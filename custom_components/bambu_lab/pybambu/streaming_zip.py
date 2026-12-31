import binascii
import os
import re
import struct
import zlib


class StreamingZipReader:
    LOCAL = b"PK\x03\x04"
    CENTRAL = b"PK\x01\x02"
    DESCRIPTOR = b"PK\x07\x08"

    def __init__(
        self,
        output_dir,
        keep=None,
        stop_at_gcode=True,
        max_entry_size=128 * 1024 * 1024,
        max_total_size=256 * 1024 * 1024,
        header_entry=None,
    ):
        self.output_dir = output_dir
        self.max_entry_size = max_entry_size
        self.max_total_size = max_total_size
        # Which entries to save: a regular expression searched against the
        # entry name, or None to keep every non-gcode entry.
        self._keep = re.compile(keep) if keep is not None else None
        # Stop at the first gcode entry instead of saving it.
        self.stop_at_gcode = stop_at_gcode

        # Capture just the prefix of an otherwise discarded member. Publish
        # it only after the complete entry passes size and CRC validation.
        self.header_entry = header_entry.lower() if header_entry else None
        self.header = b""
        self.buffer = bytearray()
        self.current = None

        self.extracted = []

        self.total_extracted = 0
        self.bytes_fed = 0

        self.stopped = False
        self.stop_reason = None

    def feed(self, data):
        """
        Feed another FTP chunk.

        Returns True while the transfer should continue, False once the
        reader has stopped and the caller should abort it.
        """

        if self.stopped:
            return False

        if data is None:
            self.stopped = True
            self.stop_reason = self.stop_reason or "archive ended"
            return False

        self.bytes_fed += len(data)
        self.buffer.extend(data)

        while not self.stopped:
            if self.current is None:
                if not self._parse_header():
                    break
            else:
                if not self._consume_entry():
                    break

        return not self.stopped

    def _parse_header(self):

        if len(self.buffer) < 30:
            return False

        signature = bytes(self.buffer[:4])

        if signature == self.CENTRAL:
            self.stopped = True
            self.stop_reason = "central directory reached"
            return False

        if signature != self.LOCAL:
            self.stopped = True
            self.stop_reason = f"unexpected ZIP signature: {signature.hex()}"
            return False

        (
            sig,
            version,
            flags,
            method,
            mtime,
            mdate,
            crc,
            compressed_size,
            uncompressed_size,
            name_len,
            extra_len,
        ) = struct.unpack_from("<IHHHHHIIIHH", self.buffer)

        header_size = 30 + name_len + extra_len

        if len(self.buffer) < header_size:
            return False

        raw_name = bytes(self.buffer[30 : 30 + name_len])

        encoding = "utf-8" if flags & 0x0800 else "cp437"
        name = raw_name.decode(encoding, errors="replace")

        del self.buffer[:header_size]

        # Stop when the corresponding G-code entry begins.
        if self.stop_at_gcode and self._is_gcode(name):
            self.stopped = True
            self.stop_reason = "reached gcode header"
            return False

        if flags & 0x0001:
            self.stopped = True
            self.stop_reason = "encrypted ZIP entries unsupported"
            return False

        if method not in (0, 8):
            self.stopped = True
            self.stop_reason = f"unsupported compression: {method}"
            return False

        descriptor = bool(flags & 0x08)

        # ZIP64 entries need a separate implementation.
        if compressed_size == 0xFFFFFFFF or uncompressed_size == 0xFFFFFFFF:
            self.stopped = True
            self.stop_reason = "ZIP64 entries unsupported"
            return False

        # Directories are not saved.
        is_directory = name.endswith("/")

        self.current = {
            "name": name,
            "method": method,
            "descriptor": descriptor,
            "remaining": (None if descriptor else compressed_size),
            "expected_crc": crc,
            "expected_size": uncompressed_size,
            "compressed": 0,
            "crc": 0,
            "size": 0,
            "output": bytearray(),
            "decoder": (zlib.decompressobj(-15) if method == 8 else None),
            "directory": is_directory,
            "keep": not is_directory and self._keeps(name),
        }

        return True

    def _is_gcode(self, name):
        base = name.rsplit("/", 1)[-1].lower()
        return base.endswith(".gcode") or base.endswith(".gcode.3mf")

    def _keeps(self, name):
        if self._keep is None:
            return True
        return self._keep.search(name) is not None

    def _consume_entry(self):

        e = self.current

        # A Deflate stream tells us exactly where its data ends,
        # even when a data descriptor follows it.
        if e["method"] == 8 and e["descriptor"]:
            if e["decoder"].eof:
                return self._read_descriptor(e)

        # Stored entries with data descriptors need to locate
        # and validate the descriptor signature.
        if e["method"] == 0 and e["descriptor"]:
            return self._consume_stored_descriptor(e)

        if e["remaining"] == 0:
            return self._finish_entry(e)

        if not self.buffer:
            return False

        take = min(
            len(self.buffer),
            e["remaining"] if e["remaining"] is not None else 4096,
        )

        chunk = bytes(self.buffer[:take])

        if e["method"] == 8:
            try:
                decoded = e["decoder"].decompress(chunk)
            except zlib.error as exc:
                self._fail(f"Deflate error: {exc}")
                return False

            consumed = len(chunk) - len(e["decoder"].unused_data)
            chunk = chunk[:consumed]
            take = consumed

            # A zero-byte consume can occur when the stream
            # has just reached EOF.
            if take == 0:
                if e["descriptor"] and e["decoder"].eof:
                    return self._read_descriptor(e)
                self._fail("Deflate stream made no progress")
                return False

        else:
            decoded = chunk

        del self.buffer[:take]

        e["compressed"] += take

        if e["remaining"] is not None:
            e["remaining"] -= take

        if not self._append_output(e, decoded):
            return False

        if e["method"] == 8 and e["descriptor"]:
            if e["decoder"].eof:
                return self._read_descriptor(e)

        if e["remaining"] == 0:
            return self._finish_entry(e)

        return True

    def _append_output(self, e, data):

        new_size = e["size"] + len(data)

        if e["keep"]:
            if new_size > self.max_entry_size:
                self._fail(f"Entry too large: {e['name']}")
                return False

            if self.total_extracted + new_size > self.max_total_size:
                self._fail("Total extraction size limit exceeded")
                return False

            e["output"].extend(data)
        elif self.header_entry and e["name"].lower() == self.header_entry:
            e["output"].extend(data[: max(0, 65536 - len(e["output"]))])

        e["size"] = new_size
        e["crc"] = binascii.crc32(data, e["crc"])

        return True

    def _consume_stored_descriptor(self, e):
        """
        Stored entries have no compression end marker.

        Locate the signed 32-bit data descriptor and validate
        its CRC and sizes.
        """

        while True:
            pos = self.buffer.find(self.DESCRIPTOR)

            if pos < 0:
                # Keep enough trailing bytes for a signature
                # split across FTP callbacks.
                take = max(0, len(self.buffer) - 15)

                if take == 0:
                    return False

                chunk = bytes(self.buffer[:take])
                del self.buffer[:take]

                if not self._append_output(e, chunk):
                    return False

                # IMPORTANT: Stored bytes are also compressed bytes.
                e["compressed"] += len(chunk)

                return True

            # Consume data preceding the candidate descriptor.
            if pos > 0:
                chunk = bytes(self.buffer[:pos])
                del self.buffer[:pos]

                if not self._append_output(e, chunk):
                    return False

                e["compressed"] += len(chunk)

            if len(self.buffer) < 16:
                return False

            sig, crc, csize, usize = struct.unpack_from("<IIII", self.buffer)

            calculated_crc = e["crc"] & 0xFFFFFFFF

            if (
                crc == calculated_crc
                and csize == e["compressed"]
                and usize == e["size"]
            ):
                del self.buffer[:16]
                return self._finish_entry(e)

            # False descriptor candidate: consume one byte
            # and continue scanning.
            chunk = bytes(self.buffer[:1])
            del self.buffer[:1]

            if not self._append_output(e, chunk):
                return False

            e["compressed"] += 1

    def _read_descriptor(self, e):

        if len(self.buffer) < 16:
            return False

        sig, crc, csize, usize = struct.unpack_from("<IIII", self.buffer)

        if sig != 0x08074B50:
            self._fail("Invalid data descriptor signature")
            return False

        if (
            crc != (e["crc"] & 0xFFFFFFFF)
            or csize != e["compressed"]
            or usize != e["size"]
        ):
            self._fail("Data descriptor validation failed")
            return False

        del self.buffer[:16]

        return self._finish_entry(e)

    def _finish_entry(self, e):

        if e["method"] == 8:
            try:
                tail = e["decoder"].flush()
            except zlib.error as exc:
                self._fail(f"Deflate flush error: {exc}")
                return False

            if not self._append_output(e, tail):
                return False

        if e["descriptor"]:
            expected_crc = e["crc"] & 0xFFFFFFFF
            expected_size = e["size"]
        else:
            expected_crc = e["expected_crc"]
            expected_size = e["expected_size"]

        if (e["crc"] & 0xFFFFFFFF) != expected_crc:
            self._fail(f"CRC mismatch: {e['name']}")
            return False

        if e["size"] != expected_size:
            self._fail(f"Size mismatch: {e['name']}")
            return False

        if e["keep"]:
            if not self._save_file(e["name"], e["output"]):
                return False

        elif self.header_entry and e["name"].lower() == self.header_entry:
            self.header = bytes(e["output"])

        self.current = None

        return True

    def _save_file(self, name, data):

        # Prevent archive paths from escaping output_dir.
        name = name.replace("\\", "/")

        parts = name.split("/")

        if name.startswith("/") or any(part in ("", ".", "..") for part in parts):
            self._fail(f"Unsafe ZIP path: {name}")
            return False

        destination = os.path.join(self.output_dir, *parts)

        try:
            os.makedirs(os.path.dirname(destination), exist_ok=True)

            with open(destination, "wb") as f:
                f.write(data)

        except OSError as exc:
            self._fail(f"Could not save {name}: {exc}")
            return False

        self.total_extracted += len(data)
        self.extracted.append(name)

        return True

    def _fail(self, reason):
        self.stopped = True
        self.stop_reason = reason

    def all_found(self):
        """
        True when the archive ended because a gcode header was
        encountered, which is how the metadata pass knows it saw
        the whole first metadata section.
        """
        return self.stop_reason == "reached gcode header"

    def best(self):
        return list(self.extracted)
