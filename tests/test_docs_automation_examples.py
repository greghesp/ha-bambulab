"""The automation examples in the docs paste into Home Assistant as-is."""

import re
from pathlib import Path

import pytest

pytest.importorskip("homeassistant")

import yaml
from homeassistant.components.automation.config import PLATFORM_SCHEMA
from homeassistant.core import HomeAssistant

from custom_components.bambu_lab.device_trigger import TRIGGER_TYPES

ROOT = Path(__file__).resolve().parent.parent
DOCS = [ROOT / "README.md", *sorted((ROOT / "docs").rglob("*.mdx"))]
YAML_BLOCK = re.compile(r"```yaml\n(.*?)```", re.S)


def _event_examples():
    for path in DOCS:
        for block in YAML_BLOCK.findall(path.read_text(encoding="utf-8")):
            if "bambu_lab_event" in block:
                yield pytest.param(block, id=f"{path.name}:{block.splitlines()[0]}")


EXAMPLES = list(_event_examples())


def test_docs_have_event_examples():
    assert EXAMPLES


@pytest.mark.asyncio
@pytest.mark.parametrize("block", EXAMPLES)
async def test_event_example_is_a_valid_automation(block, tmp_path):
    """Each example is what the automation editor's YAML mode accepts.

    Issue #2551: the README wrapped them in `automation:` with the old
    `platform:`/`service:` keys, which the editor rejects.
    """
    config = yaml.safe_load(block)
    assert "automation" not in config
    assert "triggers" in config and "actions" in config
    # Template fields only validate with a running Home Assistant.
    hass = HomeAssistant(str(tmp_path))
    try:
        validated = PLATFORM_SCHEMA(config)
    finally:
        await hass.async_stop(force=True)
    for trigger in validated["triggers"]:
        assert trigger["event_type"] == "bambu_lab_event"
        assert trigger["event_data"]["type"] in TRIGGER_TYPES
