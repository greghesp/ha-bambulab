from __future__ import annotations

import ftplib
import hashlib
import io
import json
import os
import random
import re
import socket
import ssl
import struct
import time
import zipfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .const import LOGGER

ProgressCallback = Callable[[int], None]
INTERNAL_STORAGES = {"internal", "emmc"}
EXTERNAL_STORAGES = {"", "external", "udisk", "sdcard", "usb"}


class RemoteMediaError(Exception):
    """Raised when a remote media source cannot complete an operation."""


class _StreamAborted(Exception):
    """Internal: the streaming reader stopped the transfer."""


@dataclass(frozen=True)
class RemoteMediaFile:
    name: str
    path: str
    size: int
    media_type: str
    source: str
    storage: str = ""
    modified: datetime | None = None

    @property
    def sort_time(self) -> datetime:
        return self.modified or datetime.fromtimestamp(0, UTC)

    @property
    def basename(self) -> str:
        if self.name:
            return self.name
        normalized = self.path.replace("\\", "/").rstrip("/")
        return normalized.rsplit("/", 1)[-1]


def ordered_unique(values: Iterable[str]) -> list[str]:
    out: list[str] = []
    for value in values:
        if value not in out:
            out.append(value)
    return out


def canonical_storage(storage: str) -> str:
    normalized = (storage or "").lower()
    if normalized in INTERNAL_STORAGES:
        return "internal"
    if normalized in EXTERNAL_STORAGES:
        return "external"
    return normalized


def storage_cache_segment(storage: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", canonical_storage(storage))


def sort_newest_first(files: Iterable[RemoteMediaFile]) -> list[RemoteMediaFile]:
    return sorted(
        files,
        key=lambda file: (file.sort_time, file.size),
        reverse=True,
    )


class RemoteMediaSource:
    # Whether the printer says it will serve files from its internal model folders.
    allow_internal_model_download: bool = False

    name = "remote"

    def list_files(
        self,
        media_type: str,
        extensions: list[str],
        search_paths: list[str] | None = None,
    ) -> list[RemoteMediaFile]:
        raise NotImplementedError

    def download_file(
        self,
        remote_file: RemoteMediaFile,
        local_path: str | Path,
        progress_callback: ProgressCallback | None = None,
    ) -> int:
        raise NotImplementedError

    def close(self) -> None:
        pass


# An FTP listing shows the time instead of the year for files from about the last six months.
# The printer's clock can run ahead of ours (time zone, drift), so a date up to this far in the
# future is taken as it is; a date further ahead is from the year before.
FTP_LISTING_MAX_CLOCK_AHEAD = timedelta(days=31)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _parse_ftp_timestamp(timestamp_str: str, has_year: bool) -> datetime:
    """Parse the date column of an FTP LIST line. Raises ValueError if it isn't a date."""
    if has_year:
        timestamp = datetime.strptime(timestamp_str, "%b %d %Y")
        return timestamp.replace(tzinfo=UTC)

    # Without a year the file is recent: take the latest year that doesn't put it too far in the
    # future. Parsing with the year included also accepts Feb 29, which fails on its own.
    utc_time_now = _utc_now()
    for year in (utc_time_now.year + 1, utc_time_now.year, utc_time_now.year - 1):
        try:
            timestamp = datetime.strptime(f"{year} {timestamp_str}", "%Y %b %d %H:%M")
        except ValueError:
            continue  # Feb 29 in a year without one
        timestamp = timestamp.replace(tzinfo=UTC)
        if timestamp <= utc_time_now + FTP_LISTING_MAX_CLOCK_AHEAD:
            return timestamp
    raise ValueError(f"no recent year fits FTP date '{timestamp_str}'")


def _join_ftp_path(path: str, filename: str) -> str:
    if path == "/":
        return f"/{filename}"
    return f"{path.rstrip('/')}/{filename}"


def _parse_ftp_list_line(
    media_type: str,
    path: str,
    line: str,
    extensions: list[str],
) -> RemoteMediaFile | None:
    pattern_with_time = (
        r"^\S+\s+\d+\s+\S+\s+\S+\s+(\d+)\s+(\S+\s+\d+\s+\d+:\d+)\s+(.+)$"
    )
    pattern_with_year = r"^\S+\s+\d+\s+\S+\s+\S+\s+(\d+)\s+(\S+\s+\d+\s+\d+)\s+(.+)$"

    for pattern, has_year in ((pattern_with_time, False), (pattern_with_year, True)):
        match = re.match(pattern, line)
        if not match:
            continue
        size_str, timestamp_str, filename = match.groups()
        extension = os.path.splitext(filename)[1].lower()
        if extension not in extensions:
            return None
        try:
            modified = _parse_ftp_timestamp(timestamp_str, has_year)
        except ValueError:
            # One odd line must not end the listing: retrlines stops at the first exception.
            LOGGER.debug(f"UNPARSEABLE FTP LIST DATE: '{timestamp_str}'")
            return None
        return RemoteMediaFile(
            name=filename,
            path=_join_ftp_path(path, filename),
            size=int(size_str),
            media_type=media_type,
            source=Ftps990MediaSource.name,
            storage="external",
            modified=modified,
        )

    LOGGER.debug(f"UNEXPECTED FTP LIST LINE FORMAT: '{line}'")
    return None


class Ftps990MediaSource(RemoteMediaSource):
    name = "ftps990"

    def __init__(self, client):
        self._client = client
        self._ftp: ftplib.FTP | None = None

    def _connection(self):
        if self._ftp is None:
            self._ftp = self._client.ftp_connection()
        return self._ftp

    def _drop_connection(self) -> None:
        """Abandon the cached FTPS connection and let the next _connection()
        reconnect.

        A RETR stopped early - a streamed transfer the reader cut short -
        leaves the control channel out of step: ftplib never drains the rest
        of the data connection, so the printer's transfer-complete reply is
        missed and the next command on that connection fails. A fresh
        connection per streamed file is the safe reset."""
        ftp = self._ftp
        self._ftp = None
        if ftp is not None:
            try:
                ftp.close()
            except Exception:
                pass

    def list_files(
        self,
        media_type: str,
        extensions: list[str],
        search_paths: list[str] | None = None,
    ) -> list[RemoteMediaFile]:
        if not self._client.ftp_enabled:
            return []

        paths = search_paths
        if paths is None:
            if media_type == "timelapse":
                paths = ["/timelapse"]
            elif media_type == "model":
                paths = ["/cache/", "/"]
            else:
                paths = ["/"]

        ftp = self._connection()
        files: list[RemoteMediaFile] = []
        for path in paths:
            try:
                ftp.retrlines(
                    f"LIST {path}",
                    lambda line, path=path: (
                        files.append(file)
                        if (
                            file := _parse_ftp_list_line(
                                media_type, path, line, extensions
                            )
                        )
                        is not None
                        else None
                    ),
                )
            except ftplib.error_perm as e:
                # The printer answered that it can't list this folder.
                LOGGER.debug(f"FTPS list refused for {path}: {e}")
            except Exception:
                # No answer is not an empty folder: the caller must not take the
                # missing files as deleted. The connection can't be trusted either.
                self._drop_connection()
                raise
        return files

    def download_file(
        self,
        remote_file: RemoteMediaFile,
        local_path: str | Path,
        progress_callback: ProgressCallback | None = None,
        streaming_reader=None,
    ) -> int:
        """Download a remote file over FTPS.

        With a ``streaming_reader`` (a StreamingZipReader) the transfer is
        fed through the reader instead of written to disk: the reader keeps
        the entries it is told to and stops the transfer as soon as it says
        so - which is how the metadata pass stops at the archive's gcode
        without moving the rest of it. No size check applies to a streamed
        transfer: the reader only saw a prefix of the archive.
        """
        ftp = self._connection()
        if streaming_reader is not None:
            total_downloaded = 0

            def read_with_stream(data: bytes) -> None:
                nonlocal total_downloaded, streaming_reader
                total_downloaded += len(data)
                if not streaming_reader.feed(data):
                    # The reader stopped: abort the FTP transfer.
                    raise _StreamAborted()

            try:
                ftp.retrbinary(f"RETR {remote_file.path}", read_with_stream)
            except _StreamAborted:
                pass
            finally:
                # An aborted or failed transfer leaves the connection unusable.
                self._drop_connection()
            streaming_reader.feed(None)
            return total_downloaded

        expected_size = int(remote_file.size or ftp.size(remote_file.path))
        target = Path(local_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        total_downloaded = 0
        last_percentage = -1

        with open(target, "wb") as file:

            def write_with_progress(data: bytes) -> None:
                nonlocal total_downloaded, last_percentage
                file.write(data)
                total_downloaded += len(data)
                if expected_size > 0 and progress_callback:
                    percentage = int((total_downloaded / expected_size) * 100)
                    if percentage != last_percentage:
                        progress_callback(percentage)
                        last_percentage = percentage

            ftp.retrbinary(f"RETR {remote_file.path}", write_with_progress)
            file.flush()

        local_size = target.stat().st_size
        if expected_size > 0 and local_size != expected_size:
            raise RemoteMediaError(
                f"FTPS download size mismatch for {remote_file.path}: {local_size} != {expected_size}"
            )
        return local_size

    def close(self) -> None:
        if self._ftp is not None:
            try:
                self._ftp.quit()
            except Exception:
                pass
            self._ftp = None


MAGIC_LOGIN = 0x0101013F
MAGIC_CTRL = 0x0102013F
MTYPE_CTRL_SETUP = 12291
MTYPE_CTRL_JSON = 12289
RESULT_CONTINUE = 1
RESULT_OK = 0
# The printer's SUB_FILE answer for a member its 3mf archive does not hold:
# result=14 with 'size': 0. Not an error to escalate - the member is simply
# absent - but a batch request naming such a member fails as a whole.
RESULT_MEMBER_NOT_FOUND = 14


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


def _parse_tcp6000_modified(item: dict[str, Any]) -> datetime | None:
    timestamp = item.get("time")
    try:
        if timestamp:
            return datetime.fromtimestamp(int(timestamp), UTC)
    except TypeError, ValueError, OSError:
        pass

    date_value = item.get("date")
    if isinstance(date_value, str) and date_value:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                return datetime.strptime(date_value[:19], fmt).replace(tzinfo=UTC)
            except ValueError:
                continue
    filename = str(
        item.get("name")
        or item.get("file")
        or item.get("filename")
        or item.get("path")
        or ""
    )
    match = re.search(
        r"(\d{4})[-_](\d{2})[-_](\d{2})[ _-](\d{2})[-_](\d{2})[-_](\d{2})",
        filename,
    )
    if match:
        try:
            year, month, day, hour, minute, second = (
                int(value) for value in match.groups()
            )
            return datetime(year, month, day, hour, minute, second, tzinfo=UTC)
        except ValueError:
            pass
    return None


class Tcp6000MediaSource(RemoteMediaSource):
    name = "tcp6000"
    _logged_internal_model_download = False

    def __init__(
        self, client, connect_timeout: float = 5.0, command_timeout: float = 20.0
    ):
        self._client = client
        self._connect_timeout = connect_timeout
        self._command_timeout = command_timeout
        self._ssl: ssl.SSLSocket | None = None
        self._frame_seq = random.randint(1, 0x7FFFFFFF)
        self._cmd_seq = 1
        # Bumped whenever a request is sent on a session whose pending replies
        # were never read (a timed-out read, a session left open by a previous
        # operation). Replies of the earlier generations are stale; skipping
        # them is expected, so they are not logged.
        self._session_gen = 0
        self._ability_storages: list[str] | None = None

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

    def _connect(self) -> None:
        if self._ssl is not None:
            return
        if not self._client.ftp_enabled:
            raise RemoteMediaError(
                "TCP 6000 media is disabled because no printer host is configured"
            )
        if self._client._access_code == "":
            raise RemoteMediaError("TCP 6000 media requires an access code")

        host = self._client._device.info.ip_address
        raw = socket.create_connection((host, 6000), timeout=self._connect_timeout)
        try:
            self._ssl = self._client.local_tls_context.wrap_socket(
                raw,
                server_hostname=self._client._serial or host,
            )
            self._ssl.settimeout(self._command_timeout)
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

    def _send_frame(self, magic: int, payload: bytes) -> None:
        if self._ssl is None:
            raise RemoteMediaError("TCP 6000 session is not connected")
        header = _build_frame_header(len(payload), magic, self._next_frame_seq())
        self._ssl.sendall(header)
        if payload:
            self._ssl.sendall(payload)

    def _read_exact(self, length: int, timeout: float | None = None) -> bytes:
        if self._ssl is None:
            raise RemoteMediaError("TCP 6000 session is not connected")

        original_timeout = self._ssl.gettimeout()
        if timeout is not None:
            self._ssl.settimeout(timeout)
        try:
            data = bytearray()
            while len(data) < length:
                chunk = self._ssl.recv(length - len(data))
                if not chunk:
                    raise RemoteMediaError("TCP 6000 connection closed by printer")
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

    def _handshake(self) -> None:
        self._send_frame(
            MAGIC_LOGIN, _build_login_payload("bblp", self._client._access_code)
        )
        try:
            self._read_frame(timeout=2.0)
        except Exception as e:
            raise RemoteMediaError(f"TCP 6000 login failed: {e}") from e

        self._send_frame(MAGIC_CTRL, _build_ctrl_setup_json(self._pid))
        try:
            _magic, _seq, payload = self._read_frame(timeout=3.0)
            reply, _binary = _split_json_and_binary(payload)
        except Exception as e:
            raise RemoteMediaError(f"TCP 6000 setup failed: {e}") from e

        if not reply or int(reply.get("result", -1)) != RESULT_OK:
            raise RemoteMediaError(f"TCP 6000 setup failed with reply {reply}")

    def _send_ctrl_request(self, cmdtype: int, req: dict[str, Any]) -> int:
        self._connect()
        # A reply of a previous request that timed out is still to come; the
        # generation marks it stale so the read below skips it quietly.
        self._session_gen += 1
        sequence = self._next_cmd_seq()
        self._send_frame(
            MAGIC_CTRL,
            _wrap_ctrl_json({"cmdtype": cmdtype, "sequence": sequence, "req": req}),
        )
        return sequence

    def _read_matching_reply(
        self,
        cmdtype: int,
        sequence: int,
        timeout: float | None = None,
    ) -> tuple[dict[str, Any], bytes]:
        deadline = time.monotonic() + (
            timeout if timeout is not None else self._command_timeout
        )
        generation = self._session_gen
        while time.monotonic() < deadline:
            remaining = max(0.1, deadline - time.monotonic())
            _magic, _seq, payload = self._read_frame(timeout=remaining)
            reply, binary = _split_json_and_binary(payload)
            if not reply:
                continue
            if (
                int(reply.get("sequence", -1)) != sequence
                or generation != self._session_gen
            ):
                # A reply of a timed-out or superseded request: expected noise,
                # not logged, because the session was torn down on purpose.
                continue
            if int(reply.get("cmdtype", cmdtype)) != cmdtype:
                LOGGER.debug(
                    f"Skipping stale TCP 6000 frame for cmdtype {reply.get('cmdtype')}"
                )
                continue
            return reply, binary
        raise RemoteMediaError(
            f"TCP 6000 timed out waiting for cmdtype={cmdtype} sequence={sequence}"
        )

    def media_ability(self) -> list[str]:
        sequence = self._send_ctrl_request(
            7,
            {"peer": "studio", "api_version": 2},
        )
        reply, _binary = self._read_matching_reply(7, sequence, timeout=8.0)
        if int(reply.get("result", -1)) != RESULT_OK:
            raise RemoteMediaError(
                f"TCP 6000 media ability failed with result={reply.get('result')}"
            )

        reply_body = reply.get("reply")
        # The flag is left out altogether when the printer will refuse, and it can
        # change while the printer is running, so it is read from every session.
        self.allow_internal_model_download = (
            isinstance(reply_body, dict)
            and reply_body.get("allow_internal_model_download") is True
        )
        if not Tcp6000MediaSource._logged_internal_model_download:
            Tcp6000MediaSource._logged_internal_model_download = True
            LOGGER.debug(
                "Internal model download is %s",
                "enabled" if self.allow_internal_model_download else "disabled",
            )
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

        self._ability_storages = ordered_unique(storages)
        # LOGGER.debug(f"TCP 6000 media ability storages: {self._ability_storages}")
        return self._ability_storages

    def _storage_candidates(self, media_type: str) -> list[str]:
        ability = self._ability_storages
        if ability is None:
            try:
                ability = self.media_ability()
            except Exception as e:
                LOGGER.debug(
                    f"TCP 6000 media ability probe failed, using storage fallbacks: {e}"
                )
                ability = []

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

    def list_files(
        self,
        media_type: str,
        extensions: list[str],
        search_paths: list[str] | None = None,
    ) -> list[RemoteMediaFile]:
        files: list[RemoteMediaFile] = []
        # Some firmwares ignore the storage parameter and return the same listing
        # for every name (see scripts/tcp6000_list_files.py); dedup by path so a
        # file listed under several storage aliases is only returned once.
        seen_paths: set[str] = set()
        # The printer's own sample models (/userdata/model/bbl/) are never worth
        # caching, and are filtered out here so listings count only real models.
        built_in_prefix = "/userdata/model/bbl/"
        # Per-storage failures are probe noise: most storage names don't exist on
        # most printers. Only log them when every attempt fails.
        failures: list[str] = []
        for storage in self._storage_candidates(media_type):
            req: dict[str, Any] = {
                "type": media_type,
                "api_version": 2,
                "notify": "DETAIL",
            }
            if storage:
                req["storage"] = storage

            try:
                sequence = self._send_ctrl_request(1, req)
                reply, _binary = self._read_matching_reply(1, sequence, timeout=15.0)
                result = int(reply.get("result", -1))
                if result != RESULT_OK:
                    failures.append(f"{media_type}/{storage}: result={result}")
                    continue
                raw_files = (reply.get("reply") or {}).get("file_lists", [])
                if not isinstance(raw_files, list):
                    continue

                for item in raw_files:
                    if not isinstance(item, dict):
                        continue
                    name = str(
                        item.get("name")
                        or item.get("file")
                        or item.get("filename")
                        or ""
                    )
                    path = str(item.get("path") or "")
                    basename = (
                        name or path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
                    )
                    extension = os.path.splitext(basename)[1].lower()
                    if extension not in extensions:
                        continue
                    path = path or basename
                    if path in seen_paths:
                        continue
                    if media_type == "model" and path.replace(
                        "\\", "/"
                    ).lower().startswith(built_in_prefix):
                        continue
                    modified = _parse_tcp6000_modified(item)
                    if modified is None:
                        LOGGER.debug(
                            "Ignoring remote %s '%s': listing has no modification time",
                            media_type,
                            path,
                        )
                        continue
                    seen_paths.add(path)
                    item_storage = str(item.get("storage") or "")
                    files.append(
                        RemoteMediaFile(
                            name=basename,
                            path=path,
                            size=int(item.get("size") or 0),
                            media_type=media_type,
                            source=self.name,
                            storage=item_storage or storage or "external",
                            modified=modified,
                        )
                    )
            except Exception as e:
                failures.append(f"{media_type}/{storage}: {type(e).__name__}: {e}")

        if failures and not files:
            LOGGER.debug(
                f"TCP 6000 list found nothing for {media_type}; every storage "
                f"attempt failed: {'; '.join(failures)}"
            )

        return files

    @staticmethod
    def read_zip_entries(data: bytes) -> tuple[dict[str, bytes], dict[str, str]]:
        """The entries of a SUB_FILE zip reply, by lower-cased entry name.

        The reply is a zip archive holding the requested members. Returns the entry
        contents and, separately, the archive's full name-to-name mapping so a
        caller can see which requested entries the archive actually provided."""
        entries: dict[str, bytes] = {}
        names: dict[str, str] = {}
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                names = {name.lower(): name for name in archive.namelist()}
                for entry_name in names.values():
                    with archive.open(entry_name) as member:
                        entries[entry_name.lower()] = member.read()
        except zipfile.BadZipFile as e:
            raise RemoteMediaError(
                "SUB_FILE reply was not a readable zip archive"
            ) from e
        return entries, names

    @staticmethod
    def _download_request(remote_file: RemoteMediaFile) -> dict[str, Any]:
        normalized_path = remote_file.path.replace("\\", "/")
        if normalized_path and (
            normalized_path.startswith("/")
            or normalized_path.startswith("mem:")
            or "/" in normalized_path
            or normalized_path != remote_file.basename
        ):
            return {"path": normalized_path, "offset": 0}
        return {"file": remote_file.basename, "offset": 0}

    def download_file(
        self,
        remote_file: RemoteMediaFile,
        local_path: str | Path,
        progress_callback: ProgressCallback | None = None,
    ) -> int:
        sequence = self._send_ctrl_request(4, self._download_request(remote_file))
        target = Path(local_path)
        target.parent.mkdir(parents=True, exist_ok=True)

        md5 = hashlib.md5()
        bytes_written = 0
        expected_total = int(remote_file.size or 0)
        expected_md5 = ""
        last_percentage = -1

        with open(target, "wb") as file:
            while True:
                reply, chunk = self._read_matching_reply(4, sequence, timeout=120.0)
                response = reply.get("reply") or {}
                if chunk and not response.get("mem_dl_param_size"):
                    file.write(chunk)
                    md5.update(chunk)
                    bytes_written += len(chunk)

                total = int(response.get("total") or expected_total or 0)
                if total > 0 and progress_callback:
                    percentage = int((bytes_written / total) * 100)
                    if percentage != last_percentage:
                        progress_callback(min(100, percentage))
                        last_percentage = percentage

                result = int(reply.get("result", -1))
                if result == RESULT_CONTINUE:
                    continue
                if result != RESULT_OK:
                    raise RemoteMediaError(
                        f"TCP 6000 download failed for {remote_file.path}: result={result}"
                    )

                expected_total = int(
                    response.get("total") or expected_total or bytes_written
                )
                expected_md5 = str(response.get("file_md5") or "").lower()
                break
            file.flush()

        if expected_total > 0 and bytes_written != expected_total:
            raise RemoteMediaError(
                f"TCP 6000 download size mismatch for {remote_file.path}: "
                f"{bytes_written} != {expected_total}"
            )
        if remote_file.size > 0 and bytes_written != remote_file.size:
            raise RemoteMediaError(
                f"TCP 6000 download remote size mismatch for {remote_file.path}: "
                f"{bytes_written} != {remote_file.size}"
            )
        if expected_md5 and md5.hexdigest().lower() != expected_md5:
            raise RemoteMediaError(
                f"TCP 6000 download md5 mismatch for {remote_file.path}: "
                f"{md5.hexdigest().lower()} != {expected_md5}"
            )
        return bytes_written

    def fetch_metadata_entries(
        self,
        remote_file: RemoteMediaFile,
        entry_patterns: list[str],
        known_members: frozenset[str] = frozenset(),
        optional_members: frozenset[str] = frozenset(),
    ) -> tuple[dict[str, bytes], int]:
        """Entries from inside the printer's 3mf, without downloading the file.

        SUB_FILE (cmdtype 2) takes the members as '<3mf path>#<member>' paths and
        zips them into one reply, the way Bambu Studio's file list reads a model's
        details. Members whose presence in the archive is uncertain are requested
        one per call, never in a batch: the X1C answers result=14 - 'size': 0 -
        for the whole request when even one named member is not in the archive,
        so a batch fails entirely over a member that is simply absent. Asked one
        at a time, a missing member costs nothing: the refusal is eaten silently
        and the caller keeps the entries that were served. Patterns listed in
        known_members - the ones the caller can prove are in the archive, from
        what the discovery members named - go as one batch, since members that
        all exist cost one request instead of many. Patterns listed in
        optional_members are known members some archives simply do not carry:
        their result=14 absence is not logged. Every storage the printer says it has is tried in turn -
        a 3mf on internal storage is not served as external, and vice versa.
        Returns the archive's entries keyed by lower-cased entry name, empty when
        the archive holds none of the requested members, along with how many
        SUB_FILE requests were needed. Raises RemoteMediaError when no storage
        served any member."""
        merged: dict[str, bytes] = {}
        requests = 0
        optional = {m.lower() for m in optional_members}
        batch = [p for p in entry_patterns if p.lower() in known_members]
        if batch:
            requests += 1
            merged.update(self._fetch_metadata_paths(remote_file, batch))
            if not merged:
                # The batch was refused whole: at least one named member is not
                # in the archive. Probe its members one at a time so the rest
                # still land - one absence costs requests, not the batch.
                for pattern in batch:
                    requests += 1
                    entries = self._fetch_metadata_paths(remote_file, [pattern])
                    if entries:
                        merged.update(entries)
        for pattern in entry_patterns:
            if pattern.lower() in known_members:
                continue
            if pattern.lower() in merged:
                # An earlier request already served this member; asking again
                # would only duplicate the wire traffic.
                continue
            requests += 1
            entries = self._fetch_metadata_paths(
                remote_file,
                [pattern],
                log_missing=pattern.lower() not in optional,
            )
            if entries:
                merged.update(entries)
        if not merged:
            raise RemoteMediaError(
                f"TCP 6000 SUB_FILE found none of {len(entry_patterns)} members "
                f"of {remote_file.path} on any storage"
            )
        return merged, requests

    def _fetch_metadata_paths(
        self,
        remote_file: RemoteMediaFile,
        patterns: list[str],
        log_missing: bool = True,
    ) -> dict[str, bytes]:
        """The named members of one 3mf, over every storage. Returns their
        entries keyed by lower-cased entry name, empty when no storage serves
        them. The caller passes only members known to be in the archive as one
        batch, and single uncertain members on their own: a result=14 refusal
        names a member the archive does not hold and is eaten."""
        paths = [f"{remote_file.path}#{pattern}" for pattern in patterns]
        for storage in self._storage_candidates(remote_file.media_type):
            req: dict[str, Any] = {
                "paths": paths,
                "zip": True,
                "api_version": 2,
            }
            if storage:
                req["storage"] = storage
            try:
                sequence = self._send_ctrl_request(2, req)
                # SUB_FILE can span multiple frames like download_file; accumulate
                # until the final RESULT_OK frame.
                data = bytearray()
                while True:
                    reply, chunk = self._read_matching_reply(2, sequence, timeout=30.0)
                    data.extend(chunk)
                    result = int(reply.get("result", -1))
                    if result == RESULT_CONTINUE:
                        continue
                    if result != RESULT_OK:
                        if result == RESULT_MEMBER_NOT_FOUND:
                            # The archive does not hold at least one of these
                            # members. Normal for a sidecar like
                            # filament_sequence.json: eaten silently.
                            if log_missing:
                                LOGGER.debug(
                                    f"TCP 6000 SUB_FILE member not found for "
                                    f"{remote_file.path}: {', '.join(patterns)}"
                                )
                            return {}
                        raise RemoteMediaError(
                            f"SUB_FILE result={result} reply={reply.get('reply')}"
                        )
                    if not data:
                        raise RemoteMediaError("SUB_FILE reply was empty")
                    break
                entries, _names = self.read_zip_entries(bytes(data))
            except (RemoteMediaError, OSError) as e:
                LOGGER.debug(
                    f"TCP 6000 SUB_FILE failed for {remote_file.path} "
                    f"on storage {storage!r}: {type(e).__name__}: {e}"
                )
                continue
            return entries
        return {}

    def _close_session(self) -> None:
        if self._ssl is not None:
            try:
                self._ssl.close()
            except Exception:
                pass
            self._ssl = None

    def close(self) -> None:
        self._close_session()
