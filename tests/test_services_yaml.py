"""Every action must let the user pick its target (#1041) and be documented.

normalize_service_target rejects calls without a device_id or entity_id, so an action
whose services.yaml entry declares neither cannot be used from the Home Assistant UI.
The docs must also list every action so users can find it.

send_json is the exception: it also accepts a printer serial in place of a device.
"""

from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

SERVICES_YAML = (
    Path(__file__).parent.parent / "custom_components" / "bambu_lab" / "services.yaml"
)
ACTIONS_DOCS = Path(__file__).parent.parent / "docs" / "actions.mdx"

# Services that accept a target other than a device or entity.
SERIAL_TARGETED = {"send_json"}


def _services():
    return yaml.safe_load(SERVICES_YAML.read_text(encoding="utf-8"))


@pytest.mark.parametrize("name", sorted(_services()))
def test_service_declares_a_target_field(name):
    fields = _services()[name].get("fields") or {}
    if name in SERIAL_TARGETED:
        assert fields.get("serial", {}).get("required") is not None
        return
    targets = {"device_id", "entity_id"} & set(fields)
    assert targets, f"{name} has no device_id or entity_id field"
    assert any(fields[t].get("required") for t in targets), (
        f"{name} target is not required"
    )


@pytest.mark.parametrize("name", sorted(_services()))
def test_service_is_documented_in_actions_docs(name):
    docs = ACTIONS_DOCS.read_text(encoding="utf-8")
    assert f'type="bambu_lab.{name}"' in docs, (
        f"{name} is missing from docs/actions.mdx"
    )
