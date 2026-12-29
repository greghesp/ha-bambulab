"""Tests for deleting one cached file through ModelCache.delete_cached_file."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from pybambu.media_sources import RemoteMediaFile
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
        # Only the deleted sentinel remains, standing in for the removed entry.
        self.assertEqual(
            [path.name for path in model.parent.iterdir()],
            ["100-job.gcode.3mf.deleted"],
        )

    def test_deletes_timelapse_with_sidecar(self):
        video = self.touch_cached_video("video.mp4", subdir="cache")
        (video.parent / "video.jpg").write_bytes(b"x")

        deleted, ok = self.cache.delete_cached_file("timelapse/cache/video.mp4")

        self.assertTrue(ok)
        self.assertEqual(deleted, 2)
        self.assertFalse(video.exists())
        self.assertFalse((video.parent / "video.jpg").exists())
        self.assertEqual(
            [path.name for path in video.parent.iterdir()], ["video.mp4.deleted"]
        )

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

    def test_deletes_a_sidecar_only_entry_by_its_manifest(self):
        # The 3mf is still on the printer; the manifest reserves its size and
        # the sidecars have landed through SUB_FILE.
        prints_dir = self.cache_path / "prints"
        prints_dir.mkdir(parents=True, exist_ok=True)
        (prints_dir / "2048-pending.manifest").write_text(
            '{"version": 1, "model_size": 2048, "remote_path": "/pending.3mf"}'
        )
        (prints_dir / "2048-pending.png").write_bytes(b"x")
        (prints_dir / "2048-pending.plate.1.png").write_bytes(b"x")

        deleted, ok = self.cache.delete_cached_file("prints/2048-pending.3mf")

        self.assertTrue(ok)
        self.assertEqual(deleted, 3)
        self.assertFalse(prints_dir.joinpath("2048-pending.manifest").exists())
        self.assertFalse(prints_dir.joinpath("2048-pending.png").exists())
        self.assertFalse(prints_dir.joinpath("2048-pending.plate.1.png").exists())
        # Only the sentinel stays, so the next refresh doesn't bring it back.
        self.assertEqual(
            [path.name for path in prints_dir.iterdir()], ["2048-pending.3mf.deleted"]
        )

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


class TestDeletedSentinelSuppression(unittest.TestCase):
    def setUp(self):
        self._temp_dir = tempfile.TemporaryDirectory()
        self.cache_path = Path(self._temp_dir.name)
        print_job = MagicMock()
        print_job._client = make_client(self.cache_path)
        self.cache = ModelCache(print_job)

    def tearDown(self):
        self._temp_dir.cleanup()

    def test_sentinel_suppresses_redownload(self):
        remote = RemoteMediaFile(
            name="job.gcode.3mf",
            path="/job.gcode.3mf",
            size=100,
            media_type="model",
            source="tcp6000",
            storage="emmc",
        )
        primary, legacy = self.cache._model_cache_paths(remote)
        primary.parent.mkdir(parents=True, exist_ok=True)
        # The cache holds the file at this size; the user deleted it.
        primary.write_bytes(b"x" * 100)
        deleted, ok = self.cache.delete_cached_file(
            str(primary.relative_to(self.cache_path))
        )
        self.assertEqual((deleted, ok), (1, True))

        # The refresh pass skips the file: the sentinel counts as cached.
        self.assertEqual(self.cache._cached_model_file(remote), "deleted")
        # Without the sentinel the pass would download the printer's copy again.
        self.assertFalse(primary.exists())
        self.assertFalse(legacy.exists())


class TestTimelapseSentinelSuppression(unittest.TestCase):
    """The timelapse pass honours the deleted marker like the model pass: a
    video deleted through the integration is not re-downloaded."""

    def setUp(self):
        self._temp_dir = tempfile.TemporaryDirectory()
        self.cache_path = Path(self._temp_dir.name)
        print_job = MagicMock()
        client = make_client(self.cache_path)
        # Unlimited count: never breaks on a single match, so a suppressed file
        # and the one behind it are both exercised in one pass.
        client._timelapse_cache_count = -1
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
        )

    def test_sentinel_suppresses_timelapse_redownload(self):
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
        sweep = MagicMock(wraps=self.cache._sweep_delete_sentinels)
        self.cache._sweep_delete_sentinels = sweep

        found_new = self.cache._async_download_timelapse()

        # The deleted video is not re-downloaded; the marker is left in place.
        downloaded_paths = [
            call.args[2]
            for call in self.cache._download_remote_file_atomic.call_args_list
        ]
        self.assertNotIn(local, downloaded_paths)
        self.assertTrue(local.with_name(local.name + ".deleted").exists())
        # The next candidate is still fetched.
        self.assertTrue(self.cache._timelapse_cache_path(other_remote).exists())
        self.assertTrue(found_new)
        # The pass ran against the stale-marker sweep, not around it.
        sweep.assert_called_once()

    def test_sentinel_is_swept_once_primary_is_back(self):
        remote = self._remote("back.mp4")
        local = self.cache._timelapse_cache_path(remote)
        local.parent.mkdir(parents=True, exist_ok=True)
        # A leftover marker standing in for a primary that came back.
        local.write_bytes(b"x" * 100)
        sentinel = local.with_name(local.name + ".deleted")
        sentinel.touch()
        self.cache._collect_remote_files = MagicMock(return_value=[remote])

        found_new = self.cache._async_download_timelapse()

        # The sweep removed the marker, so the cached video is honoured normally.
        self.assertFalse(sentinel.exists())
        self.cache._download_remote_file_atomic.assert_not_called()
        self.assertFalse(found_new)


class TestDeleteSentinelSweep(unittest.TestCase):
    def setUp(self):
        self._temp_dir = tempfile.TemporaryDirectory()
        self.cache_path = Path(self._temp_dir.name)
        print_job = MagicMock()
        print_job._client = make_client(self.cache_path)
        self.cache = ModelCache(print_job)

    def tearDown(self):
        self._temp_dir.cleanup()

    def _sentinel(self, relative):
        path = self.cache_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")
        return path

    def test_removes_sentinel_when_primary_returns(self):
        primary = self._sentinel("prints/job.3mf")
        sentinel = self._sentinel("prints/job.3mf.deleted")

        self.cache._sweep_delete_sentinels()

        self.assertTrue(primary.exists())
        self.assertFalse(sentinel.exists())

    def test_keeps_sentinel_without_primary(self):
        sentinel = self._sentinel("prints/job.3mf.deleted")

        # No primary file exists: the sentinel keeps the entry out of the cache.
        self.cache._sweep_delete_sentinels()

        self.assertTrue(sentinel.exists())

    def test_sweep_runs_before_download_decisions(self):
        sentinel = self._sentinel("prints/job.3mf.deleted")
        # The sweep drops sentinels whose primary is back; here the primary is
        # gone, so the sentinel stays and the pass skips the file.
        self.cache._remote_media_source = MagicMock(return_value=None)
        self.cache._list_remote_models = MagicMock(return_value=[])
        self.cache.refresh_print_cache()
        self.assertTrue(sentinel.exists())


class TestListCachedFiles(unittest.TestCase):
    def setUp(self):
        self._temp_dir = tempfile.TemporaryDirectory()
        self.cache_path = Path(self._temp_dir.name)
        print_job = MagicMock()
        print_job._client = make_client(self.cache_path)
        self.cache = ModelCache(print_job)

    def tearDown(self):
        self._temp_dir.cleanup()

    def test_lists_primary_files_newest_first(self):
        old_model = self.cache_path / "prints" / "old.3mf"
        new_model = self.cache_path / "prints" / "cache" / "new.3mf"
        old_video = self.cache_path / "timelapse" / "cache" / "old.mp4"
        new_video = self.cache_path / "timelapse" / "cache" / "new.mp4"
        for path in (old_model, new_model, old_video, new_video):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x")
        # Sidecars are not listed as primary files.
        (old_model.parent / "old.png").write_bytes(b"x")
        (new_model.parent / "new.jpg").write_bytes(b"x")
        os.utime(old_model, (1000, 1000))
        os.utime(new_model, (2000, 2000))
        os.utime(old_video, (1000, 1000))
        os.utime(new_video, (2000, 2000))

        prints = self.cache.list_cached_files("prints")
        timelapses = self.cache.list_cached_files("timelapse")

        self.assertEqual(prints, [new_model, old_model])
        self.assertEqual(timelapses, [new_video, old_video])

    def test_lists_sidecar_only_entries_by_their_manifest(self):
        # A 3mf whose sidecars landed while it is still on the printer: the
        # manifest reserves its size, and the entry is listed through it.
        landed = self.cache_path / "prints" / "cache" / "9000-landed.3mf"
        landed.parent.mkdir(parents=True)
        landed.write_bytes(b"x")
        reserved = self.cache_path / "prints" / "cache" / "4096-pending.3mf"
        (reserved.parent / "4096-pending.manifest").write_text(
            '{"version": 1, "model_size": 4096, "remote_path": "/pending.3mf"}'
        )
        # A manifest without a recorded size reserves nothing.
        (self.cache_path / "prints" / "cache" / "0-empty.manifest").write_text(
            '{"version": 1}'
        )
        os.utime(landed, (1000, 1000))
        os.utime(reserved.parent / "4096-pending.manifest", (2000, 2000))

        prints = self.cache.list_cached_files("prints")

        self.assertEqual(prints, [reserved, landed])

    def test_a_reserved_entry_lands_once_the_3mf_arrives(self):
        # The 3mf exists: one entry, listed by the file's own time.
        reserved = self.cache_path / "prints" / "cache" / "4096-pending.3mf"
        reserved.parent.mkdir(parents=True)
        reserved.write_bytes(b"x" * 4096)
        (reserved.parent / "4096-pending.manifest").write_text(
            '{"version": 1, "model_size": 4096, "remote_path": "/pending.3mf"}'
        )

        self.assertEqual(self.cache.list_cached_files("prints"), [reserved])

    def test_unknown_type_is_empty(self):
        self.assertEqual(self.cache.list_cached_files("gcode"), [])
        self.assertEqual(self.cache.list_cached_files(""), [])

    def test_missing_cache_directory_is_empty(self):
        self.assertEqual(self.cache.list_cached_files("prints"), [])

    def test_metadata_size_and_time_include_sidecars(self):
        model = self.cache_path / "prints" / "job.3mf"
        model.parent.mkdir(parents=True)
        model.write_bytes(b"12345")
        (model.parent / "job.png").write_bytes(b"12")
        os.utime(model, (1000, 1000))

        entries = self.cache.cached_files_metadata("prints")

        self.assertEqual(entries, [{"path": model, "size": 7, "modified": 1000.0}])

    def test_metadata_time_of_a_sidecar_only_entry_is_its_manifest(self):
        # The 3mf is still on the printer; the manifest and a landed sidecar
        # stand in for it.
        cache_dir = self.cache_path / "prints" / "cache"
        cache_dir.mkdir(parents=True)
        (cache_dir / "4096-pending.manifest").write_text(
            '{"version": 1, "model_size": 4096, "remote_path": "/pending.3mf"}'
        )
        os.utime(cache_dir / "4096-pending.manifest", (2000, 2000))
        (cache_dir / "4096-pending.png").write_bytes(b"x")
        os.utime(cache_dir / "4096-pending.png", (3000, 3000))

        entries = self.cache.cached_files_metadata("prints")

        self.assertEqual(entries[0]["path"], cache_dir / "4096-pending.3mf")
        self.assertEqual(entries[0]["modified"], 3000.0)


if __name__ == "__main__":
    unittest.main()
