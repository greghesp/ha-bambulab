import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

from pybambu.media_sources import Ftps990MediaSource, RemoteMediaFile
from pybambu.model_cache import ModelCache
from pybambu.model_cache_file import CachedModelFile

SLICE_INFO = b"<config><plate/></config>"


def archive() -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("Metadata/plate_1.png", b"png")
        z.writestr("Metadata/plate_1.gcode", b"G1 X1\n" * 1000)
        # The printer's archives hold the slice info after the gcode.
        z.writestr("Metadata/slice_info.config", SLICE_INFO)
    return data.getvalue()


def make_ftp(data: bytes) -> MagicMock:
    ftp = MagicMock()
    ftp.retrbinary.side_effect = lambda _cmd, callback: callback(data)
    return ftp


class FtpsFailureTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.client = MagicMock()
        self.source = Ftps990MediaSource(self.client)
        self.cache = ModelCache.__new__(ModelCache)
        self.remote = RemoteMediaFile(
            name="A.gcode.3mf",
            path="/A.gcode.3mf",
            size=10,
            media_type="model",
            source=self.source.name,
            storage="",
        )
        self.entry = CachedModelFile.from_remote(Path(directory.name), self.remote)

    def run_pass(self, data: bytes, include_slice_info=True):
        self.client.ftp_connection.return_value = make_ftp(data)
        self.cache._ftps_metadata_pass(
            self.remote,
            self.source,
            self.entry,
            include_slice_info=include_slice_info,
        )

    def complete(self) -> bool:
        return self.entry.recorded.get("metadata_complete") is True

    def slice_info(self) -> Path:
        base = self.entry.model_path.name.removesuffix(".3mf")
        return self.entry.model_path.with_name(f"{base}.slice_info.config")

    def test_slice_info_is_read_from_beyond_the_gcode(self):
        self.run_pass(archive())
        self.assertEqual(self.slice_info().read_bytes(), SLICE_INFO)
        self.assertTrue(self.complete())

    def test_without_slice_info_the_pass_still_stops_at_the_gcode(self):
        self.run_pass(archive(), include_slice_info=False)
        self.assertFalse(self.slice_info().exists())
        # This pass never asked for the slice info - on ftps990 only the
        # newest entry's pass does - so its metadata set is complete without
        # it and the entry is stamped.
        self.assertTrue(self.complete())

    def test_a_cut_off_or_unreadable_transfer_is_not_complete(self):
        for data in (archive()[:40], b"garbage" * 20):
            self.run_pass(data)
            self.assertFalse(self.complete())

    def test_a_failed_transfer_drops_the_connection(self):
        ftp = MagicMock()
        ftp.retrbinary.side_effect = TimeoutError
        self.client.ftp_connection.return_value = ftp
        self.cache._ftps_metadata_pass(self.remote, self.source, self.entry)
        self.assertIsNone(self.source._ftp)

    def test_a_listing_that_fails_raises(self):
        ftp = MagicMock()
        ftp.retrlines.side_effect = TimeoutError
        self.client.ftp_connection.return_value = ftp
        with self.assertRaises(TimeoutError):
            self.source.list_files(media_type="model", extensions=[".3mf"])
        self.assertIsNone(self.source._ftp)


if __name__ == "__main__":
    unittest.main()
