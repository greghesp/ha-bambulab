"""Tests for deleting one cached file through ModelCache.delete_cached_file."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from pybambu.model_cache import ModelCache


def make_client(cache_path):
    client = MagicMock()
    client.cache_path = str(cache_path)
    client._test_mode = False
    client._print_cache_count = 10
    client._print_cache_max_mb = 0
    client._timelapse_cache_count = 3
    client.model_download_enabled = True
    return client


class TestDeleteCachedFile(unittest.TestCase):
    def setUp(self):
        self._temp_dir = tempfile.TemporaryDirectory()
        self.cache_path = Path(self._temp_dir.name)
        print_job = MagicMock()
        print_job._client = make_client(self.cache_path)
        self.cache = ModelCache(print_job)

    def tearDown(self):
        self._temp_dir.cleanup()

    def touch_cached_model(self, filename, size=100):
        prints_dir = self.cache_path / "prints"
        prints_dir.mkdir(parents=True, exist_ok=True)
        path = prints_dir / filename
        path.write_bytes(b"x" * size)
        return path

    def touch_cached_video(self, filename, size=100, subdir="cache"):
        timelapse_dir = self.cache_path / "timelapse" / subdir
        timelapse_dir.mkdir(parents=True, exist_ok=True)
        path = timelapse_dir / filename
        path.write_bytes(b"x" * size)
        return path

    def test_deletes_model_with_sidecars(self):
        model = self.touch_cached_model("100-job.gcode.3mf")
        for sidecar in (
            "100-job.gcode.png",
            "100-job.gcode.plate.1.png",
            "100-job.gcode.plate.1.json",
            "100-job.gcode.slice_info.config",
            "100-job.gcode.manifest",
            "100-job.gcode.3mf.part",
        ):
            (model.parent / sidecar).write_bytes(b"x")

        deleted, ok = self.cache.delete_cached_file("prints/100-job.gcode.3mf")

        self.assertTrue(ok)
        # The 3mf, five sidecars sharing its base name, and the .part of the download.
        self.assertEqual(deleted, 7)
        self.assertFalse(model.exists())
        self.assertFalse((model.parent / "100-job.gcode.3mf.part").exists())
        self.assertEqual(list(model.parent.iterdir()), [])

    def test_deletes_timelapse_with_sidecar(self):
        video = self.touch_cached_video("video.mp4", subdir="cache")
        (video.parent / "video.jpg").write_bytes(b"x")

        deleted, ok = self.cache.delete_cached_file("timelapse/cache/video.mp4")

        self.assertTrue(ok)
        self.assertEqual(deleted, 2)
        self.assertFalse(video.exists())
        self.assertFalse((video.parent / "video.jpg").exists())

    def test_rejects_paths_outside_the_caches(self):
        self.cache.delete_cached_file("../secrets")
        self.cache.delete_cached_file("/etc/passwd")
        self.cache.delete_cached_file("prints/../secrets")
        self.cache.delete_cached_file("prints/job.txt")
        self.cache.delete_cached_file("")
        self.cache.delete_cached_file(None)

        # The cache is untouched: no prints or timelapse directories were created.
        self.assertFalse((self.cache_path / "prints").exists())

    def test_reports_missing_file(self):
        deleted, ok = self.cache.delete_cached_file("prints/nothing.3mf")

        self.assertEqual((deleted, ok), (0, False))

    def test_rejects_a_symlink_outside_the_cache(self):
        outside = self.cache_path.parent / "outside.3mf"
        outside.write_bytes(b"x")
        try:
            (self.cache_path / "prints").mkdir(parents=True, exist_ok=True)
            (self.cache_path / "prints" / "escape.3mf").symlink_to(outside)

            deleted, ok = self.cache.delete_cached_file("prints/escape.3mf")

            # The symlink target lives outside the cache, so it must not be
            # deleted even though the link itself points at a real file.
            self.assertTrue(outside.exists())
        finally:
            outside.unlink(missing_ok=True)

        self.assertEqual((deleted, ok), (0, False))


if __name__ == "__main__":
    unittest.main()
