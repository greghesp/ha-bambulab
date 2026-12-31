import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from pybambu.model_cache import ModelCache


class ClearCacheMarkersTest(unittest.TestCase):
    """A cleared entry must stay cleared, like one deleted by hand."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        client = MagicMock()
        client.cache_path = str(self.root)
        print_job = MagicMock()
        print_job._client = client
        client._device.print_job = print_job
        self.cache = ModelCache(print_job)
        self.cache.last_timelapse_path = None

    def write(self, name: str, content: bytes = b"x") -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def test_clearing_print_history_marks_every_entry_deleted(self):
        downloaded = self.write("prints/10-cube.gcode.3mf")
        pending = self.root / "prints/2048-pending.3mf"
        self.write(
            "prints/2048-pending.manifest",
            b'{"version": 1, "model_size": 2048, "remote_path": "/pending.3mf"}',
        )
        self.assertEqual(len(self.cache.list_cached_files("prints")), 2)

        self.cache.clear_print_history_files()

        self.assertEqual(self.cache.list_cached_files("prints"), [])
        # The markers are what stop the next refresh fetching these again.
        for path in (downloaded, pending):
            self.assertFalse(path.exists())
            self.assertTrue(self.cache._cache_entry_deleted(path), path.name)

    def test_clearing_timelapses_marks_every_video_deleted(self):
        video = self.write("timelapse/video.mp4")
        thumbnail = self.write("timelapse/video.jpg")
        self.assertEqual(self.cache.list_cached_files("timelapse"), [video])

        self.cache.clear_timelapse_files()

        self.assertFalse(video.exists())
        self.assertFalse(thumbnail.exists())
        self.assertTrue(self.cache._cache_entry_deleted(video))

    def test_clearing_timelapses_marks_thumbnail_only_entries_deleted(self):
        thumbnail = self.write("timelapse/video.jpg")
        manifest = self.write(
            "timelapse/video.manifest",
            b'{"model_size": 4096, "model_name": "video.mp4"}',
        )

        self.cache.clear_timelapse_files()

        self.assertFalse(thumbnail.exists())
        self.assertTrue(manifest.exists())
        self.assertTrue(
            self.cache._cache_entry_deleted(Path(manifest).with_suffix(".mp4"))
        )


if __name__ == "__main__":
    unittest.main()
