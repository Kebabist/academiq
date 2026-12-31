# Academiq

Local-first workspace for graduate and PhD outreach, academic discovery, scholarship funding, internships, and application deadlines.

[![CI](https://github.com/Kebabist/academiq/actions/workflows/ci.yml/badge.svg)](https://github.com/Kebabist/academiq/actions/workflows/ci.yml)
![Python 3.11 | 3.12](https://img.shields.io/badge/python-3.11%20%7C%203.12-3776AB?logo=python&logoColor=white)
![SQLite WAL](https://img.shields.io/badge/storage-SQLite%20WAL-003B57?logo=sqlite&logoColor=white)
[![Ruff](https://img.shields.io/badge/lint-ruff-261230?logo=ruff&logoColor=white)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-144e48.svg)](LICENSE)
![Version 0.2.0](https://img.shields.io/badge/version-0.2.0-144e48)

[Quick start](#quick-start) · [Screenshots](#screenshots) · [Features](#features) · [CLI reference](#cli-reference) · [Configuration](#configuration) · [Release notes](#release-notes) · [Documentation](#documentation) · [Credits](#credits-and-upstream)

![Academiq Overview dashboard showing synthetic demo data in UTC](docs/screenshots/home.png)

Academiq keeps your graduate application pipeline in one SQLite file on your computer. It imports faculty lists from CSRankings, tracks scholarships, funding, internships, and deadlines in operational tables, stores evidence-backed fit scores, drafts outreach emails in Gmail without sending them automatically, and stages discovery candidates in a review queue before promotion.

Your database stays local. Network requests run only when you invoke them (or enable an OS scheduler): CSRankings import, DBLP publication lookups, Gmail OAuth (optional), and the discovery connectors you enable (`api.ror.org`, `api.openalex.org`, `pub.orcid.org`, `api.crossref.org`, `api.semanticscholar.org`, `euraxess.ec.europa.eu`, plus any curated or custom official URLs/feeds you enable or register).

Note: The public `v0.2.0` release (`07de811`) shipped with 8 original source definitions and without `rss_feed` or custom-source registration. The expanded 21-source discovery implementation described below postdates `v0.2.0` and is separate from that published release baseline.

Academiq is the product name: the Python package is `academiq`, the CLI command is `academiq`, and the default SQLite database is `academiq.sqlite`.

## Quick start

Requires Python 3.11 or 3.12.

```bash
git clone https://github.com/Kebabist/academiq.git
cd academiq
python -m pip install -e .

mkdir my-outreach && cd my-outreach
academiq init --demo
academiq serve
```

Open `http://127.0.0.1:8000` to explore the workspace with synthetic demo data (`Ada Lovelace`, `Alan Turing`, and fictional universities).

When you are ready to work with real data, create a separate folder and import faculty filtered by country or region:

```bash
academiq init
academiq import csrankings --country Germany --country Switzerland
# Or filter by region:
academiq import csrankings --region europe
```

Edit `profile.toml` in your workspace directory to set your display timezone, research interests, venue tiers, and discovery topics, then follow [docs/scoring.md](docs/scoring.md) for the scoring workflow.

## Screenshots

All screenshots use synthetic demo data rendered in `UTC (+00:00)`.

| Professors | Professor detail |
|---|---|
| ![Filterable professors table](docs/screenshots/professors.png) | ![Professor detail with evidence, papers, and status history](docs/screenshots/professor_detail.png) |
| **Shortlist** | **Deadlines** |
| ![High-fit uncontacted shortlist](docs/screenshots/shortlist.png) | ![Upcoming program and scholarship deadlines](docs/screenshots/deadlines.png) |
| **Universities** | **Overview** |
| ![Institutions grouped with outreach progress](docs/screenshots/universities.png) | ![Overview with follow-ups and upcoming dates](docs/screenshots/home.png) |

## Features

- **Faculty import and scoring:** pull CS faculty from CSRankings with country and region filters, generate DBLP publication digests with `academiq digest`, and store validated scoring judgments that require sourced evidence quotes via `academiq apply`.
- **Academic Intelligence / Discovery Center (post-`v0.2.0` discovery implementation):** separates three source groups in a 21-source registry (7 enabled, 14 disabled by default):
  - **Academic metadata APIs (original):** OpenAlex, ROR, ORCID, Crossref, and optional Semantic Scholar (`enabled=0`). These emit institutions, professors, and research outputs, not scholarships or internships.
  - **European research jobs portal (original):** EURAXESS (`enabled=1`), returning research positions and conservatively classified internships; upstream ignores `GET keywords=`, so topic filtering runs locally.
  - **Curated opt-in scholarship/internship pages and custom sources (added after `v0.2.0`):** 13 curated official pages (all `enabled=0` by default; 4 externally blocked, timed out, or static-HTML empty as of `2026-12-29`), plus user-added custom `official_page` and SSRF/XXE-safe `rss_feed` sources registered via the UI or CLI with `allowed_hosts` and `robots.txt` checks.
  - All discovered records stay staged and unverified until a human approves or merges them. See [docs/discovery.md](docs/discovery.md) for exact source coverage, limitations, and status definitions.
- **Scholarships and funding tracker:** track tuition-only vs. stipend funding components, separate required documents from completion status, manage timezone-aware deadlines, link supervisors, and import or export CSV, JSON, XLSX, and Markdown snapshots.
- **Internships and applications:** manage research internships, application stages, university tier boards, world map country views, hidden-country filters, and overdue follow-ups.
- **Human-in-the-loop outreach:** queue paper fetches and email drafts per professor. Drafts save to Gmail Drafts and nothing sends automatically. Optional Gmail scanning classifies incoming replies and queues suggestions for manual confirmation.
- **Local-first workspace UI:** FastAPI, Jinja2, HTMX, Alpine.js, and locally compiled Tailwind CSS (no CDN build warnings), with desktop sidebar navigation, collapsible mobile menu, global search, and a light/dark theme toggle.
- **Configurable display timezone:** all dashboard timestamps read `timezone` from `profile.toml` and fall back to `UTC` if missing, blank, malformed, or invalid.
- **Encrypted backups and safe migrations:** consistent SQLite backup API snapshots, `academiq restore` with integrity checks and pre-restore safety copies, optional GPG symmetric encryption (`ACADEMIQ_BACKUP_PASSPHRASE`), and additive schema migrations with automatic pre-migration backups.

## CLI reference

| Command | Purpose |
|---|---|
| `academiq init [--demo] [--force] [--db PATH]` | Create `./data/academiq.sqlite` (or `--db`) and starter `profile.toml` |
| `academiq demo [--reset [--yes]]` | Seed synthetic demo data, or wipe demo data (non-demo DB requires `--yes`) |
| `academiq import csrankings [--country ...] [--region ...] [--limit N] [--refresh]` | Import CS faculty from CSRankings and cache locally |
| `academiq serve [--host 127.0.0.1] [--port 8000] [--no-open]` | Start the local dashboard |
| `academiq digest <ids...> [--out DIR]` | Fetch DBLP publication digests for scoring |
| `academiq apply <judgment.json>` | Validate and save an evidence-backed scoring judgment |
| `academiq worker tasks [--batch-size N] [--status]` | Process queued paper-fetch and draft-email tasks |
| `academiq worker gmail-scan [--dry-run] [--status]` | Classify Gmail replies into the confirmation queue, or show scan status |
| `academiq setup-gmail [--client-secret FILE]` | Run one-time Gmail OAuth setup |
| `academiq discovery run [--source ID] [--track masters\|phd\|both] [--due] [--limit N]` | Collect discovery candidates into the staging queue |
| `academiq discovery [status]` / `sources [--json]` | Show collector health, next due time, categories, and run history |
| `academiq discovery add-source` / `remove-source` | Register or remove custom `official_page` or `rss_feed` sources |
| `academiq discovery review [--status ...] [--track ...] [--candidate ID] [--action ...]` | Inspect or resolve queued candidates |
| `academiq discovery schedule [--run-once]` / `scheduler` | Run due collectors once/in a loop, or print setup (Windows `--apply` installs Task Scheduler) |
| `academiq scholarships import` / `export` | Import research files idempotently or export CSV/JSON/XLSX/Markdown |
| `academiq audit` | Run a read-only database quality report |
| `academiq migrate [--no-backup]` | Apply pending additive database migrations |
| `academiq backup [--dest DIR] [--keep N] [--encrypt]` | Create a gzipped (optionally GPG-encrypted) SQLite snapshot |
| `academiq restore <backup> [--force]` | Verify and restore a gzipped or `.gpg` backup |
| `academiq build-css` | Rebuild committed Tailwind CSS via `scripts/build_tailwind.sh` |

Most database commands also accept `--db <path>` or read `ACADEMIQ_DB_PATH`.

## Configuration

Personal settings live in `profile.toml`, never in source code. Copy and edit the starter file created by `academiq init` (full template in [academiq/profiles/example.toml](academiq/profiles/example.toml)):

```toml
timezone = "UTC"            # e.g. "America/New_York", "Europe/Berlin", "Asia/Tokyo"

[identity]
name = ""
email = ""
bio = ""
interests_short = ""
signature = ""

[self_filter]
domains = []
name_tokens = []
skip_subject_patterns = []

[gmail]
token_path = ""             # default: ~/.config/academiq/google_token.json

[venues]
preset = "theory"           # built-in preset or path to your own .toml file
strong = []
moderate = []
lower = []

[outreach]
follow_up_days = 21
min_score_shortlist = 7

[discovery]
topics = []
tracks = ["masters", "phd"]
target_countries = []
contact_email = ""          # optional polite-pool address for OpenAlex/Crossref
citizenship = ""            # optional; leave empty for nationality-neutral eligibility checks
```

Environment variables:

| Variable | Purpose |
|---|---|
| `ACADEMIQ_DB_PATH` | Override the active SQLite database path |
| `ACADEMIQ_PROFILE` | Override the `profile.toml` path |
| `ACADEMIQ_BACKUP_PASSPHRASE` | Passphrase for `academiq backup --encrypt` and `.gpg` restores (passed via stdin, not argv) |
| `ACADEMIQ_BROWSER_PATH` | Explicit Chrome or Chromium executable path for browser tests |
| `ACADEMIQ_LIVE_SMOKE` | Set to `1` to opt in to live provider smoke tests |
| `OPENALEX_MAILTO` | Optional polite-pool email for OpenAlex (and fallback for Crossref) |
| `CROSSREF_MAILTO` | Optional polite-pool email for Crossref REST API |
| `SEMANTIC_SCHOLAR_API_KEY` | Optional API key enabling Semantic Scholar topic-to-paper-to-author discovery |
| `XDG_CONFIG_HOME` | Override base directory for `~/.config/academiq` (e.g. default Gmail token path) |
| `XDG_CACHE_HOME` | Override base directory for `~/.cache/academiq/csrankings` dataset cache |
| `ACADEMIQ_PROJECT_ROOT` | Primary root override for locating `research/scholarships-2027` on import |
| `PROJECT_ROOT` | Fallback root override for locating `research/scholarships-2027` on import |
| `ACADEMIQ_WORKSPACE` | Workspace root override for locating scholarship import sources |

## Security and privacy model

- **Localhost-only by default:** `academiq serve` binds to `127.0.0.1`, warns on non-loopback `--host`, and enforces loopback `Host` validation, client IP checks, defensive response headers (including CSP), and same-origin CSRF checks on state-changing requests.
- **No built-in authentication:** do not expose the dashboard directly to the public internet. Use loopback binding plus an SSH tunnel or authenticated reverse proxy if remote access is needed.
- **Least-privilege Gmail OAuth:** requests `gmail.readonly` and `gmail.compose` only. Reply classifications always stop at a human confirmation queue before changing professor statuses.
- **Encrypted backups:** `academiq backup --encrypt` writes intermediate plaintext only inside a locked private temp directory, invokes GPG with `--passphrase-fd 0`, cleans up temporary files in `finally`, and removes partial ciphertext on failure.
- **Repository hygiene:** `.gitignore` excludes `data/`, `profile.toml`, `*.sqlite*`, `*.gpg`, `.env*`, `*token*`, `.config/`, `backups/`, and `exports/`.

## Development and testing

```bash
python -m unittest discover -s tests -v
ruff check .
python -m compileall -q academiq tests
bash scripts/build_tailwind.sh
```

CI runs on every push and pull request across Python 3.11 and 3.12, including headless Chromium discovery tests, pinned Ruff (`ruff==0.17.8`), and Tailwind CSS reproducibility verification (`.github/workflows/ci.yml`). Remote CI has not been executed for local uncommitted or unpushed revisions. See [docs/testing.md](docs/testing.md) for exact commands, skips, live-smoke behavior, and verification chronology.

## Release notes

### v0.2.0 (2026-12-28): Initial public release

First clean public release of Academiq, built on the `sahroush/profdash` v0.2.0 foundation with unified `academiq` naming (`academiq` package, `academiq` CLI, `academiq.sqlite` default DB, `ACADEMIQ_*` environment variables, and `~/.config/academiq` / `~/.cache/academiq` paths).

**Added**
- Academic Intelligence / Discovery Center with OpenAlex, ROR, ORCID, Crossref, Semantic Scholar, EURAXESS, and official university page connectors, separate `masters` and `phd` degree-track handling, identity matching, provenance tracking, bulk review queue, and OS scheduler helpers.
- Structured scholarships and funding tracker (tuition vs. stipend components, document requirement vs. completion tracking, timezone-aware deadlines, supervisor links, and idempotent CSV/JSON/XLSX/Markdown import and export).
- Dedicated research internships tracker, university tier board, world map country views, and global search.
- Read-only database preflight diagnostic (`scripts/db_preflight.py`) with missing canonical column detection and legacy extension reporting.
- Real-browser Chromium regression suite (`tests/test_browser_discovery.py`), privacy regression suite (`tests/test_privacy_remediation.py`), and pinned Ruff plus Tailwind reproducibility CI checks.

**Security and privacy**
- Centralized, thread-safe display timezone handling backed by `profile.toml`, defaulting and falling back safely to `UTC`.
- Neutralized hardcoded nationality-specific UI labels while preserving underlying eligibility enum keys and dataset import logic.
- Hardened SQLite backups and restores with atomic replacement, integrity checks, pre-restore safety copies, optional GPG symmetric encryption, and stale temp-directory cleanup.
- Same-origin POST guard and localhost-only request guard in the dashboard, plus bounded HTTP decompression, SSRF protections, and strict URL sanitization across connectors and templates.
- Removed unreferenced legacy standalone Gmail scripts from the public release snapshot, redacted local filesystem paths in audit artifacts, and regenerated all six documentation screenshots from synthetic demo data in `UTC (+00:00)`.

**Verified at release (`v0.2.0` public baseline, `07de811`, historical)**
- Python 3.11 and Python 3.12 test suites: 297 tests discovered, 284 passed, 13 skipped (11 opt-in live tests and 2 Windows symlink OS-policy tests), 0 failures, 0 errors.
- Ruff linting and Tailwind CSS reproducibility passed locally and in GitHub Actions CI.
- Gitleaks v8.30.1 reported 0 leaks across both repository history and tracked files.

Note: Verification results for the post-`v0.2.0` automatic scholarship/internship discovery implementation are tracked separately in [docs/testing.md](docs/testing.md) and are not part of the `v0.2.0` (`07de811`) release baseline above.

## Documentation

- [docs/discovery.md](docs/discovery.md): automatic scholarship & internship discovery, custom feeds, scheduling, and safeguards
- [docs/setup.md](docs/setup.md): installation and first workspace setup
- [docs/scoring.md](docs/scoring.md): DBLP digest generation and AI-assisted scoring prompts
- [docs/gmail.md](docs/gmail.md): optional Gmail OAuth and reply scanning setup
- [docs/self-hosting.md](docs/self-hosting.md): persistent systemd/cron operation and security caveats
- [docs/testing.md](docs/testing.md): running unit, browser, and live smoke tests

## Credits and upstream

Academiq is built on and extends [**sahroush/profdash**](https://github.com/sahroush/profdash): *Self-hosted professor outreach tracker for prospective CS grad students: CSRankings import, AI-assisted scoring, Gmail reply scanning, local-first dashboard.*

Data sources:
- Faculty directory: [CSRankings](https://github.com/emeryberger/CSrankings) (MIT license)
- Publication metadata: [DBLP](https://dblp.org) ([CC0](https://dblp.org/legal.html) / dblp.org terms)

## License

MIT. See [LICENSE](LICENSE). Upstream copyright and attribution are preserved.
