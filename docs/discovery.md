# Discovery Center and Automatic Opportunity Collection

> **Scope note:** This document describes the post-`v0.2.0` automatic discovery implementation (21 registry sources, `rss_feed` connector, custom-source CRUD, `opportunity_status`, neutral `citizenship`, schema v5). The published `v0.2.0` release at `07de811` shipped with 8 original source definitions and without `rss_feed` or custom-source registration UI/CLI; the newer implementation documented here is separate from that release baseline.

Academiq's Academic Intelligence / Discovery Center collects candidate professors, institutions, programmes, scholarships, funding announcements, research positions, and internships into a provenance-aware staging queue. Operational tables (`scholarships`, `internships`, `positions`, `university_programs`, `professors`) are modified only after explicit human review and approval.

## Interpreting source outcomes separately

Do not treat these distinct stages as interchangeable:

1. **HTTP transport success:** the server returned an HTTP response (e.g., `200 OK`).
2. **Robots/access permission:** `/robots.txt` allowed the fetch (fails closed on disallow, HTTP `403`/`429`, or fetch error).
3. **Format recognition:** response content type and structure matched HTML or valid RSS/Atom XML.
4. **Parser success:** the parser ran without raising errors or rejecting malformed/unsafe input.
5. **Records extracted:** raw candidate items extracted from the page/feed before filtering.
6. **Records accepted after filtering:** items remaining after category, keyword, and degree-track filters.
7. **Candidates staged in SQLite:** rows inserted/updated/unchanged in `discovery_candidates` (bounded by `--limit`).
8. **Verified funding or eligibility:** human-confirmed operational data (never established automatically by discovery).

## What each source provides

### Academic metadata & research-platform sources (8 original definitions)

| Source ID | Connector | Entities | Default | Notes |
|---|---|---|---|---|
| `ror` | `ror` | `university` | enabled | Public ROR API; no key required |
| `openalex_institutions` | `openalex_institutions` | `university` | enabled | Public OpenAlex API; optional `OPENALEX_MAILTO` |
| `openalex_authors` | `openalex_authors` | `professor` | enabled | Public OpenAlex API; topic-aware |
| `openalex_works` | `openalex_works` | `research_output` | enabled | Public OpenAlex API; topic-aware |
| `semantic_scholar` | `semantic_scholar_authors` | `professor` | disabled | Optional; shared pool 429 limits without `SEMANTIC_SCHOLAR_API_KEY` |
| `orcid` | `orcid_search` | `professor` | enabled | Public ORCID expanded search |
| `crossref` | `crossref_works` | `research_output` | enabled | Public Crossref REST API |
| `euraxess` | `euraxess_jobs` | `research_position`, `internship` | enabled | European jobs portal; classifies explicit internships/traineeships conservatively; GET keywords ignored upstream so filtering runs locally |

Note: publication registries, institution APIs, and researcher profiles are not scholarship feeds. They do not emit scholarship or internship candidates.

### Curated official scholarship & internship sources (13 added, all opt-in `enabled = 0`)

All 21 sources in `academiq/discovery/registry.py` consist of **8 original sources** (7 enabled, 1 disabled: `semantic_scholar`) plus **13 newly added curated scholarship/internship sources** (all `enabled = 0`, opt-in), giving **7 enabled / 14 disabled by default**.

Probe outcomes below come from point-in-time read-only checks on `2026-12-29` (not guarantees of ongoing availability). Separate measurements are kept distinct: the initial probe ran `OfficialPageConnector` with `limit=5` (reporting extracted items without DB staging), whereas a separate end-to-end temp-DB canary ran `service.run_source(..., limit=3)` (no persistent run ID recorded).

- `erasmus_mundus_catalogue`: `limit=5` probe extracted 5 link items; separate `limit=3` temp-DB canary staged 3 `programme` rows (`masters`, `undated`). Link titles describe Joint Master programmes without stating "scholarship", so Academiq does not infer scholarship funding from them.
- `inria_internships`: `limit=5` probe extracted 5 link items from `https://jobs.inria.fr/`; separate `limit=3` temp-DB canary staged 3 rows (2 `internship` + 1 `research_position`).
- `radboud_rsp`: `limit=3` temp-DB canary staged 1 `scholarship` row (`masters`, `open`, deadline `2027-01-04`).
- `ntu_grad_scholarships`: Although the URL contains `/rss`, the probes recorded on `2026-12-29` returned HTML (`text/html; charset=utf-8`) rather than a raw RSS document. The source therefore uses the HTML page extractor (`extract_mode = "page"`). Recheck the response format if the endpoint changes.
- `eth_ssrf`: display label is **ETH Zurich Summer Research Fellowship**; the internal persisted source ID remains `eth_ssrf` for database compatibility (unrelated to server-side request forgery).
- `euraxess` probe findings (`2026-12-29`): bare `AcademiqDiscovery/0.2` received HTTP `403`, while the connector's `Mozilla/5.0 (compatible; AcademiqDiscovery/0.2)` UA received HTTP `200`; `GET /jobs/search?keywords=...` was ignored upstream (identical 187,621-byte response and first-5 job IDs as unfiltered search), so topic filtering runs client-side; `page=3` returned a duplicate of `page=0`, triggering the repeated-page early-stop guard intentionally to avoid looping.

| Source ID | Label | Entities | Mode | Probe outcome on 2026-12-29 |
|---|---|---|---|---|
| `erasmus_mundus_catalogue` | EU EACEA Erasmus Mundus | `scholarship`, `programme` | `links` | HTTP 200, robots OK, 5 extracted in `limit=5` probe (emits `programme` for Joint Master links) |
| `secclo_erasmus` | Erasmus Mundus SECCLO | `scholarship`, `programme` | `page` | HTTP 200, robots OK, 1 extracted (`title_hint` used because `<h1>` is a slogan) |
| `goi_ies_ireland` | HEA Ireland (GOI-IES) | `scholarship` | `page` | HTTP 200, robots OK, 1 extracted (single-page summary) |
| `radboud_rsp` | Radboud University (RSP) | `scholarship` | `page` | HTTP 200, robots OK, 1 extracted (single-page summary) |
| `ntu_grad_scholarships` | NTU Singapore Graduate Scholarships | `scholarship` | `page` | HTTP 200, robots OK, `text/html` despite `/rss` path, 1 extracted |
| `eth_ssrf` | ETH Zurich Summer Research Fellowship | `internship` | `page` | HTTP 200, robots OK, 1 extracted (internal ID `eth_ssrf` kept for compatibility) |
| `inria_internships` | Inria Jobs & Internships | `internship`, `research_position` | `links` | HTTP 200, robots OK, 5 extracted in `limit=5` probe (`https://jobs.inria.fr/`) |
| `ista_internships` | ISTA Scientific Internships | `internship` | `page` | HTTP 200, robots OK, 1 extracted (year-round single-page summary) |
| `mpi_inf_internships` | Max Planck CS Internships (incl. MPI-INF) | `internship` | `page` | HTTP 200, robots OK, 1 extracted (`https://www.cis.mpg.de/internships/`; `apply.cis.mpg.de` disallowed by `robots.txt`) |
| `ipcvai_erasmus` | Erasmus Mundus IPCVai | `scholarship`, `programme` | `page` | Blocked by remote `robots.txt` (HTTP 403); never bypassed |
| `epfl_summer` | EPFL Summer@EPFL | `internship` | `page` | Timeout observed on `robots.txt` under 8s `http_fetch` timeout |
| `cern_summer_students` | CERN Summer Student Programme | `internship` | `page` | HTTP 200, robots OK, 0 static records extracted (likely JS-rendered) |
| `dfki_jobs` | DFKI Jobs | `internship`, `research_position` | `links` | HTTP 200, robots OK, 0 static English links matched (likely JS/German portal) |

The 13 curated definitions are **not** 13 continuously confirmed opportunity feeds; 4 remain blocked, timed out, or static-HTML empty and stay disabled.

## Adding custom official pages and RSS/Atom feeds

Use either `/discovery/sources` -> **Add custom official page or RSS/Atom feed**, or the CLI (example flags verified against `academiq discovery add-source --help` and executed against a disposable SQLite database on `2026-12-29`):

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

# Optional: add --db path/to/academiq.sqlite to target a specific workspace DB
# (--url is repeatable; up to 10 URLs are allowed per custom source)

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

## Opportunity status semantics (`opportunity_status`)

Each candidate stores `opportunity_status` (computed by `classify_opportunity_status()` in `academiq/discovery/normalize.py`) with `opportunity_status_reason` and `opportunity_status_evidence` in `relevance_json`:

- `open`: either (a) explicit open-application text (with a valid future deadline `>= today`, `open` wins even if other signals appear; with no dates, only when no future opening date or closed text conflicts), **or** (b) heuristic inference from a valid future deadline (`>= today`, including deadlines more than 120 days away) with no future opening date, no closed-application text, and no upcoming text (unless past deadlines also appear). A distant future deadline alone is never rewritten to `upcoming`.
- `upcoming`: explicit future opening date (`> today`) or text indicating applications are not yet open / will open later (without conflicting open text; when a valid future deadline exists, generic upcoming text only triggers when no past deadlines also appear).
- `expired`: all valid extracted deadlines are strictly `< today` (unless open text appears without closed text), or (when no dates are extracted) source text states applications are closed without conflicting open text.
- `undated`: no valid deadline or open/closed signal found, **or** conflicting signals (future deadline alongside closed text without open text, future opening date alongside open text without a future deadline, past deadline alongside open text without closed text, or open and closed text with no valid deadline).

Note: `open` inferred from a future deadline without explicit "applications open" text is a heuristic assumption of an active cycle; reviewers should verify the actual opening date on the official page before applying.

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

Failed-source backoff (`min(schedule_days, 6 hours)` via `FAILURE_RETRY_SECONDS` in `academiq/discovery/store.py`) is evaluated during subsequent collector or scheduler runs. A source is not retried autonomously unless an appropriate scheduler or repeated collection command is running. Concurrent overlapping runs for the same source are skipped via `BEGIN IMMEDIATE` run locking with a 30-minute stale-run guard.

`academiq serve` always sets `ACADEMIQ_DB_PATH` to the resolved database path (including default `./data/academiq.sqlite`, fixed in `f094f74`).

`academiq discovery scheduler` prints instructions only. Passing `--apply` creates or updates the Windows Task Scheduler task `Academiq-Discovery` on Windows only (on Linux/macOS it prints a message directing you to the printed cron line or systemd snippet).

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
