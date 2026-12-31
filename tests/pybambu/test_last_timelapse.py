import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from pybambu.media_sources import RemoteMediaFile
from pybambu.models import PrintJob


def _remote_file(name="video_2025-09-25_10-00-00.mp4"):
    return RemoteMediaFile(
        name=name,
        path=f"/timelapse/{name}",
        size=4,
        media_type="timelapse",
        source="ftps",
        storage="sdcard",
    )


class TestLastTimelapse(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = Path(self.tmp.name)
        self.client = MagicMock()
        self.client.cache_path = str(self.cache)
        self.client._test_mode = False
        self.client._timelapse_cache_count = 1
        self.print_job = PrintJob(self.client)
        self.client._device.print_job = self.print_job

        source = MagicMock()
        source.name = "ftps"
        self.print_job.model_cache._remote_media_source = MagicMock(return_value=source)
        self.print_job.model_cache._close_remote_media_source = MagicMock()
        self.print_job.model_cache._remote_file_is_stable = MagicMock(return_value=True)
        self.print_job.model_cache._download_remote_file_atomic = MagicMock(
            side_effect=self._write_local
        )

    def tearDown(self):
        self.tmp.cleanup()

    def _write_local(self, source, remote_file, local_path, progress_callback=None):
        local_path.parent.mkdir(parents=True, exist_ok=True)
        local_path.write_bytes(b"data")

    def _callbacks(self):
        return [c.args[0] for c in self.client.callback.call_args_list]

    def test_last_timelapse_is_none_before_any_download(self):
        self.assertIsNone(self.print_job.model_cache.last_timelapse_path)

    def test_initial_refresh_downloads_thumbnail_only(self):
        remote = _remote_file()
        self.print_job.model_cache._collect_remote_files = MagicMock(
            return_value=[remote]
        )

        self.print_job._async_download_timelapse()

        expected = self.print_job.model_cache._timelapse_cache_path(remote)
        self.assertIsNone(self.print_job.model_cache.last_timelapse_path)
        self.assertFalse(expected.exists())
        self.assertTrue(expected.with_suffix(".jpg").exists())
        self.assertNotIn("event_timelapse_downloaded", self._callbacks())

    def test_on_demand_download_progress_is_throttled_and_logs_completion(self):
        remote = _remote_file()
        self.print_job.model_cache._collect_remote_files = MagicMock(
            return_value=[remote]
        )

        def download(source, remote_file, local_path, progress_callback=None):
            for percentage in (0, 20, 50, 60, 100):
                progress_callback(percentage)
            self._write_local(source, remote_file, local_path)

        self.print_job.model_cache._download_remote_file_atomic = MagicMock(
            side_effect=download
        )
        with (
            patch(
                "pybambu.model_cache.time.monotonic",
                side_effect=[0.0, 1.0, 9.0, 10.0, 10.1],
            ),
            patch("pybambu.model_cache.LOGGER.debug") as debug,
        ):
            self.print_job.model_cache.download_timelapse_to_cache(remote.path)

        messages = [
            call.args[0]
            for call in debug.call_args_list
            if call.args and call.args[0].startswith("Timelapse download progress:")
        ]
        self.assertEqual(
            [
                "Timelapse download progress: 0%",
                "Timelapse download progress: 60%",
                "Timelapse download progress: 100%",
            ],
            messages,
        )

    def test_on_demand_download_reports_percentage_to_print_job(self):
        remote = _remote_file()
        self.print_job.model_cache._collect_remote_files = MagicMock(
            return_value=[remote]
        )
        seen_percentages = []

        def download(source, remote_file, local_path, progress_callback=None):
            for percentage in (0, 20, 60, 100):
                progress_callback(percentage)
                seen_percentages.append(self.print_job.video_download_percentage)
            self._write_local(source, remote_file, local_path)

        self.print_job.model_cache._download_remote_file_atomic = MagicMock(
            side_effect=download
        )
        with patch("pybambu.model_cache.time.monotonic", return_value=100.0):
            self.print_job.model_cache.download_timelapse_to_cache(remote.path)

        # Every progress report is published, not only the throttled log lines.
        self.assertEqual(seen_percentages, [0, 20, 60, 100])
        self.assertIn("event_printer_data_update", self._callbacks())

    def test_failed_on_demand_download_resets_percentage_to_100(self):
        remote = _remote_file()
        self.print_job.model_cache._collect_remote_files = MagicMock(
            return_value=[remote]
        )

        def download(source, remote_file, local_path, progress_callback=None):
            progress_callback(40)
            raise OSError("boom")

        self.print_job.model_cache._download_remote_file_atomic = MagicMock(
            side_effect=download
        )

        self.print_job.model_cache.download_timelapse_to_cache(remote.path)

        # A download that fails part way must not leave the percentage below 100.
        self.assertEqual(self.print_job.video_download_percentage, 100)

    def test_cached_file_still_records_path(self):
        remote = _remote_file()
        local = self.print_job.model_cache._timelapse_cache_path(remote)
        self._write_local(None, remote, local)
        self.print_job.model_cache._collect_remote_files = MagicMock(
            return_value=[remote]
        )

        self.print_job._async_download_timelapse()

        video_downloads = [
            call
            for call in self.print_job.model_cache._download_remote_file_atomic.call_args_list
            if call.args[1].name.endswith(".mp4")
        ]
        self.assertEqual(video_downloads, [])
        self.assertEqual(self.print_job.model_cache.last_timelapse_path, str(local))
        self.assertIn("event_timelapse_downloaded", self._callbacks())

    def test_no_candidates_leaves_path_unset_and_fires_no_event(self):
        self.print_job.model_cache._collect_remote_files = MagicMock(return_value=[])

        self.print_job._async_download_timelapse()

        self.assertIsNone(self.print_job.model_cache.last_timelapse_path)
        self.assertNotIn("event_timelapse_downloaded", self._callbacks())

    def test_failed_on_demand_download_fires_no_event(self):
        self.print_job.model_cache._collect_remote_files = MagicMock(
            return_value=[_remote_file()]
        )
        self.print_job.model_cache._download_remote_file_atomic = MagicMock(
            side_effect=OSError("boom")
        )

        self.print_job.model_cache.download_timelapse_to_cache(_remote_file().path)

        self.assertIsNone(self.print_job.model_cache.last_timelapse_path)
        self.assertNotIn("event_timelapse_downloaded", self._callbacks())

    def test_prune_restores_newest_cached_timelapse(self):
        older = self.cache / "timelapse" / "sdcard" / "old.mp4"
        newer = self.cache / "timelapse" / "sdcard" / "new.mp4"
        for path, age in ((older, 120), (newer, 10)):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"data")
            stamp = time.time() - age
            os.utime(path, (stamp, stamp))
        self.client._timelapse_cache_count = -1

        self.print_job.prune_timelapse_files()

        self.assertEqual(self.print_job.model_cache.last_timelapse_path, str(newer))

    def test_prune_clears_path_when_file_is_gone(self):
        self.print_job.model_cache.last_timelapse_path = str(
            self.cache / "timelapse" / "missing.mp4"
        )

        self.print_job.prune_timelapse_files()

        self.assertIsNone(self.print_job.model_cache.last_timelapse_path)


if __name__ == "__main__":
    unittest.main()
