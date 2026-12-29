"""Per-source usage must describe the job, independently of the active nozzle.

Cloud weights and AMS_MAPPING are redacted excerpts supplied by an H2C user
running v3.0.2 with two AMS units, an AMS HT and an external spool. MAPPING
encodes their HA ams_mapping attribute as unit << 8 | tray; it is reconstructed
test input, not a raw MQTT capture. Lengths, task IDs, 3MF metadata and edge
cases are synthetic; no hardware verification of the fix is claimed.
"""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from pybambu.const import Printers
from pybambu.models import PrintJob

MAPPING = [65535, 65024, 65535, 65535, 259, 0, 1]
AMS_MAPPING = [-1, -1, -1, -1, 7, 0, 1]
DETAILS = [
    {"ams": 254, "weight": 6.36},
    {"ams": 7, "weight": 0.53},
    {"ams": 0, "weight": 0.15},
    {"ams": 1, "weight": 0.18},
]
WEIGHTS = {
    "External Spool 2": 6.36,
    "AMS 2 Tray 4": 0.53,
    "AMS 1 Tray 1": 0.15,
    "AMS 1 Tray 2": 0.18,
}


def cloud_task(**overrides):
    return {
        "id": 12345,
        "status": 4,
        "weight": 7.22,
        "length": 722,
        "amsDetailMapping": deepcopy(DETAILS),
        **overrides,
    }


def running_status(**overrides):
    return {
        "gcode_state": "RUNNING",
        "print_type": "cloud",
        "subtask_name": "Mixed spool regression",
        "gcode_file": "/data/Metadata/plate_1.gcode",
        "task_id": "12345",
        "subtask_id": "12345",
        "plate_idx": 1,
        "mapping": list(MAPPING),
        "ams_mapping": list(AMS_MAPPING),
        **overrides,
    }


@pytest.fixture
def job(tmp_path):
    client = MagicMock()
    client.cache_path = str(tmp_path)
    client._test_mode = False
    client.ftp_enabled = False
    client.model_download_enabled = False
    client._device.info.device_type = Printers.H2C
    client._device.info.usage_hours = 0
    client._device.ams.data = {}
    client._device.supports_feature.return_value = False
    client._device.external_spool = [
        SimpleNamespace(active=False),
        SimpleNamespace(active=True),
    ]
    result = PrintJob(client)
    result._update_task_data = MagicMock()
    result._download_timelapse = MagicMock()
    result.print_update(running_status())
    return result


def set_active(job, index):
    for spool in range(2):
        job._client._device.external_spool[spool].active = spool == index


def test_h2c_cloud_weights_survive_nozzle_changes(job):
    job._apply_cloud_task(cloud_task())

    assert job.ams_mapping == AMS_MAPPING
    assert job.get_ams_mapping[1] == {"ams": 254, "tray": 0}
    for active in (1, None, 0, 1):
        set_active(job, active)
        assert job.get_print_weights == WEIGHTS
        assert job.get_print_lengths == pytest.approx(WEIGHTS)
    assert sum(job.get_print_weights.values()) == pytest.approx(7.22)


@pytest.mark.parametrize(
    ("model", "source", "name"),
    [
        (Printers.H2C, 255, "External Spool"),
        (Printers.H2C, 254, "External Spool 2"),
        (Printers.H2D, 255, "External Spool"),
        (Printers.H2D, 254, "External Spool 2"),
        (Printers.X1C, 255, "External Spool"),
    ],
)
def test_explicit_external_source_does_not_follow_active_spool(
    job, model, source, name
):
    # Synthetic protocol coverage, not a hardware compatibility claim.
    job._client._device.info.device_type = model
    job._apply_cloud_task(
        cloud_task(amsDetailMapping=[{"ams": source, "weight": 7.22}])
    )
    for active in (None, 0, 1):
        set_active(job, active)
        assert job.get_print_weights == {name: 7.22}
        assert job.get_print_lengths == {name: 7.22}


@pytest.mark.parametrize("slot", [16, 128])
def test_ams_ht_cloud_usage(job, slot):
    job._apply_cloud_task(cloud_task(amsDetailMapping=[{"ams": slot, "weight": 7.22}]))
    assert job.get_print_weights == {"AMS HT 1": 7.22}
    assert job.get_print_lengths == {"AMS HT 1": 7.22}


def test_ams_only_cloud_usage(job):
    job._client._device.info.device_type = Printers.X1C
    job._apply_cloud_task(cloud_task(amsDetailMapping=DETAILS[1:]))
    expected = {
        key: value for key, value in WEIGHTS.items() if key != "External Spool 2"
    }
    assert job.get_print_weights == expected
    assert job.get_print_lengths == pytest.approx(expected)


@pytest.mark.parametrize("details", [None, [], {}, 23])
def test_missing_mixed_breakdown_never_assigns_total_to_active_spool(job, details):
    job._apply_cloud_task(cloud_task(amsDetailMapping=details))
    assert job.print_weight == 7.22
    assert job.get_print_weights == {}
    assert job.get_print_lengths == {}


def test_absent_detail_field(job):
    task = cloud_task()
    del task["amsDetailMapping"]
    job._apply_cloud_task(task)
    assert job.get_print_weights == {}
    assert job.get_print_lengths == {}


def test_partial_breakdown_keeps_only_reported_weights(job):
    job._apply_cloud_task(cloud_task(amsDetailMapping=DETAILS[:2]))
    assert job.get_print_weights == {"External Spool 2": 6.36, "AMS 2 Tray 4": 0.53}
    assert job.get_print_lengths == pytest.approx(job.get_print_weights)


def test_missing_details_without_full_mapping_still_do_not_assign_mixed_total(job):
    job._tray_mapping = None
    job._apply_cloud_task(cloud_task(amsDetailMapping=[]))
    assert job.get_print_weights == {}
    assert job.get_print_lengths == {}


@pytest.mark.parametrize(
    ("source", "name"), [(255, "External Spool"), (254, "External Spool 2")]
)
def test_single_mapped_external_source_fallback_is_stable(job, source, name):
    job.ams_mapping = [-1]
    job._tray_mapping = [source << 8]
    job._apply_cloud_task(cloud_task(amsDetailMapping=[]))
    for active in (None, 0, 1):
        set_active(job, active)
        assert job.get_print_weights == {name: 7.22}
        assert job.get_print_lengths == {name: 7.22}


@pytest.mark.parametrize("total", [7.21, 7.23, 7.220000000000001])
def test_rounding_does_not_discard_reported_weights(job, total):
    job._apply_cloud_task(cloud_task(weight=total))
    assert job.get_print_weights == WEIGHTS


@pytest.mark.parametrize("status", [2, 4])
def test_previous_cloud_task_is_rejected_even_if_still_marked_running(job, status):
    job._apply_cloud_task(cloud_task(id=12344, status=status))
    assert job.print_weight == 0
    assert job.print_length == 0
    assert job.get_print_weights == {}
    assert job.get_print_lengths == {}


def test_late_task_id_change_hides_previous_breakdown(job):
    job._apply_cloud_task(cloud_task())
    job.print_update({"task_id": "12346", "subtask_id": "12346"})
    assert job.get_print_weights == {}
    assert job.get_print_lengths == {}


def test_same_file_reprint_waits_for_its_own_task(job):
    job._apply_cloud_task(cloud_task())
    job.print_update({"gcode_state": "FINISH"})
    job.print_update(running_status(task_id="12346", subtask_id="12346"))
    job._apply_cloud_task(cloud_task())
    assert job.get_print_weights == {}
    job._apply_cloud_task(cloud_task(id=12346))
    assert job.get_print_weights == WEIGHTS


def test_restart_mid_print_recovers_sources_without_start_only_mapping(job):
    restarted = PrintJob(job._client)
    restarted._update_task_data = MagicMock()
    restarted._download_timelapse = MagicMock()
    status = running_status()
    del status["ams_mapping"]
    restarted.print_update(status)
    restarted._apply_cloud_task(cloud_task())
    assert restarted.get_print_weights == WEIGHTS
    assert restarted.get_print_lengths == pytest.approx(WEIGHTS)


@pytest.mark.parametrize("active", [0, 1])
def test_legacy_external_only_fallback_without_source_metadata(job, active):
    job.ams_mapping = []
    job._tray_mapping = None
    job._apply_cloud_task(cloud_task(amsDetailMapping=[]))
    set_active(job, active)
    name = "External Spool" if active == 0 else "External Spool 2"
    assert job.get_print_weights == {name: 7.22}
    assert job.get_print_lengths == {name: 7.22}


@pytest.mark.parametrize("details", [[{"ams": 254, "weight": 0}], []])
def test_empty_job_does_not_report_consumption(job, details):
    job._apply_cloud_task(cloud_task(weight=0, length=0, amsDetailMapping=details))
    assert job.get_print_weights == {}
    assert job.get_print_lengths == {}


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {},
        {"ams": 254},
        {"ams": "254", "weight": 6.36},
        {"ams": 254, "weight": -1},
        {"ams": 254, "weight": float("nan")},
        {"ams": 254, "weight": "6.36"},
        {"ams": 999, "weight": 6.36},
    ],
)
def test_malformed_detail_does_not_lose_other_sources(job, bad):
    job._apply_cloud_task(cloud_task(amsDetailMapping=[bad, *DETAILS[1:]]))
    assert job.get_print_weights == {
        key: value for key, value in WEIGHTS.items() if key != "External Spool 2"
    }


def test_duplicate_cloud_source_is_ambiguous_without_losing_other_sources(job):
    job._apply_cloud_task(
        cloud_task(amsDetailMapping=[*DETAILS, {"ams": 254, "weight": 5}])
    )
    assert job.get_print_weights == {
        key: value for key, value in WEIGHTS.items() if key != "External Spool 2"
    }


@pytest.mark.parametrize("have_ams_mapping", [True, False])
def test_local_3mf_mixed_usage_uses_explicit_external_mapping(job, have_ams_mapping):
    job._client.ftp_enabled = True
    job._print_type = "local"
    if not have_ams_mapping:
        job.ams_mapping = []
    metadata = (
        b'<config><plate><metadata key="index" value="1" />'
        b'<metadata key="weight" value="7.22" />'
        b'<filament id="2" used_g="6.36" used_m="2.0" />'
        b'<filament id="5" used_g="0.53" used_m="0.3" />'
        b'<filament id="6" used_g="0.15" used_m="0.1" />'
        b'<filament id="7" used_g="0.18" used_m="0.2" />'
        b"</plate></config>"
    )
    assert job._parse_and_apply_model_metadata(metadata)
    for active in (1, None, 0):
        set_active(job, active)
        assert job.get_print_weights == WEIGHTS
        assert job.get_print_lengths == {
            "External Spool 2": 2.0,
            "AMS 2 Tray 4": 0.3,
            "AMS 1 Tray 1": 0.1,
            "AMS 1 Tray 2": 0.2,
        }
    # A late cloud response must not replace the local 3MF figures.
    job._apply_cloud_task(cloud_task(id=12344, weight=99))
    assert job.get_print_weights == WEIGHTS
