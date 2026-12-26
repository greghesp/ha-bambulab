"""Tests for ModelCache: cache filling, limits and the models-before-timelapses order."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from pybambu.media_sources import RemoteMediaFile
from pybambu.model_cache import ModelCache

LOGGER_NAME = "pybambu"


def make_client(cache_path, **overrides):
    client = MagicMock()
    client.cache_path = str(cache_path)
    client._test_mode = False
    client._print_cache_count = 10
    client._print_cache_max_mb = 0
    client._timelapse_cache_count = 3
    client.model_download_enabled = True
    for key, value in overrides.items():
        setattr(client, key, value)
    return client


def make_model(name, size=100, source="tcp6000", storage="emmc", path=None):
    return RemoteMediaFile(
        name=name,
        path=path or f"/{name}",
        size=size,
        media_type="model",
        source=source,
        storage=storage,
    )


def make_video(name, size=100, source="tcp6000", storage="emmc", path=None):
    return RemoteMediaFile(
        name=name,
        path=path or f"/timelapse/{name}",
        size=size,
        media_type="timelapse",
        source=source,
        storage=storage,
    )


class ModelCacheTestBase(unittest.TestCase):
    def setUp(self):
        self._temp_dir = tempfile.TemporaryDirectory()
        self.cache_path = Path(self._temp_dir.name)
        self.client = make_client(self.cache_path)
        self.print_job = MagicMock()
        self.print_job._client = self.client
        self.print_job.last_timelapse_path = None
        self.print_job._is_printing.return_value = False
        self.print_job._cached_model_file.return_value = None
        self.print_job._remote_file_is_stable.return_value = True
        self.source = MagicMock()
        self.source.name = "tcp6000"
        self.print_job._remote_media_sources.return_value = [self.source]
        self.cache = ModelCache(self.print_job)
        # The listing and the download live on the cache itself now.
        self.cache._list_remote_models = MagicMock(return_value=[])
        self.cache._download_model_file_from_remote = MagicMock()
        self.cache._apply_active_print_model = MagicMock()

    def tearDown(self):
        self._temp_dir.cleanup()

    def touch_cached_model(self, filename, size=100):
        prints_dir = self.cache_path / "prints"
        prints_dir.mkdir(parents=True, exist_ok=True)
        path = prints_dir / filename
        path.write_bytes(b"x" * size)
        return path

    def touch_cached_video(self, filename, size=100, subdir="internal"):
        timelapse_dir = self.cache_path / "timelapse" / subdir
        timelapse_dir.mkdir(parents=True, exist_ok=True)
        path = timelapse_dir / filename
        path.write_bytes(b"x" * size)
        return path


class TestPrintCacheFull(ModelCacheTestBase):
    def test_zero_count_is_full(self):
        self.client._print_cache_count = 0
        self.assertTrue(self.cache._print_cache_full())

    def test_unlimited_count_is_never_full(self):
        self.client._print_cache_count = -1
        for i in range(5):
            self.touch_cached_model(f"model_{i}.3mf")
        self.assertFalse(self.cache._print_cache_full())

    def test_full_at_the_configured_count(self):
        self.client._print_cache_count = 2
        self.assertFalse(self.cache._print_cache_full())
        self.touch_cached_model("model_0.3mf")
        self.assertFalse(self.cache._print_cache_full())
        self.touch_cached_model("model_1.3mf")
        self.assertTrue(self.cache._print_cache_full())

    def test_full_at_the_configured_bytes(self):
        self.client._print_cache_count = 100
        self.client._print_cache_max_mb = 1
        self.assertFalse(self.cache._print_cache_full())
        # One byte past the limit; the limit is in whole megabytes.
        self.touch_cached_model("big.3mf", size=1024 * 1024 + 1)
        self.assertTrue(self.cache._print_cache_full())

    def test_ignores_files_that_are_not_models(self):
        self.client._print_cache_count = 1
        timelapse_dir = self.cache_path / "timelapse" / "internal"
        timelapse_dir.mkdir(parents=True)
        (timelapse_dir / "video.mp4").write_bytes(b"v")
        self.assertFalse(self.cache._print_cache_full())


class TestPopulatePrintCache(ModelCacheTestBase):
    def test_stops_downloading_once_the_count_limit_is_reached(self):
        """Nothing is downloaded that the limits would delete at once: population stops
        with the newest files already in the cache."""
        self.client._print_cache_count = 2
        files = [make_model(f"model_{i}.3mf", size=10) for i in range(4)]
        self.cache._list_remote_models.return_value = files
        self.cache._download_model_file_from_remote.side_effect = (
            lambda source, remote_file: (
                self.touch_cached_model(remote_file.name, size=remote_file.size),
                f"/cache/prints/{remote_file.name}",
            )[1]
        )

        self.cache._populate_print_cache()

        downloaded = [
            call.args[1].name
            for call in self.cache._download_model_file_from_remote.call_args_list
        ]
        # The listing is newest first; the two newest fill the cache and the rest stay put.
        self.assertEqual(downloaded, ["model_0.3mf", "model_1.3mf"])

    def test_stops_downloading_once_the_size_limit_is_reached(self):
        self.client._print_cache_count = 100
        self.client._print_cache_max_mb = 1
        files = [make_model(f"model_{i}.3mf", size=600 * 1024) for i in range(4)]
        self.cache._list_remote_models.return_value = files
        self.cache._download_model_file_from_remote.side_effect = (
            lambda source, remote_file: (
                self.touch_cached_model(remote_file.name, size=remote_file.size),
                f"/cache/prints/{remote_file.name}",
            )[1]
        )

        self.cache._populate_print_cache()

        self.assertEqual(self.cache._download_model_file_from_remote.call_count, 2)

    def test_unlimited_count_downloads_every_uncached_file(self):
        self.client._print_cache_count = -1
        files = [make_model(f"model_{i}.3mf", size=10) for i in range(3)]
        self.cache._list_remote_models.return_value = files
        self.cache._download_model_file_from_remote.side_effect = (
            lambda source, remote_file: (
                self.touch_cached_model(remote_file.name, size=remote_file.size),
                f"/cache/prints/{remote_file.name}",
            )[1]
        )

        self.cache._populate_print_cache()

        downloaded = [
            call.args[1].name
            for call in self.cache._download_model_file_from_remote.call_args_list
        ]
        self.assertEqual(downloaded, ["model_0.3mf", "model_1.3mf", "model_2.3mf"])

    def test_stops_when_printer_starts_printing_mid_loop(self):
        files = [make_model(f"model_{i}.3mf", size=10) for i in range(5)]
        self.cache._list_remote_models.return_value = files
        self.cache._download_model_file_from_remote.side_effect = (
            lambda source, remote_file: (
                setattr(self.print_job._is_printing, "return_value", True),
                self.touch_cached_model(remote_file.name, size=remote_file.size),
            )[1]
        )

        self.cache._populate_print_cache()

        # The first download happens, the second sees the printer busy and stops.
        self.assertEqual(self.cache._download_model_file_from_remote.call_count, 1)

    def test_skips_files_already_cached_without_download(self):
        files = [make_model("cached.3mf"), make_model("fresh.3mf")]
        self.cache._list_remote_models.return_value = files
        self.print_job._cached_model_file.side_effect = lambda remote_file: (
            "/cache/prints/cached.3mf" if remote_file.name == "cached.3mf" else None
        )
        self.cache._download_model_file_from_remote.return_value = "/ok"

        self.cache._populate_print_cache()

        names = [
            call.args[1].name
            for call in self.cache._download_model_file_from_remote.call_args_list
        ]
        self.assertEqual(names, ["fresh.3mf"])

    def test_skips_files_whose_source_is_not_available(self):
        files = [make_model("no_source.3mf", source="other"), make_model("ok.3mf")]
        self.cache._list_remote_models.return_value = files

        self.cache._populate_print_cache()

        names = [
            call.args[1].name
            for call in self.cache._download_model_file_from_remote.call_args_list
        ]
        self.assertEqual(names, ["ok.3mf"])

    def test_stops_when_a_download_fails(self):
        files = [make_model(f"model_{i}.3mf") for i in range(3)]
        self.cache._list_remote_models.return_value = files
        self.cache._download_model_file_from_remote.side_effect = [
            None,
            "/ok",
            "/ok",
        ]

        self.cache._populate_print_cache()

        # A refused file means the rest are likely to fail too: stop after the first miss.
        self.assertEqual(self.cache._download_model_file_from_remote.call_count, 1)

    def test_prunes_history_after_populating(self):
        self.cache._list_remote_models.return_value = []

        self.cache._populate_print_cache()

        self.print_job.prune_print_history_files.assert_called_once()

    def test_re_matches_the_task_when_a_new_file_landed(self):
        """A file pulled by the population may be the active print's own, so the
        task match is re-run against the cache."""
        files = [make_model("fresh.3mf")]
        self.cache._list_remote_models.return_value = files
        self.cache._download_model_file_from_remote.return_value = (
            "/cache/prints/fresh.3mf"
        )

        self.cache._populate_print_cache()

        self.cache._apply_active_print_model.assert_called_once_with()

    def test_does_not_re_match_when_nothing_new_landed(self):
        self.cache._list_remote_models.return_value = [make_model("cached.3mf")]
        self.print_job._cached_model_file.side_effect = lambda remote_file: (
            "/cache/prints/cached.3mf"
        )

        self.cache._populate_print_cache()

        self.cache._apply_active_print_model.assert_not_called()

    def test_closes_sources_even_when_listing_fails(self):
        self.cache._list_remote_models.side_effect = RuntimeError("ftp down")

        with self.assertRaises(RuntimeError):
            self.cache._populate_print_cache()

        self.print_job._close_remote_media_sources.assert_called_once()


class TestTimelapseCacheNeedsPopulation(ModelCacheTestBase):
    def test_false_while_printing(self):
        self.print_job._is_printing.return_value = True

        self.assertFalse(self.cache._timelapse_cache_needs_population())

    def test_false_when_last_timelapse_file_still_exists(self):
        video = self.touch_cached_video("done.mp4")
        self.print_job.last_timelapse_path = str(video)

        self.assertFalse(self.cache._timelapse_cache_needs_population())

    def test_true_when_timelapse_cache_is_short(self):
        self.client._timelapse_cache_count = 2
        self.touch_cached_video("only.mp4")

        self.assertTrue(self.cache._timelapse_cache_needs_population())

    def test_false_when_timelapse_cache_is_full(self):
        self.client._timelapse_cache_count = 1
        self.touch_cached_video("full.mp4")

        self.assertFalse(self.cache._timelapse_cache_needs_population())

    def test_true_when_no_timelapse_dir(self):
        self.client._timelapse_cache_count = 3

        self.assertTrue(self.cache._timelapse_cache_needs_population())


class TestDownloadTimelapseGate(ModelCacheTestBase):
    def test_test_mode_does_nothing(self):
        self.client._test_mode = True

        with unittest.mock.patch.object(
            ModelCache, "_async_download_timelapse"
        ) as download_mock:
            self.cache._download_timelapse()

        download_mock.assert_not_called()

    def test_ftp_disabled_does_nothing(self):
        self.client.ftp_enabled = False

        with unittest.mock.patch.object(
            ModelCache, "_async_download_timelapse"
        ) as download_mock:
            self.cache._download_timelapse()

        download_mock.assert_not_called()

    def test_zero_count_disables(self):
        self.client._timelapse_cache_count = 0

        with unittest.mock.patch.object(
            ModelCache, "_async_download_timelapse"
        ) as download_mock:
            self.cache._download_timelapse()

        download_mock.assert_not_called()

    def test_printing_does_not_fetch_timelapse(self):
        self.print_job._is_printing.return_value = True

        with unittest.mock.patch.object(
            ModelCache, "_async_download_timelapse"
        ) as download_mock:
            self.cache._download_timelapse()

        download_mock.assert_not_called()

    def test_fetches_timelapse_when_needed(self):
        self.client._timelapse_cache_count = 1

        with unittest.mock.patch.object(
            ModelCache, "_async_download_timelapse"
        ) as download_mock:
            self.cache._download_timelapse()

        download_mock.assert_called_once()


class TestAsyncDownloadTimelapse(ModelCacheTestBase):
    def run_download(self, videos):
        self.print_job._collect_remote_files.return_value = videos
        self.cache._async_download_timelapse()

    def download_writes(self, source, remote_file, local_path, **kwargs):
        local_path.parent.mkdir(parents=True, exist_ok=True)
        local_path.write_bytes(b"v" * remote_file.size)
        return remote_file.size

    def test_downloads_every_uncached_video_in_listed_order(self):
        videos = [make_video(f"video_{i}.mp4") for i in range(3)]
        self.print_job._download_remote_file_atomic.side_effect = self.download_writes

        self.run_download(videos)

        downloaded = [
            call.args[1].name
            for call in self.print_job._download_remote_file_atomic.call_args_list
        ]
        self.assertEqual(downloaded, ["video_0.mp4", "video_1.mp4", "video_2.mp4"])

    def test_cached_file_records_path_without_download(self):
        self.client._timelapse_cache_count = 1
        video = make_video("cached.mp4")
        local = self.touch_cached_video("cached.mp4")
        os.utime(local, None)
        self.print_job.last_timelapse_path = None
        self.client.callback = MagicMock()

        self.run_download([video])

        self.print_job._download_remote_file_atomic.assert_not_called()
        self.assertEqual(self.print_job.last_timelapse_path, str(local))
        self.client.callback.assert_any_call("event_timelapse_downloaded")

    def test_cached_path_not_overwritten_when_already_set(self):
        self.client._timelapse_cache_count = 1
        video = make_video("cached.mp4")
        self.touch_cached_video("cached.mp4")
        other = self.cache_path / "other.mp4"
        other.write_bytes(b"o")
        self.print_job.last_timelapse_path = str(other)

        self.run_download([video])

        self.assertEqual(self.print_job.last_timelapse_path, str(other))

    def test_size_mismatch_re_downloads(self):
        self.client._timelapse_cache_count = 2
        video = make_video("growing.mp4", size=200)
        local = self.touch_cached_video("growing.mp4", size=100)
        self.print_job._download_remote_file_atomic.side_effect = self.download_writes

        self.run_download([video])

        self.print_job._download_remote_file_atomic.assert_called_once()
        self.assertEqual(local.stat().st_size, 200)

    def test_size_mismatch_file_is_re_downloaded_even_over_the_count(self):
        # Pruning evicts older videos, so a stale local copy is replaced, never left alone.
        self.client._timelapse_cache_count = 1
        video = make_video("stale.mp4", size=200)
        local = self.touch_cached_video("stale.mp4", size=100)
        self.print_job._download_remote_file_atomic.side_effect = self.download_writes

        self.run_download([video])

        self.print_job._download_remote_file_atomic.assert_called_once()
        self.assertEqual(local.stat().st_size, 200)

    def test_warns_when_nothing_downloaded(self):
        self.client._timelapse_cache_count = 1
        video = make_video("broken.mp4")
        self.print_job._download_remote_file_atomic.side_effect = RuntimeError("ftp")

        with self.assertLogs(LOGGER_NAME, level="WARNING") as logs:
            self.run_download([video])

        self.assertIn("broken.mp4", logs.records[0].getMessage())

    def test_no_warning_when_a_later_candidate_lands(self):
        self.client._timelapse_cache_count = 2
        broken = make_video("broken.mp4")
        good = make_video("good.mp4")
        self.print_job._download_remote_file_atomic.side_effect = [
            RuntimeError("ftp"),
            lambda source, remote_file, local_path, **kwargs: local_path.write_bytes(
                b"v"
            ),
        ]

        with self.assertNoLogs(LOGGER_NAME, level="WARNING"):
            self.run_download([broken, good])

    def test_prunes_timelapses_after_download(self):
        self.client._timelapse_cache_count = 1
        self.run_download([])

        self.print_job.prune_timelapse_files.assert_called_once()

    def test_closes_sources_even_without_candidates(self):
        self.print_job._collect_remote_files.return_value = []

        self.cache._async_download_timelapse()

        self.print_job._close_remote_media_sources.assert_called_once()


class TestAsyncPopulatePrintCache(ModelCacheTestBase):
    def test_defers_when_media_thread_running(self):
        self.print_job._ftpThread = MagicMock()
        self.print_job._printCacheRunAgain = False

        with unittest.mock.patch.object(
            ModelCache, "_populate_print_cache"
        ) as populate_mock:
            self.cache._async_populate_print_cache()

        self.assertTrue(self.print_job._printCacheRunAgain)
        populate_mock.assert_not_called()

    def test_populates_and_clears_thread(self):
        self.print_job._ftpThread = None
        self.print_job._printCacheRunAgain = False
        self.cache._list_remote_models.return_value = []

        with unittest.mock.patch.object(
            ModelCache, "_populate_print_cache"
        ) as populate_mock:
            self.cache._async_populate_print_cache()

        populate_mock.assert_called_once()
        self.assertIsNone(self.print_job._ftpThread)

    def test_exception_does_not_leave_thread_set(self):
        self.print_job._ftpThread = None
        self.print_job._printCacheRunAgain = False
        self.cache._list_remote_models.side_effect = RuntimeError("boom")

        self.cache._async_populate_print_cache()

        self.assertIsNone(self.print_job._ftpThread)


class TestFindCachedModel(ModelCacheTestBase):
    def test_matches_by_task_name_with_size_prefix(self):
        self.print_job.gcode_file = ""
        self.print_job._subtask_name = "Hase / Osterhase"
        cached = self.touch_cached_model("12345-Hase 2f Osterhase.gcode.3mf")

        result = self.cache._find_cached_model()

        self.assertEqual(result, str(cached))

    def test_newest_match_wins(self):
        self.print_job.gcode_file = ""
        self.print_job._subtask_name = "Cube"
        old = self.touch_cached_model("1-Cube.gcode.3mf")
        new = self.touch_cached_model("2-Cube.gcode.3mf")
        os.utime(old, (1000, 1000))
        os.utime(new, (2000, 2000))

        result = self.cache._find_cached_model()

        self.assertEqual(result, str(new))

    def test_fallback_pattern_matches_separator_differences(self):
        self.print_job.gcode_file = ""
        self.print_job._subtask_name = "Mini Hase / Osterhase"
        cached = self.touch_cached_model("Mini_Hase_Osterhase.3mf")

        result = self.cache._find_cached_model()

        self.assertEqual(result, str(cached))

    def test_nothing_matched_returns_none(self):
        self.print_job.gcode_file = ""
        self.print_job._subtask_name = "Cube"
        self.touch_cached_model("Other.3mf")

        self.assertIsNone(self.cache._find_cached_model())

    def test_touches_matched_file(self):
        self.print_job.gcode_file = ""
        self.print_job._subtask_name = "Cube"
        cached = self.touch_cached_model("Cube.gcode.3mf")
        os.utime(cached, (1000, 1000))

        self.cache._find_cached_model()

        self.assertGreater(cached.stat().st_mtime, 1001)


if __name__ == "__main__":
    unittest.main()
