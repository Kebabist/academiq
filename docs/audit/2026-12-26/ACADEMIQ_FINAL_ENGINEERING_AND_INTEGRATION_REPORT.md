# Academiq — Final Engineering and Integration Report (Phases 1–3.2)

**Date:** 2026-12-26  
**Branch:** `fix/discovery-tracks-and-apis` (base `c71497f` + PR #5 merge `ad29634` -> target `main` @ `e653eac`)  
**Scope:** Sanitized engineering summary consolidating Phases 1, 2, 3, 3.1, and 3.2 (Gate A). Unredacted intermediate reports are retained strictly in a private external archive outside the repository.

---

## 1. Major Improvements Integrated

### Phase 1 — Discovery Tracks, Connectors, Backup & UI Foundations
- Added MSc/PhD discovery track classification and filtering (`masters`, `phd`, `both`, `unknown`) with explicit entity-type guards and reviewer-edit preservation.
- Hardened discovery HTTP transport (decompression bounds, retry/timeout handling, error reporting), connector contracts (`openalex`, `orcid`, `ror`, `crossref`, `euraxess`, `semantic_scholar`), and backup/restore safety.
- Fixed CSRankings import handling, scholarship export performance, search/sorting consistency, and browser-tested dashboard templates.
- Updated `pyproject.toml` package data to include `dashboard/static/vendor/*`.

### Phase 2 — Correctness, Security, Concurrency & Recovery
- **Database connection lifecycle:** `_ManagedConnection` auto-close preserving commit/rollback semantics without prematurely closing externally owned connections.
- **Security & URL/HTML safety:** Centralized `safe_href` and `safe_mailto` filters, template XSS fixes (`_application_tbody.html`, `_base.html`, `map.html`, `professors.html`, `_row.html`, `_table_content.html`, plus `home.html`, `professor_detail.html`, `_confirmations_list.html`, `_shortlist_table.html`, `follow_ups.html`, `university_detail.html`), and `quote(slug)` redirects.
- **Aggregation & ranking correctness:** Fixed `get_pipeline_stats()` empty-dataset NULLs, `get_stats()` `NULL`/empty/whitespace status classification and `unknown` bucket accumulation, distinct hard-exclusion and pending-task counts, `get_tier_board()` key accumulation, deterministic tie-breaking, `_escape_like` escaping, and unified `days_left` calculation.
- **Transactions, recovery & idempotency:** `BEGIN IMMEDIATE` optimistic concurrency in `scholarships_db.py`, worker atomicity and `reap_stale_tasks`, `manually_edited` and cross-day idempotency, ETag/fingerprint deferral, Windows Task Scheduler UTF-16 XML handling, and indexed `build_dedup_index()` duplicate resolution.

### Phase 3 — Schema Governance, Deliverables Format & Read-Only Preflight
- Added `schema_migrations.version` parity between fresh and legacy migrated databases.
- Aligned promotion allowlists (`funding_category='discovery'`, internship `status='unknown'`) across Python validation and UI forms (fixing an internship-promotion placeholder mismatch).
- Added `run_migrations()` open-transaction refusal and `foreign-key-check` step attribution.
- Added optional, strict, data-only `deliverables.json` schema v1 loader with legacy `build_deliverables.py` fallback only when JSON is absent.
- Added strictly read-only `scripts/db_preflight.py` diagnostic tool (`file:...?mode=ro` + `PRAGMA query_only=ON`).

### Phase 3.2 (Gate A) — Critical Defect Fixes & Review Remediation
- **Funding classifier (`academiq/scholarships_import.py`):** Rebuilt `_funding_level_from_glorno()` precedence (`None`-safe; `full`/`100%` tuition waiver + positive non-zero stipend → `full`; waiver alone / living excluded → `tuition_only`; negated `"full scholarship"`, `"no stipend or tuition waiver"`, `"no tuition fee waiver"`, `"conditional"`, `"not guaranteed"`, and `"TBD"` → `unknown`; currency amounts scoped to stipend terms).
- **Application routes (`academiq/dashboard/app.py`):** Accurate `400` messages for invalid URL vs invalid status on create; `ValueError` caught as `400` (not `500`) on update; `404` preserved for missing rows; `quote(slug)` on `university_toggle_favorite`.
- **Deliverables JSON (`academiq/scholarships_import.py`):** `10 MiB` limit with single-fd `os.fstat()` + bounded `read(MAX + 1)`; fail-closed detection for directories, broken/escaping symlinks, symlink loops (`RuntimeError`), and `PermissionError`; UTF-8-BOM decode catching `UnicodeDecodeError`/`RecursionError`/`MemoryError`; lone UTF-16 surrogate rejection; URL validation via `safe_href(allow_mailto=False, allow_relative=False)`; relative `source_file` provenance.
- **Dedup parity & placeholder guard (`academiq/discovery/store.py`):** Shared `_norm_openalex_id()`, `_norm_ror_id()` (rejecting bare root URLs and stripping `?`/`#`), and `_norm_s2_id()` across indexed and uncached paths; aligned uncached `_find_cross_source_candidate()` to indexed semantic precedence (**ORCID > OpenAlex > S2 > URL; ROR > OpenAlex**); `dedup_key` ORCID conflict guard checks `orcid`/`orcid_id`/`ORCID` + URL fallback regardless of `payload_json`; `external_id IS NULL` 3VL parity; URL-form/padded `university_programs.notes` matching with `ORDER BY id`; empty-university promotion creates placeholder `disc-prog-*` only when a `YYYY-MM-DD` deadline exists.
- **Table rebuild safety (`academiq/migrations.py`):** Refuses `PRAGMA foreign_keys=ON`; single-pass SQL lexer `_strip_sql_comments_and_strings()`; quote-aware `_split_sql_ident_list()` and quoted-schema `UPDATE OF` parsing; `PRAGMA table_xinfo()` checks `hidden != 0` before target-column skip; rejects expression defaults, dependent views, and external triggers; case-insensitive `LOWER(tbl_name)=LOWER(?)` capture/restore; stale `sqlite_sequence` cleanup; `sqlite3.Row`-safe `PRAGMA quick_check`; wraps non-`MigrationError` as `MigrationError`.
- **Backup & migration entry points (`academiq/cli.py`, `academiq/backup.py`):** Read-only `_pending_migration_steps()` (including 4-slash Windows UNC URIs and safe non-numeric version handling); `_backup_before_migrate()` passes `encrypt=bool(os.environ.get("ACADEMIQ_BACKUP_PASSPHRASE"))` and honors `quiet`; `_ensure_migrated()` skips backup when zero steps are pending; `cmd_serve()` migrates before opening the browser or serving; `_discovery_db(..., read_only=True)` skips migration/seeding when current; `cmd_init()` closes connections in `finally`; `backup.restore()` cleans `.pre-restore.tmp` on failure.
- **Strict URL/email & ETag hygiene (`normalize.py`, `service.py`, `db.py`):** `safe_href()` validates `sp.hostname`, `sp.port` (`1..65535`), pre-strip ASCII/C1/Unicode line and bidi controls, whitespace/HTML delimiters, userinfo (when `allow_relative=False`), and delegates `allow_mailto=True` to `safe_mailto()`; `service.py` `_doc_is_clean()` requires `stats["failed"] == 0`, `stats["invalid"] == 0`, and normalized URL isolation for multi-URL `official_page` partial failures; `db.get_stats()` accumulates colliding `unknown` keys and strips tab/CR/LF in SQLite `TRIM`.
- **Preflight hardening (`scripts/db_preflight.py`):** Enforces read-back `PRAGMA query_only == 1`, handles 4-slash UNC URIs and `DatabaseError`/`OSError` cleanly (exit 2), classifies `7` protected extension tables and `trg\_cl\_%` triggers, adds `integrity_check`, `foreign_key_check`, `journal_mode`, `views`, `gmail_audit` (hashed IDs only, tab/CR/LF/NBSP trim, independent column guards, `has_flag_conflict`), `migrations_diff` (`missing`, `outdated`, `ahead`, `invalid_versions`, `extra`), `index_sql_drift`/`trigger_sql_drift` (normalizing `IF NOT EXISTS`), `invalid_enums` count accumulation, partial `scholarship_funding` guard, and `confidence_anomalies`.

---

## 2. Verification Summary (Local Windows Environment)

- **`ruff check .`:** Passed.
- **`python -B -m compileall -q academiq tests scripts/db_preflight.py`:** Passed.
- **`tests.test_phase3_2_gate_a`:** `24` ran — `22` passed, `2` skipped (Windows symlink OS policy; mocked `Path` symlink tests passed), `0` failed, `0` errors.
- **Full offline + browser suite (`python -B -m unittest discover -s tests -q`):** **`284` ran — `271` passed, `13` skipped (`11` live + `2` Windows symlink OS policy), `0` failed, `0` errors.** Encrypted GPG backup/restore round-trip passed on default Windows `PATH`.
- **Dedup parity benchmark (isolated synthetic DBs, `20` probes each):** `100` profs `8.70×`, `1,000` profs `11.86×`, `5,000` profs `11.98×` speedup; `parity=true` at all sizes.
- **Read-only snapshot preflight (disposable WAL-inclusive copy, zero PII, zero mutation):** `query_only=1`, SHA-256 unchanged, `integrity_check=["ok"]`, `0` FK violations, `0` index/trigger DDL drift, `7` protected extension tables (`2,286` rows), `24` `trg_cl_*` triggers.

*Note:* The `11` skipped live/authenticated tests are **not** counted as passed.

---

## 3. Protected Legacy Data-Integrity Extension

See [data_integrity_extension_manifest.md](data_integrity_extension_manifest.md) for verbatim DDL, index/trigger lists, and preservation rules. The populated local database contains a `data-integrity-hardening` migration (`7` tables, `2,286` rows, `7` indexes, `24` `trg_cl_*` triggers) absent from repository Git history. All `7` tables, their contents, indexes, triggers, migration record, and the opportunistic `change_log` writer in `academiq/dashboard/scholarships_db.py` are preserved intact and must never be dropped, truncated, or consolidated into `funding_history`.

---

## 4. Branch & Integration History

- `58be741` -> `c74e8bf` (`rename/academiq`): merged into `main` via PR #5 (`e653eac`); `tree(c74e8bf) == tree(e653eac)`.
- `c71497f`: MSc/PhD discovery tracks and API connector/route/aggregation fixes.
- `ad29634`: merge of `c74e8bf` into `fix/discovery-tracks-and-apis` (cleanly incorporates PR #5 with zero duplicated content).
- Phase 1–3.2 verified changes were added on `fix/discovery-tracks-and-apis` as logically grouped commits and integrated via PR into `main`.

---

## 5. Known Unresolved Issues & Deferred Phase 4 Work

- **External provider limitation:** Live `euraxess` GET endpoint ignores `keywords=`; client-side track/topic filtering is used and the previously reported `euraxess` live smoke failure remains documented and unmasked.
- **Unverified live/authenticated integrations:** `11` live tests skip offline (Gmail OAuth, Semantic Scholar key-backed discovery, live API smoke).
- **Phase 4 schema decisions (not applied):** Gmail message ID uniqueness index, programme deadline FK deletion-policy redesign, additive four-state `coverage_status` funding field, selective FK constraints, redundant index benchmarking/removal, and formal adoption/ownership decision for the `7`-table `data-integrity-hardening` extension.
- **Minor deferred LOW polish items:** `/professor/{{ id }}` `|urlencode` consistency across remaining templates, structured JSON `notes` for promoted universities, per-restore unique temporary filename, incremental single-batch `dedup_index` updates, `safe_mailto` apostrophe/IDN support, and `days_left` UTC-vs-local midnight alignment.
- **Specialist review note:** Four separate read-only `research` subagents (`Model="inherit"`, Reviewers A–D; Astra Extra High was unavailable in that environment) completed initial Gate A reviews before hitting quota; final review-fix patches were verified by expanded automated regression tests and CI rather than a second subagent pass.
