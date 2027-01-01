"""Per-tray print usage for the AMS Lite of an A2L.

On an A2L the AMS Lite is unit 16, not 0, and its trays are the flat slots 24-27, between the
AMS HT units (16-23) and the rack units (28 and up). Neither numbering was known, so a print's
usage was dropped: the print weight had a total but no per-tray attributes.

The values below are from an A2L (firmware 01.01.06.00) with an AMS Lite (module ams_f1/16)
printing a two colour cloud job from trays 3 and 1. The slice info is hand-built to match.
"""

import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

from pybambu.models import (
    PrintJob,
    ams_slot_location,
    ams_slot_name,
    tray_mapping_slot_index,
)

# print.mapping, print.ams_mapping and the cloud task's amsDetailMapping for the same job.
A2L_TRAY_MAPPING = [4098, 4096] + [65535] * 30
A2L_AMS_MAPPING = [26, 24]
A2L_AMS_DETAIL_MAPPING = [
    {"ams": 26, "weight": 15.8, "amsId": 16, "slotId": 2},
    {"ams": 24, "weight": 1.48, "amsId": 16, "slotId": 0},
]

SLICE_INFO = (
    b"<config><plate>"
    b'<metadata key="index" value="1" />'
    b'<filament id="1" type="PLA" color="#757575" used_m="5.0" used_g="15.8" />'
    b'<filament id="2" type="PLA" color="#00AE42" used_m="0.47" used_g="1.48" />'
    b"</plate></config>"
)


class A2LSlotNameTest(unittest.TestCase):
    def test_ams_lite_slots(self):
        self.assertEqual(ams_slot_name(24), "AMS Lite Tray 1")
        self.assertEqual(ams_slot_name(27), "AMS Lite Tray 4")

    def test_neighbours_unchanged(self):
        self.assertEqual(ams_slot_name(23), "AMS HT 8")
        self.assertEqual(ams_slot_name(28), "AMS 3H Tray 1")


class A2LTrayMappingTest(unittest.TestCase):
    def test_unit_16(self):
        self.assertEqual(tray_mapping_slot_index(0x1000), 24)
        self.assertEqual(tray_mapping_slot_index(0x1002), 26)
        self.assertEqual(tray_mapping_slot_index(0x1003), 27)

    def test_tray_past_the_units_slots(self):
        self.assertIsNone(tray_mapping_slot_index(0x1004))

    def test_regular_units_unchanged(self):
        self.assertEqual(tray_mapping_slot_index(0x0002), 2)
        self.assertEqual(tray_mapping_slot_index(0x8100), 17)

    def test_slot_location(self):
        self.assertEqual(ams_slot_location(26), {"ams": 16, "tray": 2})
        self.assertEqual(ams_slot_location(24), {"ams": 16, "tray": 0})


class A2LPrintJobTest(unittest.TestCase):
    def setUp(self):
        cache = tempfile.TemporaryDirectory()
        client = MagicMock()
        client.cache_path = cache.name
        client.ftp_enabled = True
        client._device.supports_feature.return_value = False
        client._device.external_spool[0].active = False
        client._device.external_spool[1].active = False
        client._device.ams.data = {
            16: SimpleNamespace(model="AMS Lite", reported_model="AMS Lite"),
        }
        self.job = PrintJob(client)
        self.job._update_task_data = MagicMock()
        self.job._download_timelapse = MagicMock()
        # The record is written by a background thread; wait for it before the
        # temp dir is torn down, or the write races the cleanup. Cleanups run
        # last-in-first-out, so register the dir cleanup first and the wait
        # after it: the wait runs before the dir goes away.
        self.addCleanup(cache.cleanup)
        self.addCleanup(self.job._wait_for_record_thread)

    def _running(self, **status):
        self.job.print_update(
            {
                "gcode_state": "RUNNING",
                "subtask_name": "Handle",
                "gcode_file": "/data/Metadata/plate_1.gcode",
                "task_id": "12345",
                "plate_idx": 1,
                **status,
            }
        )

    def test_3mf_usage_from_tray_mapping(self):
        self._running(mapping=A2L_TRAY_MAPPING)

        self.assertTrue(self.job._parse_and_apply_model_metadata(SLICE_INFO))

        self.assertEqual(
            self.job.get_print_weights,
            {"AMS Lite Tray 1": 1.48, "AMS Lite Tray 3": 15.8},
        )

    def test_3mf_usage_from_ams_mapping(self):
        self._running(ams_mapping=A2L_AMS_MAPPING)

        self.job._parse_and_apply_model_metadata(SLICE_INFO)

        self.assertEqual(self.job.get_print_weights["AMS Lite Tray 3"], 15.8)

    def test_ams_mapping_attribute(self):
        self._running(mapping=A2L_TRAY_MAPPING)
        self.assertEqual(
            self.job.get_ams_mapping[:2],
            [{"ams": 16, "tray": 2}, {"ams": 16, "tray": 0}],
        )

    def test_ams_mapping_attribute_from_flat_slots(self):
        self._running(ams_mapping=A2L_AMS_MAPPING)
        self.assertEqual(
            self.job.get_ams_mapping,
            [{"ams": 16, "tray": 2}, {"ams": 16, "tray": 0}],
        )

    def test_cloud_task_usage(self):
        self._running(print_type="cloud", mapping=A2L_TRAY_MAPPING)

        self.job._apply_cloud_task(
            {
                "id": 12345,
                "status": 2,
                "weight": 17.29,
                "length": 547,
                "cover": "",
                "amsDetailMapping": A2L_AMS_DETAIL_MAPPING,
            }
        )

        self.assertEqual(
            self.job.get_print_weights,
            {"AMS Lite Tray 1": 1.48, "AMS Lite Tray 3": 15.8},
        )


if __name__ == "__main__":
    unittest.main()
