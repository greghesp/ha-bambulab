"""Uploading a cached print must not copy a file onto itself (#2597)."""

import logging
from unittest.mock import MagicMock

from pybambu.models import PrintJob


class FakeFTP:
    def __init__(self, data: bytes):
        self.data = data
        self.mkd_calls = []
        self.stored = None
        self.quit_called = False

    def mkd(self, path):
        self.mkd_calls.append(path)

    def storbinary_no_unwrap(self, cmd, fileobj, blocksize=8192, callback=None):
        data = fileobj.read()
        self.stored = (cmd, data, blocksize)
        if callback:
            callback(data)

    def size(self, remote_path):
        return len(self.data)

    def quit(self):
        self.quit_called = True


def _print_job(tmp_path, ftp_data):
    client = MagicMock()
    client.cache_path = str(tmp_path / "cache")
    ftp = FakeFTP(ftp_data)
    client.ftp_connection.return_value = ftp
    return PrintJob(client), ftp


def test_upload_from_same_printer_cache_does_not_copy_onto_itself(tmp_path, caplog):
    local = tmp_path / "cache" / "prints" / "job.gcode.3mf"
    local.parent.mkdir(parents=True)
    local.write_bytes(b"model-bytes")
    job, ftp = _print_job(tmp_path, b"model-bytes")

    with caplog.at_level(logging.DEBUG):
        assert job._sync_ftp_upload(str(local), "/job.gcode.3mf") is True

    assert "Failed to copy file to local cache" not in caplog.text
    assert "are the same file" not in caplog.text
    assert ftp.stored == ("STOR /job.gcode.3mf", b"model-bytes", 8192)
    assert ftp.quit_called is True


def test_upload_from_another_cache_still_copies_into_this_printer_cache(
    tmp_path, caplog
):
    local = tmp_path / "other-cache" / "prints" / "job.gcode.3mf"
    local.parent.mkdir(parents=True)
    local.write_bytes(b"other-bytes")
    destination = tmp_path / "cache" / "prints" / "job.gcode.3mf"
    job, ftp = _print_job(tmp_path, b"other-bytes")

    with caplog.at_level(logging.DEBUG):
        assert job._sync_ftp_upload(str(local), "/job.gcode.3mf") is True

    assert destination.read_bytes() == b"other-bytes"
    assert "Copied file to local cache" in caplog.text
    assert "Failed to copy file to local cache" not in caplog.text
    assert ftp.stored == ("STOR /job.gcode.3mf", b"other-bytes", 8192)
