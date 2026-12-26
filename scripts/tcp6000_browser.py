#!/usr/bin/env python3
"""Connect to a printer's port 6000 file-access service and list the files
that ha-bambulab reads from it, per storage and directory.

Mirrors pybambu's Tcp6000MediaSource handshake and LIST_INFO requests
(custom_components/bambu_lab/pybambu/media_sources.py), including the
media-ability probe and the storage fallback candidates.

Usage:
    uv run python scripts/tcp6000_browser.py <printer_ip> <access_code> [--insecure]
"""

from __future__ import annotations

import argparse
import json
import os
import random
import socket
import ssl
import struct
import sys
import time
from typing import Any

MAGIC_LOGIN = 0x0101013F
MAGIC_CTRL = 0x0102013F
MTYPE_CTRL_SETUP = 12291
MTYPE_CTRL_JSON = 12289
RESULT_OK = 0

INTERNAL_STORAGES = {"internal", "emmc"}
EXTERNAL_STORAGES = {"", "external", "udisk", "sdcard", "usb"}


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
    except UnicodeDecodeError, json.JSONDecodeError:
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


class Tcp6000Browser:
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
        self._ssl.sendall(
            _build_frame_header(len(payload), magic, self._next_frame_seq())
        )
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

    @staticmethod
    def storage_candidates(media_type: str, ability: list[str]) -> list[str]:
        """Same candidate expansion the integration's _storage_candidates uses."""
        candidates: list[str] = []
        for storage in ability:
            storage = (storage or "").lower()
            if storage in INTERNAL_STORAGES:
                candidates.extend(
                    ["internal", "emmc"]
                    if media_type != "model"
                    else ["emmc", "internal"]
                )
            elif storage in EXTERNAL_STORAGES:
                candidates.extend(["udisk", "sdcard", "usb", "external", ""])
            else:
                candidates.append(storage)

        if media_type == "model":
            candidates.extend(
                ["emmc", "internal", "udisk", "sdcard", "usb", "external", ""]
            )
        else:
            candidates.extend(
                ["internal", "emmc", "udisk", "sdcard", "usb", "external", ""]
            )
        return ordered_unique(candidates)

    def list_files(self, media_type: str, storage: str) -> list[dict[str, Any]]:
        """cmdtype 1 (LIST_INFO) for one media type on one storage."""
        req: dict[str, Any] = {
            "type": media_type,
            "api_version": 2,
            "notify": "DETAIL",
        }
        if storage:
            req["storage"] = storage
        sequence = self._send_ctrl_request(1, req)
        reply, _binary = self._read_matching_reply(1, sequence, timeout=15.0)
        result = int(reply.get("result", -1))
        if result != RESULT_OK:
            print(f"  storage={storage!r}: LIST_INFO result={result}")
            return []
        raw_files = (reply.get("reply") or {}).get("file_lists", [])
        return raw_files if isinstance(raw_files, list) else []

    def close(self) -> None:
        if self._ssl is not None:
            try:
                self._ssl.close()
            except Exception:
                pass
            self._ssl = None


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "List the files ha-bambulab reads over printer port 6000, "
            "grouped by storage and directory."
        )
    )
    parser.add_argument("host", help="printer IP address")
    parser.add_argument("access_code", help="printer access code")
    parser.add_argument(
        "--insecure", action="store_true", help="skip certificate verification"
    )
    args = parser.parse_args()

    browser = Tcp6000Browser(args.host, args.access_code, verify_ssl=not args.insecure)
    try:
        browser.connect()

        try:
            ability = browser.media_ability()
            print(f"Media ability storages: {ability}")
        except Exception as e:
            print(f"Media ability probe failed ({e}); using storage fallbacks")
            ability = []

        for media_type in ("model", "timelapse"):
            print(f"\n=== {media_type} ===")
            seen: set[str] = set()
            for storage in browser.storage_candidates(media_type, ability):
                try:
                    files = browser.list_files(media_type, storage)
                except Exception as e:
                    print(f"  storage={storage!r}: {type(e).__name__}: {e}")
                    continue
                for item in files:
                    if not isinstance(item, dict):
                        continue
                    path = str(item.get("path") or item.get("name") or "?")
                    name = str(item.get("name") or item.get("filename") or path)
                    item_storage = str(item.get("storage") or storage)
                    size = item.get("size")
                    directory = path.rsplit("/", 1)[0] if "/" in path else "(root)"
                    key = (item_storage, directory)
                    if key not in seen:
                        seen.add(key)
                        print(f"  storage={item_storage!r} directory={directory!r}")
                    print(f"    {path} ({size} bytes)")
            if not seen:
                print("  (no files found)")

        return 0
    except Exception as e:
        print(f"Error: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    finally:
        browser.close()


if __name__ == "__main__":
    sys.exit(main())
