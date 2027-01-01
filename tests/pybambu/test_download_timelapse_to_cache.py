"""On-demand timelapse cache downloads."""

import json
import tempfile
import unittest
from datetime import UTC, datetime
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
            modified=datetime.fromtimestamp(1000, tz=UTC),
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

    def test_download_keeps_timelapse_printer_modified_time(self):
        result = self.cache.download_timelapse_to_cache(self.remote.path)

        self.assertIsNotNone(result)
        entry = CachedTimelapseFile(Path(result))
        self.assertTrue(entry.model_path.is_file())
        manifest = json.loads(entry.manifest_path.read_text())
        self.assertEqual(manifest["effective_time"], 1000)
        self.assertEqual(manifest["model_modified"], 1000)

    def test_a_new_remote_entry_counts_only_cached_files(self):
        entry = CachedTimelapseFile.from_remote(
            Path(self.temp_dir.name) / "timelapse", self.remote
        )
        entry.thumbnail_path.write_bytes(b"thumbnail")

        self.assertEqual(entry.cache_size_bytes(), len(b"thumbnail"))
        self.assertEqual(self.remote.size, 10)

    def test_unknown_timelapse_returns_none(self):
        self.assertIsNone(self.cache.download_timelapse_to_cache("/missing.mp4"))

    def test_reports_download_progress(self):
        progress_callback = MagicMock()

        self.cache.download_timelapse_to_cache(self.remote.path, progress_callback)

        assert progress_callback.called


if __name__ == "__main__":
    unittest.main()
