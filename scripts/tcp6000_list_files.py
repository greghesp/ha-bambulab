#!/usr/bin/env python3
"""Connect to a printer's port 6000 file-access service and recursively list
every file visible through it.

Uses the printer's own media-ability reply (cmdtype 7) for the storage
names - no alias expansion or fallback candidates - and lists each of them
recursively, descending into every directory the printer reports. Results
are deduplicated by path, because some firmwares ignore the storage
parameter and return the same listing for every name.

Usage:
    uv run python scripts/tcp6000_list_files.py <printer_ip> <access_code> [--insecure]
    uv run python scripts/tcp6000_list_files.py <printer_ip> <access_code> <path> [--insecure]
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import random
import socket
import ssl
import struct
import sys
import time
import zipfile
from datetime import UTC, datetime
from typing import Any
from xml.etree import ElementTree

MAGIC_LOGIN = 0x0101013F
MAGIC_CTRL = 0x0102013F
MTYPE_CTRL_SETUP = 12291
MTYPE_CTRL_JSON = 12289
RESULT_OK = 0
RESULT_CONTINUE = 1

# The job files the old on-demand loader asked for.
METADATA_DIR = "/data/Metadata"
PLATE = 1


def _build_frame_header(payload_len: int, magic: int, seq: int) -> bytes:
    header = bytearray(16)
    struct.pack_into("<I", header, 0, payload_len)
    struct.pack_into("<I", header, 4, magic)
    struct.pack_into("<I", header, 8, seq)
    return bytes(header)


def _build_login_payload(username: str, access_code: str) -> bytes:
    user = username.encode("ascii", errors="replace")[:8].ljust(8, b"\0")
    code = access_code.encode("ascii", errors="replace")[:8].ljust(8, b"\0")
    return user + code


def _build_ctrl_setup_json(pid: str) -> bytes:
    payload = {
        "sequence": 0,
        "mtype": MTYPE_CTRL_SETUP,
        "req": {
            "t_av": 1,
            "mtype": MTYPE_CTRL_JSON,
            "peer_t": 3,
            "pid": pid,
            "ver": "02.03.00.00",
        },
    }
    return json.dumps(payload, separators=(",", ":")).encode("ascii")


def _wrap_ctrl_json(obj: dict[str, Any]) -> bytes:
    if "mtype" not in obj:
        obj = {"mtype": MTYPE_CTRL_JSON, **obj}
    return json.dumps(obj, separators=(",", ":")).encode("utf-8")


def _json_prefix_end(data: bytes) -> int | None:
    if not data.startswith(b"{"):
        return None

    depth = 0
    in_str = False
    escaped = False
    for idx, byte in enumerate(data):
        if in_str:
            if escaped:
                escaped = False
            elif byte == ord("\\"):
                escaped = True
            elif byte == ord('"'):
                in_str = False
            continue
        if byte == ord('"'):
            in_str = True
        elif byte == ord("{"):
            depth += 1
        elif byte == ord("}"):
            depth -= 1
            if depth == 0:
                return idx + 1
    return None


def _split_json_and_binary(data: bytes) -> tuple[dict[str, Any] | None, bytes]:
    json_end = _json_prefix_end(data)
    if json_end is None:
        return None, data

    try:
        payload = json.loads(data[:json_end].decode("utf-8"))
    except UnicodeDecodeError:
        return None, data
    except json.JSONDecodeError:
        return None, data

    binary_start = json_end
    if data[binary_start : binary_start + 2] == b"\n\n":
        binary_start += 2
    elif data[binary_start : binary_start + 4] == b"\r\n\r\n":
        binary_start += 4

    if not isinstance(payload, dict):
        return None, data[binary_start:]
    return payload, data[binary_start:]


def create_local_ssl_context():
    """Same as pybambu: trust the bundled printer certs, cap TLS at 1.2."""
    directory_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "custom_components",
        "bambu_lab",
        "pybambu",
        "certs",
    )
    context = ssl.create_default_context()
    for filename in os.listdir(directory_path):
        if filename.endswith(".cert"):
            context.load_verify_locations(cafile=os.path.join(directory_path, filename))

    # Ignore "CA cert does not include key usage extension" error since python 3.13
    context.verify_flags &= ~ssl.VERIFY_X509_STRICT
    context.check_hostname = False
    context.maximum_version = ssl.TLSVersion.TLSv1_2
    return context


def ordered_unique(values: list[str]) -> list[str]:
    out: list[str] = []
    for value in values:
        if value not in out:
            out.append(value)
    return out


class Tcp6000Lister:
    """Minimal standalone client for the printer's TCP 6000 file-access service."""

    def __init__(self, host: str, access_code: str, verify_ssl: bool = True):
        self._host = host
        self._access_code = access_code
        self._ssl: ssl.SSLSocket | None = None
        self._frame_seq = random.randint(1, 0x7FFFFFFF)
        self._cmd_seq = 1
        if verify_ssl:
            self._ctx = create_local_ssl_context()
        else:
            self._ctx = ssl.SSLContext(ssl.PROTOCOL_TLS)
            self._ctx.check_hostname = False
            self._ctx.verify_mode = ssl.CERT_NONE
            self._ctx.maximum_version = ssl.TLSVersion.TLSv1_2

    def _next_frame_seq(self) -> int:
        seq = self._frame_seq
        self._frame_seq += 1
        return seq

    def _next_cmd_seq(self) -> int:
        seq = self._cmd_seq
        self._cmd_seq += 1
        return seq

    @property
    def _pid(self) -> str:
        return f"{self._frame_seq & 0xFFFFFFFF:08x}"

    def _send_frame(self, magic: int, payload: bytes) -> None:
        if self._ssl is None:
            raise RuntimeError("TCP 6000 session is not connected")
        header = _build_frame_header(len(payload), magic, self._next_frame_seq())
        self._ssl.sendall(header)
        if payload:
            self._ssl.sendall(payload)

    def _read_exact(self, length: int, timeout: float | None = None) -> bytes:
        if self._ssl is None:
            raise RuntimeError("TCP 6000 session is not connected")
        original_timeout = self._ssl.gettimeout()
        if timeout is not None:
            self._ssl.settimeout(timeout)
        try:
            data = bytearray()
            while len(data) < length:
                chunk = self._ssl.recv(length - len(data))
                if not chunk:
                    raise RuntimeError("TCP 6000 connection closed by printer")
                data.extend(chunk)
            return bytes(data)
        finally:
            if timeout is not None:
                self._ssl.settimeout(original_timeout)

    def _read_frame(self, timeout: float | None = None) -> tuple[int, int, bytes]:
        header = self._read_exact(16, timeout)
        payload_len = struct.unpack_from("<I", header, 0)[0]
        magic = struct.unpack_from("<I", header, 4)[0]
        sequence = struct.unpack_from("<I", header, 8)[0]
        payload = self._read_exact(payload_len, timeout) if payload_len else b""
        return magic, sequence, payload

    def connect(self) -> None:
        if self._ssl is not None:
            return
        print(f"Connecting to {self._host}:6000 ...")
        raw = socket.create_connection((self._host, 6000), timeout=5.0)
        try:
            self._ssl = self._ctx.wrap_socket(raw, server_hostname=self._host)
            self._ssl.settimeout(20.0)
            self._handshake()
        except Exception:
            if self._ssl is not None:
                try:
                    self._ssl.close()
                except Exception:
                    pass
            try:
                raw.close()
            except Exception:
                pass
            self._ssl = None
            raise

    def _handshake(self) -> None:
        self._send_frame(MAGIC_LOGIN, _build_login_payload("bblp", self._access_code))
        try:
            self._read_frame(timeout=2.0)
        except Exception as e:
            raise RuntimeError(f"TCP 6000 login failed: {e}") from e

        self._send_frame(MAGIC_CTRL, _build_ctrl_setup_json(self._pid))
        try:
            _magic, _seq, payload = self._read_frame(timeout=3.0)
            reply, _binary = _split_json_and_binary(payload)
        except Exception as e:
            raise RuntimeError(f"TCP 6000 setup failed: {e}") from e

        if not reply or int(reply.get("result", -1)) != RESULT_OK:
            raise RuntimeError(f"TCP 6000 setup failed with reply {reply}")
        print("Handshake OK")

    def _send_ctrl_request(self, cmdtype: int, req: dict[str, Any]) -> int:
        self.connect()
        sequence = self._next_cmd_seq()
        self._send_frame(
            MAGIC_CTRL,
            _wrap_ctrl_json({"cmdtype": cmdtype, "sequence": sequence, "req": req}),
        )
        return sequence

    def _read_matching_reply(
        self, cmdtype: int, sequence: int, timeout: float = 15.0
    ) -> tuple[dict[str, Any], bytes]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            remaining = max(0.1, deadline - time.monotonic())
            _magic, _seq, payload = self._read_frame(timeout=remaining)
            reply, binary = _split_json_and_binary(payload)
            if not reply:
                continue
            if int(reply.get("sequence", -1)) != sequence:
                continue
            if int(reply.get("cmdtype", cmdtype)) != cmdtype:
                continue
            return reply, binary
        raise RuntimeError(
            f"TCP 6000 timed out waiting for cmdtype={cmdtype} sequence={sequence}"
        )

    def media_ability(self) -> list[str]:
        """cmdtype 7: which storages this printer supports for media."""
        sequence = self._send_ctrl_request(7, {"peer": "studio", "api_version": 2})
        reply, _binary = self._read_matching_reply(7, sequence, timeout=8.0)
        if int(reply.get("result", -1)) != RESULT_OK:
            raise RuntimeError(
                f"TCP 6000 media ability failed with result={reply.get('result')}"
            )

        reply_body = reply.get("reply")
        storages: list[str] = []
        if isinstance(reply_body, list):
            storages = [str(item) for item in reply_body]
        elif isinstance(reply_body, dict):
            for key in ("upload_storage", "storage", "storage_list", "storages"):
                value = reply_body.get(key)
                if isinstance(value, list):
                    storages = [str(item) for item in value]
                    break
            if not storages and isinstance(reply_body.get("ability"), dict):
                ability = reply_body["ability"]
                for key in ("upload_storage", "storage", "storage_list", "storages"):
                    value = ability.get(key)
                    if isinstance(value, list):
                        storages = [str(item) for item in value]
                        break
        return ordered_unique(storages)

    def list_dir(
        self,
        storage: str,
        directory: str | None,
        media_type: str | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        """cmdtype 1 (LIST_INFO) for one directory on one storage.

        Returns {"files": [...], "dirs": [...]} with the raw reply items.
        """
        req: dict[str, Any] = {
            "api_version": 2,
            "notify": "DETAIL",
        }
        if media_type is not None:
            req["type"] = media_type
        if storage:
            req["storage"] = storage
        if directory:
            req["path"] = directory
        sequence = self._send_ctrl_request(1, req)
        reply, _binary = self._read_matching_reply(1, sequence, timeout=timeout)
        result = int(reply.get("result", -1))
        if result != RESULT_OK:
            raise RuntimeError(f"LIST_INFO result={result}")
        body = reply.get("reply") or {}
        files = body.get("file_lists")
        dirs = body.get("dirs") or body.get("directories") or []
        return {
            "files": files if isinstance(files, list) else [],
            "dirs": dirs if isinstance(dirs, list) else [],
        }

    def download(self, path: str) -> bytes:
        """cmdtype 4, sent and checked as Tcp6000MediaSource.download_file does."""
        sequence = self._send_ctrl_request(4, {"path": path, "offset": 0})
        data = bytearray()
        while True:
            reply, chunk = self._read_matching_reply(4, sequence, timeout=120.0)
            response = reply.get("reply") or {}
            if chunk and not response.get("mem_dl_param_size"):
                data.extend(chunk)
            result = int(reply.get("result", -1))
            if result == RESULT_CONTINUE:
                continue
            if result != RESULT_OK:
                raise RuntimeError(f"download result={result}")
            break
        total = int(response.get("total") or len(data))
        if len(data) != total:
            raise RuntimeError(f"size mismatch: {len(data)} != {total}")
        md5 = str(response.get("file_md5") or "").lower()
        if md5 and hashlib.md5(data).hexdigest() != md5:
            raise RuntimeError("md5 mismatch")
        return bytes(data)

    def get_project_file(self, rel_path: str, number: int) -> bytes:
        """cmdtype 4 on mem:/16, with a second JSON block naming the file."""
        param = json.dumps(
            {
                "sequence_id": number,
                "version": 1,
                "peer_host": "studio",
                "command": "get_project_file",
                "file_rel_path": rel_path,
            },
            separators=(",", ":"),
        ).encode("utf-8")
        self.connect()
        sequence = self._next_cmd_seq()
        request = {"path": "mem:/16", "offset": 0, "mem_dl_param_size": len(param)}
        envelope = _wrap_ctrl_json({"cmdtype": 4, "sequence": sequence, "req": request})
        self._send_frame(MAGIC_CTRL, envelope + b"\n\n" + param)

        data = bytearray()
        status = ""
        while True:
            reply, chunk = self._read_matching_reply(4, sequence, timeout=30.0)
            response = reply.get("reply") or {}
            if response.get("mem_dl_param_size"):
                # The printer's answer to the second block, not file content.
                status = chunk.decode("utf-8", "replace")
            else:
                data.extend(chunk)
            result = int(reply.get("result", -1))
            if result == RESULT_CONTINUE:
                continue
            if result != RESULT_OK:
                raise RuntimeError(f"result={result} {status}".strip())
            break
        if not data:
            raise RuntimeError(f"no data {status}".strip())
        return bytes(data)

    def sub_file(self, request: dict[str, Any]) -> bytes:
        """cmdtype 2: entries from inside a 3mf, without downloading the file."""
        sequence = self._send_ctrl_request(2, request)
        data = bytearray()
        while True:
            reply, chunk = self._read_matching_reply(2, sequence, timeout=30.0)
            data.extend(chunk)
            result = int(reply.get("result", -1))
            if result == RESULT_CONTINUE:
                continue
            if result != RESULT_OK or not data:
                raise RuntimeError(f"result={result} reply={reply.get('reply')}")
            return bytes(data)

    def close(self) -> None:
        if self._ssl is not None:
            try:
                self._ssl.close()
            except Exception:
                pass
            self._ssl = None


def _item_path(item: Any) -> str | None:
    """Best-effort path/name extracted from a raw LIST_INFO reply item."""
    if isinstance(item, dict):
        path = item.get("path") or item.get("name")
        if path:
            return str(path)
    elif isinstance(item, str) and item:
        return item
    return None


def _format_size(size: Any) -> str:
    """Human-readable file size."""
    if size is None:
        return "?"
    try:
        size = int(size)
    except TypeError, ValueError:
        return str(size)
    if size < 1024:
        return f"{size} B"
    elif size < 1024 * 1024:
        return f"{size / 1024:.1f} KiB"
    elif size < 1024 * 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MiB"
    else:
        return f"{size / (1024 * 1024 * 1024):.2f} GiB"


def _format_time(item: dict[str, Any]) -> str:
    """Human-readable timestamp from a raw LIST_INFO reply item."""
    # Try Unix timestamp first
    ts = item.get("time")
    if ts:
        try:
            dt = datetime.fromtimestamp(int(ts), tz=UTC)
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        except TypeError, ValueError, OSError:
            pass
    # Try date string
    date_val = item.get("date")
    if isinstance(date_val, str) and date_val:
        return date_val
    return "?"


def list_storage_files(
    lister: Tcp6000Lister, storage: str, media_types: list[str]
) -> dict[str, dict[str, Any]]:
    """All files under one storage, recursing into every directory.

    Queries each media type and merges the results, deduplicated by path.
    """
    files: dict[str, dict[str, Any]] = {}
    visited_dirs: set[str] = set()

    def recurse(directory: str | None) -> None:
        canonical_dir = (directory or "").rstrip("/")
        if canonical_dir in visited_dirs:
            return
        visited_dirs.add(canonical_dir)
        for media_type in media_types:
            try:
                listing = lister.list_dir(storage, directory, media_type)
            except Exception as e:
                print(
                    f"  storage={storage!r} dir={canonical_dir!r} "
                    f"type={media_type!r}: {type(e).__name__}: {e}"
                )
                continue
            for item in listing["files"]:
                path = _item_path(item)
                if path is not None:
                    files[path] = item if isinstance(item, dict) else {"path": path}
            child_dirs: list[str] = []
            for item in listing["dirs"]:
                child = _item_path(item)
                if child is not None:
                    child_dirs.append(child.rstrip("/"))
            for child in sorted(child_dirs):
                recurse(child)

    recurse(None)
    return files


def fetch_project_files(lister: Tcp6000Lister) -> None:
    """Ask for the active job's files as Bambu Studio's skip-object dialog does."""
    print("\nTCP 6000, get_project_file for the active job")
    names = [
        "slice_info.config",
        "model_settings.config",
        f"pick_{PLATE}.png",
        f"plate_{PLATE}.png",
        f"plate_{PLATE}.gcode",
        f"plate_{PLATE}.gcode.md5",
        f"plate_{PLATE}.json",
        "project_settings.config",
    ]
    for number, name in enumerate(names, 1):
        path = f"Metadata/{name}"
        try:
            data = lister.get_project_file(path, number)
        except Exception as e:
            print(f"  FAIL  {path}  ({type(e).__name__}: {e})")
            continue
        print(f"  OK    {path}  ({_format_size(len(data))})")


def fetch_tcp6000(lister: Tcp6000Lister) -> None:
    print(f"\nTCP 6000, by exact path from {METADATA_DIR}")

    def fetch(name: str) -> bool:
        path = f"{METADATA_DIR}/{name}"
        try:
            data = lister.download(path)
        except Exception as e:
            print(f"  FAIL  {path}  ({type(e).__name__}: {e})")
            return False
        print(f"  OK    {path}  ({_format_size(len(data))})")
        return bool(data)

    fetch(f"plate_{PLATE}.png")
    fetch(f"plate_{PLATE}.json")
    for name in ordered_unique([f"pick_{PLATE}.png", "pick_1.png"]):
        if fetch(name):
            break
    fetch(f"plate_{PLATE}.gcode.md5")
    fetch("slice_info.config")
    fetch("project_settings.config")


def fetch_sub_files(lister: Tcp6000Lister, path: str) -> None:
    """Get a 3mf's details and thumbnail the way Bambu Studio's file list does."""
    print(f"\nSUB_FILE for {path}")
    try:
        storages = lister.media_ability()
    except Exception as e:
        print(f"  media ability failed: {e}")
        storages = []
    members = [
        "_rels/.rels",
        "3D/3dmodel.model",
        "Metadata/model_settings.config",
        "Metadata/slice_info.config",
        "Metadata/project_settings.config",
    ]
    for storage in ordered_unique(["internal", *storages, ""]):
        extra = {"storage": storage} if storage else {}
        try:
            data = lister.sub_file(
                {"paths": [f"{path}#{m}" for m in members], "zip": True, **extra}
            )
        except Exception as e:
            print(f"  FAIL  metadata, storage={storage!r}  ({e})")
            continue
        break
    else:
        return

    stem = os.path.basename(path)
    with open(f"{stem}.metadata.zip", "wb") as handle:
        handle.write(data)
    print(f"  OK    metadata, storage={storage!r}  -> {stem}.metadata.zip")

    thumbnail = "Metadata/plate_1.png"
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = archive.namelist()
            print(f"  entries: {names}")
            if "Metadata/slice_info.config" in names:
                root = ElementTree.fromstring(
                    archive.read("Metadata/slice_info.config")
                )
                for item in root.iter("metadata"):
                    if item.get("key") in ("index", "prediction", "weight"):
                        print(f"    {item.get('key')}: {item.get('value')}")
            if "_rels/.rels" in names:
                for rel in ElementTree.fromstring(archive.read("_rels/.rels")):
                    if rel.get("Type", "").endswith("/metadata/thumbnail"):
                        thumbnail = rel.get("Target", "").lstrip("/")
                        break
    except Exception as e:
        print(f"  could not read the reply: {type(e).__name__}: {e}")

    try:
        image = lister.sub_file({"paths": [f"{path}#{thumbnail}"], **extra})
    except Exception as e:
        print(f"  FAIL  {thumbnail}  ({e})")
        return
    name = f"{stem}.{os.path.basename(thumbnail)}"
    with open(name, "wb") as handle:
        handle.write(image)
    print(f"  OK    {thumbnail}  ({_format_size(len(image))}) -> {name}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Recursively list every file visible over printer port 6000, "
            "descending into all directories."
        )
    )
    parser.add_argument("host", help="printer IP address")
    parser.add_argument("access_code", help="printer access code")
    parser.add_argument(
        "path",
        nargs="?",
        help="download this file instead of listing: a path from the listing, or "
        "Metadata/<name> for a file of the active job",
    )
    parser.add_argument(
        "-o",
        "--output",
        help="local file to write when downloading (default: the path's basename in the current directory)",
    )
    parser.add_argument(
        "--insecure", action="store_true", help="skip certificate verification"
    )
    args = parser.parse_args()

    lister = Tcp6000Lister(args.host, args.access_code, verify_ssl=not args.insecure)
    try:
        lister.connect()

        if args.path:
            # Try this first: it can work for files the download below refuses.
            if args.path.lower().endswith(".3mf"):
                fetch_sub_files(lister, args.path)

            dest = args.output or os.path.basename(args.path) or "downloaded_file"
            print(f"Downloading {args.path} -> {dest} ...")
            # A relative Metadata/ name is a file of the active project, which
            # the printer only serves through get_project_file.
            if args.path.startswith("Metadata/"):
                data = lister.get_project_file(args.path, 1)
            else:
                data = lister.download(args.path)
            with open(dest, "wb") as handle:
                handle.write(data)
            print(f"Saved {dest} ({_format_size(len(data))})")
            return 0

        try:
            ability = lister.media_ability()
            print(f"Media ability storages: {ability}")
        except Exception as e:
            print(
                f"Media ability probe failed ({e}); listing with no storage parameter"
            )
            ability = [""]

        # Try all storage × type combinations and merge everything.
        # The printer rejects some combinations (e.g. timelapse on emmc),
        # so we just collect what works. "internal" is included explicitly:
        # timelapse videos live on a mount the ability reply doesn't report.
        seen_paths: set[str] = set()
        for storage in ["", "internal"] + ability:
            for media_type in ["model", "timelapse"]:
                try:
                    files = list_storage_files(lister, storage, [media_type])
                except Exception as e:
                    print(
                        f"  storage={storage!r} type={media_type!r}: {type(e).__name__}: {e}"
                    )
                    continue
                for path in sorted(files):
                    if path in seen_paths:
                        continue
                    seen_paths.add(path)
                    item = files[path]
                    size_str = _format_size(item.get("size"))
                    time_str = _format_time(item)
                    print(f"  {size_str:>10}  {time_str}  {path}")

        fetch_tcp6000(lister)
        fetch_project_files(lister)
        lister.close()

        return 0
    except Exception as e:
        print(f"Error: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    finally:
        lister.close()


if __name__ == "__main__":
    sys.exit(main())
