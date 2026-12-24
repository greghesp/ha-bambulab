"""The entity and device trigger docs must name everything the integration exposes.

This is a text check over the English translations and the docs pages, so it needs
no Home Assistant install. It catches new entities or triggers being added without
updating the tables users read.
"""

import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TRANSLATIONS = ROOT / "custom_components" / "bambu_lab" / "translations" / "en.json"
ENTITIES_DOCS = ROOT / "docs" / "entities.mdx"
TRIGGERS_DOCS = ROOT / "docs" / "device-triggers.mdx"


def _translations():
    return json.loads(TRANSLATIONS.read_text(encoding="utf-8"))


TRIGGER_NAMES = sorted(_translations()["device_automation"]["trigger_type"].items())
FAN_NAMES = sorted(
    (key, spec["name"]) for key, spec in _translations()["entity"]["fan"].items()
)


def _fan_table_names():
    docs = ENTITIES_DOCS.read_text(encoding="utf-8")
    section = docs.split("## Fans", 1)[1].split("## Temperatures", 1)[0]
    return {
        line.strip("|").split("|", 1)[0].strip()
        for line in section.splitlines()
        if line.startswith("|")
    }


@pytest.mark.parametrize(("trigger_type", "name"), TRIGGER_NAMES)
def test_device_trigger_is_documented(trigger_type, name):
    docs = TRIGGERS_DOCS.read_text(encoding="utf-8")
    assert f"| {name} |" in docs, (
        f"{trigger_type} ({name}) is missing from docs/device-triggers.mdx"
    )


@pytest.mark.parametrize(("key", "name"), FAN_NAMES)
def test_fan_is_documented(key, name):
    if key == "air_purifier":
        docs = ENTITIES_DOCS.read_text(encoding="utf-8")
        assert "## E1 Air Purifier" in docs
        return
    assert name in _fan_table_names(), (
        f"{key} ({name}) is missing from the fans table in docs/entities.mdx"
    )
