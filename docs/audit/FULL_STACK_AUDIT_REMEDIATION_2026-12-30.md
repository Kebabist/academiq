# Full-Stack Audit Remediation Report (2026-12-30)

- **Repository:** `Kebabist/academiq`
- **Audited baseline:** `main` @ `7d2d21de572b66851a19fae2b8d7206b837d46e6`
- **Remediation branch:** `remediation/full-stack-audit-2026-12-30` (isolated worktree, no changes to `main`, no push, no PR, no merge)
- **Author / committer:** `Kebabist <83098161+Kebabist@users.noreply.github.com>`
- **Source audit report:** `full_stack_audit_report.md` (external session artifact, not committed in this worktree; 2026-12-30: 0 P0, 16 P1, 24 P2, 14 P3 groups)
- **Operational DB safety:** Operational databases (`<OPERATIONAL_DB_1>`, `<OPERATIONAL_DB_2>`) were not opened or modified. All tests and browser checks used disposable temporary SQLite databases.

## A. Verdict

**Ready for local owner review and PR consideration (not pushed or merged).**

All 16 P1 findings, 23 of 24 P2 findings (`P2-24` is partial because the cross-platform lockfile is deferred), and the independent read-only reviews' findings (1 P1 and 7 P2 from the first review; 0 P0/P1 and 2 P2 from the final RC review) are resolved and covered by automated regression tests and live Chrome CDP verification. One visual regression introduced during Stage A6 (`#htmx-error-banner` kept visible by Tailwind `.flex` specificity over `[hidden]`) was caught during screenshot inspection and fixed in `1f9b67f`.

## B. Commit Log (`7d2d21d..1f9b67f`)

| Commit | Summary |
|---|---|
| `7de96b4` | `fix: secure local dashboard request validation` (Stage A1: `P1-03`, `P2-07`, `P2-09`) |
| `0bb666e` | `fix: preserve scholarship, position, and funding data integrity` (Stage A2: `P1-04`, `P1-07`, `P1-08`, `P1-09`, `P2-14`, `P2-15`) |
| `12acc2a` | `fix: harden database recovery, audit, and destructive CLI operations` (Stage A3: `P1-10`, `P1-11`, `P2-13`, `P2-18`, `P2-24` demo) |
| `03aa460` | `fix: repair Gmail CLI, optional dep, draft contract, and worker reliability` (Stage A4: `P1-01`, `P1-02`, `P1-05`, `P2-19`) |
| `e6fadf9` | `fix: validate API inputs, discovery allowlists, and relationships` (Stage A5: `P1-06`, `P2-01`, `P2-16`, `P2-20`, `P2-24` 404, `P3-11`, `P3-14`) |
| `a8c465e` | `fix: recover frontend submission state, selection sync, and URL encoding` (Stage A6: `P1-12` to `P1-16`, `P2-05`, `P2-10` to `P2-12`, `P3-07`) |
| `5941fd0` | `fix: improve accessibility, contrast, and responsive dashboard UI` (Stage B: `P2-02` to `P2-04`, `P2-06`, `P2-22`, `P2-23`, `P3-01` to `P3-07`, `P3-12`) |
| `d17d6e0` | `fix: harden exports, outbound HTTP, connectors, CLI hygiene, and indexes` (Stage C: `P2-08`, `P2-17`, `P2-21`, `P3-08`, `P3-09`, `P3-12`, `P3-13`, dead code cleanup) |
| `8a18696` | `docs: align setup, CI, env example, and design guidance with current behavior` (Stage D: `.env.example`, `.gitignore`, `README.md`, `docs/setup.md`, `DESIGN.md`, removed duplicate `.github/workflows/tailwind.yml`) |
| `510d1b1` | `fix: resolve full-suite regressions and independent review findings` (Stage E: 5 full-suite regression fixes + independent review 1 P1, 7 P2, and selected P3 fixes) |
| `1f9b67f` | `fix: keep global HTMX error banner hidden until triggered` (caught via live Chrome screenshot inspection) |

## C. P1 Disposition (16/16 Fixed)

| ID | Status | Commit(s) | Verification |
|---|---|---|---|
| `P1-01` | Fixed | `03aa460` | `worker gmail-scan --dry-run` / `--status` parse and dispatch directly to `gmail_scan.scan()`. Verified in unit test + live CLI probe. |
| `P1-02` | Fixed | `03aa460` | Added `google-auth-oauthlib>=1.0` to `[gmail]` extra and `_require_google_libs()`. Unit test verified. |
| `P1-03` | Fixed | `7de96b4`, `510d1b1` | Strict loopback `Host` allowlist (`testserver` allowed only when `raw_client == "testclient"`), IPv4-mapped IPv6 unwrap, ASCII-only port validation. |
| `P1-04` | Fixed | `0bb666e` | `update_position_application_status` defaults `application_notes=None`; preserves existing notes on status update. Unit + live probe (`KEEP_ME_NOTE`) verified. |
| `P1-05` | Fixed | `03aa460` | `workers/tasks.py` accepts both `str` and `dict` return values from `create_draft()`. |
| `P1-06` | Fixed | `e6fadf9`, `510d1b1` | Empty/whitespace/comma-only `allowed_hosts` rejected on update and falls back to `config["urls"]` hostnames on create (never `ctx.query`). Verified via unit + live probe (`303 ?error=` with unchanged DB `allowed_hosts`). |
| `P1-07` | Fixed | `0bb666e` | `_is_synthetic_scholarship_program` protects real `university_programs` rows during scholarship edits. |
| `P1-08` | Fixed | `0bb666e`, `510d1b1` | `program_deadlines.university_program_id` made nullable with `ON DELETE SET NULL` (`p0-foreign-keys` v2); `_safe_create_index` prevents premature index creation on legacy DBs before `applications-scholarship-link`; `test_p0_integration.py` updated to assert `SET NULL`. |
| `P1-09` | Fixed | `0bb666e` | Manual funding `source_field` uses `manual:<uuid12>` and catches `IntegrityError`. Unit + live probe (2 stipend components -> `303`) verified. |
| `P1-10` | Fixed | `12acc2a`, `510d1b1` | `seed_demo` marks `config.is_demo='1'` and is idempotent; `reset_db` refuses non-demo DB unless `--yes` (`force=True`) and takes an online backup (or raw copy if corrupt) after clearing stale `.pre-reset-wal`/`-shm`; `_is_marked_demo` uses RO URI + `PRAGMA query_only=ON`. |
| `P1-11` | Fixed | `12acc2a`, `510d1b1` | `backup._copy_safety_backup` captures `-wal`/`-shm` before opening SQLite, falls back to raw copy only for corruption errors, and unlinks stale `safety-wal`/`safety-shm` sidecars. |
| `P1-12` | Fixed | `a8c465e`, `510d1b1` | Global submit lock sets `submitting` synchronously and clears if `e.defaultPrevented`; skips GET/HTMX forms. Verified live on `/map` empty `Hide` submit (`disabled: false`). |
| `P1-13` | Fixed | `a8c465e` | `/applications` URL input always visible (removed erroneous `x-show`). |
| `P1-14` | Fixed | `a8c465e`, `510d1b1` | `syncCandidateInputs` syncs from active breakpoint on transition only (no OR-resurrection), updates active "Select all" checkbox, restricts Select All to visible inputs, adds mobile Select All and `#bulk-selected-count`. Verified live in Chrome (`desk0: false -> mob0: false, desk1: true -> mob1: true, saMobChecked: false`). |
| `P1-15` | Fixed | `a8c465e` | Registered `path_seg` filter (`quote(str(v or ""), safe="")`) across path links and guarded empty `university_slug` / `o.university`. (Remaining unencoded `/professor/` links noted in Section F.) |
| `P1-16` | Fixed | `a8c465e` | Replaced nested `<a>` inside `<button>` on `country.html` with sibling `<a>` and `<button aria-expanded>`. Verified live in Chrome (`0` nested interactives). |

## D. P2 Disposition (23 Fixed, 1 Deferred)

| ID | Status | Commit(s) | Notes |
|---|---|---|---|
| `P2-01` | Fixed | `e6fadf9`, `510d1b1` | `400`/`404` validation on `/settings/hidden-countries`, `/bulk-status`, `/professor/{id}/status`, `/notes`, `/status-detail`, `/university/{slug}/tier`; `status_history` inserted only when `rowcount == 1`; ASCII digit checks and invalid `duplicate_of` rejection. |
| `P2-02` | Fixed | `5941fd0` | Compacted `/discovery/queue` from 12 to 9 columns with `whitespace-nowrap`. Visually verified at `1280x800`. |
| `P2-03` | Fixed | `5941fd0` | Replaced `text-sky-500` (`2.77:1`) with `text-sky-700 dark:text-sky-300` (`5.93:1` light / `10.2:1` dark). |
| `P2-04` | Fixed | `5941fd0` | Added `--c-border-control` (`4.03:1` light / `4.05:1` dark vs `--c-surface`). |
| `P2-05` | Fixed | `a8c465e` | Bulk action `?ran=` banner passed and rendered on `/discovery/queue`. |
| `P2-06` | Fixed | `5941fd0` | Added `.hover\:pd-danger:hover` in light and dark modes. |
| `P2-07` | Fixed | `7de96b4`, `510d1b1` | Emits defensive headers including CSP; CSRF checks `Sec-Fetch-Site`, `Origin`, and `Referer` independently and fails closed when all three are absent. |
| `P2-08` | Fixed | `d17d6e0`, `510d1b1` | Disabled env proxies (`ProxyHandler({})`) on discovery `_OPENER` and allowlist openers; 5 MB cap + HTTPS/host/port checks in `safe_dblp_get()` + `trust_env=False` in `fetch_digest()`; 50 MB streaming cap + atomic replace in `csrankings.py`. |
| `P2-09` | Fixed | `7de96b4` | Updated `docs/self-hosting.md` to loopback + SSH tunnel; IPv4-mapped IPv6 normalized. |
| `P2-10` | Fixed | `a8c465e`, `510d1b1` | `data-dirty-guard` on 5 detail/new forms with `beforeunload` and sibling-form confirm; clears dirty flag asynchronously only when `!e.defaultPrevented`. |
| `P2-11` | Fixed | `a8c465e`, `510d1b1`, `1f9b67f` | Wired `hx-indicator="#htmx-indicator"`, global `#htmx-error-banner` (with `[hidden]` CSS fix in `1f9b67f`), `<select>` revert with `prevValue` refresh on success, `!r.ok` / `!event.detail.failed` checks. |
| `P2-12` | Fixed | `a8c465e` | Eliminated literal `None` on `/positions`, `/discovery/candidate/{id}`, and `professor_detail.html`. Verified live. |
| `P2-13` | Fixed | `12acc2a` | `audit.py` escapes RO SQLite URI (`#`-safe), enables `PRAGMA query_only=ON`, closes in `finally`, checks `integrity_check`, `foreign_key_check`, counts, and orphans. |
| `P2-14` | Fixed | `0bb666e` | Added `NEW.col IS NULL OR` to required-enum validation triggers (`discovery-and-professor-constraints` v4). |
| `P2-15` | Fixed | `0bb666e` | Preserved terminal `submission_status`, non-empty internship fields, `manually_edited` flags on excluded funding/plan docs, and masked `_HISTORY_PAREN_RE` before date extraction. |
| `P2-16` | Fixed | `e6fadf9`, `510d1b1` | Atomic `delete_custom_source` child cleanup; incremental `update_dedup_index()` matching `build_dedup_index()` entity-type gating and called only on `state == "inserted"`; reviewer-edit preservation; `merge_target` and `duplicate_of` validation; internship promotion enum parity. |
| `P2-17` | Fixed | `0bb666e`, `d17d6e0` | Finite non-negative amount bounds added in `0bb666e` (`scholarships_db.py`); missing DB raises `FileNotFoundError`, `BEGIN` snapshot txn, illegal XML 1.0 control chars stripped in XLSX and Markdown cells, `allow_nan=False`, past deadlines excluded from `next_dl`, aligned XLSX sheets (`History`, `Imports`), and atomic per-file temp-dir staging in `d17d6e0`. Single-directory swap remains deferred. |
| `P2-18` | Fixed | `12acc2a` | 512 MB gzip cap, core-table and FK checks on restore, sidecar parking/cleanup around `os.replace`, `transaction(immediate=True)`, atomic `toggle_favorite_university`, duplicate check in `update_deadline`, `submission_status` validation in `add_document`. |
| `P2-19` | Fixed | `03aa460`, `510d1b1` | UTC ISO cursor timestamps, bounded `nextPageToken` pagination with truncation warning, atomic UTF-8 token save, `GmailUnavailable` wrapping on refresh, DBLP `429` error propagation + 20s retry sleep budget, OpenAlex error propagation. |
| `P2-20` | Fixed | `e6fadf9` | Candidate `edit` accepts explicit field presence to clear optional values; `discovery_source_add`/`update` offload DNS/SQLite to `anyio.to_thread.run_sync`. |
| `P2-21` | Fixed | `d17d6e0`, `510d1b1` | Bare `academiq discovery` defaults to `status` (both `--db` orderings work via `default=argparse.SUPPRESS`), `init --db`, UTF-8 file I/O, non-zero exit codes on `schedule --interval` / `scheduler --apply` / `--remove` failures (two legacy tests updated to assert `SystemExit(1)` + error output), clean CLI error handling in `main()`. |
| `P2-22` | Fixed | `5941fd0` | Global search includes scholarships; `source_urls` split on `|`/`\n`/`;`; `confirmed`/`expected` deadline badges; removed `"System Integrity"` tooltip; added labels/`aria-label`s, Escape handling, keyboard-accessible map SVG paths. |
| `P2-23` | Fixed | `5941fd0` | Added `scope="col"`, `<caption class="sr-only">`, and focusable scroll wrappers across dashboard tables. |
| `P2-24` | Partial (404 + demo fixed; lockfile deferred) | `12acc2a`, `e6fadf9` | Branded HTML 404 handler (JSON preserved for API/HTMX) and idempotent demo seeding implemented. Cross-platform dependency lockfile deferred because `pyproject.toml` uses platform markers and an untested lockfile would risk breaking installs. |

## E. P3 Disposition

- **Resolved / substantially addressed:** `P3-01` (sidebar fits at `1280x800`: `scrollHeight=800`, `lastBottom=703.58`), `P3-02` (table clipping resolved on `/scholarships` and `/internships`, shortened placeholders; `positions.html` trailing `"professo"` clipping remains deferred), `P3-03` (em dash replaced, `Recent runs` formatting fixed, `completed_with_errors` uses `pd-badge-warn`), `P3-04` (sage-teal map palette, removed `__mapDebug`), `P3-05` (`|local_ts` applied across discovery/detail views), `P3-06` (heading skip, `type="button"`, Forced-Colors outline, follow-ups typo, PhD/MS chip labels), `P3-07` (`schedule_days` bounds, `priority_rank type="number"`, `type="url"`, `duplicate_of` input, clipboard `.catch`, zero-div guard, `deadline_type` null guard), `P3-08` (7 indexes added via `performance-indexes` v1), `P3-09` (EURAXESS scheme/userinfo/host check + original rejection substring preserved, `safe_href` credential ban, strict bracketed IPv6/port `1..65535` validation in `normalize_host_allowlist`), `P3-10` (`.env.example`, `!.env.example`, removed duplicate `.github/workflows/tailwind.yml` and badge, `README.md`, `docs/setup.md`, and `DESIGN.md` measured ratios in `8a18696`; `docs/testing.md` chronology updated in `c779fca` and follow-up), `P3-11` (`/health` returns generic `503` JSON on DB error), `P3-12` (removed `extra|safe`, evicted oldest half of `_SUBMIT_TOKENS`, removed dead `JUDGMENT_TEMPLATE`, `filter_options_json`, `input_cls`, `/tiers-board`, `scripts/test_dedup.py`), `P3-13` (`restore --help` mentions `.gpg`, `paths.py` docstrings, `XDG_CACHE_HOME` in `csrankings.py`), `P3-14` (word-boundary `MIT` match, missing ORCID fill on promote, `digest` cache filename and `cli.py` `--out` sanitization).
- **Intentionally preserved:** `academiq/dashboard/scholarships_db.py:298-305` `INSERT INTO change_log` (suppressed `OperationalError`) is a compatibility hook for the operational database's `data-integrity-hardening` extension and `test_phase3_2_gate_a.py`. `scripts/db_preflight.py` (tested by 3 suites) and `scripts/generate_world_map.py` are kept. `.pd-*` internal CSS prefixes remain unchanged for stability.

## F. Independent Read-Only Reviews & Follow-Up

An independent read-only subagent reviewed `git diff 7d2d21d..8a18696` and reported **0 P0**, **1 P1**, **7 P2**, and **14 P3** findings.

- **Fixed in `510d1b1`:**
  - P1: stale `.pre-restore-wal`/`-shm` and `.pre-reset-wal`/`-shm` sidecar cleanup in `backup.py` and `demo.py` (plus RO URI + online backup in `demo.py`).
  - P2-1: whitespace/comma-only `allowed_hosts` fallback on `add_custom_source()`.
  - P2-2: `update_dedup_index()` entity-type parity and `state == "inserted"` guard in `service.py`.
  - P2-3: synchronous `form.dataset.submitting = '1'` in `_base.html` to close double-click race.
  - P2-4: deferred `form.dataset.dirty = '0'` clear until after bubble listeners finish.
  - P2-5: ASCII-only `.isdigit()` checks and explicit rejection of invalid `duplicate_of` in `app.py`.
  - P2-6: switched `get_professor_university_context` and `get_upcoming_application_deadlines` in `db.py` to `LEFT JOIN university_programs` + `LEFT JOIN scholarships`.
  - P2-7: `sp.port not in (None, 443)`, `trust_env=False`, and `429` error propagation into `fetch_xml()` in `digest.py`.
  - Selected P3s: independent `Sec-Fetch-Site`/`Origin`/`Referer` checks (`app.py`), `htmx:afterRequest` `prevValue` refresh (`_base.html`), `euraxess.py` scheme/userinfo check, strict `normalize_host_allowlist` IPv6/port validation, `digest`/`cmd_digest` filename sanitization, and `discovery_queue.html` "Select all" resize sync.

A second independent read-only RC review of `7d2d21d..c779fca` reported **0 P0**, **0 P1**, **2 P2**, **5 P3**, and **5 report-accuracy discrepancies** (plus the privacy-path test failure caught by running the full suites on `c779fca`):

- **Fixed in the final RC follow-up commit:**
  - P2-1: `official_pages.py` and `rss_feed.py` now normalize `allowed_hosts` before falling back to `configured_urls` (closing whitespace/comma-only bypass), and `store.update_source()` derives `eff_allow` from URLs if omitted on a whitespace-only row.
  - P2-2: `get_university_detail` and `get_tier_board` in `db.py` switched to `LEFT JOIN university_programs` + `LEFT JOIN scholarships` so orphaned scholarship deadlines remain visible.
  - P3-1 / test failure on `c779fca`: redacted local Windows paths from this report (`test_sanitized_audit_and_docs_contain_no_local_paths_or_usernames`).
  - P3-2: `demo.reset_db()` now delegates to `backup._copy_safety_backup()` so WAL/SHM sidecars are staged before opening SQLite and written via temp file + `os.replace`.
  - P3-3: guarded empty `d.university` link in `search.html`.
  - P3-5: enforced `1 <= port <= 65535` in `app.py` and `discovery/http.py`.
  - Reconciled all 5 report-accuracy discrepancies (including `P2-17` `0bb666e` attribution, `get_professor_university_context` name, `P2-24` partial wording, P3 partial/deferred sub-item clarity, and `docs/testing.md` `c779fca` attribution).
- **Deferred minor items (low risk, non-blocking):**
  - Remaining unencoded `/professor/` and `country.html` links (follow-up consistency sweep) and `app.py` redirects calling `quote(...)` without `safe=""`.
  - `Starlette`'s outer `ServerErrorMiddleware` bypassing `_apply_security_headers` on unhandled 500s.
  - `csrankings.py` streaming directly to disk with `trust_env=False` instead of in-memory `bytearray`.
  - `delete_custom_source` subquery rewrite and dangling cross-source `duplicate_of` cleanup.
  - `positions.html` placeholder trailing character clipping (`"professo"`) observed in `1280x800` screenshot.
  - `scholarships_db.py` moving duplicate deadline check inside `BEGIN IMMEDIATE` transaction.
  - `export_all()` single-directory swap vs per-file atomic replace.
  - Eager `google_auth_oauthlib` import in `client.py` for token-only `gmail-scan` installs.
  - Cross-platform dependency lockfile (`P2-24` partial).
  - Unchanged pre-existing P3 sub-items (e.g., `semantic_scholar` 25-paper cap, `ror`/`openalex` partial-page discard on error, `professors.status` default drift, optimistic locking on sub-entity updates, `get_university_detail` nested connections).

## G. Verification Evidence

### Executed on `510d1b1`

| Check | Environment | Result |
|---|---|---|
| `ruff check --no-cache .` | `ruff 0.17.8` | Exit `0`, `All checks passed!` |
| `python -m compileall -q academiq tests scripts` | Python `3.12.10` | Exit `0` |
| `git diff --check 7d2d21d..HEAD` | Git | Exit `0` |
| `python -m unittest discover -s tests -v` | Python `3.12.10` (`venv-remediation`) | Exit `0`: `Ran 347 tests in 148.930s`, `OK (skipped=13)` |
| `python -m unittest discover -s tests -v` | Python `3.11.15` (`venv311` + `PYTHONPATH`) | Exit `0`: `Ran 347 tests in 146.423s`, `OK (skipped=13)` |

*(The 13 skips are 11 opt-in `ACADEMIQ_LIVE_SMOKE=1` tests and 2 Windows OS-policy symlink tests; skips are not passes.)*

### Executed on `1f9b67f` (working tree immediately prior to commit)

| Check | Environment | Result |
|---|---|---|
| `scripts/build_tailwind.sh` + `git diff --exit-code -- academiq/dashboard/static/tailwind.css` | Git Bash + Node | Exit `0` (`Done in 1209ms.`, zero drift) |
| `ruff check --no-cache .` | `ruff 0.17.8` | Exit `0`, `All checks passed!` |
| `tests.test_audit_remediation_2026_12_30` + `tests.test_browser_discovery` | Python `3.12.10` + Chrome | Exit `0`: `Ran 37 tests in 28.245s`, `OK` |
| Headless Chrome CDP visual + regression script (`verify_ui.py`) | 20 screenshots (`375x812`, `768x1024`, `1280x800`, `1440x900`, light & dark) | Exit `0`: `overflows=[]`, `console_errors=[]`, `#htmx-error-banner` hidden on all 20 loads, `P1-01`/`P1-04`/`P1-06`/`P1-09`/`P1-12`/`P1-14`/`P1-16`/`P2-12`/`P3-01` all `true` |

Visually inspected screenshots confirmed zero error banner toast, readable footer, single-line `/discovery/queue` columns, crisp `sky-700`/`sky-300` contrast, sage-teal `/map`, branded HTML 404, and `KEEP_ME_NOTE` preserved on `/positions`.

### Not Executed / Unavailable

- Full 347-test suites were not re-run after `1f9b67f` (only the 37 targeted + Chrome browser tests and 20-screenshot CDP pass ran after that 3-file CSS/template fix).
- Remote GitHub Actions CI has not run on `remediation/full-stack-audit-2026-12-30` (branch is local only).
- `ACADEMIQ_LIVE_SMOKE=1` live external provider smoke tests were not executed.
- Live Gmail OAuth and API calls were not executed (no credentials in remediation environment).
- Unavailable tools (not installed): `mypy`, `pyright`, `bandit`, `vulture`, `pip-audit`, `safety`, `pytest`.
- Operational database migrations were not run.

## H. Next Actions & Recommendation

1. Review commits `7d2d21d..1f9b67f` (plus this docs commit) locally on `remediation/full-stack-audit-2026-12-30`.
2. When ready to publish, push the branch and open a PR against `main` so GitHub Actions runs full Linux Python 3.11/3.12 CI, Ruff, and Tailwind checks on the final commit.
3. Re-install `academiq` in the local stale venv (`<STALE_ARCHIVE_VENV>`, currently editable-installed from `<STALE_ARCHIVE_SRC>`) only if desired; also reinstall `<REMEDIATION_VENV>` if you need refreshed `dist-info` metadata listing `google-auth-oauthlib>=1.0` from `pyproject.toml`.
4. Before running `academiq migrate` against any real operational database, take a fresh encrypted backup and follow the existing Gate 0/preflight process.
