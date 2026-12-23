"""Flag translations that don't use Bambu's own word for a printer term.

Auto-translation sees each string without context, so ambiguous words come out
wrong (in zh-Hans "filament" became the light bulb's 灯丝, #2401). The glossary
in scripts/translation_glossary.json lists, per language, the word Bambu itself
uses, taken from Bambu Studio's translation files. For every string whose
English text contains a glossary term, this script checks that the translation
contains one of the listed forms. "verbatim" terms such as AMS must appear
unchanged in every language.

It is plain string matching, so it only flags strings for review and never
edits them. Findings are informational and don't fail the check.
"""

import argparse
import glob
import json
import os
import re
import sys
from dataclasses import dataclass

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
TRANSLATIONS_DIR = os.path.normpath(
    os.path.join(SCRIPTS_DIR, "..", "custom_components", "bambu_lab", "translations")
)
GLOSSARY_PATH = os.path.join(SCRIPTS_DIR, "translation_glossary.json")

# Entry keys that aren't locales.
NON_LOCALE_KEYS = ("en", "source")
PLACEHOLDER = re.compile(r"\{[^{}]*\}")


@dataclass(frozen=True)
class Finding:
    key: str
    term: str
    expected: list


def flatten(d, prefix=""):
    """Flatten a nested translation dict to {"a.b.c": "value"}."""
    out = {}
    for key, value in d.items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            out.update(flatten(value, path))
        else:
            out[path] = value
    return out


def load_glossary(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _english_term_in(text, forms, case_sensitive=False):
    """The first form found in text as a whole word, or None."""
    flags = 0 if case_sensitive else re.IGNORECASE
    for form in forms:
        if re.search(rf"(?<!\w){re.escape(form)}(?!\w)", text, flags):
            return form
    return None


def glossary_findings(english, translated, locale, glossary):
    """Glossary terms used in the English text but missing from this locale's text."""
    ignored = glossary.get("ignore", {}).get(locale, {})
    findings = []
    for key, english_text in sorted(english.items()):
        if key in ignored or not isinstance(english_text, str):
            continue
        translated_text = translated.get(key)
        if not isinstance(translated_text, str):
            continue
        english_words = PLACEHOLDER.sub(" ", english_text)
        translated_words = PLACEHOLDER.sub(" ", translated_text)

        for term in glossary.get("verbatim", []):
            if (
                _english_term_in(english_words, [term], case_sensitive=True)
                and term not in translated_words
            ):
                findings.append(Finding(key, term, [term]))

        for entry in glossary.get("terms", []):
            forms = entry.get(locale)
            if not forms:
                continue
            term = _english_term_in(english_words, entry["en"])
            if term and not any(form in translated_words for form in forms):
                findings.append(Finding(key, term.lower(), list(forms)))
    return findings


def build_markdown(findings_by_file):
    if not any(findings_by_file.values()):
        return "## Translation glossary\n\nAll checked locales match the glossary. :white_check_mark:\n"

    lines = [
        "## Translation glossary",
        "",
        "Strings whose translation doesn't use the glossary word for a term in the English text. "
        "These are informational and do not block merging. Review each one: fix the translation, "
        "or add the key to `ignore` in `scripts/translation_glossary.json` with the reason.",
        "",
        "| Locale | Findings |",
        "| --- | --- |",
    ]
    for filename, findings in findings_by_file.items():
        if findings:
            lines.append(f"| `{filename}` | {len(findings)} |")
    lines.append("")
    for filename, findings in findings_by_file.items():
        for finding in findings:
            expected = " / ".join(finding.expected)
            lines.append(
                f'- `{filename}:{finding.key}`: "{finding.term}" should use {expected}'
            )
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--translations", default=TRANSLATIONS_DIR)
    parser.add_argument("--glossary", default=GLOSSARY_PATH)
    args = parser.parse_args(argv)

    glossary = load_glossary(args.glossary)
    with open(os.path.join(args.translations, "en.json"), encoding="utf-8") as f:
        english = flatten(json.load(f))

    findings_by_file = {}
    for filepath in sorted(glob.glob(os.path.join(args.translations, "*.json"))):
        filename = os.path.basename(filepath)
        if filename == "en.json":
            continue
        with open(filepath, encoding="utf-8") as f:
            translated = flatten(json.load(f))
        locale = os.path.splitext(filename)[0]
        findings = glossary_findings(english, translated, locale, glossary)
        findings_by_file[filename] = findings
        for finding in findings:
            print(
                f"::warning file={os.path.relpath(filepath)}::{filename}:{finding.key}: "
                f'"{finding.term}" should use {" / ".join(finding.expected)}'
            )

    markdown = build_markdown(findings_by_file)
    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        # Appended: the parity check writes the same summary in an earlier step.
        with open(step_summary, "a", encoding="utf-8") as f:
            f.write(markdown)

    total = sum(len(findings) for findings in findings_by_file.values())
    print(f"{total} glossary finding(s).")
    # Informational, not a merge gate.
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
