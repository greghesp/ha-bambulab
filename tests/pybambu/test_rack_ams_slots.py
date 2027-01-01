"""Per-tray print usage for the AMS units built into Swaptek printers (issue #2422).

The AMS 3H and AMS 3P have their own flat slot ranges, 28-36 and 37-43, as in Bambu Studio's
DevAms::GetTrayId. Their unit ids (32 on the H3C, 33 on the P3C) are not part of that numbering,
so a print.mapping entry is resolved through the model of the unit it names.

The values below are from a P3C with an AMS 3P (unit 33) printing a four colour cloud job.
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

P3C_RACK = {33: "AMS 3P"}
H3C_RACK = {32: "AMS 3H"}

# print.mapping and the cloud task's amsMapping for the same P3C job.
P3C_TRAY_MAPPING = [65535, 8451, 8449, 8450, 8448]
P3C_AMS_MAPPING = [-1, 40, 38, 39, 37, -1, -1, -1, -1, -1, -1]
P3C_AMS_DETAIL_MAPPING = [
    {"ams": 40, "weight": 110.28, "amsId": 0, "slotId": 0},
    {"ams": 38, "weight": 53.94, "amsId": 0, "slotId": 0},
    {"ams": 39, "weight": 46.17, "amsId": 0, "slotId": 0},
    {"ams": 37, "weight": 56.03, "amsId": 0, "slotId": 0},
]

SLICE_INFO = (
    b"<config><plate>"
    b'<metadata key="index" value="1" />'
    b'<filament id="1" type="PLA" color="#FFFFFF" used_m="1.0" used_g="3.0" />'
    b'<filament id="2" type="PLA" color="#FFFFFF" used_m="36.0" used_g="110.0" />'
    b'<filament id="3" type="PLA" color="#EC008C" used_m="18.0" used_g="54.0" />'
    b'<filament id="4" type="PLA" color="#F4EE2A" used_m="15.0" used_g="46.0" />'
    b'<filament id="5" type="PLA" color="#0086D6" used_m="19.0" used_g="56.0" />'
    b"</plate></config>"
)


class RackSlotNameTest(unittest.TestCase):
    def test_ams_3h_slots(self):
        self.assertEqual(ams_slot_name(28), "AMS 3H Tray 1")
        self.assertEqual(ams_slot_name(36), "AMS 3H Tray 9")

    def test_ams_3p_slots(self):
        self.assertEqual(ams_slot_name(37), "AMS 3P Tray 1")
        self.assertEqual(ams_slot_name(43), "AMS 3P Tray 7")

    def test_gaps_are_not_slots(self):
        # 24-27 are the AMS Lite of an A2L (test_a2l_ams_lite_slots.py).
        for index in (44, 127):
            self.assertIsNone(ams_slot_name(index))


class RackTrayMappingTest(unittest.TestCase):
    def test_ams_3p_unit(self):
        self.assertEqual(tray_mapping_slot_index(0x2100, P3C_RACK), 37)
        self.assertEqual(tray_mapping_slot_index(0x2103, P3C_RACK), 40)
        self.assertEqual(tray_mapping_slot_index(0x2106, P3C_RACK), 43)

    def test_ams_3h_unit(self):
        self.assertEqual(tray_mapping_slot_index(0x2000, H3C_RACK), 28)
        self.assertEqual(tray_mapping_slot_index(0x2008, H3C_RACK), 36)

    def test_tray_past_the_units_slots(self):
        self.assertIsNone(tray_mapping_slot_index(0x2107, P3C_RACK))

    def test_unit_of_unknown_model(self):
        self.assertIsNone(tray_mapping_slot_index(0x2103))
        self.assertIsNone(tray_mapping_slot_index(0x2103, H3C_RACK))

    def test_regular_units_unchanged(self):
        self.assertEqual(tray_mapping_slot_index(0x0103, P3C_RACK), 7)
        self.assertEqual(tray_mapping_slot_index(0x8100, P3C_RACK), 17)

    def test_slot_location(self):
        self.assertEqual(ams_slot_location(40, {"AMS 3P": 33}), {"ams": 33, "tray": 3})
        self.assertIsNone(ams_slot_location(40))
        self.assertEqual(ams_slot_location(5, {"AMS 3P": 33}), {"ams": 1, "tray": 1})


class RackPrintJobTest(unittest.TestCase):
    def setUp(self):
        cache = tempfile.TemporaryDirectory()
        client = MagicMock()
        client.cache_path = cache.name
        client.ftp_enabled = True
        client._device.supports_feature.return_value = False
        client._device.external_spool[0].active = False
        client._device.external_spool[1].active = False
        # The model can still be "Unknown" while the unit's version module hasn't arrived.
        client._device.ams.data = {
            33: SimpleNamespace(model="Unknown", reported_model="AMS 3P"),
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
                "subtask_name": "Vase",
                "gcode_file": "/data/Metadata/plate_1.gcode",
                "task_id": "12345",
                "plate_idx": 1,
                **status,
            }
        )

    def test_3mf_usage_from_tray_mapping(self):
        self._running(mapping=P3C_TRAY_MAPPING)

        self.assertTrue(self.job._parse_and_apply_model_metadata(SLICE_INFO))

        self.assertEqual(
            self.job.get_print_weights,
            {
                "AMS 3P Tray 1": 56.0,
                "AMS 3P Tray 2": 54.0,
                "AMS 3P Tray 3": 46.0,
                "AMS 3P Tray 4": 110.0,
            },
        )

    def test_3mf_usage_from_ams_mapping(self):
        self._running(ams_mapping=P3C_AMS_MAPPING)

        self.job._parse_and_apply_model_metadata(SLICE_INFO)

        self.assertEqual(self.job.get_print_weights["AMS 3P Tray 4"], 110.0)

    def test_ams_mapping_attribute(self):
        self._running(mapping=P3C_TRAY_MAPPING)
        self.assertEqual(self.job.get_ams_mapping[1], {"ams": 33, "tray": 3})

    def test_ams_mapping_attribute_from_flat_slots(self):
        self._running(ams_mapping=P3C_AMS_MAPPING)
        mapping = self.job.get_ams_mapping
        self.assertIsNone(mapping[0])
        self.assertEqual(
            mapping[1:5],
            [
                {"ams": 33, "tray": 3},
                {"ams": 33, "tray": 1},
                {"ams": 33, "tray": 2},
                {"ams": 33, "tray": 0},
            ],
        )

    def test_cloud_task_usage(self):
        self._running(print_type="cloud", mapping=P3C_TRAY_MAPPING)

        self.job._apply_cloud_task(
            {
                "id": 12345,
                "status": 2,
                "weight": 266.42,
                "length": 8790,
                "cover": "",
                "amsDetailMapping": P3C_AMS_DETAIL_MAPPING,
            }
        )

        self.assertEqual(
            self.job.get_print_weights,
            {
                "AMS 3P Tray 1": 56.03,
                "AMS 3P Tray 2": 53.94,
                "AMS 3P Tray 3": 46.17,
                "AMS 3P Tray 4": 110.28,
            },
        )


if __name__ == "__main__":
    unittest.main()
