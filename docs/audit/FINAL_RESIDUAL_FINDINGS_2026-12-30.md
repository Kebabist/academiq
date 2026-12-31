# Final Residual Findings Closure Report (2026-12-30)

- **Repository:** `Kebabist/academiq`
- **Branch:** `remediation/full-stack-audit-2026-12-30`
- **Starting documentation HEAD:** `5796ffb6a34b57b1e0b37f9ed2564cd7e4d2fb41`
- **Prior verified code baseline:** `10134bf78493c01765fdfddfe572270ee745dfbe`
- **Residual closure commits:**
  - `62f2e5e10c77acd099d0cf99f3c201b65b00c4dc`: `fix: close residual path encoding, Select All, 500 headers, DB, export, and Gmail items`
  - `fd154645b4e5d91cca9af77698ede1230d0044b0`: `fix: rebuild Tailwind CSS and close residual review edge cases`
  - `d9973a8ce264a15776b630797eac4286069a8816`: `test: import Path in path_seg residual regression test`
- **Docs commit:** the commit adding this report and updating `docs/testing.md` (zero diff under `academiq/`, `tests/`, or `scripts/` vs `d9973a8`)
- **Author / committer:** `Kebabist <83098161+Kebabist@users.noreply.github.com>`

## 1. Verdict

**PASS WITH QUALIFICATIONS**

Every targeted residual P1/P2/polish finding was closed, independently reviewed, and verified on `d9973a8` with full Python `3.12.10` and `3.11.15` suites (`355` tests each, `342` passed, `13` skipped, `0` failed, `0` errors), Ruff, `compileall`, `git diff --check`, Tailwind CSS rebuild/drift, Python 3.12 `pip check`, and live headless Chrome CDP verification (`21` screenshots, `0` overflows, `0` console errors).

## 2. Finding-by-Finding Disposition

| Finding | Disposition | Root Cause & Affected Files | Evidence |
|---|---|---|---|
| **P1-15: Remaining path-segment encoding** | **Fixed (with `/` constraint documented)** | Remaining `/professor/{{ ... }}` links, HTMX actions, `/discovery/sources/{{ ... }}` forms, `_application_tbody.html` remove/action forms (`a.id`, `pr.id`, `e.id`), and `app.py` redirects (`quote(...)` without `safe=""`) left reserved chars unencoded; `_path_seg(0)` returned `""`. Added `_path_seg(value)` (`quote("" if value is None else str(value), safe="")`) in `academiq/dashboard/app.py` (used for redirects, `_error_redirect`, and Jinja `path_seg`), and applied `\|path_seg` across `_agent_section.html`, `_application_tbody.html`, `_confirmations_list.html`, `_notes_card.html`, `_row.html`, `_shortlist_table.html`, `_status_card.html`, `_table_content.html`, `activity.html`, `country.html`, `discovery_sources.html`, `follow_ups.html`, `home.html`, `search.html`, and `university_detail.html`. | `test_p1_15_path_seg_encoding_and_redirect_safety` verifies spaces, Unicode (`café`, `東京`), `%`, `?`, `#`, empty, `0`, and query-param delimiter escaping end-to-end. Empirical Starlette `1.11.2` + live uvicorn socket probe confirmed `%2F` and `%252F` return `404` because single-segment routes decode `%2F` before matching. Slash-containing identifiers are therefore **unsupported** on single-segment routes (scholarships, internships, and custom sources already enforce `[A-Za-z0-9_-]` ID regexes without `/`). |
| **Discovery queue Select All indicator** | **Fixed** | `updateSelectedCount()` only updated the text badge and skipped updating the active breakpoint's Select All checkbox on individual row `change` events. Replaced with `updateSelectionUI()` in `academiq/dashboard/templates/discovery_queue.html`, reading only active-viewport enabled `candidate_ids`, setting both `.checked` and `.indeterminate` on the active Select All, and clearing both on the inactive view. | Chrome test `test_select_all_sync_desktop_mobile_and_bulk_submit` verified desktop (`1280x800`) and mobile (`375x812`) Select All -> uncheck 1 (`checked=false, indeterminate=true`) -> recheck (`checked=true, indeterminate=false`) -> resize without resurrection -> bulk defer updating only ticked DB rows; `verify_final_ui.py` confirmed `step1_desktop.saD=false`. |
| **HTTP 500 security headers** | **Fixed** | Starlette's outer `ServerErrorMiddleware` bypassed `@app.middleware("http")` on unhandled exceptions. Added `@app.exception_handler(Exception)` in `academiq/dashboard/app.py` returning generic `500` JSON or `error.html` (with a standalone static HTML fallback if `TemplateResponse` fails due to a broken DB) wrapped in `_apply_security_headers()`. | `test_http_500_security_headers_and_generic_body` (`raise_server_exceptions=False`) verified status `500`, zero leaked trace markers, and defensive headers for HTML, JSON, and template-failure fallback responses. |
| **Deadline duplicate concurrency** | **Fixed** | `add_deadline()` and `update_deadline()` in `academiq/dashboard/scholarships_db.py` ran existence and duplicate checks outside `db.transaction(conn)` (`BEGIN IMMEDIATE`). Moved checks inside the `BEGIN IMMEDIATE` transaction. | `test_concurrent_duplicate_deadlines_prevented_inside_immediate_txn` ran 2 concurrent threads submitting identical deadlines: exactly 1 succeeded, 1 raised `ValidationError`, 1 row stored. |
| **Custom discovery source deletion** | **Fixed** | `delete_custom_source()` in `academiq/discovery/store.py` expanded `cand_ids` in Python (`IN (?, ...)`, hitting SQLite variable caps on large sources) and left dangling cross-source `duplicate_of` pointers. Switched to atomic parameterized subqueries (`IN (SELECT id FROM discovery_candidates WHERE source_id=?)`) and added `UPDATE discovery_candidates SET duplicate_of=NULL` for cross-source pointers before deletion. | `test_delete_custom_source_subquery_and_cross_source_duplicate_cleanup` verified source rows/claims/history/docs/runs deleted while cross-source candidate had `duplicate_of` cleared and unrelated runs/candidates stayed intact. |
| **Scholarship export atomicity** | **Fixed** | `export_all()` in `academiq/scholarships_export.py` replaced files one by one without rollback and wrote `export_manifest.json` after replacing earlier files. Staged `export_manifest.json` inside `stage_dir`, used atomic `stage_dir.rename(out)` for new directories, and implemented per-file backup-and-rollback for existing directories (keeping unrelated files intact and retaining `rollback_dir` if any rollback `OSError` occurs). | `test_export_all_rolls_back_existing_dir_on_midway_failure` simulated `OSError` on the 3rd file replacement and confirmed original `funding_database.json` and unrelated `keep_unrelated.txt` were preserved intact. |
| **Optional Gmail imports** | **Fixed** | `_require_google_libs()` in `academiq/gmail/client.py` eagerly imported `google_auth_oauthlib.flow.InstalledAppFlow`, blocking token-only `get_service()` / `gmail-scan` installs. Split out `_require_oauth_libs()` for `run_oauth_flow()` while keeping `google-auth-oauthlib>=1.0` in `pyproject.toml` `[gmail]`. | `test_gmail_token_only_deps_do_not_require_oauthlib` verified `_require_google_libs()` succeeds when `google_auth_oauthlib` is absent while `_require_oauth_libs()` and `run_oauth_flow()` raise `GmailUnavailable`. |
| **`positions.html` placeholder clipping** | **Fixed** | Input width `sm:w-60` clipped `"Search title / institution / professor…"`. Updated to `sm:w-64` and `"Search title, org, professor"` in `academiq/dashboard/templates/positions.html`, and rebuilt committed `academiq/dashboard/static/tailwind.css` (`fd15464`). | Visually inspected `positions_1280_light.png` (unclipped, balanced spacing) and verified Tailwind rebuild/drift exit `0`. |
| **P2-24: Dependency lockfile** | **Deferred (qualified)** | `uv` is not installed in this environment, and `pyproject.toml` contains platform markers (`tzdata; sys_platform == 'win32'`) plus optional `[gmail]`/`[dev]` extras. Generating an untested lockfile would risk breaking cross-platform installs. | Retained as documented qualification; `pip check` passes in the isolated Python 3.12 venv. |
| **CSRankings download handling** | **Not a defect (kept as-is)** | `academiq/ingest/csrankings.py` already enforces a 50 MB streaming cap with temp-file atomic replacement and error cleanup. No concrete integrity or security defect was reproduced to warrant changing it. | Existing Stage C behavior unchanged; all tests pass. |
| **Other pre-existing P3 items** | **Deferred** | Low-risk items without demonstrated data-loss impact: `semantic_scholar` 25-paper cap, `ror`/`openalex` partial-page discard on error, `professors.status` default drift, nested connections in `get_university_detail`, sub-entity optimistic locking, `export_all` regular-file/dangling-symlink target edge and manifest self-listing quirk, `update_deadline` taking `BEGIN IMMEDIATE` on no-op/missing-ID calls, and fractional `767.5px` breakpoint edge in `discovery_queue.html`. | Explicitly deferred to avoid unnecessary regression risk. |

## 3. Exact Verification Evidence on `d9973a8`

| Check | Environment | Exit | Result |
|---|---|---:|---|
| `ruff check --no-cache .` | `ruff 0.17.8` | `0` | `All checks passed!` |
| `python -m compileall -q academiq tests scripts` | Python `3.12.10` | `0` | Clean |
| `git diff --check 7d2d21d..HEAD` | Git | `0` | Clean |
| `scripts/build_tailwind.sh` + drift check | Git Bash + Node | `0` / `0` | `Done in 1315ms.`, zero drift |
| `python -m pip check` | Isolated Py 3.12 venv | `0` | `No broken requirements found.` |
| `python -m pip check` | Isolated Py 3.11 venv | N/A | Unavailable (`No module named pip`) |
| Full `unittest discover -s tests -v` | Python `3.12.10` | `0` | `Ran 355 tests in 161.100s`, `OK (skipped=13)` (`342` passed, `0` failed, `0` errors) |
| Full `unittest discover -s tests -v` | Python `3.11.15` | `0` | `Ran 355 tests in 172.598s`, `OK (skipped=13)` (`342` passed, `0` failed, `0` errors) |
| Chrome CDP `verify_final_ui.py` | Disposable rich DB, `375`/`768`/`1280`/`1440`, light & dark | `0` | `21` screenshots, `overflows=[]`, `console_errors=[]`, `hidden_banner_leaks=[]`, `step1_desktop.saD=false` |

*(The 13 skips are 11 opt-in `ACADEMIQ_LIVE_SMOKE=1` tests and 2 Windows OS-policy symlink tests; skips are not passes. Note `verify_final_ui.py` wrote screenshots under the session scratch directory `residual-closure-fd15464/screenshots/`; no code or visual changes exist between `fd15464` and `d9973a8`.)*

## 4. Boundaries & Residual Limitations

- **Unchanged `main`:** `7d2d21de572b66851a19fae2b8d7206b837d46e6`.
- **No publication:** No push, pull request, merge, or release occurred.
- **Operational DBs untouched:** Neither operational SQLite database was opened or modified (file sizes and UTC modification timestamps unchanged).
- **Unexecuted / unavailable:** Remote GitHub Actions CI, `ACADEMIQ_LIVE_SMOKE=1`, live Gmail OAuth/API calls, `uv`, `mypy`, `pyright`, `bandit`, `vulture`, `pip-audit`, `safety`, `pytest`, `pip` in the Py 3.11 venv, and `setuptools` in the Py 3.12 venv.
- **Stale editable `dist-info`:** The isolated Py 3.12 venv's `dist-info` still predates `03aa460` (`google-auth-oauthlib>=1.0` is present in `pyproject.toml`).

## 5. Addendum (2026-12-31) — Precision Corrections & Follow-Up Remediation

Historical sections 1–4 above are preserved as recorded on `2026-12-30`. Subsequent independent release-gate verification (`2026-12-31`) identified precision gaps and residual items, addressed in `4a7eb4d..84cc8ce` (see `docs/audit/FINAL_RELEASE_REMEDIATION_2026-12-31.md`):

- **P1-15 note:** `_position_row.html` (`p.id`) and `shortlist.html` (`track`) were still unencoded on `2484a8e`; closed in `e357005` (`dom_id` + `path_seg` + `_validated_shortlist_track()`).
- **HTTP 500 handler note:** On `2484a8e`, non-HTMX `POST` (`Accept: text/html`) and `HEAD` returned `JSONResponse`, and `bool(hx-request)` treated `"false"` as true; closed in `6745359` and `84cc8ce`.
- **CSRankings note:** On `2484a8e`, `refresh_cache()` buffered up to 50 MiB in a `bytearray` (~100 MiB peak RAM) and omitted `trust_env=False`; switched to direct disk streaming with `trust_env=False`, header validation, and truncation checks in `6745359` and `84cc8ce`.
- **`export_all()` note:** On `2484a8e`, `default_export_dir()` had 1-second resolution without locking, `export_manifest.json` omitted `"manifest"` on disk, and incomplete rollback preserved `rollback_dir` silently; closed in `4a7eb4d` and `84cc8ce`.
- **Historical `P3-05` note:** Earlier `FULL_STACK_AUDIT_REMEDIATION_2026-12-30.md` claimed `|local_ts` across discovery/detail views; raw UTC timestamps remain in several secondary fields (`discovery.html:99`, `discovery_candidate.html:28,88,147`, `discovery_sources.html:100,101,133`, `country.html:44`, `scholarship_detail.html:49,356,357`) and are tracked as deferred P3 polish.
- **Branch-protection gate note:** Deleting `.github/workflows/tailwind.yml` in `8a18696` conflicted with `main`'s required `"tailwind"` status-check context; restored with SHA pinning and minimal permissions in `ba95351`.
