"""Tests for scripts/lint_changed_lines.py."""

import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "lint_changed_lines.py"
spec = importlib.util.spec_from_file_location("lint_changed_lines", SCRIPT)
lint_changed_lines = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lint_changed_lines)


def _ruff_finding(path_parts, row):
    return {
        # Ruff reports absolute paths with the platform's separator.
        "filename": os.path.join(lint_changed_lines.REPO_ROOT, *path_parts),
        "location": {"row": row},
        "end_location": {"row": row},
        "code": "F401",
        "message": "`os` imported but unused",
    }


def test_lint_finding_on_a_changed_line_is_reported(monkeypatch):
    finding = _ruff_finding(["custom_components", "bambu_lab", "sensor.py"], 3)
    monkeypatch.setattr(
        lint_changed_lines,
        "run",
        lambda *_, **__: SimpleNamespace(returncode=1, stdout=json.dumps([finding])),
    )
    # git diff names files with forward slashes on every platform.
    changed = {"custom_components/bambu_lab/sensor.py": {3}}

    findings = lint_changed_lines.lint_findings(["ruff"], changed)

    assert findings == [
        (
            "custom_components/bambu_lab/sensor.py",
            3,
            3,
            "ruff F401",
            "`os` imported but unused",
        )
    ]


def test_lint_finding_on_an_unchanged_line_is_ignored(monkeypatch):
    finding = _ruff_finding(["custom_components", "bambu_lab", "sensor.py"], 10)
    monkeypatch.setattr(
        lint_changed_lines,
        "run",
        lambda *_, **__: SimpleNamespace(returncode=1, stdout=json.dumps([finding])),
    )
    changed = {"custom_components/bambu_lab/sensor.py": {3}}

    assert lint_changed_lines.lint_findings(["ruff"], changed) == []


def test_ruff_target_python_reads_pyproject():
    target = lint_changed_lines.ruff_target_python()

    assert isinstance(target, tuple) and len(target) == 2
    assert target >= (3, 13)


def test_fix_is_blocked_on_python_older_than_ruff_target():
    reason = lint_changed_lines.fix_blocked_reason((3, 13, 5, "final", 0), (3, 14))

    assert reason is not None
    assert "Python 3.14 or newer" in reason
    assert "uv venv --python 3.14" in reason


def test_fix_is_allowed_on_ruff_target_python_or_newer():
    assert (
        lint_changed_lines.fix_blocked_reason((3, 14, 2, "final", 0), (3, 14)) is None
    )
    assert (
        lint_changed_lines.fix_blocked_reason((3, 15, 0, "final", 0), (3, 14)) is None
    )
