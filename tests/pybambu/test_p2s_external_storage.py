"""External storage capacity on printers without a device.storage list (P2S)."""

import unittest
from unittest.mock import MagicMock

from pybambu.const import Printers
from pybambu.models import HomeFlag

# Recorded from a P2S (firmware 01.03.00.00, Bambu Cloud) with a 64 GB USB stick inserted.
# The P2S sends no device.storage list; the stick shows up in the legacy home_flag
# storage bit and in the camera's timelapse counters.
P2S_WITH_USB = {
    "home_flag": -1066968680,
    "sdcard": True,
    "device": {
        "cam": {
            "timelapse_path": "",
            "tl_external_free_kb": 51692160,
            "tl_external_total_kb": 60080896,
            "tl_internal_free_kb": 711609,
            "tl_internal_total_kb": 962560,
        }
    },
}


class TestP2SExternalStorageCapacity(unittest.TestCase):
    def setUp(self):
        self.client = MagicMock()
        self.client._device_type = Printers.P2S
        self.home = HomeFlag(self.client)

    def test_capacity_comes_from_camera_counters_when_stick_present(self):
        self.home.print_update(P2S_WITH_USB)
        self.assertIsNone(self.home.usb_connected)
        self.assertEqual(self.home.sdcard_status, "normal")
        self.assertTrue(self.home.reports_external_capacity)
        self.assertEqual(self.home.usb_capacity_kib("total"), 60080896)
        self.assertEqual(self.home.usb_capacity_kib("free"), 51692160)
        self.assertEqual(self.home.usb_capacity_kib("used"), 8388736)

    def test_no_capacity_when_storage_flag_says_missing(self):
        self.home.print_update(P2S_WITH_USB)
        # Clear the storage-present bit: stick removed.
        self.home.print_update({"home_flag": -1066968680 & ~0x100})
        self.assertEqual(self.home.sdcard_status, "missing")
        self.assertIsNone(self.home.usb_capacity_kib("total"))
        self.assertIsNone(self.home.usb_capacity_kib("free"))

    def test_printer_without_counters_does_not_report_capacity(self):
        self.home.print_update({"home_flag": 0x100, "sdcard": True})
        self.assertFalse(self.home.reports_external_capacity)
        self.assertIsNone(self.home.usb_capacity_kib("total"))


if __name__ == "__main__":
    unittest.main()
