"""On-demand timelapse cache downloads."""

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from pybambu.media_sources import RemoteMediaFile
from pybambu.model_cache import ModelCache
from pybambu.model_cache_file import CachedTimelapseFile


class DownloadTimelapseToCacheTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        client = MagicMock()
        client.cache_path = self.temp_dir.name
        client.callback = MagicMock()
        job = MagicMock()
        job._client = client
        self.cache = ModelCache(job)
        self.remote = RemoteMediaFile(
            name="video.mp4",
            path="/timelapse/video.mp4",
            size=10,
            media_type="timelapse",
            source="tcp6000",
            storage="internal",
        )
        self.cache._collect_remote_files = MagicMock(return_value=[self.remote])
        self.cache._download_timelapse_thumbnail = MagicMock()
        self.cache._download_remote_file_atomic = MagicMock(side_effect=self._download)

    def tearDown(self):
        self.temp_dir.cleanup()

    @staticmethod
    def _download(_source, remote_file, local_path, **_kwargs):
        local_path.parent.mkdir(parents=True, exist_ok=True)
        local_path.write_bytes(b"x" * remote_file.size)
        return remote_file.size

    def test_downloads_and_updates_timelapse_effective_time(self):
        result = self.cache.download_timelapse_to_cache(self.remote.path)

        self.assertIsNotNone(result)
        entry = CachedTimelapseFile(Path(result))
        self.assertTrue(entry.model_path.is_file())
        manifest = json.loads(entry.manifest_path.read_text())
        self.assertEqual(manifest["state"], "full")
        self.assertAlmostEqual(manifest["effective_time"], time.time(), delta=2)

    def test_new_remote_entry_is_minimal_and_counts_only_cached_files(self):
        entry = CachedTimelapseFile.from_remote(
            Path(self.temp_dir.name) / "timelapse", self.remote
        )
        entry.thumbnail_path.write_bytes(b"thumbnail")

        manifest = json.loads(entry.manifest_path.read_text())
        self.assertEqual(manifest["state"], "minimal")
        self.assertEqual(entry.cache_size_bytes(), len(b"thumbnail"))
        self.assertEqual(self.remote.size, 10)

    def test_unknown_timelapse_returns_none(self):
        self.assertIsNone(self.cache.download_timelapse_to_cache("/missing.mp4"))
        self.cache._download_remote_file_atomic.assert_not_called()

    def test_thumbnail_only_fetches_the_cover_and_no_video(self):
        result = self.cache.download_timelapse_to_cache(
            self.remote.path, thumbnail_only=True
        )

        self.assertIsNotNone(result)
        self.cache._download_timelapse_thumbnail.assert_called_once()
        self.cache._download_remote_file_atomic.assert_not_called()
        entry = CachedTimelapseFile(Path(result))
        # A thumbnail-only fetch is not made newer for cache aging.
        manifest = json.loads(entry.manifest_path.read_text())
        self.assertNotIn("effective_time", manifest)


if __name__ == "__main__":
    unittest.main()
