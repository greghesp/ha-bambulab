# AGENTS.md

Guidance for AI coding agents (Claude Code, Codex, Cursor, Copilot and others) working on ha-bambulab. Human contributors should read [CONTRIBUTING.md](CONTRIBUTING.md); everything there applies to agents too.

## What this repo is

A Home Assistant custom integration (`bambu_lab`, installed through HACS) for Bambu Lab 3D printers. It talks to printers over MQTT, either on the LAN or through Bambu Cloud.

## Layout

- `custom_components/bambu_lab/`: the integration itself (config flow, coordinator, and one module per entity platform: `sensor.py`, `switch.py`, `camera.py` and so on).
- `custom_components/bambu_lab/pybambu/`: a plain-Python client library for the printer (MQTT, cloud API, models). It must not import Home Assistant.
- `custom_components/bambu_lab/pybambu/mock_data/`: recorded printer payloads used by the mock MQTT client.
- `custom_components/bambu_lab/translations/`: UI strings. `en.json` is the source.
- `custom_components/bambu_lab/frontend/ha-bambulab-cards.js`: the built Lovelace cards bundle. It is synced from a frontend release; don't hand-edit it.
- `tests/`: integration tests. `tests/pybambu/`: library tests, with real printer payloads as JSON fixtures.
- `scripts/`: maintenance tooling (linting, translation checks, data fetchers).
- `docs/`: user documentation, published with [docs.page](https://use.docs.page) from `.mdx` files and `docs.json`. Use only [docs.page components](https://use.docs.page/components): callouts are `<Info>`, `<Warning>`, `<Error>` and `<Success>` (there is no `<Note>` or `<Tip>`).

## Commands

```bash
npm run tests                            # full suite against the newest Home Assistant (uv picks the Python it needs)
npm run tests -- minimum                   # against the minimum Home Assistant in hacs.json
uv run python scripts/lint_changed_lines.py    # Ruff on the files your branch changes; add --fix to format them
python scripts/check_translation_parity.py
python scripts/check_translation_glossary.py  # strings not using Bambu's word for a term (scripts/translation_glossary.json)
```

CI runs the tests twice: against the newest Home Assistant and against the minimum in `hacs.json`, each on the oldest Python that release supports. Code has to work on both. The minimum follows a "last 6 months of releases" policy: a monthly workflow raises it with a PR (`scripts/ha_min_version.py`). Don't use a Home Assistant API newer than the minimum without raising it by hand in the same PR. Ruff is pinned in `pyproject.toml` (`ruff==0.17.6`); use that version.

## Rules

- **Branch from and target `main`.** The old `develop` branch is retired.
- **Python is the version required by the minimum supported HA version, provided by uv.** `.python-version`, `uv.lock` Ruff's `target-version` are all set to that minimum HA version requirement — the Python both CI legs run on. Never run tests or lint with the system `python3`; it is often older than what current Home Assistant supports, and the suite then fails in confusing ways. Inside the repo, plain `uv run …` already resolves to the correct version with no flags; install the linter with `uv tool install ruff==0.17.6` so `scripts/lint_changed_lines.py` finds `ruff` on PATH. If `uv` itself is missing, `npm run tests` bootstraps it into `.cache/test-tools/`. The linter enforces this for itself: `--fix` refuses to run on a Python older than Ruff's `target-version` and exits with an error, so a wrong interpreter fails loudly instead of writing code it can't import.
- **Commit messages** use Conventional Commits prefixes (`fix:`, `feat:`, `docs:`, `chore:`, `ci:`) and describe the user-visible effect in plain words, e.g. `fix: don't report the printer offline when the connection drops for a moment`.
- **Lint every file you change, in full.** The linter checks whole files the branch touches, so pre-existing findings in a touched file get fixed in the same PR. Don't lint or reformat files the branch doesn't touch; that makes PRs hard to review.
- **Keep `pybambu` free of Home Assistant imports.** Tests live at the repo root, outside `custom_components/`, so collecting them never imports `homeassistant`. Keep it that way.
- **New user-facing strings always go in `translations/en.json`.** Then ask the contributor whether they speak any of the other languages in `translations/` and want to translate the new strings themselves. If they do, add their wording to those locale files exactly as they give it. Any locale left out is filled in later by the auto-translation process, and the parity check only warns, so missing locales don't block the PR. Don't write other locales yourself (machine-translated or not) unless the contributor gave you the text.
- **Add or update tests** for behaviour changes. Printer behaviour differs by model and firmware, so prefer tests driven by a real payload fixture (see `tests/pybambu/*.json`) over hand-built dicts.
- **Don't invent printer fields.** If a change depends on what a printer reports, base it on a real MQTT payload or debug log. If you don't have one, say so in the PR instead of guessing field names or values.
- **Never commit secrets.** Strip serial numbers, access codes, IP addresses and account tokens from fixtures, logs and PR text.

## Pull requests

Fill in every section of [the PR template](.github/pull_request_template.md). In particular:

- **Tested on**: the printer model, firmware and connection the change was actually run against. If it was only tested with unit tests and no real printer, say that plainly.
- **Evidence**: the relevant payload or log excerpt, with identifiers removed.
- **Checklist**: only tick items that were actually done.

If an AI agent wrote a substantial part of the change, say so in "Notes for the reviewer". A human contributor is responsible for reviewing, testing and standing behind every PR they open.
