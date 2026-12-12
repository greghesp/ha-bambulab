"""Tests for scripts/check_translation_glossary.py."""

import importlib.util
import json
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1] / "scripts" / "check_translation_glossary.py"
)
spec = importlib.util.spec_from_file_location("check_translation_glossary", SCRIPT)
glossary_check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(glossary_check)

GLOSSARY = {
    "verbatim": ["AMS"],
    "terms": [
        {
            "en": ["filament", "filaments"],
            "zh-Hans": ["耗材"],
            "zh-Hant": ["耗材", "線材"],
        },
        {"en": ["heatbed", "heat bed", "bed"], "zh-Hans": ["热床"]},
    ],
    "ignore": {
        "zh-Hans": {"entity.sensor.ignored.name": "reviewed: means something else here"}
    },
}


def _findings(english, translated, locale="zh-Hans", glossary=GLOSSARY):
    return glossary_check.glossary_findings(english, translated, locale, glossary)


def test_flags_a_translation_missing_the_glossary_term():
    findings = _findings({"a.name": "Filament type"}, {"a.name": "灯丝类型"})

    assert [(f.key, f.term) for f in findings] == [("a.name", "filament")]
    assert findings[0].expected == ["耗材"]


def test_accepts_any_listed_form():
    findings = _findings({"a.name": "Filaments"}, {"a.name": "線材"}, locale="zh-Hant")

    assert findings == []


def test_matches_english_case_insensitively_on_whole_words_only():
    english = {"a.name": "BED temperature", "b.name": "Bedtime", "c.name": "Embedded"}
    translated = {"a.name": "温度", "b.name": "x", "c.name": "y"}

    assert [f.key for f in _findings(english, translated)] == ["a.name"]


def test_matches_multi_word_english_terms():
    findings = _findings({"a.name": "Heat bed temperature"}, {"a.name": "床温度"})

    assert [f.term for f in findings] == ["heat bed"]


def test_ignores_placeholders_in_the_english_text():
    findings = _findings(
        {"a.name": "Loaded {filament}"}, {"a.name": "已加载 {filament}"}
    )

    assert findings == []


def test_skips_missing_and_non_string_translations():
    english = {"a.name": "Filament", "b.name": "Filament"}
    translated = {"b.name": ["not", "a", "string"]}

    assert _findings(english, translated) == []


def test_skips_terms_without_forms_for_the_locale():
    findings = _findings({"a.name": "Bed"}, {"a.name": "x"}, locale="zh-Hant")

    assert findings == []


def test_skips_reviewed_exceptions():
    english = {"entity.sensor.ignored.name": "Filament"}

    assert _findings(english, {"entity.sensor.ignored.name": "x"}) == []


def test_verbatim_terms_apply_to_every_locale():
    english = {"a.name": "AMS humidity", "b.name": "Samsung"}
    translated = {"a.name": "Humidité de l'appareil", "b.name": "x"}

    findings = _findings(english, translated, locale="fr")

    assert [(f.key, f.term, f.expected) for f in findings] == [
        ("a.name", "AMS", ["AMS"])
    ]


def test_verbatim_terms_are_case_sensitive():
    findings = _findings({"a.name": "AMS"}, {"a.name": "ams"}, locale="fr")

    assert [f.term for f in findings] == ["AMS"]


def test_build_markdown_lists_findings_per_locale():
    findings = {"zh-Hans.json": _findings({"a.name": "Filament"}, {"a.name": "灯丝"})}

    markdown = glossary_check.build_markdown(findings)

    assert "| `zh-Hans.json` | 1 |" in markdown
    assert "`zh-Hans.json:a.name`" in markdown
    assert "filament" in markdown


def test_build_markdown_reports_a_clean_run():
    assert "match the glossary" in glossary_check.build_markdown({})


def test_main_reports_but_never_fails(tmp_path, monkeypatch):
    translations = tmp_path / "translations"
    translations.mkdir()
    (translations / "en.json").write_text(
        json.dumps({"a": {"name": "Filament"}}), encoding="utf-8"
    )
    (translations / "zh-Hans.json").write_text(
        json.dumps({"a": {"name": "灯丝"}}), encoding="utf-8"
    )
    glossary_path = tmp_path / "glossary.json"
    glossary_path.write_text(json.dumps(GLOSSARY), encoding="utf-8")
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    summary.write_text("earlier step\n", encoding="utf-8")

    result = glossary_check.main(
        ["--translations", str(translations), "--glossary", str(glossary_path)]
    )

    assert result == 0
    text = summary.read_text(encoding="utf-8")
    assert text.startswith("earlier step\n")
    assert "`zh-Hans.json:a.name`" in text


def test_shipped_glossary_is_well_formed():
    glossary = glossary_check.load_glossary(glossary_check.GLOSSARY_PATH)
    locales = {
        path.stem for path in Path(glossary_check.TRANSLATIONS_DIR).glob("*.json")
    }

    for entry in glossary["terms"]:
        assert entry["en"], entry
        assert all(form == form.lower() for form in entry["en"]), entry
        for locale, forms in entry.items():
            if locale in ("en", "source"):
                continue
            assert locale in locales, locale
            assert forms and all(isinstance(form, str) and form for form in forms), (
                entry
            )
    for locale in glossary.get("ignore", {}):
        assert locale in locales, locale
