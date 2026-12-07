"""The previous job's cover image and model data are not shown while the printer is IDLE (issue #2445).

IDLE means the printer has no job: it was just switched on, or the last job was cleared. A finished
or failed print reports FINISH or FAILED instead, and keeps its cover so finish notifications can use it.
"""

import tempfile
import unittest
from unittest.mock import MagicMock

from pybambu.models import PrintJob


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

    def _finished_job(self):
        """A job whose finished print's model data has been loaded."""
        self.job._update_task_data = MagicMock()
        self.job.print_update({"gcode_state": "FINISH", "subtask_name": "Benchy"})
        self.job._loaded_model_data = True
        self.job.print_weight = 12.5
        self.client._device.cover_image.set_image.reset_mock()

    def test_startup_in_idle_does_not_guess_a_model(self):
        self.job._update_task_data = MagicMock()

        self.job.print_update({"gcode_state": "IDLE", "subtask_name": ""})

        self.job._update_task_data.assert_not_called()

    def test_startup_after_a_finished_print_still_loads_its_model(self):
        self.job._update_task_data = MagicMock()

        self.job.print_update({"gcode_state": "FINISH", "subtask_name": "Benchy"})

        self.job._update_task_data.assert_called_once_with()

    def test_finished_print_to_idle_clears_cover_and_model_data(self):
        self._finished_job()

        self.job.print_update({"gcode_state": "IDLE"})

        self.client._device.cover_image.set_image.assert_called_once_with(None)
        self.assertFalse(self.job._loaded_model_data)
        self.assertEqual(self.job.print_weight, 0)
        self.job._update_task_data.assert_called_once_with()  # only the startup load

    def test_failed_print_to_idle_clears_cover(self):
        self.job._update_task_data = MagicMock()
        self.job.print_update({"gcode_state": "FAILED", "subtask_name": "Benchy"})
        self.client._device.cover_image.set_image.reset_mock()

        self.job.print_update({"gcode_state": "IDLE"})

        self.client._device.cover_image.set_image.assert_called_once_with(None)

    def test_finished_print_keeps_its_cover(self):
        self._finished_job()

        self.job.print_update({"gcode_state": "FINISH", "mc_percent": 100})

        self.client._device.cover_image.set_image.assert_not_called()
        self.assertTrue(self.job._loaded_model_data)

    def test_repeated_idle_updates_clear_only_once(self):
        self._finished_job()

        self.job.print_update({"gcode_state": "IDLE"})
        self.job.print_update({"gcode_state": "IDLE"})

        self.client._device.cover_image.set_image.assert_called_once_with(None)


if __name__ == "__main__":
    unittest.main()
