import copy
import json
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from pybambu.const import Features
from pybambu.models import AMSList, ExternalSpool, Extruder

TESTS_DIR = Path(__file__).resolve().parent
MOCK_DATA_DIR = (
    TESTS_DIR.parents[1] / "custom_components" / "bambu_lab" / "pybambu" / "mock_data"
)

PETG_PROFILE = {
    "tray_info_idx": "GFG00",
    "tray_type": "PETG",
    "tray_color": "001489FF",
    "nozzle_temp_min": "230",
    "nozzle_temp_max": "260",
}
BLANK_PROFILE = {
    "tag_uid": "",
    "tray_info_idx": "",
    "tray_type": "",
    "tray_sub_brands": "",
    "tray_color": "",
    "tray_weight": "0",
    "state": 8,
}

# extruder.info[].info values captured from an X2D, bit 1 is the filament sensor.
EXTRUDER_WITH_FILAMENT = 1102
EXTRUDER_WITHOUT_FILAMENT = 1240

AMS_0_TRAY_2 = 2
NOTHING_ON_MAIN = 0xFFFF
NOTHING_ON_DEPUTY = 0xFEFF
MAIN_EXTERNAL_SPOOL = 0xFF00
DEPUTY_EXTERNAL_SPOOL = 0xFE00


def load_mock(name: str) -> dict:
    return json.loads((MOCK_DATA_DIR / name).read_text(encoding="utf-8"))["pushall"][
        "print"
    ]


def load_fixture(name: str, key: str) -> dict:
    return json.loads((TESTS_DIR / name).read_text(encoding="utf-8"))[key]


class ExternalSpoolTestCase(unittest.TestCase):
    """Wires real AMS, extruder and external spool models to a mocked client."""

    def setUp(self):
        self.client = MagicMock()
        self.client.slicer_settings.custom_filaments = {}
        device = self.client._device
        device.extruder = Extruder(self.client)
        device.ams = AMSList(self.client)
        device.external_spool = [
            ExternalSpool(self.client, 0),
            ExternalSpool(self.client, 1),
        ]
        device.supports_feature.side_effect = lambda feature: (
            len(device.ams.data) != 0 if feature == Features.AMS else False
        )
        self.ams = device.ams
        self.spools = device.external_spool

    def update(self, data: dict) -> None:
        # Same order as Device.print_update.
        self.client._device.extruder.print_update(data)
        self.ams.print_update(data)
        for spool in self.spools:
            spool.print_update(data)

    def dual_nozzle_update(
        self,
        main_snow,
        main_info,
        deputy_snow,
        deputy_info,
        active_nozzle=0,
        vir_slot=None,
    ):
        data = {
            "ams": {"ams": [{"id": "0", "tray": []}]},
            "device": {
                "extruder": {
                    "info": [
                        {"id": 0, "snow": main_snow, "info": main_info},
                        {"id": 1, "snow": deputy_snow, "info": deputy_info},
                    ],
                    "state": 2 | (active_nozzle << 4),
                }
            },
        }
        if vir_slot is not None:
            data["vir_slot"] = vir_slot
        self.update(data)

    def legacy_update(self, tray_now, hw_switch_state, vt_tray=None, with_ams=True):
        data = {
            "ams": {
                "ams": [{"id": "0", "tray": []}] if with_ams else [],
                "tray_now": str(tray_now),
            },
            "hw_switch_state": hw_switch_state,
        }
        if vt_tray is not None:
            data["vt_tray"] = vt_tray
        self.update(data)


class TestExternalSpoolProfile(ExternalSpoolTestCase):
    """A full payload with blank filament fields is how the printer reports that no
    profile is assigned to the holder (#2097)."""

    def test_blank_profile_without_filament_is_empty_not_unknown(self):
        self.legacy_update(
            tray_now=255, hw_switch_state=0, vt_tray={"id": "254", **BLANK_PROFILE}
        )

        spool = self.spools[0]
        self.assertFalse(spool.has_profile)
        self.assertTrue(spool.empty)
        self.assertFalse(spool.unknown)
        self.assertEqual(spool.name, "Empty")
        self.assertEqual(spool.type, "Empty")

    def test_blank_profile_with_filament_loaded_is_not_empty(self):
        self.legacy_update(
            tray_now=254, hw_switch_state=1, vt_tray={"id": "254", **BLANK_PROFILE}
        )

        spool = self.spools[0]
        self.assertFalse(spool.has_profile)
        self.assertFalse(spool.empty)
        self.assertFalse(spool.unknown)
        self.assertEqual(spool.name, "Empty")

    def test_assigned_profile_is_kept_while_empty(self):
        self.legacy_update(
            tray_now=255,
            hw_switch_state=0,
            vt_tray={"id": "254", **BLANK_PROFILE, **PETG_PROFILE},
        )

        spool = self.spools[0]
        self.assertTrue(spool.empty)
        self.assertTrue(spool.has_profile)
        self.assertEqual(spool.type, "PETG")
        self.assertEqual(spool.idx, "GFG00")
        self.assertEqual(spool.nozzle_temp_max, "260")

    def test_type_without_profile_id_counts_as_profile(self):
        self.legacy_update(
            tray_now=254,
            hw_switch_state=1,
            vt_tray={"id": "254", **BLANK_PROFILE, "tray_type": "PETG"},
        )

        spool = self.spools[0]
        self.assertTrue(spool.has_profile)
        self.assertFalse(spool.unknown)
        self.assertEqual(spool.name, "PETG")


class TestExternalSpoolDualNozzle(ExternalSpoolTestCase):
    """Presence follows every extruder, not only the active one (#2239), and needs the
    filament sensor rather than an assigned profile (#2428)."""

    VIR_SLOT = [{"id": "254", **PETG_PROFILE}, {"id": "255", **PETG_PROFILE}]

    def test_assigned_profile_without_filament_is_empty(self):
        self.dual_nozzle_update(
            AMS_0_TRAY_2,
            EXTRUDER_WITH_FILAMENT,
            NOTHING_ON_DEPUTY,
            EXTRUDER_WITHOUT_FILAMENT,
            vir_slot=self.VIR_SLOT,
        )

        for spool in self.spools:
            self.assertTrue(spool.empty)
            self.assertFalse(spool.active)
            self.assertFalse(spool.unknown)
            self.assertTrue(spool.has_profile)

    def test_spool_loaded_into_inactive_extruder_is_not_empty(self):
        # The right nozzle prints from the AMS, the external spool sits in the left one.
        self.dual_nozzle_update(
            AMS_0_TRAY_2,
            EXTRUDER_WITH_FILAMENT,
            DEPUTY_EXTERNAL_SPOOL,
            EXTRUDER_WITH_FILAMENT,
            active_nozzle=0,
            vir_slot=self.VIR_SLOT,
        )

        self.assertFalse(self.spools[1].empty)
        self.assertFalse(self.spools[1].active)
        self.assertTrue(self.spools[0].empty)

    def test_spool_feeding_the_active_extruder_is_active(self):
        self.dual_nozzle_update(
            AMS_0_TRAY_2,
            EXTRUDER_WITH_FILAMENT,
            DEPUTY_EXTERNAL_SPOOL,
            EXTRUDER_WITH_FILAMENT,
            active_nozzle=1,
            vir_slot=self.VIR_SLOT,
        )

        self.assertFalse(self.spools[1].empty)
        self.assertTrue(self.spools[1].active)

    def test_both_external_spools_loaded(self):
        self.dual_nozzle_update(
            MAIN_EXTERNAL_SPOOL,
            EXTRUDER_WITH_FILAMENT,
            DEPUTY_EXTERNAL_SPOOL,
            EXTRUDER_WITH_FILAMENT,
            active_nozzle=0,
            vir_slot=self.VIR_SLOT,
        )

        self.assertFalse(self.spools[0].empty)
        self.assertTrue(self.spools[0].active)
        self.assertFalse(self.spools[1].empty)
        self.assertFalse(self.spools[1].active)

    def test_extruder_pointing_at_slot_without_filament_is_empty(self):
        self.dual_nozzle_update(
            MAIN_EXTERNAL_SPOOL,
            EXTRUDER_WITHOUT_FILAMENT,
            NOTHING_ON_DEPUTY,
            EXTRUDER_WITHOUT_FILAMENT,
            vir_slot=self.VIR_SLOT,
        )

        self.assertTrue(self.spools[0].empty)

    def test_filament_from_ams_does_not_load_the_external_slot(self):
        self.dual_nozzle_update(
            AMS_0_TRAY_2,
            EXTRUDER_WITH_FILAMENT,
            NOTHING_ON_DEPUTY,
            EXTRUDER_WITHOUT_FILAMENT,
            vir_slot=self.VIR_SLOT,
        )

        self.assertTrue(self.spools[0].empty)
        self.assertTrue(self.spools[1].empty)

    def test_removing_filament_empties_the_slot(self):
        self.dual_nozzle_update(
            MAIN_EXTERNAL_SPOOL,
            EXTRUDER_WITH_FILAMENT,
            NOTHING_ON_DEPUTY,
            EXTRUDER_WITHOUT_FILAMENT,
            vir_slot=self.VIR_SLOT,
        )
        self.assertFalse(self.spools[0].empty)

        self.dual_nozzle_update(
            NOTHING_ON_MAIN,
            EXTRUDER_WITHOUT_FILAMENT,
            NOTHING_ON_DEPUTY,
            EXTRUDER_WITHOUT_FILAMENT,
        )

        self.assertTrue(self.spools[0].empty)
        self.assertTrue(self.spools[0].has_profile)

    def test_hw_switch_state_does_not_override_per_extruder_sensors(self):
        self.dual_nozzle_update(
            MAIN_EXTERNAL_SPOOL,
            EXTRUDER_WITHOUT_FILAMENT,
            NOTHING_ON_DEPUTY,
            EXTRUDER_WITH_FILAMENT,
        )

        # Left extruder only: must not be read as "the only extruder has filament".
        self.update({"hw_switch_state": 2})

        self.assertTrue(self.spools[0].empty)

    def test_x2d_capture_with_external_spools_loaded(self):
        data = copy.deepcopy(load_fixture("X2D.json", "push_dual_nozzle"))
        extruders = {entry["id"]: entry for entry in data["device"]["extruder"]["info"]}

        self.update(data)
        self.assertTrue(self.spools[0].empty)
        self.assertTrue(self.spools[1].empty)

        # Both filament sensors are on in this capture, point the extruders at the external slots.
        extruders[0]["snow"] = MAIN_EXTERNAL_SPOOL
        extruders[1]["snow"] = DEPUTY_EXTERNAL_SPOOL
        self.update(data)

        self.assertFalse(self.spools[0].empty)
        self.assertFalse(self.spools[1].empty)

    def test_h2d_capture_with_external_spool_feeding(self):
        self.update(load_mock("MOCK-H2DEXTSPOOLACTIVE.json"))

        self.assertFalse(self.spools[0].empty)
        self.assertTrue(self.spools[0].active)
        self.assertEqual(self.spools[0].type, "TPU")
        # A profile is assigned to the second holder but nothing is loaded from it.
        self.assertTrue(self.spools[1].has_profile)
        self.assertTrue(self.spools[1].empty)
        self.assertFalse(self.spools[1].active)


class TestExternalSpoolLegacyPayload(ExternalSpoolTestCase):
    """Printers without device.extruder report ams.tray_now and hw_switch_state."""

    VT_TRAY = {"id": "254", **PETG_PROFILE}

    def test_external_spool_loaded(self):
        self.legacy_update(tray_now=254, hw_switch_state=1, vt_tray=self.VT_TRAY)

        self.assertFalse(self.spools[0].empty)
        self.assertTrue(self.spools[0].active)
        self.assertTrue(self.spools[1].empty)

    def test_ams_tray_loaded(self):
        self.legacy_update(tray_now=2, hw_switch_state=1, vt_tray=self.VT_TRAY)

        self.assertTrue(self.spools[0].empty)
        self.assertFalse(self.spools[0].active)

    def test_nothing_loaded(self):
        self.legacy_update(tray_now=255, hw_switch_state=0, vt_tray=self.VT_TRAY)

        self.assertTrue(self.spools[0].empty)

    def test_external_spool_selected_without_filament(self):
        self.legacy_update(tray_now=254, hw_switch_state=0, vt_tray=self.VT_TRAY)

        self.assertTrue(self.spools[0].empty)

    def test_a1_capture_with_profile_but_no_filament(self):
        self.update(load_mock("MOCK-A1.json"))

        self.assertTrue(self.spools[0].has_profile)
        self.assertTrue(self.spools[0].empty)


class TestExternalSpoolWithoutAms(ExternalSpoolTestCase):
    """Without an AMS the external spool is the only source, so the sensor alone decides."""

    def test_p1p_capture_with_filament(self):
        self.update(load_mock("MOCK-P1PNOAMS.json"))

        self.assertFalse(self.client._device.supports_feature(Features.AMS))
        self.assertFalse(self.spools[0].empty)
        self.assertTrue(self.spools[0].active)
        self.assertEqual(self.spools[0].type, "PETG")

    def test_filament_removed(self):
        self.update(load_mock("MOCK-P1PNOAMS.json"))

        self.update({"hw_switch_state": 0})

        self.assertTrue(self.spools[0].empty)
        self.assertTrue(self.spools[0].has_profile)

    def test_sensor_decides_without_tray_now(self):
        self.update({"hw_switch_state": 1, "vt_tray": {"id": "254", **PETG_PROFILE}})

        self.assertFalse(self.spools[0].empty)

    def test_each_spool_follows_its_own_extruder(self):
        data = {
            "device": {
                "extruder": {
                    "info": [
                        {
                            "id": 0,
                            "snow": NOTHING_ON_MAIN,
                            "info": EXTRUDER_WITHOUT_FILAMENT,
                        },
                        {
                            "id": 1,
                            "snow": DEPUTY_EXTERNAL_SPOOL,
                            "info": EXTRUDER_WITH_FILAMENT,
                        },
                    ],
                    "state": 2,
                }
            }
        }
        self.update(data)

        self.assertTrue(self.spools[0].empty)
        self.assertFalse(self.spools[1].empty)


class TestExternalSpoolDualNozzleWithoutAms(unittest.TestCase):
    """An IDEX/dual-nozzle printer (X2D, H2D) with no AMS feeds each nozzle from its own
    external spool. Only the spool feeding the active nozzle is active (#2181)."""

    # Extruder "snow" is unit << 8 | tray. Unit 255 is external spool 0, 254 external spool 1,
    # tray 0xFF means nothing loaded.
    RIGHT_EXT_LOADED = 0xFF00
    LEFT_EXT_LOADED = 0xFE00
    NOTHING_LOADED = 0xFFFF

    def setUp(self):
        self.client = MagicMock()
        self.client.slicer_settings.custom_filaments = {}
        device = self.client._device
        device.extruder = Extruder(self.client)
        device.ams = AMSList(self.client)
        device.external_spool = [ExternalSpool(self.client, 0), ExternalSpool(self.client, 1)]
        device.supports_feature.side_effect = lambda feature: {
            Features.AMS: len(device.ams.data) != 0,
            Features.DUAL_NOZZLES: True,
        }.get(feature, False)

    def _push(self, active_index: int, right_snow: int, left_snow: int):
        data = {"device": {"extruder": {
            "state": (active_index << 4) | 2,
            "info": [
                {"id": 0, "snow": right_snow},
                {"id": 1, "snow": left_snow},
            ],
        }}}
        self.client._device.extruder.print_update(data)
        self.client._device.ams.print_update(data)

    def test_right_nozzle_printing_activates_only_first_spool(self):
        self._push(0, self.RIGHT_EXT_LOADED, self.LEFT_EXT_LOADED)
        spools = self.client._device.external_spool

        self.assertTrue(spools[0].active)
        self.assertFalse(spools[1].active)
        self.assertIs(self.client._device.ams.active_tray, spools[0])

    def test_switching_to_left_nozzle_moves_active_spool(self):
        self._push(0, self.RIGHT_EXT_LOADED, self.LEFT_EXT_LOADED)
        self._push(1, self.RIGHT_EXT_LOADED, self.LEFT_EXT_LOADED)
        spools = self.client._device.external_spool

        self.assertFalse(spools[0].active)
        self.assertTrue(spools[1].active)
        self.assertIs(self.client._device.ams.active_tray, spools[1])

    def test_nothing_loaded_leaves_both_spools_inactive(self):
        self._push(0, self.NOTHING_LOADED, self.NOTHING_LOADED)
        spools = self.client._device.external_spool

        self.assertFalse(spools[0].active)
        self.assertFalse(spools[1].active)
        self.assertIsNone(self.client._device.ams.active_tray)


class TestExternalSpoolSingleNozzleWithoutAms(unittest.TestCase):
    """Single-nozzle printers without an AMS only have the one spool, so it stays active."""

    def test_only_spool_is_active(self):
        client = MagicMock()
        client.slicer_settings.custom_filaments = {}
        client._device.supports_feature.return_value = False

        self.assertTrue(ExternalSpool(client, 0).active)


if __name__ == "__main__":
    unittest.main()
