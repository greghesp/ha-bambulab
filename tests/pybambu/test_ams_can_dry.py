"""Which AMS units can dry, read from what each unit reports instead of its name.

The rule is Bambu Studio's (DevAms::SupportDrying): the AMS 2 Pro and AMS HT types can
always dry, and a rack AMS (AMS 3H, AMS 3P) can dry in a zone that holds two slots.
"""

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from pybambu.const import Features
from pybambu.models import AMSInstance, AMSList, ExternalSpool, Extruder

TESTS = Path(__file__).resolve().parent
MOCK_DATA = (
    TESTS.parent.parent / "custom_components" / "bambu_lab" / "pybambu" / "mock_data"
)


def ams_list(report: dict) -> AMSList:
    # Same set-up as test_x2d_drying_settings.py.
    client = MagicMock()
    client.slicer_settings.custom_filaments = {}
    device = client._device
    device.extruder = Extruder(client)
    device.ams = ams = AMSList(client)
    device.external_spool = [ExternalSpool(client, 0), ExternalSpool(client, 1)]
    device.supports_feature.side_effect = lambda feature: feature == Features.AMS
    device.extruder.print_update(report)
    ams.print_update(report)
    return ams


def fixture(path: Path, *keys) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    for key in keys:
        data = data[key]
    return data


def test_x2d_ams_2_pro_and_ams_ht_can_dry_and_report_why_not_now():
    ams = ams_list(fixture(TESTS / "X2D.json", "push_ams_ht_left"))
    pro, ht = ams.data[0], ams.data[128]
    assert pro.can_dry and ht.can_dry
    assert pro.max_drying_temperature == 65
    assert ht.max_drying_temperature == 85
    # The capture's AMS 2 Pro reports dry_sf_reason [1]; the AMS HT reports none.
    assert pro.drying_blocked_reasons == ["insufficient_power"]
    assert ht.drying_blocked_reasons == []


def test_h3c_ams_3h_dries_in_its_two_slot_zone():
    ams = ams_list(fixture(TESTS / "H3C_AMS3H.json", "push_status"))
    unit = ams.data[32]
    assert unit.can_dry
    assert unit.drying_zone["zone_slots"] == [5, 7]
    assert unit.max_drying_temperature == 85
    assert unit.drying_blocked_reasons == []


def test_ams_3p_without_a_drying_zone_cannot_dry():
    ams = ams_list(fixture(MOCK_DATA / "MOCK-P3C.json", "pushall", "print"))
    unit = ams.data[36]
    assert unit.drying_zone is None
    assert not unit.can_dry


def test_ams_lite_cannot_dry_even_though_it_reports_drying_fields():
    ams = ams_list(fixture(MOCK_DATA / "MOCK-A2L.json", "pushall", "print"))
    unit = ams.data[16]
    assert (
        "dry_sf_reason"
        in fixture(MOCK_DATA / "MOCK-A2L.json", "pushall", "print", "ams", "ams")[0]
    )
    assert not unit.can_dry


@pytest.mark.parametrize(
    ("model", "expected"),
    [("AMS 2 Pro", True), ("AMS HT", True), ("AMS 3H", True), ("AMS", False)],
)
def test_before_the_unit_reports_its_type_the_known_models_are_used(model, expected):
    unit = AMSInstance(MagicMock(), model, 0)
    assert unit.can_dry is expected


def test_unknown_blocked_reason_codes_are_kept_as_unknown():
    unit = AMSInstance(MagicMock(), "AMS 2 Pro", 0)
    assert unit.drying_blocked_reasons is None
    unit.dry_sf_reason = [6, 99]
    assert unit.drying_blocked_reasons == ["drying_in_progress", "unknown"]
