# Academiq

**A self-hosted professor outreach, applications, scholarships, and academic discovery workspace for prospective CS grad students.**

Academiq is the product name. The Python package is `academiq`, the CLI command is `academiq`, and the default SQLite database file is `academiq.sqlite`.

Import the CS faculty landscape, discover new programmes, professors, scholarships, and internships from public academic APIs, score fit against *your* research interests with an AI agent you control, track every email you send, and let Gmail reply-classification surface the responses that matter — all in a fast local dashboard. Your database stays on your machine. Network calls happen only when you run them: AI/scoring providers you configure, DBLP, Gmail (read-only + compose OAuth), and the academic discovery connectors you enable, which send their public lookup queries to `api.ror.org`, `api.openalex.org`, `pub.orcid.org`, `api.crossref.org`, `api.semanticscholar.org`, and `euraxess.ec.europa.eu` (plus any official university URLs you configure).

![Mission Control](docs/screenshots/home.png)

## Why

Applying to CS grad programs means tracking dozens (often hundreds) of professors, programmes, scholarships, internships, and deadlines. Spreadsheets collapse fast. Academiq is a single local pipeline:

1. **Import** ~10k active CS faculty from [CSRankings](https://csrankings.org) (name, university, country, homepage, Scholar, ORCID) — filtered to whatever countries you care about.
2. **Discover** additional professors, institutions, scholarships, and internships through the Academic Intelligence / Discovery Center, with provenance and human review before anything enters your main tables.
3. **Score** the backlog with an AI coding agent (Claude Code, Codex, ...) driven by a prompt pack this repo ships: the agent fetches each professor's DBLP publication digest, judges research fit against your profile, and writes **evidence-backed** judgments into SQLite. Nothing is invented — every claim quotes a real fetched source.
4. **Outreach**: one-click paper-fetching and email-drafting per professor (drafts land in your Gmail Drafts folder — nothing is ever sent automatically).
5. **Track replies & funding**: a Gmail scanner classifies incoming replies (interested / no-funding / template / rejected / ...) with confidence levels and queues them for **your confirmation**, while dedicated views track applications, scholarships, internships, and deadlines.

## What Academiq adds over original profdash

Academiq grew out of the original `profdash` v0.2.0 tracker and adds:

- **Scholarships & funding tracker** — structured scholarship records with funding components (tuition vs. stipend semantics), required document checklists separated from completion state, timezone-aware deadlines, professor-scholarship links, and CSV/JSON/XLSX import & export.
- **Internships tracker** — dedicated tracking for research internships, eligibility, compensation, deadlines, and application status.
- **Academic Intelligence / Discovery Center** — multi-source collectors for OpenAlex, ROR, ORCID, Crossref, Semantic Scholar, EURAXESS, and official university pages, with identity matching, provenance tracking, a human-in-the-loop review queue (including bulk approve/reject/defer), configurable research topics in `profile.toml [discovery]`, an in-app digest banner, and scheduler setup instructions (`academiq discovery scheduler`).
- **Research workspace shell & responsive UI** — redesigned desktop sidebar, collapsible mobile navigation, global search, accessible form labels, light/dark theme toggle, and locally compiled Tailwind CSS (no CDN warning) with CI drift checking.
- **Hardened backups, restore & security** — consistent SQLite backup snapshots, `academiq restore`, optional GPG symmetric encryption (`ACADEMIQ_BACKUP_PASSPHRASE`) with stdin passphrase handling, plaintext kept out of the destination directory, stale temp-directory cleanup, and origin/localhost guard hardening across routes and workers.
- **Expanded verification & CI** — automated Python 3.11 & 3.12 test suites, real-browser Chromium discovery tests (`tests/test_browser_discovery.py`), audit-remediation regression tests (`tests/test_remediation.py`), live provider smoke tests (`ACADEMIQ_LIVE_SMOKE=1`), pinned Ruff linting, and Tailwind CSS reproducibility checks.
- **Unified `academiq` naming** — package (`academiq`), CLI (`academiq`), default SQLite database (`data/academiq.sqlite`), environment variables (`ACADEMIQ_*`), config/cache paths (`~/.config/academiq`, `~/.cache/academiq`), and backup filenames (`academiq-*.sqlite.gz`).

## Screenshots

| | |
|---|---|
| ![Professors table](docs/screenshots/professors.png) | ![Professor detail](docs/screenshots/professor_detail.png) |
| **Filterable, sortable table with bulk actions** | **Scores, evidence, papers, drafts per professor** |

## Quickstart

```bash
pip install academiq            # or: pipx install academiq

mkdir my-outreach && cd my-outreach
academiq init --demo                # database + starter profile + sample data
academiq serve                      # → http://localhost:8000
```

Explore the demo, then get real data:

```bash
academiq import csrankings --country Germany --country Switzerland
# or everything: academiq import csrankings        (≈30k rows, cached locally)
```

Then edit `profile.toml` (your name, bio, research interests, timezone, venue tiers, discovery topics) and start scoring — see [docs/scoring.md](docs/scoring.md).

## What's in the box

| Command | What it does |
|---|---|
| `academiq init [--demo]` | Create `./data/academiq.sqlite` + `profile.toml` in this directory |
| `academiq import csrankings` | Pull faculty from CSRankings (GitHub), map affiliations → countries |
| `academiq serve` | Run the dashboard (FastAPI + HTMX, no build step) |
| `academiq digest <ids...>` | Fetch DBLP publication digests for scoring |
| `academiq apply judgment.json` | Apply one AI/human scoring judgment (validated, evidence-required) |
| `academiq worker tasks` | Process the paper-fetch / email-draft queue |
| `academiq worker gmail-scan` | Scan Gmail replies → confirmation queue |
| `academiq setup-gmail` | One-time OAuth flow for the Gmail features |
| `academiq discovery ...` | Run, review, check status, and schedule Academic Intelligence collectors |
| `academiq scholarships ...` | Import or export scholarships & funding data |
| `academiq audit` / `academiq backup` / `academiq restore` / `academiq build-css` | Data-quality report / consistent snapshot backups / restore a backup / rebuild Tailwind CSS |

## The dashboard

- **Mission control** — stats, pending confirmations, overdue follow-ups, deadlines
- **Professors** — sortable/filterable table, bulk status updates, stage tracking (`triaged` → `deep_reviewed`)
- **Professor detail** — scores with evidence quotes, fetched papers, email drafts, status history
- **Universities / Deadlines / Positions** — program intel grouped the way you decide
- **Scholarships / Internships / Scholarship links** — funding, requirements, documents, and linked supervisors
- **Discovery Center** — source health, run history, and human review queue for new candidates
- **Follow-ups** — contacted-but-silent past your threshold (default 21 days)
- **Confirmations** — human-in-the-loop queue for Gmail-detected replies
- **Activity** — full feed of background worker runs

The dashboard uses the Research workspace shell: a sidebar on desktop, a collapsible navigation menu on phone, a global search box, and a light/dark theme toggle.

Dark mode by default. Server-rendered Jinja2 + HTMX + Alpine.js + Tailwind (compiled CSS committed; rebuild with `scripts/build_tailwind.sh`). Single SQLite file, WAL mode.

## Configuration: `profile.toml`

Everything personal lives here — never in code:

```toml
timezone = "Europe/Berlin"

[identity]
name = "Jane Smith"
bio = "I am a CS masters student at ... with research interests in ..."
interests_short = "verification and formal methods"
signature = "Jane Smith | MSc CS, Some University"

[self_filter]                  # so the Gmail backfill ignores your own mail
domains = ["myuni.edu"]
name_tokens = ["jsmith42"]
skip_subject_patterns = ['homework|exam|tuition']

[venues]                       # paper relevance + scoring digests
preset = "theory"              # built-in; or point at your own .toml
strong = []                    # extra venues beyond the preset

[outreach]
follow_up_days = 21
min_score_shortlist = 7

[discovery]
topics = ["formal verification", "machine learning"]
```

## Scoring with an AI agent

The scoring pass is deliberately tool-agnostic. You (or your coding agent) run:

```bash
academiq digest <professor-id>          # → compact publication digest
# ...agent judges fit against your profile...
academiq apply judgment.json            # validated write, ≥2 sourced evidence rows required
```

[docs/scoring.md](docs/scoring.md) contains a ready-to-paste prompt pack for Claude Code / Codex / any agent, including the calibration guidance and the safety rules (never invent papers, never score without evidence, unreachable source ⇒ leave unscored).

## Gmail integration (optional)

```bash
pip install academiq[gmail]
academiq setup-gmail --client-secret ~/client_secret.json
academiq worker gmail-scan --dry-run
```

Uses read-only + compose scopes. The scanner **suggests** reply classifications into a confirmation queue; you approve or reject each one in the dashboard. Full setup: [docs/gmail.md](docs/gmail.md).

## Self-hosting

The server binds to `127.0.0.1` by default. For LAN access, systemd units and cron schedules, see [docs/self-hosting.md](docs/self-hosting.md). **Note: the dashboard has no authentication** — it's designed for localhost/personal LAN use; don't expose it to the internet.

## Testing

Run `python -m unittest discover -s tests -v`, `ruff check .` and `python -m compileall -q academiq tests`. Browser tests need Chrome or Chromium; see [docs/testing.md](docs/testing.md) for the browser install step and how CI runs the suite on every commit.

## Data & provenance

- Faculty data: [CSRankings](https://github.com/emeryberger/CSrankings) (MIT license), cached under `~/.cache/academiq/`
- Publications: [DBLP](https://dblp.org) search API (mirrors + case-form retries built in)
- Everything else is your SQLite file — back it up with `academiq backup`, restore with `academiq restore`

## Status

v0.2 — applications tracker, university tier board, world map with country pages, view-level country filters, Gmail applications labeler, scholarships & internships tracker, Academic Intelligence / Discovery Center, Research workspace shell, and full `academiq` package/CLI rename. Built on the original `profdash` v0.1/v0.2 foundation. Expect rough edges; [issues](../../issues) welcome.

## License

MIT — see [LICENSE](LICENSE). CSRankings data is MIT-licensed by its maintainers; DBLP data is licensed under [CC0](https://dblp.org/legal.html) / in accordance with dblp.org terms.
