"""Active tray changed event fired by Device.print_update."""

import copy
import json
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from pybambu.const import Printers
from pybambu.models import Device

EVENT = "event_active_tray_changed"
FIXTURES = Path(__file__).parent


class ActiveTrayChangedTestCase(unittest.TestCase):
    fixture = "P1P.json"
    device_type = Printers.P1P

    def setUp(self):
        self.payload = json.loads((FIXTURES / self.fixture).read_text())
        self.client = MagicMock()
        self.client._device_type = self.device_type
        self.client.slicer_settings.custom_filaments = {}
        self.device = Device(self.client)
        self.client._device = self.device

    def connect(self):
        """Deliver the full status and version info, then forget the setup events."""
        self.device.print_update(copy.deepcopy(self.payload["push_all"]))
        self.device.info_update(copy.deepcopy(self.payload["get_version"]))
        self.device.print_update(copy.deepcopy(self.payload["push_all"]))
        self.assertTrue(self.device.has_full_printer_data)
        self.client.callback.reset_mock()

    def events(self):
        return [c.args[0] for c in self.client.callback.call_args_list]

    def push_tray_now(self, tray_now: str):
        self.device.print_update({"ams": {"tray_now": tray_now}})


class TestLegacyTrayNow(ActiveTrayChangedTestCase):
    def test_fires_when_switching_between_trays(self):
        self.connect()
        self.push_tray_now("0")
        self.client.callback.reset_mock()

        self.push_tray_now("1")

        self.assertEqual(self.events().count(EVENT), 1)
        self.assertEqual(self.device.last_active_tray_change, ((0, 0), (0, 1)))

    def test_fires_between_trays_holding_the_same_filament(self):
        self.connect()
        self.push_tray_now("0")
        self.client.callback.reset_mock()

        # A different AMS unit, same slot number: the filament name alone wouldn't change.
        self.push_tray_now("4")

        self.assertIn(EVENT, self.events())
        self.assertEqual(self.device.last_active_tray_change, ((0, 0), (1, 0)))

    def test_does_not_fire_when_the_tray_is_unchanged(self):
        self.connect()
        self.push_tray_now("2")
        self.client.callback.reset_mock()

        self.push_tray_now("2")
        self.device.print_update({"mc_percent": 50})

        self.assertNotIn(EVENT, self.events())

    def test_unload_and_load_fire_one_event_each(self):
        self.connect()
        self.push_tray_now("0")
        self.client.callback.reset_mock()

        self.push_tray_now("255")
        self.assertEqual(self.device.last_active_tray_change, ((0, 0), (255, 255)))
        self.push_tray_now("3")
        self.assertEqual(self.device.last_active_tray_change, ((255, 255), (0, 3)))

        self.assertEqual(self.events().count(EVENT), 2)

    def test_external_spool_and_ams_ht(self):
        self.connect()
        self.push_tray_now("254")
        self.assertEqual(self.device.ams.active_slot, (255, 0))
        self.push_tray_now("128")
        self.assertEqual(self.device.last_active_tray_change, ((255, 0), (128, 0)))

    def test_does_not_fire_before_the_printer_data_is_complete(self):
        # Status without version info: the tray already in use isn't a change.
        self.device.print_update(copy.deepcopy(self.payload["push_all"]))
        self.push_tray_now("1")
        self.push_tray_now("2")

        self.assertNotIn(EVENT, self.events())
        self.assertIsNone(self.device.last_active_tray_change)

    def test_does_not_fire_for_the_status_that_completes_the_data(self):
        self.device.info_update(copy.deepcopy(self.payload["get_version"]))
        status = copy.deepcopy(self.payload["push_all"])
        status["ams"]["tray_now"] = "2"

        self.device.print_update(status)

        self.assertIn("event_printer_ready", self.events())
        self.assertNotIn(EVENT, self.events())

    def test_fires_after_the_data_update(self):
        self.connect()
        self.push_tray_now("0")
        self.client.callback.reset_mock()

        self.push_tray_now("1")

        events = self.events()
        self.assertLess(events.index("event_printer_data_update"), events.index(EVENT))


class TestDualNozzle(ActiveTrayChangedTestCase):
    fixture = "H2D.json"
    device_type = Printers.H2D

    def test_fires_when_the_other_nozzle_becomes_active(self):
        self.connect()
        before = self.device.ams.active_slot

        self.device.print_update(copy.deepcopy(self.payload["push_left_extruder"]))

        self.assertIn(EVENT, self.events())
        self.assertEqual(self.device.last_active_tray_change[0], before)
        self.assertEqual(
            self.device.last_active_tray_change[1], self.device.ams.active_slot
        )
        self.assertNotEqual(before, self.device.ams.active_slot)

    def test_fires_when_the_active_nozzle_snow_changes(self):
        self.connect()
        extruder = copy.deepcopy(self.payload["push_all"]["device"]["extruder"])
        extruder["info"][0]["snow"] = (1 << 8) | 2

        self.device.print_update({"device": {"extruder": extruder}})

        self.assertIn(EVENT, self.events())
        self.assertEqual(self.device.last_active_tray_change[1], (1, 2))

    def test_nozzle_switch_in_progress_is_not_a_tray(self):
        self.connect()
        right_slot = self.device.ams.active_slot

        # Nozzle index 15 while switching, then the left nozzle (index 1).
        self.device.print_update({"device": {"extruder": {"state": (15 << 4) | 2}}})
        self.assertNotIn(EVENT, self.events())
        self.device.print_update(copy.deepcopy(self.payload["push_left_extruder"]))

        self.assertEqual(self.events().count(EVENT), 1)
        self.assertEqual(self.device.last_active_tray_change[0], right_slot)


if __name__ == "__main__":
    unittest.main()
