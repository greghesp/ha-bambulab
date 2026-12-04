"""The printer asks the user to confirm an external spool load through print_error."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.bambu_lab.pybambu.models import PrintError

# Values from issue 1041 diagnostics (P1S, external spool load waiting on the printer screen).
OBSERVE_NOZZLE_MAIN = 0x07FF8007  # 134184967
OBSERVE_NOZZLE_DEPUTY = 0x07FE8007
UNRELATED_ERROR = 0x07008006


def make_print_error(device_type="P1S"):
    client = MagicMock()
    client._device = SimpleNamespace(info=SimpleNamespace(device_type=device_type))
    client.user_language = "en"
    return PrintError(client=client)


@pytest.mark.parametrize("code", [OBSERVE_NOZZLE_MAIN, OBSERVE_NOZZLE_DEPUTY])
def test_load_prompt_detected(code):
    error = make_print_error()
    error.print_update({"print_error": code})
    assert error.awaiting_filament_load_confirmation


@pytest.mark.parametrize("code", [0, UNRELATED_ERROR])
def test_no_load_prompt_for_other_states(code):
    error = make_print_error()
    error.print_update({"print_error": code})
    assert not error.awaiting_filament_load_confirmation


def test_load_prompt_clears_when_error_clears():
    error = make_print_error()
    error.print_update({"print_error": OBSERVE_NOZZLE_MAIN})
    error.print_update({"print_error": 0})
    assert not error.awaiting_filament_load_confirmation


def test_missing_print_error_keeps_state():
    error = make_print_error()
    error.print_update({"print_error": OBSERVE_NOZZLE_MAIN})
    error.print_update({"nozzle_temper": 250})
    assert error.awaiting_filament_load_confirmation
