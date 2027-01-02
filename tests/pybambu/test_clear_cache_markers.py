import json
import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from pybambu.model_cache import ModelCache


class ClearCacheMarkersTest(unittest.TestCase):
    """Clearing removes the media files and keeps the manifest stamps."""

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

    def test_clearing_print_history_deletes_only_the_3mf_files(self):
        sidecar = self.write("prints/10-cube.plate.1.png")
        downloaded = self.write("prints/10-cube.gcode.3mf")
        manifest = self.write(
            "prints/2048-pending.manifest",
            b'{"version": 1, "model_size": 2048, "model_modified": 1000, '
            b'"thumbnail_path": "2048-pending.png", "remote_path": "/pending.3mf"}',
        )

        self.cache.clear_print_history_files()

        # Only the .3mf files go; sidecars and manifests stay behind.
        self.assertFalse(downloaded.exists())
        self.assertTrue(sidecar.exists())
        self.assertTrue(manifest.exists())
        # No state marker marks the entry; the missing .3mf is the whole
        # story now, and the entry is enumerated off the manifest alone.
        self.assertNotIn("state", json.loads(manifest.read_text()))

    def test_clearing_print_history_ignores_missing_payloads(self):
        manifest = self.write(
            "prints/2048-pending.manifest",
            b'{"version": 1, "model_size": 2048, "model_modified": 1000, '
            b'"thumbnail_path": "2048-pending.png", "remote_path": "/pending.3mf"}',
        )

        with self.assertNoLogs("custom_components.bambu_lab.pybambu", logging.ERROR):
            self.cache.clear_print_history_files()

        self.assertTrue(manifest.exists())

    def test_clearing_timelapses_deletes_only_the_videos(self):
        video = self.write("timelapse/video.mp4")
        thumbnail = self.write("timelapse/video.jpg")

        self.cache.clear_timelapse_files()

        self.assertFalse(video.exists())
        self.assertTrue(thumbnail.exists())
        self.assertFalse(video.with_suffix(".mp4").exists())

    def test_clearing_timelapses_keeps_thumbnail_only_entries(self):
        thumbnail = self.write("timelapse/video.jpg")
        manifest = self.write(
            "timelapse/video.manifest",
            b'{"model_size": 4096, "model_modified": 1000, '
            b'"remote_path": "/timelapse/video.mp4"}',
        )

        self.cache.clear_timelapse_files()

        self.assertTrue(thumbnail.exists())
        self.assertTrue(manifest.exists())
        self.assertFalse(Path(manifest).with_suffix(".mp4").exists())

    def test_clearing_timelapses_ignores_missing_payloads(self):
        manifest = self.write(
            "timelapse/video.manifest",
            b'{"model_size": 4096, "model_modified": 1000, '
            b'"remote_path": "/timelapse/video.mp4"}',
        )

        with self.assertNoLogs("custom_components.bambu_lab.pybambu", logging.ERROR):
            self.cache.clear_timelapse_files()

        self.assertTrue(manifest.exists())


if __name__ == "__main__":
    unittest.main()
