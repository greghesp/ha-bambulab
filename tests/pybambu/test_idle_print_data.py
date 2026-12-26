"""What an idle printer shows as its print (issue #2445).

An idle printer that still reports its last job's name keeps showing that job, like Bambu Studio.
An idle printer that reports no name has no job to show, so the integration must not guess the
newest 3mf on the printer, which can be a print from long ago.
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
        self.job._update_task_data = MagicMock()

    def test_startup_in_idle_without_a_task_name_does_not_guess_a_model(self):
        self.job.print_update({"gcode_state": "IDLE", "subtask_name": ""})

        self.job._update_task_data.assert_not_called()

    def test_startup_fills_the_print_cache_even_without_a_task_name(self):
        """The startup cache fill is an update of the print cache, separate from the
        task-name lookup: it runs even when there is no print to match."""
        self.client.model_download_enabled = True
        self.job.model_cache.refresh_print_cache_async = MagicMock()

        self.job.print_update({"gcode_state": "IDLE", "subtask_name": ""})

        self.job.model_cache.refresh_print_cache_async.assert_called_once_with()

    def test_startup_cache_fill_is_deferred_while_a_print_is_running(self):
        self.client.model_download_enabled = True
        self.job.model_cache.refresh_print_cache_async = MagicMock()

        self.job.print_update({"gcode_state": "RUNNING"})

        self.job.model_cache.refresh_print_cache_async.assert_not_called()

    def test_startup_in_idle_with_the_last_task_name_loads_that_print(self):
        self.job.print_update({"gcode_state": "IDLE", "subtask_name": "Benchy"})

        self.job._update_task_data.assert_called_once_with()

    def test_startup_after_a_finished_print_loads_its_model(self):
        self.job.print_update({"gcode_state": "FINISH", "subtask_name": "Benchy"})

        self.job._update_task_data.assert_called_once_with()

    def test_finished_print_going_idle_keeps_its_cover(self):
        self.job.print_update({"gcode_state": "FINISH", "subtask_name": "Benchy"})
        self.job._loaded_model_data = True
        self.client._device.cover_image.set_image.reset_mock()

        self.job.print_update({"gcode_state": "IDLE"})

        self.client._device.cover_image.set_image.assert_not_called()
        self.assertTrue(self.job._loaded_model_data)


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
