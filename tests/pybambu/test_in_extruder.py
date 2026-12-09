"""Which slot the filament in each extruder comes from (#2428).

Same rule as Bambu Studio's IsSlotLoaded: an extruder points at the slot (`snow`)
and its filament sensor detects filament. The sensor is bit 1 of the extruder's
`info`, or `hw_switch_state` on printers that don't report per-extruder info.
"""

import copy
import json
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from pybambu.const import Features, Printers
from pybambu.models import AMSList, Device, ExternalSpool, Extruder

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

# extruder.info[].snow is unit << 8 | tray.
AMS_0_TRAY_2 = 2
NOTHING_ON_MAIN = 0xFFFF
NOTHING_ON_DEPUTY = 0xFEFF
MAIN_EXTERNAL_SPOOL = 0xFF00
DEPUTY_EXTERNAL_SPOOL = 0xFE00

AMS_HT_INDEX = 128
AMS_3H_INDEX = 32


def load_mock(name: str) -> dict:
    return json.loads((MOCK_DATA_DIR / name).read_text(encoding="utf-8"))["pushall"][
        "print"
    ]


def load_fixture(name: str, key: str) -> dict:
    return json.loads((TESTS_DIR / name).read_text(encoding="utf-8"))[key]


class InExtruderTestCase(unittest.TestCase):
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


class TestExternalSpoolDualNozzle(InExtruderTestCase):
    """Follows every extruder, not only the active one, and needs the filament
    sensor rather than a filament assigned to the holder."""

    VIR_SLOT = [{"id": "254", **PETG_PROFILE}, {"id": "255", **PETG_PROFILE}]

    def test_assigned_filament_alone_is_not_in_the_extruder(self):
        self.dual_nozzle_update(
            AMS_0_TRAY_2,
            EXTRUDER_WITH_FILAMENT,
            NOTHING_ON_DEPUTY,
            EXTRUDER_WITHOUT_FILAMENT,
            vir_slot=self.VIR_SLOT,
        )

        for spool in self.spools:
            self.assertFalse(spool.in_extruder)
            # `empty` keeps telling whether a filament is set on the holder.
            self.assertFalse(spool.empty)

    def test_spool_loaded_into_the_idle_extruder(self):
        # The right nozzle prints from the AMS, the external spool sits in the left one.
        self.dual_nozzle_update(
            AMS_0_TRAY_2,
            EXTRUDER_WITH_FILAMENT,
            DEPUTY_EXTERNAL_SPOOL,
            EXTRUDER_WITH_FILAMENT,
            active_nozzle=0,
            vir_slot=self.VIR_SLOT,
        )

        self.assertTrue(self.spools[1].in_extruder)
        self.assertFalse(self.spools[1].active)
        self.assertFalse(self.spools[0].in_extruder)

    def test_spool_feeding_the_active_extruder(self):
        self.dual_nozzle_update(
            AMS_0_TRAY_2,
            EXTRUDER_WITH_FILAMENT,
            DEPUTY_EXTERNAL_SPOOL,
            EXTRUDER_WITH_FILAMENT,
            active_nozzle=1,
            vir_slot=self.VIR_SLOT,
        )

        self.assertTrue(self.spools[1].in_extruder)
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

        self.assertTrue(self.spools[0].in_extruder)
        self.assertTrue(self.spools[0].active)
        self.assertTrue(self.spools[1].in_extruder)
        self.assertFalse(self.spools[1].active)

    def test_extruder_pointing_at_the_slot_without_filament(self):
        self.dual_nozzle_update(
            MAIN_EXTERNAL_SPOOL,
            EXTRUDER_WITHOUT_FILAMENT,
            NOTHING_ON_DEPUTY,
            EXTRUDER_WITHOUT_FILAMENT,
            vir_slot=self.VIR_SLOT,
        )

        self.assertFalse(self.spools[0].in_extruder)

    def test_filament_without_an_assigned_profile(self):
        blank = [{"id": "254", **BLANK_PROFILE}, {"id": "255", **BLANK_PROFILE}]
        self.dual_nozzle_update(
            MAIN_EXTERNAL_SPOOL,
            EXTRUDER_WITH_FILAMENT,
            NOTHING_ON_DEPUTY,
            EXTRUDER_WITHOUT_FILAMENT,
            vir_slot=blank,
        )

        self.assertTrue(self.spools[0].in_extruder)
        self.assertTrue(self.spools[0].empty)

    def test_removing_the_filament(self):
        self.dual_nozzle_update(
            MAIN_EXTERNAL_SPOOL,
            EXTRUDER_WITH_FILAMENT,
            NOTHING_ON_DEPUTY,
            EXTRUDER_WITHOUT_FILAMENT,
            vir_slot=self.VIR_SLOT,
        )
        self.assertTrue(self.spools[0].in_extruder)

        self.dual_nozzle_update(
            NOTHING_ON_MAIN,
            EXTRUDER_WITHOUT_FILAMENT,
            NOTHING_ON_DEPUTY,
            EXTRUDER_WITHOUT_FILAMENT,
        )

        self.assertFalse(self.spools[0].in_extruder)
        self.assertEqual(self.spools[0].type, "PETG")

    def test_hw_switch_state_does_not_override_per_extruder_sensors(self):
        self.dual_nozzle_update(
            MAIN_EXTERNAL_SPOOL,
            EXTRUDER_WITHOUT_FILAMENT,
            NOTHING_ON_DEPUTY,
            EXTRUDER_WITH_FILAMENT,
        )

        # Left extruder only: must not be read as "the only extruder has filament".
        self.update({"hw_switch_state": 2})

        self.assertFalse(self.spools[0].in_extruder)

    def test_x2d_capture_pointed_at_the_external_spools(self):
        data = copy.deepcopy(load_fixture("X2D.json", "push_dual_nozzle"))
        extruders = {entry["id"]: entry for entry in data["device"]["extruder"]["info"]}

        self.update(data)
        self.assertFalse(self.spools[0].in_extruder)
        self.assertFalse(self.spools[1].in_extruder)

        # Both filament sensors are on in this capture.
        extruders[0]["snow"] = MAIN_EXTERNAL_SPOOL
        extruders[1]["snow"] = DEPUTY_EXTERNAL_SPOOL
        self.update(data)

        self.assertTrue(self.spools[0].in_extruder)
        self.assertTrue(self.spools[1].in_extruder)

    def test_h2d_capture_with_external_spool_feeding(self):
        self.update(load_mock("MOCK-H2DEXTSPOOLACTIVE.json"))

        self.assertTrue(self.spools[0].in_extruder)
        self.assertTrue(self.spools[0].active)
        # A filament is set on the second holder but nothing is loaded from it.
        self.assertFalse(self.spools[1].empty)
        self.assertFalse(self.spools[1].in_extruder)


class TestExternalSpoolLegacyPayload(InExtruderTestCase):
    """Printers without device.extruder report ams.tray_now and hw_switch_state."""

    VT_TRAY = {"id": "254", **PETG_PROFILE}

    def test_external_spool_loaded(self):
        self.legacy_update(tray_now=254, hw_switch_state=1, vt_tray=self.VT_TRAY)

        self.assertTrue(self.spools[0].in_extruder)
        self.assertFalse(self.spools[1].in_extruder)

    def test_ams_tray_loaded(self):
        self.legacy_update(tray_now=2, hw_switch_state=1, vt_tray=self.VT_TRAY)

        self.assertFalse(self.spools[0].in_extruder)

    def test_nothing_loaded(self):
        self.legacy_update(tray_now=255, hw_switch_state=0, vt_tray=self.VT_TRAY)

        self.assertFalse(self.spools[0].in_extruder)

    def test_external_spool_selected_without_filament(self):
        self.legacy_update(tray_now=254, hw_switch_state=0, vt_tray=self.VT_TRAY)

        self.assertFalse(self.spools[0].in_extruder)

    def test_a1_capture_with_assigned_filament_but_none_loaded(self):
        self.update(load_mock("MOCK-A1.json"))

        self.assertFalse(self.spools[0].empty)
        self.assertFalse(self.spools[0].in_extruder)


class TestExternalSpoolWithoutAms(InExtruderTestCase):
    """Without an AMS the external spool is the only source, so the sensor alone decides."""

    def test_p1p_capture_with_filament(self):
        self.update(load_mock("MOCK-P1PNOAMS.json"))

        self.assertFalse(self.client._device.supports_feature(Features.AMS))
        self.assertTrue(self.spools[0].in_extruder)

    def test_filament_removed(self):
        self.update(load_mock("MOCK-P1PNOAMS.json"))

        self.update({"hw_switch_state": 0})

        self.assertFalse(self.spools[0].in_extruder)
        self.assertFalse(self.spools[0].empty)

    def test_sensor_decides_without_tray_now(self):
        self.update({"hw_switch_state": 1, "vt_tray": {"id": "254", **PETG_PROFILE}})

        self.assertTrue(self.spools[0].in_extruder)

    def test_each_spool_follows_its_own_extruder(self):
        self.update(
            {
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
        )

        self.assertFalse(self.spools[0].in_extruder)
        self.assertTrue(self.spools[1].in_extruder)


class TestAmsTray(InExtruderTestCase):
    def test_x2d_capture_with_a_tray_in_each_extruder(self):
        # Right extruder: AMS 0 tray 3. Left extruder: the AMS HT. The right one prints.
        self.update(load_fixture("X2D.json", "push_dual_nozzle"))

        self.assertTrue(self.ams.is_slot_loaded(0, 2))
        self.assertTrue(self.ams.data[0].tray[2].active)
        self.assertTrue(self.ams.is_slot_loaded(AMS_HT_INDEX, 0))
        self.assertFalse(self.ams.data[AMS_HT_INDEX].tray[0].active)
        self.assertFalse(self.ams.is_slot_loaded(0, 0))

    def test_x2d_capture_with_the_right_extruder_unloaded(self):
        self.update(load_fixture("X2D.json", "push_ams_ht_left"))

        self.assertTrue(self.ams.is_slot_loaded(AMS_HT_INDEX, 0))
        self.assertFalse(
            any(self.ams.is_slot_loaded(0, tray_index) for tray_index in range(4))
        )

    def test_extruder_pointing_at_the_tray_without_filament(self):
        self.dual_nozzle_update(
            AMS_0_TRAY_2,
            EXTRUDER_WITHOUT_FILAMENT,
            NOTHING_ON_DEPUTY,
            EXTRUDER_WITHOUT_FILAMENT,
        )

        self.assertFalse(self.ams.is_slot_loaded(0, 2))

    def test_legacy_payload(self):
        self.legacy_update(tray_now=2, hw_switch_state=1)
        self.assertTrue(self.ams.is_slot_loaded(0, 2))
        self.assertFalse(self.ams.is_slot_loaded(0, 1))

        self.legacy_update(tray_now=2, hw_switch_state=0)
        self.assertFalse(self.ams.is_slot_loaded(0, 2))


class TestAms3hTray(unittest.TestCase):
    """The H3C reports some AMS 3H slots as virtual slots: slot k is unit 255 - k (#2253)."""

    VIRTUAL_SLOT_TRAY = 7

    def setUp(self):
        payload = json.loads((TESTS_DIR / "H3C_AMS3H.json").read_text(encoding="utf-8"))
        self.push_status = payload["push_status"]
        client = MagicMock()
        client._device_type = Printers.H3C
        client.slicer_settings.custom_filaments = {}
        self.device = Device(client)
        client._device = self.device
        self.device.info_update(payload["get_version"])

    def test_h3c_capture_with_the_first_tray_loaded(self):
        self.device.print_update(copy.deepcopy(self.push_status))

        self.assertTrue(self.device.ams.is_slot_loaded(AMS_3H_INDEX, 0))
        self.assertFalse(self.device.ams.is_slot_loaded(AMS_3H_INDEX, 1))
        self.assertFalse(self.device.external_spool[0].in_extruder)

    def test_tray_reported_as_a_virtual_slot(self):
        status = copy.deepcopy(self.push_status)
        virtual_slot_id = 255 - self.VIRTUAL_SLOT_TRAY
        status["device"]["extruder"]["info"][0]["snow"] = virtual_slot_id << 8
        self.device.print_update(status)

        self.assertTrue(
            self.device.ams.is_slot_loaded(AMS_3H_INDEX, self.VIRTUAL_SLOT_TRAY)
        )
        self.assertFalse(self.device.ams.is_slot_loaded(AMS_3H_INDEX, 0))


if __name__ == "__main__":
    unittest.main()
