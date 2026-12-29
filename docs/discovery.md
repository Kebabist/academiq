# Discovery Center and Automatic Opportunity Collection

Academiq's Academic Intelligence / Discovery Center collects candidate professors, institutions, programmes, scholarships, funding announcements, research positions, and internships into a provenance-aware staging queue. Nothing is promoted into operational tables without explicit human review.

## What each source provides

### Academic metadata & research-platform sources (existing defaults)

| Source ID | Connector | Entities | Default | Notes |
|---|---|---|---|---|
| `ror` | `ror` | `university` | enabled | Public ROR API; no key required |
| `openalex_institutions` | `openalex_institutions` | `university` | enabled | Public OpenAlex API; optional `OPENALEX_MAILTO` |
| `openalex_authors` | `openalex_authors` | `professor` | enabled | Public OpenAlex API; topic-aware |
| `openalex_works` | `openalex_works` | `research_output` | enabled | Public OpenAlex API; topic-aware |
| `semantic_scholar` | `semantic_scholar_authors` | `professor` | disabled | Shared pool 429 limits; optional `SEMANTIC_SCHOLAR_API_KEY` |
| `orcid` | `orcid_search` | `professor` | enabled | Public ORCID expanded search |
| `crossref` | `crossref_works` | `research_output` | enabled | Public Crossref REST API |
| `euraxess` | `euraxess_jobs` | `research_position`, `internship` | enabled | European jobs portal; classifies explicit internships/traineeships conservatively; GET keywords ignored upstream so filtering runs locally |

Note: publication registries, institution APIs, and researcher profiles are not scholarship feeds. They do not emit scholarship or internship candidates.

### Curated official scholarship & internship sources (opt-in, `enabled = 0`)

All 21 sources in `academiq/discovery/registry.py` consist of **8 original sources** (7 enabled, 1 disabled: `semantic_scholar`) plus **13 newly added curated scholarship/internship sources** (all `enabled = 0`, opt-in), giving **7 enabled / 14 disabled by default**. Live HTTP + `robots.txt` probe date: `2026-12-29`.

Note: `erasmus_mundus_catalogue` emits `programme` entries when link titles describe Joint Master programmes without stating "scholarship"; Academiq does not infer a scholarship solely from a programme page title.

`euraxess` live findings (`2026-12-29`): bare `AcademiqDiscovery/0.2` receives HTTP 403, while the connector's `Mozilla/5.0 (compatible; AcademiqDiscovery/0.2)` UA receives HTTP 200; `GET /jobs/search?keywords=...` is ignored upstream (identical 187,621-byte response and job IDs as unfiltered search), so topic filtering runs client-side; `page=3` returned a duplicate of `page=0`, triggering the repeated-page early-stop guard intentionally to avoid looping.

| Source ID | Entities | Mode | Status on 2026-12-29 |
|---|---|---|---|
| `erasmus_mundus_catalogue` | `scholarship`, `programme` | `links` | Verified (HTTP 200, robots allowed, 5 sample items extracted) |
| `secclo_erasmus` | `scholarship`, `programme` | `page` | Verified (HTTP 200, robots allowed, single-page programme summary) |
| `goi_ies_ireland` | `scholarship` | `page` | Verified (HTTP 200, robots allowed, single-page summary) |
| `radboud_rsp` | `scholarship` | `page` | Verified (HTTP 200, robots allowed, single-page summary) |
| `ntu_grad_scholarships` | `scholarship` | `page` | Verified (HTTP 200, robots allowed, single-page summary; updated to `/admissions/graduate/financialmatters/scholarships/rss`) |
| `eth_ssrf` | `internship` | `page` | Verified (HTTP 200, robots allowed, single-page summary) |
| `inria_internships` | `internship`, `research_position` | `links` | Verified (HTTP 200, robots allowed, 5 sample items extracted; updated to `https://jobs.inria.fr/`) |
| `ista_internships` | `internship` | `page` | Verified (HTTP 200, robots allowed, single-page summary) |
| `mpi_inf_internships` | `internship` | `page` | Verified (HTTP 200, robots allowed, single-page summary at `https://www.cis.mpg.de/internships/`; `apply.cis.mpg.de` disallows automated crawling) |
| `ipcvai_erasmus` | `scholarship`, `programme` | `page` | Blocked by remote `robots.txt` (HTTP 403); never bypassed |
| `epfl_summer` | `internship` | `page` | Timeout observed on `robots.txt` during 2026-12-29 probe |
| `cern_summer_students` | `internship` | `page` | HTTP 200, 0 static records extracted (likely JS-rendered) |
| `dfki_jobs` | `internship`, `research_position` | `links` | HTTP 200, 0 static English links matched (likely JS/German portal) |

## Adding custom official pages and RSS/Atom feeds

Use either `/discovery/sources` -> **Add custom official page or RSS/Atom feed**, or the CLI:

```bash
# Add an RSS or Atom feed (defaults to disabled unless --enable is passed)
academiq discovery add-source \
  --id my-lab-feed \
  --name "Example Lab Opportunities" \
  --url https://example.edu/opportunities.rss \
  --connector rss_feed \
  --entities scholarship,internship \
  --allowed-hosts example.edu,apply.example.edu \
  --country Germany \
  --schedule-days 7 \
  --keywords "machine learning,master,phd" \
  --official \
  --enable

# List sources with next due time, categories, and health
academiq discovery sources
academiq discovery sources --json

# Remove a custom source (built-in registry sources cannot be deleted; disable them instead)
academiq discovery remove-source my-lab-feed
```

## Profile-aware matching and neutral eligibility

Configure `[discovery]` in `profile.toml`:

```toml
[discovery]
topics = ["machine learning", "computer vision"]
tracks = ["masters", "phd"]
target_countries = ["Germany", "Switzerland"]
contact_email = ""
citizenship = ""   # optional; leave empty for nationality-neutral checks
```

- When `citizenship` is empty, Academiq never assumes any nationality. It distinguishes explicit open-to-all statements, explicit restrictions on other groups, and unknown eligibility.
- Missing profile fields and uncertain source fields are surfaced directly on each candidate page (`why_matched`, `uncertain_criteria`, `missing_profile_fields`).
- A heuristic relevance score is never treated as proof of eligibility.

## Opportunity status semantics

Each candidate records an evidence-based `opportunity_status`:

- `open`: source states applications are open, or a valid future deadline supports an active application cycle with no contrary future-opening signal (including deadlines more than 120 days away).
- `upcoming`: credible evidence indicates applications have not opened yet (for example, an explicit future opening date or statement that applications will open later).
- `expired`: all valid extracted deadlines have passed with no credible evidence of a later active cycle.
- `undated`: insufficient trustworthy information or conflicting open/closed signals.

On `/discovery/queue`, selecting **Active (excl. expired)** hides `expired` opportunities while keeping `undated` records visible for review.

## Deduplication, provenance, and review

- Candidates deduplicate across sources by canonical URL (scheme/host normalized, tracking query parameters such as `utm_*`, `fbclid`, `gclid` stripped), provider ID, and normalized `(name, organization/university)`.
- Cross-source matches merge `provenance_sources` with official and higher-confidence records ordered first so weaker duplicates do not erase authoritative sources.
- Re-running a collector is idempotent: `first_seen_at` stays preserved, `last_seen_at` updates, reviewer-edited `degree_track` and verified claims stay intact, and deadline changes append an unverified `deadline_change` claim plus `deadline_history`.
- Approving a scholarship keeps `verification_status='unverified'`, `eligibility_status='unknown'`, and places funding signals only in `funding_summary` (never into verified structured funding rows).
- Approving an internship creates a `DISC-INT-*` record with `verification_status='unverified'`.

## Recurring scheduling

Network collection never runs automatically on dashboard startup or ordinary page loads. Trigger collection explicitly or schedule `discovery run --due`:

```bash
# Run due enabled sources once
academiq discovery run --due
academiq discovery schedule --run-once

# Local bounded loop (e.g., every hour, 24 passes)
academiq discovery schedule --interval 3600 --iterations 24

# Print Windows Task Scheduler, cron, and systemd user timer setup
academiq discovery scheduler --interval 360
```

Failed sources retry on a bounded backoff (6 hours, or `schedule_days` if shorter). Concurrent overlapping runs for the same source are skipped via `BEGIN IMMEDIATE` run locking with a 30-minute stale-run guard.

`academiq serve` always sets `ACADEMIQ_DB_PATH` to the resolved database path (including default `./data/academiq.sqlite`, fixed in `f094f74`).

`academiq discovery scheduler` prints instructions only unless `--apply` is passed explicitly on Windows.

## Security and source safeguards

- Only public `http`/`https` URLs are allowed; localhost, private/link-local/reserved IPs, non-canonical numeric hosts, and credentials in URLs are blocked.
- DNS resolution is validated and socket connections pin to a validated public IP.
- `allowed_hosts` restricts fetches and redirects per source.
- `official_page` and `rss_feed` check `/robots.txt` via the same SSRF-safe fetcher and fail closed on disallow, HTTP 403/429, or fetch errors.
- XML feeds reject `<!DOCTYPE` and `<!ENTITY` declarations (including NUL-obfuscated variants) before parsing and cap response size at 2 MB.
- Gzip decompression is strictly bounded and `Retry-After` waits are capped.

## Troubleshooting

- `disallowed by robots.txt` or `blocked: robots.txt returned HTTP 403`: the target site disallows automated access. Leave the source disabled and review it manually.
- `host '...' is outside allowed_hosts`: add the verified institutional redirect hostname to the source's `allowed_hosts` only if it belongs to the same institution/portal.
- `0` candidates from an official HTML page: verify whether the page is JS-rendered or uses non-English keywords; for a single-programme page, configure `extract_mode = "page"`.
