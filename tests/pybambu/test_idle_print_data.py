"""What an idle printer shows as its print (issue #2445).

An idle printer that still reports its last job's name keeps showing that job, like Bambu Studio.
An idle printer that reports no name has no job to show: the task update still runs, but every
lookup in it matches by name alone, so nothing is ever guessed from the newest file on the
printer, which can be a print from long ago.
"""

import tempfile
import unittest
from unittest.mock import MagicMock

from pybambu.models import CoverImage, PrintJob


class IdlePrintDataTest(unittest.TestCase):
    def setUp(self):
        cache = tempfile.TemporaryDirectory()
        self.addCleanup(cache.cleanup)
        self.client = MagicMock()
        self.client.cache_path = cache.name
        self.client.ftp_enabled = True
        self.client._test_mode = False
        self.client._device.supports_feature.return_value = False
        self.job = PrintJob(self.client)
        self.job._download_timelapse = MagicMock()

    def test_startup_fills_the_print_cache_even_without_a_task_name(self):
        """The startup cache fill is an update of the print cache, separate from the
        task-name lookup: it runs even when there is no print to match."""
        self.client.model_download_enabled = True
        self.job.model_cache.refresh_print_cache_async = MagicMock()

        self.job.print_update({"gcode_state": "IDLE", "subtask_name": ""})

        self.job.model_cache.refresh_print_cache_async.assert_called_once_with()

    def test_startup_in_idle_with_the_last_task_name_loads_that_print(self):
        self.job._update_task_data = MagicMock()
        self.job.print_update({"gcode_state": "IDLE", "subtask_name": "Benchy"})

        self.job._update_task_data.assert_called_once_with()

    def test_startup_after_a_finished_print_loads_its_model(self):
        self.job._update_task_data = MagicMock()
        self.job.print_update({"gcode_state": "FINISH", "subtask_name": "Benchy"})

        self.job._update_task_data.assert_called_once_with()

    def test_finished_print_going_idle_keeps_its_cover(self):
        self.job.print_update({"gcode_state": "FINISH", "subtask_name": "Benchy"})
        self.job._loaded_model_data = True
        self.client._device.cover_image.set_image.reset_mock()

        self.job.print_update({"gcode_state": "IDLE"})

        self.client._device.cover_image.set_image.assert_not_called()
        self.assertTrue(self.job._loaded_model_data)

    def test_model_refresh_stops_when_nothing_more_is_available(self):
        """After a pass the cache asks PrintJob what is next: while more models are
        available they go first; with none left the timelapse gets its turn."""
        self.job.model_cache._model_refresh_needed = True
        self.job.model_cache._timelapse_refresh_needed = True
        self.job.model_cache.refresh_print_cache_async = MagicMock()

        self.job.model_refresh_completed(True)

        self.job.model_cache.refresh_print_cache_async.assert_called_once_with()

        self.job.model_cache._model_refresh_needed = False
        self.job.model_cache.refresh_print_cache_async = MagicMock()

        self.job.model_refresh_completed(True)

        self.job.model_cache.refresh_print_cache_async.assert_not_called()
        self.job._download_timelapse.assert_called_once_with()

    def test_model_refresh_stops_when_nothing_was_downloaded(self):
        """A pass that found no file and nothing left available means the cache is
        as full as it can get: no further attempt."""
        self.job.model_cache._model_refresh_needed = False
        self.job.model_cache._timelapse_refresh_needed = False
        self.job.model_cache.refresh_print_cache_async = MagicMock()

        self.job.model_refresh_completed(False)

        self.job.model_cache.refresh_print_cache_async.assert_not_called()
        self.job._download_timelapse.assert_not_called()

    def test_the_task_match_runs_once_per_print_even_after_later_refreshes(self):
        """The cache can be asked to refresh again mid-print, and the pass that
        ends with nothing more available must not match the task a second time."""
        self.job.model_cache._model_refresh_needed = False
        self.job.model_cache._timelapse_refresh_needed = False
        self.job.model_cache.refresh_print_cache_async = MagicMock()
        # The match only holds once it succeeded: a print whose 3mf never lands in
        # the cache is re-matched by later refreshes until it does.
        self.job._apply_model_from_cache = MagicMock(return_value=True)

        self.job.model_refresh_completed(False)
        self.job.model_refresh_completed(False)
        self.job.model_refresh_completed(True)

        self.job._apply_model_from_cache.assert_called_once_with()

    def test_a_print_without_a_cached_model_is_matched_again_by_later_refreshes(self):
        """A failed match is not final: when a later refresh still finds no model,
        the match runs again, so a 3mf that lands later is still picked up."""
        self.job.model_cache._model_refresh_needed = False
        self.job.model_cache._timelapse_refresh_needed = False
        self.job.model_cache.refresh_print_cache_async = MagicMock()
        self.job._apply_model_from_cache = MagicMock(return_value=False)

        self.job.model_refresh_completed(False)
        self.job.model_refresh_completed(False)

        self.assertEqual(self.job._apply_model_from_cache.call_count, 2)

    def test_a_new_print_matches_again_once_its_refresh_ends(self):
        """The once-per-print guard is reset with the model data at print start,
        so the next print's refresh still matches its own file."""
        self.job.model_cache._model_refresh_needed = False
        self.job.model_cache._timelapse_refresh_needed = False
        self.job.model_cache.refresh_print_cache_async = MagicMock()
        self.job._apply_model_from_cache = MagicMock(return_value=True)

        self.job.model_refresh_completed(False)
        self.job._clear_model_data()
        # The clear re-arms the flag for the new print's model pass; the fresh
        # listing it starts settled the second match.
        self.job.model_cache._model_refresh_needed = False
        self.job.model_refresh_completed(False)

        self.assertEqual(self.job._apply_model_from_cache.call_count, 2)

    def test_print_start_rearms_the_refresh_needed_flag(self):
        """A timelapse download still in flight at print start must chain into a
        model pass for the new print: the flag is re-armed True, so the download's
        completion callback starts that pass - its own listing then settles whether
        more models are really out there."""
        self.job.model_cache._model_refresh_needed = False
        self.job._download_timelapse = MagicMock()
        self.job.model_cache.refresh_print_cache_async = MagicMock()

        self.job._clear_model_data()
        self.job.timelapse_refresh_completed(True)

        self.assertTrue(self.job.model_cache.model_refresh_needed)
        self.job.model_cache.refresh_print_cache_async.assert_called_once_with()
        self.job._download_timelapse.assert_not_called()

    def test_timelapse_refresh_defers_to_available_models(self):
        """A finished timelapse pass yields the slot to the model pass whenever a
        model the cache would keep is still off the printer."""
        self.job.model_cache._model_refresh_needed = True
        self.job._download_timelapse = MagicMock()
        self.job.model_cache.refresh_print_cache_async = MagicMock()

        self.job.timelapse_refresh_completed(True)

        self.job.model_cache.refresh_print_cache_async.assert_called_once_with()
        self.job._download_timelapse.assert_not_called()

    def test_timelapse_refresh_stops_when_nothing_was_downloaded(self):
        """No models outstanding and no new timelapse this pass: there is nothing
        left worth fetching."""
        self.job.model_cache._model_refresh_needed = False
        self.job.model_cache._timelapse_refresh_needed = False
        self.job._download_timelapse = MagicMock()

        self.job.timelapse_refresh_completed(False)

        self.job._download_timelapse.assert_not_called()


class CoverImageAvailabilityTest(unittest.TestCase):
    """The cover entity is available only while there is an image (image.py checks the time)."""

    def setUp(self):
        self.cover = CoverImage(MagicMock())

    def test_no_image_before_one_is_loaded(self):
        self.assertIsNone(self.cover.get_last_update_time())

    def test_loaded_image_has_an_update_time(self):
        self.cover.set_image(b"cover")

        self.assertIsNotNone(self.cover.get_last_update_time())

    def test_clearing_the_image_clears_the_update_time(self):
        self.cover.set_image(b"cover")

        self.cover.set_image(None)

        self.assertIsNone(self.cover.get_last_update_time())
        self.assertIsNone(self.cover.get_image())


if __name__ == "__main__":
    unittest.main()
