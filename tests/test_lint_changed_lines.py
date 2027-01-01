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
    # Shape of one entry from `ruff check --output-format=json` (Ruff 0.17.6).
    return {
        # Ruff reports absolute paths with the platform's separator.
        "filename": os.path.join(lint_changed_lines.REPO_ROOT, *path_parts),
        "location": {"row": row},
        "end_location": {"row": row},
        "code": "F401",
        "message": "`os` imported but unused",
        "url": "https://docs.astral.sh/ruff/rules/unused-import",
        "fix": {"applicability": "safe", "message": "Remove unused import: `os`"},
    }


def test_lint_finding_in_a_changed_file_is_reported(monkeypatch):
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
            "`os` imported but unused\n"
            "Suggested fix: Remove unused import: `os`\n"
            "Why, with examples: https://docs.astral.sh/ruff/rules/unused-import",
        )
    ]


def test_lint_message_without_a_fix_still_links_the_rule():
    finding = _ruff_finding(["x.py"], 1) | {"fix": None}

    assert lint_changed_lines.lint_message(finding) == (
        "`os` imported but unused\n"
        "Why, with examples: https://docs.astral.sh/ruff/rules/unused-import"
    )


def test_format_finding_shows_ruffs_diff(monkeypatch):
    diff = (
        "--- custom_components/bambu_lab/sensor.py\n"
        "+++ custom_components/bambu_lab/sensor.py\n"
        "@@ -3,1 +3,1 @@\n"
        "-x=  [1,2]\n"
        "+x = [1, 2]\n"
    )
    monkeypatch.setattr(
        lint_changed_lines,
        "run",
        lambda *_, **__: SimpleNamespace(returncode=1, stdout=diff, stderr=""),
    )

    [(*_, title, message)] = lint_changed_lines.format_findings(
        ["ruff"], {"custom_components/bambu_lab/sensor.py": {3}}, fix=False
    )

    assert title == "ruff format"
    assert "@@ -3,1 +3,1 @@\n-x=  [1,2]\n+x = [1, 2]\n" in message
    assert "+++" not in message


def test_ci_annotation_keeps_multiline_message(monkeypatch, capsys):
    monkeypatch.setattr(lint_changed_lines, "IN_CI", True)

    lint_changed_lines.report("a.py", 3, 3, "ruff F401", "first\n100% second")

    out = capsys.readouterr().out
    # Readable in the job log...
    assert "a.py:3: [ruff F401]\n    first\n    100% second\n" in out
    # ...and one escaped workflow command for the annotation.
    assert (
        "::error file=a.py,line=3,endLine=3,title=ruff F401::first%0A100%25 second\n"
        in out
    )


def test_step_summary_lists_every_finding(monkeypatch, tmp_path):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    findings = [
        ("a.py", 3, 3, "ruff F401", "msg\nSuggested fix: do it"),
        ("a.py", 5, 6, "ruff format", "intro\n-x=1\n+x = 1\nrun --fix"),
    ]

    lint_changed_lines.write_step_summary(findings)

    text = summary.read_text(encoding="utf-8")
    assert "## Ruff: 2 problem(s)" in text
    assert "### `a.py:3` ruff F401\n\nmsg\n\n- Suggested fix: do it" in text
    assert "```diff\n-x=1\n+x = 1\n```\n\nrun --fix" in text


def test_lint_finding_elsewhere_in_a_changed_file_is_reported(monkeypatch):
    """Whole-file lint: an old finding on a line the PR didn't touch is still a finding."""
    finding = _ruff_finding(["custom_components", "bambu_lab", "sensor.py"], 10)
    monkeypatch.setattr(
        lint_changed_lines,
        "run",
        lambda *_, **__: SimpleNamespace(returncode=1, stdout=json.dumps([finding])),
    )
    changed = {"custom_components/bambu_lab/sensor.py": {3}}

    findings = lint_changed_lines.lint_findings(["ruff"], changed)

    assert [f[:4] for f in findings] == [
        ("custom_components/bambu_lab/sensor.py", 10, 10, "ruff F401")
    ]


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
