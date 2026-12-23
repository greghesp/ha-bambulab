"""Which printers the AMS drying actions are sent to, PR #2411 follow-up and issue #2109."""

from unittest.mock import MagicMock

import pytest
from pybambu.const import Features, Printers
from pybambu.models import Device


def _supports_remote_drying(model: Printers, status: dict) -> bool:
    client = MagicMock()
    client._device_type = model
    device = Device(client)
    device.info.device_type = model
    # Feature checks need a known version, but this one doesn't compare it.
    device.info.sw_ver = "01.12.00.00"
    device.print_fun.print_update(status)
    return device.supports_feature(Features.AMS_REMOTE_DRYING)


# Values from an X1C on 01.12.00.00, issue #2122: bit 5 is clear. Drying does start on an X1C
# that doesn't advertise it, reported on PR #2411.
def test_x1c_is_supported_although_fun2_bit5_is_clear():
    assert _supports_remote_drying(
        Printers.X1C, {"fun": "20011A30F9CFF", "fun2": "1000"}
    )


@pytest.mark.parametrize(
    ("model", "status"),
    [
        (Printers.X1C, {}),  # older firmware, no fun2
        (Printers.P2S, {"fun2": "1"}),  # older P2S capture
        (Printers.H2C, {"fun2": "E"}),  # 01.00.11.19, issue #1894
        (Printers.H2D, {"fun2": "1001A131F7"}),  # 01.04.20.00, issue #2254
    ],
)
def test_other_printers_are_not_blocked_by_fun2(model, status):
    assert _supports_remote_drying(model, status)


# These acknowledge the command with "success" and never start drying (issues #1448, #2109).
@pytest.mark.parametrize(
    "model", [Printers.A1, Printers.A1MINI, Printers.P1P, Printers.P1S]
)
def test_a1_and_p1_are_unsupported_until_the_firmware_advertises_it(model):
    assert not _supports_remote_drying(model, {"flag3": 221839})
    assert _supports_remote_drying(model, {"fun2": "20"})
