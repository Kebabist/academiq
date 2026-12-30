# Setup guide

## Requirements

- Python 3.11+
- That's it. No database server, no node_modules, no build step.

## Install

```bash
pip install academiq          # into a venv is fine too
# or isolated:
pipx install academiq
```

Gmail features (optional): `pip install academiq[gmail]`

## First run

```bash
mkdir my-outreach && cd my-outreach
academiq init --demo              # try it with sample data first
academiq serve --no-open          # http://localhost:8000
```

`academiq init` creates:

```
./data/academiq.sqlite    # the entire database (WAL mode)
./profile.toml            # your personalization
```

All commands resolve these from the current directory — run `academiq` from
this folder (or pass `--db` / set `ACADEMIQ_DB_PATH`).

## Real data

```bash
academiq import csrankings                     # everything (~10k rows)
academiq import csrankings --region europe     # or filter
academiq import csrankings --country "South Korea" --country Japan
```

Dataset files are downloaded from the CSRankings GitHub repo and cached in
`~/.cache/academiq/csrankings` (or `$XDG_CACHE_HOME/academiq/csrankings`) for a week (`--refresh` forces re-download).

Rows land in stage `triaged` with status `not_contacted` — ready for the
scoring pass. Re-running the import is idempotent: existing rows get
missing metadata refreshed; scores/statuses are never touched.

## Configure your profile

Edit `profile.toml`. The important parts for outreach:

- `[identity]` — used verbatim in drafted emails
- `[venues]` — which venues count as strong/moderate for *your field*
  (built-in preset: `theory`; ship your own `.toml` and point at it)
- `[self_filter]` — how the Gmail backfill recognizes your own addresses
- `[discovery]` — research `topics`, `tracks` (`["masters", "phd"]`), `target_countries`, optional `contact_email`, and optional `citizenship` (leave empty for neutral checks). See [discovery.md](discovery.md).
- `timezone` — display timezone for every timestamp in the UI

## Scoring pass

See [scoring.md](scoring.md).

## Updating

```bash
pip install --upgrade academiq
academiq migrate        # apply any pending additive migrations (usually a no-op)
```

## Backups

```bash
academiq backup                     # ~/backups/academiq/academiq-<ts>.sqlite.gz
academiq backup --dest /path --keep 30
```

Uses the SQLite backup API — consistent even while the dashboard is running.
