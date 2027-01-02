"""Tests for deleting one cached file through ModelCache.delete_cached_file."""

import os
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

from pybambu.media_sources import RemoteMediaFile
from pybambu.model_cache import ModelCache
from pybambu.model_cache_file import CachedModelFile


def make_client(cache_path):
    client = MagicMock()
    client.cache_path = str(cache_path)
    client.settings = {}
    client._test_mode = False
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

    def test_deletes_model_but_keeps_sidecars(self):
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
        self.assertEqual(deleted, 2)
        self.assertFalse(model.exists())
        self.assertFalse((model.parent / "100-job.gcode.3mf.part").exists())
        self.assertEqual(
            sorted(path.name for path in model.parent.iterdir()),
            [
                "100-job.gcode.manifest",
                "100-job.gcode.plate.1.json",
                "100-job.gcode.plate.1.png",
                "100-job.gcode.png",
                "100-job.gcode.slice_info.config",
            ],
        )

    def test_deletes_timelapse_video_but_keeps_thumbnail(self):
        video = self.touch_cached_video("video.mp4", subdir="cache")
        thumbnail = video.with_suffix(".jpg")
        thumbnail.write_bytes(b"x")
        manifest = video.with_suffix(".manifest")
        manifest.write_text(
            '{"video_name": "video.mp4", "remote_path": "/timelapse/video.mp4", '
            '"model_modified": 1000, "effective_time": 1000}'
        )

        deleted, ok = self.cache.delete_cached_file("timelapse/cache/video.mp4")

        self.assertTrue(ok)
        self.assertEqual(deleted, 1)
        self.assertFalse(video.exists())
        self.assertTrue(thumbnail.exists())
        self.assertTrue(manifest.exists())
        history = self.cache.get_timelapse_history()[0]
        self.assertEqual(history["path_exists"], False)
        self.assertEqual(history["modified"], datetime.fromtimestamp(1000).isoformat())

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

    def test_sidecar_only_model_reports_nothing_to_delete(self):
        prints_dir = self.cache_path / "prints"
        prints_dir.mkdir(parents=True, exist_ok=True)
        (prints_dir / "2048-pending.manifest").write_text(
            '{"version": 1, "model_size": 2048, "remote_path": "/pending.3mf"}'
        )
        (prints_dir / "2048-pending.png").write_bytes(b"x")
        (prints_dir / "2048-pending.plate.1.png").write_bytes(b"x")

        deleted, ok = self.cache.delete_cached_file("prints/2048-pending.3mf")

        self.assertFalse(ok)
        self.assertEqual(deleted, 0)
        self.assertTrue(prints_dir.joinpath("2048-pending.manifest").exists())
        self.assertTrue(prints_dir.joinpath("2048-pending.png").exists())
        self.assertTrue(prints_dir.joinpath("2048-pending.plate.1.png").exists())

    def test_rejects_a_sidecar_only_entry_that_records_no_size(self):
        # A manifest with no reservation is not a pending entry: the 3mf's path
        # is just a name with no entry behind it, so nothing is deleted.
        prints_dir = self.cache_path / "prints"
        prints_dir.mkdir(parents=True, exist_ok=True)
        (prints_dir / "0-pending.manifest").write_text('{"version": 1}')
        (prints_dir / "0-pending.png").write_bytes(b"x")

        deleted, ok = self.cache.delete_cached_file("prints/0-pending.3mf")

        self.assertEqual((deleted, ok), (0, False))
        self.assertTrue((prints_dir / "0-pending.png").exists())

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


class TestDeletedEntryRefetch(unittest.TestCase):
    """Deleting a primary file leaves the entry in history, and the refresh
    pass never downloads 3mf or video files on its own."""

    def setUp(self):
        self._temp_dir = tempfile.TemporaryDirectory()
        self.cache_path = Path(self._temp_dir.name)
        print_job = MagicMock()
        client = make_client(self.cache_path)
        print_job._client = client
        self.cache = ModelCache(print_job)
        source = MagicMock()
        source.name = "tcp6000"
        self.cache._remote_media_source = MagicMock(return_value=source)
        self.cache._close_remote_media_source = MagicMock()
        self.cache._remote_file_is_stable = MagicMock(return_value=True)
        self.cache._download_remote_file_atomic = MagicMock(
            side_effect=self._write_local
        )

    def tearDown(self):
        self._temp_dir.cleanup()

    def _write_local(self, source, remote_file, local_path, progress_callback=None):
        local_path.parent.mkdir(parents=True, exist_ok=True)
        local_path.write_bytes(b"x" * int(remote_file.size))

    def _remote(self, name, size=100):
        return RemoteMediaFile(
            name=name,
            path=f"/timelapse/{name}",
            size=size,
            media_type="timelapse",
            source="tcp6000",
            storage="emmc",
            modified=datetime.fromtimestamp(1000, tz=UTC),
        )

    def test_videos_are_never_downloaded_by_the_refresh_pass(self):
        deleted_remote = self._remote("deleted.mp4")
        other_remote = self._remote("other.mp4")
        local = self.cache._timelapse_cache_path(deleted_remote)
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_bytes(b"x" * 100)
        deleted, ok = self.cache.delete_cached_file(
            str(local.relative_to(self.cache_path))
        )
        self.assertEqual((deleted, ok), (1, True))
        self.cache._collect_remote_files = MagicMock(
            return_value=[deleted_remote, other_remote]
        )

        found_new = self.cache._async_download_timelapse_metadata()

        # Nothing lands on its own: the pass only fetches the missing
        # thumbnails. The deleted video is gone and stays gone.
        downloaded_paths = [
            call.args[2]
            for call in self.cache._download_remote_file_atomic.call_args_list
        ]
        self.assertNotIn(local, downloaded_paths)
        self.assertFalse(local.exists())
        # Both candidates get a thumbnail, but their videos remain remote.
        self.assertFalse(self.cache._timelapse_cache_path(other_remote).exists())
        self.assertTrue(
            self.cache._timelapse_cache_path(other_remote).with_suffix(".jpg").exists()
        )
        self.assertFalse(found_new)

    def test_cached_video_is_not_re_downloaded(self):
        remote = self._remote("back.mp4")
        local = self.cache._timelapse_cache_path(remote)
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_bytes(b"x" * 100)
        self.cache._collect_remote_files = MagicMock(return_value=[remote])

        found_new = self.cache._async_download_timelapse_metadata()

        # The cached video itself is honoured; a missing thumbnail may still land.
        self.assertFalse(
            any(
                call.args[1].name.endswith(".mp4")
                for call in self.cache._download_remote_file_atomic.call_args_list
            )
        )
        self.assertFalse(found_new)


class TestCacheHistory(unittest.TestCase):
    def setUp(self):
        self._temp_dir = tempfile.TemporaryDirectory()
        self.cache_path = Path(self._temp_dir.name)
        print_job = MagicMock()
        print_job._client = make_client(self.cache_path)
        self.cache = ModelCache(print_job)

    def tearDown(self):
        self._temp_dir.cleanup()

    def test_print_history_includes_cached_file_size_and_time(self):
        model = self.cache_path / "prints" / "job.3mf"
        model.parent.mkdir(parents=True)
        model.write_bytes(b"12345")
        (model.parent / "job.plate.1.png").write_bytes(b"12")
        (model.parent / "job.manifest").write_text(
            '{"version": 1, "model_size": 5, "model_name": "job.3mf", '
            '"model_modified": 1000, "remote_path": "/job.3mf", '
            '"thumbnail_path": "job.plate.1.png"}'
        )
        os.utime(model, (1000, 1000))
        os.utime(model.parent / "job.manifest", (1000, 1000))

        entries = self.cache.get_print_history()

        self.assertEqual(
            entries,
            [
                {
                    "filename": "job.3mf",
                    "thumbnail_path": (
                        f"{self.cache_path.name}/prints/job.plate.1.png"
                    ),
                    "slice_info_path": (
                        f"{self.cache_path.name}/prints/job.slice_info.config"
                    ),
                    "path": f"{self.cache_path.name}/prints/job.3mf",
                    "path_exists": True,
                    "slice_info_path_exists": False,
                    "type": "prints",
                    "size": 7,
                    "remote_path": "/job.3mf",
                    "modified": datetime.fromtimestamp(1000).isoformat(),
                    "cached": True,
                    "reprint_ready": True,
                }
            ],
        )

    def test_print_history_reprint_ready_requires_root_or_cache(self):
        for remote_path, expected in (
            ("/job.3mf", True),
            ("\\job.3mf", True),
            ("/cache/job.3mf", True),
            ("\\cache\\job.3mf", True),
            ("/mnt/sdcard/job.3mf", True),
            ("/mnt/sdcard/cache/job.3mf", True),
            ("/media/usb0/job.3mf", True),
            ("/media/usb0/cache/job.3mf", True),
            ("/archive/job.3mf", False),
            ("/cache/archive/job.3mf", False),
            ("/media/usb0/archive/job.3mf", False),
        ):
            with self.subTest(remote_path=remote_path):
                entry = CachedModelFile(self.cache_path / "prints" / "100-job.3mf")
                entry.record_remote(
                    RemoteMediaFile(
                        name="job.3mf",
                        path=remote_path,
                        size=100,
                        media_type="model",
                        source="tcp6000",
                        modified=datetime.fromtimestamp(1000, tz=UTC),
                    )
                )
                self.assertEqual(entry.reprint_ready(), expected)

    def test_cached_model_is_reprint_ready_from_any_remote_path(self):
        entry = CachedModelFile(self.cache_path / "prints" / "job.3mf")
        entry.model_path.parent.mkdir(parents=True, exist_ok=True)
        entry.model_path.write_bytes(b"model")
        self.assertTrue(entry.reprint_ready())

    def test_missing_cache_directory_is_empty(self):
        self.assertEqual(self.cache.get_print_history(), [])
        self.assertEqual(self.cache.get_timelapse_history(), [])


if __name__ == "__main__":
    unittest.main()
