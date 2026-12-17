import unittest
from unittest.mock import MagicMock, create_autospec, patch

try:
    import homeassistant  # noqa: F401

    from custom_components.bambu_lab.const import DOMAIN
    from custom_components.bambu_lab.panda_devices import (
        PANDA_BREATH,
        PANDA_KINDS,
        async_setup_panda_devices,
        async_update_panda_device,
    )

    HAS_HA = True
except ModuleNotFoundError:
    HAS_HA = False


class _NewDeviceRegistry:
    def async_get_device_by_identifier(self, identifier, *, config_entry_id=None):
        return None

    def async_get_device(self, identifiers=None, connections=None):
        return None

    def async_update_device(self, device_id, **changes):
        return None

    def async_remove_device(self, device_id):
        return None


class _OldDeviceRegistry:
    def async_get_device(
        self, identifiers=None, connections=None, *, config_entry_id=None
    ):
        return None

    def async_update_device(self, device_id, **changes):
        return None

    def async_remove_device(self, device_id):
        return None


@unittest.skipUnless(HAS_HA, "homeassistant not installed")
class TestPandaDeviceRegistryLookup(unittest.TestCase):
    def _coordinator(self):
        coordinator = MagicMock()
        coordinator.hass = MagicMock()
        coordinator.config_entry.entry_id = "entry-1"
        coordinator.config_entry.data = {"serial": "SERIAL123"}
        coordinator.panda_devices = {
            PANDA_BREATH: MagicMock(state=MagicMock(firmware_version="1.0"))
        }
        coordinator.get_ha_printer_device.return_value = None
        return coordinator

    def test_update_uses_new_identifier_lookup_with_config_entry_id(self):
        coordinator = self._coordinator()
        device = MagicMock()
        device.id = "dev-1"
        device.sw_version = "1.0"
        device.via_device_id = None
        dev_reg = create_autospec(_NewDeviceRegistry, instance=True)
        dev_reg.async_get_device_by_identifier.return_value = device

        with patch("custom_components.bambu_lab.panda_devices.device_registry") as dr:
            dr.async_get.return_value = dev_reg
            async_update_panda_device(coordinator, PANDA_BREATH)

        dev_reg.async_get_device_by_identifier.assert_called_once_with(
            (DOMAIN, "SERIAL123_PandaBreath"),
            config_entry_id="entry-1",
        )
        dev_reg.async_get_device.assert_not_called()

    def test_update_falls_back_to_async_get_device_when_new_lookup_missing(self):
        coordinator = self._coordinator()
        device = MagicMock()
        device.id = "dev-1"
        device.sw_version = "1.0"
        device.via_device_id = None
        dev_reg = create_autospec(_OldDeviceRegistry, instance=True)
        dev_reg.async_get_device.return_value = device

        with patch("custom_components.bambu_lab.panda_devices.device_registry") as dr:
            dr.async_get.return_value = dev_reg
            async_update_panda_device(coordinator, PANDA_BREATH)

        dev_reg.async_get_device.assert_called_once_with(
            identifiers={(DOMAIN, "SERIAL123_PandaBreath")},
            config_entry_id="entry-1",
        )

    def test_setup_removal_uses_new_identifier_lookup_with_config_entry_id(self):
        coordinator = self._coordinator()
        entry = MagicMock()
        entry.options = {}
        entry.entry_id = "entry-1"
        hass = MagicMock()
        device = MagicMock()
        device.id = "dev-old"
        dev_reg = create_autospec(_NewDeviceRegistry, instance=True)
        dev_reg.async_get_device_by_identifier.return_value = device

        with (
            patch("custom_components.bambu_lab.panda_devices.device_registry") as dr,
            patch.dict(
                "custom_components.bambu_lab.panda_devices.PANDA_KINDS",
                {PANDA_BREATH: PANDA_KINDS[PANDA_BREATH]},
                clear=True,
            ),
        ):
            dr.async_get.return_value = dev_reg
            result = async_setup_panda_devices(hass, entry, coordinator)

        self.assertEqual(result, {})
        dev_reg.async_get_device_by_identifier.assert_called_once_with(
            (DOMAIN, "SERIAL123_PandaBreath"),
            config_entry_id="entry-1",
        )
        dev_reg.async_get_device.assert_not_called()
        dev_reg.async_remove_device.assert_called_once_with("dev-old")

    def test_setup_removal_falls_back_when_new_lookup_missing(self):
        coordinator = self._coordinator()
        entry = MagicMock()
        entry.options = {}
        entry.entry_id = "entry-1"
        hass = MagicMock()
        dev_reg = create_autospec(_OldDeviceRegistry, instance=True)
        dev_reg.async_get_device.return_value = None

        with (
            patch("custom_components.bambu_lab.panda_devices.device_registry") as dr,
            patch.dict(
                "custom_components.bambu_lab.panda_devices.PANDA_KINDS",
                {PANDA_BREATH: PANDA_KINDS[PANDA_BREATH]},
                clear=True,
            ),
        ):
            dr.async_get.return_value = dev_reg
            result = async_setup_panda_devices(hass, entry, coordinator)

        self.assertEqual(result, {})
        dev_reg.async_get_device.assert_called_once_with(
            identifiers={(DOMAIN, "SERIAL123_PandaBreath")},
            config_entry_id="entry-1",
        )


if __name__ == "__main__":
    unittest.main()
