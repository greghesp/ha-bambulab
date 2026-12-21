"""The nozzle temperature of a Swaptek printer is the mounted PrintTool's (#2490).

After a tool change the P3C's extruder block can follow the PrintTool that was just parked
as it cools to standby, while the rack reports each tool's own temperature correctly.
"""

from pybambu.const import Printers
from test_p3c import device, make_device  # noqa: F401  (fixture)


def packed(current, target):
    return (target << 16) | current


def extruder(current, target):
    return {
        "device": {
            "extruder": {
                "info": [{"id": 0, "temp": packed(current, target)}],
                "state": 1,
            }
        }
    }


def rack(*tools):
    """Nozzle block: tools are (addr_id, live id, current, target)."""
    return {
        "device": {
            "nozzle": {
                "exist": 0x7F0000,
                "info": [
                    {
                        "addr_id": addr,
                        "id": live_id,
                        "type": "HS01",
                        "diameter": 0.4,
                        "temp": packed(current, target),
                    }
                    for addr, live_id, current, target in tools
                ],
            }
        }
    }


def both(extruder_block, nozzle_block):
    return {"device": {**extruder_block["device"], **nozzle_block["device"]}}


def swap_tool_2_for_tool_7(device):  # noqa: F811
    device.print_update(rack((1, 0, 220, 220), (6, 22, 80, 80)))
    device.print_update(rack((1, 17, 220, 80), (6, 0, 218, 220)))


def test_nozzle_follows_the_mounted_tool_not_a_stale_extruder_block(device):  # noqa: F811
    swap_tool_2_for_tool_7(device)
    device.print_update(extruder(181, 80))

    assert device.hotend_rack.mounted_slot_id == 22
    assert device.temperature.active_nozzle_temperature == 218
    assert device.temperature.active_nozzle_target_temperature == 220


def test_parked_tool_cooling_does_not_move_the_nozzle(device):  # noqa: F811
    swap_tool_2_for_tool_7(device)
    for parked in (209, 191, 137, 80):
        device.print_update(both(extruder(parked, 80), rack((1, 17, parked, 80))))
        assert device.temperature.active_nozzle_temperature == 218

    device.print_update(rack((6, 0, 220, 220)))
    assert device.temperature.active_nozzle_temperature == 220


def test_extruder_block_is_used_while_no_tool_is_mounted(device):  # noqa: F811
    device.print_update(rack((6, 22, 80, 80)))
    assert device.hotend_rack.mounted_slot_id is None

    device.print_update(extruder(35, 0))
    assert device.temperature.active_nozzle_temperature == 35
    assert device.temperature.active_nozzle_target_temperature == 0


def test_extruder_block_is_used_until_the_mounted_tool_reports_a_temperature():
    device = make_device()  # noqa: F811
    device.print_update(
        {
            "device": {
                "nozzle": {
                    "exist": 0x7F0000,
                    "info": [{"addr_id": 3, "id": 0, "type": "HS01", "diameter": 0.4}],
                }
            }
        }
    )
    device.print_update(extruder(150, 220))

    assert device.hotend_rack.mounted_slot_id == 19
    assert device.temperature.active_nozzle_temperature == 150
    assert device.temperature.active_nozzle_target_temperature == 220


def test_printers_without_a_swaptek_rack_keep_the_extruder_block():
    device = make_device(Printers.X1C)  # noqa: F811
    device.print_update(both(extruder(200, 210), rack((6, 0, 50, 60))))

    assert device.temperature.active_nozzle_temperature == 200
    assert device.temperature.active_nozzle_target_temperature == 210
