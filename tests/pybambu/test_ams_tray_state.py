"""Tests for AMS tray state interpretation."""

import unittest
from unittest.mock import MagicMock

from pybambu.models import AMSTray
from pybambu.utils import ams_tray_spool_loaded


class TestAMSTraySpoolLoaded(unittest.TestCase):
    def test_legacy(self):
        self.assertFalse(ams_tray_spool_loaded(0))
        self.assertFalse(ams_tray_spool_loaded(1))
        self.assertFalse(ams_tray_spool_loaded(2))
        self.assertTrue(ams_tray_spool_loaded(3))
        self.assertFalse(ams_tray_spool_loaded(5))

    def test_new_format_steady(self):
        self.assertFalse(ams_tray_spool_loaded(8))
        self.assertTrue(ams_tray_spool_loaded(9))
        self.assertFalse(ams_tray_spool_loaded(10))
        self.assertTrue(ams_tray_spool_loaded(11))

    def test_new_format_motion(self):
        self.assertFalse(ams_tray_spool_loaded(17))
        self.assertFalse(ams_tray_spool_loaded(21))


class TestAMSTrayState(unittest.TestCase):
    def setUp(self):
        self.client = MagicMock()
        self.client.slicer_settings.custom_filaments = {}
        self.client.slicer_settings.filaments = {}
        self.tray = AMSTray(self.client)

    def test_legacy_state_0_empty(self):
        self.tray.print_update({"id": "0", "state": 0})
        self.assertTrue(self.tray.empty)
        self.assertEqual(self.tray.state, 0)

    def test_legacy_state_1_empty(self):
        self.tray.print_update({"id": "0", "state": 1})
        self.assertTrue(self.tray.empty)

    def test_legacy_state_2_loading_empty(self):
        self.tray.print_update({"id": "0", "state": 2})
        self.assertTrue(self.tray.empty)

    def test_legacy_state_3_uses_metadata(self):
        self.tray.print_update(
            {
                "id": "0",
                "state": 3,
                "tray_type": "PLA",
                "tray_info_idx": "GFA00",
            }
        )
        self.assertFalse(self.tray.empty)
        self.assertFalse(self.tray.unknown)
        self.assertNotEqual(self.tray.name, "?")
        self.assertEqual(self.tray.type, "PLA")

    def test_legacy_state_3_bad_metadata_unknown(self):
        self.tray.print_update(
            {
                "id": "0",
                "state": 3,
                "tray_type": "",
                "tray_info_idx": "",
            }
        )
        self.assertFalse(self.tray.empty)
        self.assertTrue(self.tray.unknown)

    def test_legacy_state_3_type_only(self):
        self.tray.print_update(
            {
                "id": "0",
                "state": 3,
                "tray_type": "PLA",
                "tray_info_idx": "",
            }
        )
        self.assertFalse(self.tray.empty)
        self.assertFalse(self.tray.unknown)
        self.assertEqual(self.tray.name, "PLA")

    def test_legacy_state_5_empty(self):
        self.tray.print_update({"id": "0", "state": 5})
        self.assertTrue(self.tray.empty)
        self.assertEqual(self.tray.state, 5)

    def test_state_9_unknown_spool(self):
        self.tray.print_update({"id": "0", "state": 9})
        self.assertFalse(self.tray.empty)
        self.assertTrue(self.tray.unknown)

    def test_state_8_empty(self):
        self.tray.print_update({"id": "0", "state": 8})
        self.assertTrue(self.tray.empty)

    def test_motion_state_21_empty_despite_type(self):
        self.tray.print_update(
            {
                "id": "0",
                "state": 21,
                "tray_type": "PETG",
            }
        )
        self.assertTrue(self.tray.empty)

    def test_state_11_full_payload(self):
        self.tray.print_update(
            {
                "id": "1",
                "state": 11,
                "tray_info_idx": "P3507b3f",
                "tray_type": "PETG",
                "tray_color": "E1E1E1FF",
            }
        )
        self.assertFalse(self.tray.empty)
        self.assertFalse(self.tray.unknown)
        self.assertEqual(self.tray.name, "PETG")

    def test_motion_state_21_metadata_only_clears_tray(self):
        self.tray.name = "PETG"
        self.tray.empty = False
        self.tray.print_update({"id": "0", "state": 21})
        self.assertTrue(self.tray.empty)
        self.assertEqual(self.tray.name, "Empty")

    def test_state_11_clear_profile_keeps_slot_loaded(self):
        self.tray.print_update(
            {
                "id": "1",
                "state": 11,
                "tray_info_idx": "",
                "tray_type": "PETG",
                "tray_color": "E1E1E1FF",
                "tray_sub_brands": "",
            }
        )
        self.assertFalse(self.tray.empty)
        self.assertEqual(self.tray.name, "PETG")

    def test_state_11_clear_all_metadata_unknown(self):
        self.tray.print_update(
            {
                "id": "1",
                "state": 11,
                "tray_info_idx": "",
                "tray_type": "",
                "tray_sub_brands": "",
            }
        )
        self.assertFalse(self.tray.empty)
        self.assertTrue(self.tray.unknown)

    def test_metadata_only_state_11_after_clear_unknown(self):
        self.tray.type = ""
        self.tray.print_update({"id": "1", "state": 11})
        self.assertFalse(self.tray.empty)
        self.assertTrue(self.tray.unknown)

    def test_metadata_only_state_11_with_type(self):
        self.tray.type = "PETG"
        self.tray.print_update({"id": "1", "state": 11})
        self.assertFalse(self.tray.empty)
        self.assertEqual(self.tray.name, "PETG")

    def test_id_only_legacy_empty(self):
        self.tray.print_update({"id": "0"})
        self.assertTrue(self.tray.empty)
        self.assertEqual(self.tray.state, 0)


class TestAMSTrayNoStateFirmware(unittest.TestCase):
    """Firmware that never reports a per-tray 'state' field.

    The full tray payload carries filament metadata but no 'state', so
    loaded/empty must be inferred from that metadata instead of the (never
    updated) default state.
    """

    def setUp(self):
        self.client = MagicMock()
        self.client.slicer_settings.custom_filaments = {}
        self.client.slicer_settings.filaments = {}
        self.tray = AMSTray(self.client)

    def test_full_payload_without_state_is_loaded(self):
        self.tray.print_update(
            {
                "id": "0",
                "remain": 43,
                "tag_uid": "0000000000000000",
                "tray_info_idx": "GFA01",
                "tray_type": "PLA",
                "tray_sub_brands": "PLA Matte",
                "tray_color": "FFFFFFFF",
            }
        )
        self.assertFalse(self.tray.empty)
        self.assertEqual(self.tray.type, "PLA")

    def test_empty_slot_without_state_is_empty(self):
        self.tray.print_update(
            {
                "id": "1",
                "tray_info_idx": "",
                "tray_type": "",
                "tray_color": "00000000",
            }
        )
        self.assertTrue(self.tray.empty)

    def test_type_only_without_state_is_loaded(self):
        self.tray.print_update(
            {
                "id": "0",
                "tray_info_idx": "",
                "tray_type": "PETG",
            }
        )
        self.assertFalse(self.tray.empty)
        self.assertEqual(self.tray.name, "PETG")

    def test_state_takes_over_once_reported(self):
        # Loaded via metadata fallback first...
        self.tray.print_update(
            {"id": "0", "tray_type": "PLA", "tray_info_idx": "GFA01"}
        )
        self.assertFalse(self.tray.empty)
        # ...then firmware starts reporting state: an empty state must win.
        self.tray.print_update({"id": "0", "state": 8})
        self.assertTrue(self.tray.empty)


class TestAMSTrayWithoutStateField(unittest.TestCase):
    """Firmware such as the A1 mini with a BMCU never reports a per-tray ``state``. It
    signals an emptied slot with a bare ``{"id": n}`` object instead (#2164)."""

    LOADED = {
        "id": "0",
        "tray_info_idx": "GFA00",
        "tray_type": "PLA",
        "tray_color": "FFFFFFFF",
        "tray_uuid": "00000000000000000000000000000000",
    }

    def setUp(self):
        self.client = MagicMock()
        self.client.slicer_settings.custom_filaments = {}
        self.client.slicer_settings.filaments = {}
        self.tray = AMSTray(self.client)

    def test_full_payload_is_loaded(self):
        self.tray.print_update(self.LOADED)
        self.assertFalse(self.tray.empty)

    def test_bare_id_clears_a_previously_loaded_tray(self):
        self.tray.print_update(self.LOADED)

        changed = self.tray.print_update({"id": "0"})

        self.assertTrue(changed)
        self.assertTrue(self.tray.empty)
        self.assertEqual(self.tray.name, "Empty")
        self.assertEqual(self.tray.tray_uuid, "")
        self.assertEqual(self.tray.idx, "")

    def test_tray_can_be_reloaded_after_being_cleared(self):
        self.tray.print_update(self.LOADED)
        self.tray.print_update({"id": "0"})

        self.tray.print_update(self.LOADED)

        self.assertFalse(self.tray.empty)
        self.assertEqual(self.tray.type, "PLA")


if __name__ == "__main__":
    unittest.main()
