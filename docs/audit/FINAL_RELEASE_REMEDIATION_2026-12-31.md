# Final Release Remediation & Supply-Chain Hardening Addendum (2026-12-31)

- **Repository:** `Kebabist/academiq`
- **Branch:** `remediation/full-stack-audit-2026-12-30` (local only; unpushed)
- **Baseline `main`:** `7d2d21de572b66851a19fae2b8d7206b837d46e6`
- **Prior verified candidate HEAD:** `2484a8e1f08df74a48baac982e5cfc974cf972ed` (code `d9973a8ce264a15776b630797eac4286069a8816`)
- **New remediation commits (`2484a8e..84cc8ce`):**
  - `4a7eb4dbb9a09ab5eb0826a4083393bc1ea9e0c2`: `fix: make scholarships export concurrency-safe and explicit on target errors`
  - `e3570054bc7f1cde496d034c9fdc2fa47fee5340`: `fix: close encoding gaps, deadline/document txns, and custom-source deletion semantics`
  - `6745359ed80676f463f5fa3d5e1c0d68d9fb52d9`: `fix: harden 500 negotiation, queue pageshow sync, positions width, Gmail client, and CSRankings streaming`
  - `ba95351d5c3edd7e05af9cb4aaf1f75594be11c2`: `ci: restore legacy tailwind check context and harden workflow pinning`
  - `84cc8ce9066a873913d0a3d5320b103646b06372`: `fix: address independent review findings in export locking, positions table, store deletion, and CSRankings`
- **Final docs commit:** the commit adding this report, appending the `2026-12-31` addendum to `docs/audit/FINAL_RESIDUAL_FINDINGS_2026-12-30.md`, and updating `docs/testing.md` (zero diff under `academiq/`, `tests/`, `scripts/`, or `.github/` relative to `84cc8ce`).
- **Diff summary (`7d2d21d..84cc8ce`):** `23` commits, `100 files changed, 5329 insertions(+), 1218 deletions(-)` (`2484a8e..84cc8ce`: `16 files changed, 1440 insertions(+), 113 deletions(-)`).

## 1. Executive Verdict

**`PASS WITH QUALIFICATIONS` (local code & PR-readiness remediation complete; remote CI, review, and production gates remain pending)**

- Every targeted `P2` and `P3` finding from the `2026-12-31` independent release-gate review is fixed, covered by new regression tests, independently reviewed (approved with zero regressions on `84cc8ce`), and verified across Python `3.12.10`, Python `3.11.15`, Ruff `0.17.8`, `compileall`, `git diff --check`, Tailwind CSS `3.4.17` SHA-256 reproducibility, Python `3.12` `pip check`, and live Chrome CDP verification (`21` screenshots).
- The `main` branch-protection **`tailwind`** required check blocker is addressed via a protection-preserving restoration of `.github/workflows/tailwind.yml` (exact job key `tailwind`, minimal `permissions: contents: read`, SHA-pinned actions, `timeout-minutes: 10`), without modifying GitHub branch-protection settings. **Actual remote emission of all 5 required checks can only be confirmed after pushing and opening a PR.**
- **Production deployment is NOT yet qualified:** remote CI, human PR review, `ACADEMIQ_LIVE_SMOKE=1`, live Gmail OAuth/API checks, dependency CVE scanning (`pip-audit`), cross-platform lockfile evaluation (`P2-24`), and pre-migration encrypted WAL-inclusive backup/preflight remain unexecuted.

## 2. Finding-by-Finding Remediation Matrix

| Finding | Severity | Status | Fix & Evidence (`84cc8ce`) |
|---|---|---|---|
| **A. Concurrent `export_all()` & target handling** | **P2** | **Fixed** | `academiq/scholarships_export.py`: `default_export_dir()` appends `secrets.token_hex(4)`; `_export_target_lock()` uses bounded finite non-negative timeout, `normcase`-keyed reference-counted thread lock, POSIX per-user `0o700` dir + `O_NOFOLLOW` + regular-file/UID check, OS advisory lock (`fcntl.flock` / `msvcrt.locking`), and contention-only `errno` retry. `_validate_and_resolve_target()` resolves `Path(".")`/`Path("..")` outside target, refuses regular files/dangling symlinks/non-dir symlinks, rejects existing subdir collisions, and retries symlink retargeting up to 3x. Manifest self-lists `"manifest"` and replaces last; `clean_rollback_dir` preserves backups on `BaseException` and incomplete rollback (logging + raising path). Docstring explicitly notes existing-dir updates are not crash-atomic across power loss. Verified by `ExportConcurrencyTests` (including subprocess cross-process contention, `NaN` timeout, `KeyboardInterrupt`, clean rollback cleanup, and `Path(".")`). |
| **B. Remaining path/URL/selector/query encoding** | **P3** | **Fixed (with `/` constraint documented)** | `academiq/dashboard/app.py` adds `_dom_id()` (16-char SHA-256 hex token; docstring notes letter prefix required for CSS `#id` selectors) and `_validated_shortlist_track()` (`"" -> "both"`, rejects invalid values with HTTP `400`). `_position_row.html` uses `pos-row-{{ p.id\|dom_id }}` and `{{ p.id\|path_seg }}`; `shortlist.html` encodes `{{ track\|path_seg }}`. Starlette `1.11.2` `%2F` single-segment `404` constraint documented and tested. Verified by `EncodingAndValidationTests`. |
| **C. Deadline & document transaction boundaries** | **P3** | **Fixed** | `academiq/dashboard/scholarships_db.py`: `delete_deadline()` and `add_document()` move existence, duplicate, and `MAX(sort_order)+1` checks inside `BEGIN IMMEDIATE` (`db.transaction(conn)`), with no nested connections. `app.py`: `scholarship_deadline_update()` and `scholarship_deadline_delete()` return `404` when helper returns `False`. Verified by `DeadlineAndDocumentTransactionTests` (concurrent delete audit log, concurrent case-variant dup dedup, concurrent distinct `sort_order`). |
| **D. Custom-source deletion semantics** | **P3** | **Fixed** | `academiq/discovery/store.py`: `delete_custom_source()` uses `BEGIN IMMEDIATE` (or `SAVEPOINT sp_delete_custom_source` when `conn.in_transaction` is already `True`), refuses built-ins, reconciles surviving `review_status='duplicate' AND NOT matched_entity_id` rows to `needs_review` + `match_confidence='new'` + `duplicate_of=NULL` + `recheck` history entry (and resets Case B `possible`/`confident` non-duplicate rows with `recheck` history entry while keeping `matched_entity_id` duplicates intact), cleans `doc_cache_fp:<source_id>:*` fingerprints, and deletes in FK-safe order. Verified by `CustomSourceDeletionTests`. |
| **E. HTTP 500 & 404 header negotiation** | **P3** | **Fixed** | `academiq/dashboard/app.py`: both `_academiq_http_exception_handler` and `_academiq_server_error_handler` check `(hx-request).strip().lower() == "true"`. Server error handler returns HTML (`GET`/`POST`), empty HTML `500` (`HEAD`), static HTML fallback when `TemplateResponse` raises, or JSON (`HTMX`/non-HTML/other methods), always applying defensive security headers with zero secret/trace leakage. Verified by `ServerErrorNegotiationTests`. |
| **F. Queue `pageshow`/breakpoint sync & `/positions` layout** | **P3** | **Fixed** | `discovery_queue.html` inverts `(max-width: 767px)` to `!(min-width: 768px)` (eliminating `767.5px` gap) and binds `window.addEventListener("pageshow", syncCandidateInputs)`. `positions.html` narrows `min-w-[64rem]` to `min-w-[54rem]` (rebuilt `tailwind.css`); `_position_row.html` adds `hidden lg:table-cell` on Contact `<td>` to match `<th>`. Verified by `test_pageshow_sync_breakpoint_and_positions_select_visible` (`wait_for` viewport width, `768px` column parity, `1280px` zero inner overflow) and visual inspection of `positions_1280_light.png` (unclipped `Applied` chevron, zero scrollbar). |
| **G. Gmail client edge cases** | **P3** | **Fixed** | `academiq/gmail/client.py`: `_validate_scopes()` fails closed on missing/empty/malformed/broadened scopes (subset of `{gmail.readonly, gmail.compose}`) in both `get_service()` and `run_oauth_flow()` (including `creds.scopes is None`). Token persistence `OSError` raises actionable non-sensitive `GmailUnavailable` without leaking paths or overwriting existing valid token files. Lazy optional dependency split preserved. Verified by `GmailClientHardeningTests`. |
| **H. CSRankings disk streaming & proxy hygiene** | **P3** | **Fixed** | `academiq/ingest/csrankings.py`: streams directly to `tempfile.mkstemp(..., dir=cache)` with `fsync`, 50 MiB cap, `content-encoding in ("", "identity")` truncation check, UTF-8 non-empty CSV header validation per file, `trust_env=False` (matching `digest.py`), `client_to_close` init guard, and `BaseException` cleanup preserving existing `dst`. Verified by `CsRankingsStreamingTests`. |
| **I. Documentation accuracy** | **P3** | **Fixed** | Added this dated addendum, appended `2026-12-31` correction notes to `docs/audit/FINAL_RESIDUAL_FINDINGS_2026-12-30.md` (without rewriting historical conclusions), and updated `docs/testing.md` chronology. |
| **CI / Branch protection `tailwind` gate** | **Merge Gate** | **Addressed (pending remote PR)** | Restored `.github/workflows/tailwind.yml` (exact job key `tailwind`), pinned all 11 `uses:` across `ci.yml`, `live-smoke.yml`, and `tailwind.yml` to verified 40-char commit SHAs (`actions/checkout`, `actions/setup-python`, `actions/setup-node`, `browser-actions/setup-chrome`), added `permissions: contents: read`, job `timeout-minutes`, and `live-smoke.yml` `concurrency` guard. Branch protection was **not** modified. |
| **Dependency lockfile (`P2-24`) & version `0.2.0`** | **P3 / Policy** | **Deferred (documented)** | `uv` and CVE scanners (`pip-audit`, `safety`) are absent in the local environment; `pyproject.toml` keeps `tzdata; sys_platform == 'win32'`, `[gmail]`/`[dev]` extras, and version `0.2.0` intentionally unchanged (no unrequested release bump). |
| **Pre-existing adjacent P3 items** | **P3** | **Deferred (documented)** | Outside bounded remediation scope: `toggle_document`/`update_document`/`delete_document` reads outside txn; `funding_*`/`document_*`/`professor_*` routes ignoring `False`; HTTP `Accept` q-value parsing; raw `creds.refresh()` upstream error text; `_shortlist_table.html` stripping `#shortlist-region` wrapper on HTMX swap; fractional `767.5px` Chrome zoom test; `lock_dir` mode-bit check (`0o077`), per-retry `lock_timeout` bound (`3x`), `LIKE` vs `substr` key match and guarded `ROLLBACK TO SAVEPOINT` on auto-rollback in `store.py`; `stderr` drain in cross-process lock test; stale editable `dist-info` in isolated Py `3.12` venv; `StarletteDeprecationWarning` (`httpx` -> `httpx2`); `ResourceWarning` temp-dir cleanup in pre-existing tests. |

## 3. Verification Evidence on Exact Final Code SHA `84cc8ce`

| Check | Environment | Exit | Result |
|---|---|---:|---|
| `git diff --check 7d2d21d..84cc8ce` | Git | `0` | Clean |
| `ruff check --no-cache .` | `ruff 0.17.8` | `0` | `All checks passed!` |
| `python -m compileall -q -f academiq tests scripts` | Python `3.12.10` | `0` | Clean |
| `python -m pip check` | Isolated Py `3.12.10` venv | `0` | `No broken requirements found.` (resolution only, not CVE scan) |
| `python -m pip check` | Isolated Py `3.11.15` venv | N/A | Unavailable (`No module named pip`) |
| Tailwind CSS `3.4.17` rebuild to temp file + SHA-256 compare | Node + npx | `0` | `Done in 1843ms.`, `25548` bytes, identical SHA-256 `9E5FFCFCA67AA7E10D68ACE66895E2ADDF3E0EAB00B3B11B7DCCF19183359652` |
| Full `unittest discover -s tests -v` | Python `3.12.10` | `0` | `Ran 375 tests in 314.985s`, `OK (skipped=14)` (`361` passed, `0` failed, `0` errors) |
| Full `unittest discover -s tests -v` | Python `3.11.15` | `0` | `Ran 375 tests in 314.022s`, `OK (skipped=14)` (`361` passed, `0` failed, `0` errors) |
| Chrome CDP `verify_final_ui_84cc8ce.py` | Disposable rich DB, `375`/`768`/`1280`/`1440`, light & dark | `0` | `21` screenshots, `overflows=[]`, `console_errors=[]`, `hidden_banner_leaks=[]`, `step1_desktop.saD=false`; `positions_1280_light.png` visually inspected (zero scrollbar, chevron unclipped) |
| Independent read-only review | `2484a8e..ba95351`, then delta `ba95351..84cc8ce` | — | **Approved** — all targeted P2/P3 items closed, zero regressions |

**14 skips (not passes):** `11` opt-in `ACADEMIQ_LIVE_SMOKE=1` tests in `tests/test_live_smoke.py` and `3` Windows OS-policy symlink tests (`2` in `tests/test_phase3_2_gate_a.py`, `1` in `tests/test_release_remediation_2026_12_31.py`).

## 4. Supply-Chain & CI Status Summary

- **Branch protection on `main` (read-only query, unmodified):** `strict: true`, `required_approving_review_count: 1`, `dismiss_stale_reviews: true`, `enforce_admins: false`; required contexts (`app_id: 15368`): `"Offline tests (Python 3.11)"`, `"Offline tests (Python 3.12)"`, `"Ruff lint"`, `"Tailwind CSS reproducibility"`, and `"tailwind"`.
- **Verified action pins:** `actions/checkout@11d5960a326750d5838078e36cf38b85af677262` (`v4`), `actions/setup-python@a26af69be951a213d495a4c3e4e4022e16d87065` (`v5`), `actions/setup-node@49933ea5288caeca8642d1e84afbd3f7d6820020` (`v4`), `browser-actions/setup-chrome@48ad923757ca74d66703209fe939badbdf80f2f4` (`v2.2.0`).
- **Unavailable scanners:** `mypy`, `pyright`, `bandit`, `vulture`, `pip-audit`, `safety`, `uv`, `gitleaks`; `setuptools` absent in isolated Py `3.12` venv; `pip` absent in isolated Py `3.11` venv.

## 5. Remaining Merge & Production Prerequisites

- **Pre-merge:** Push branch (when authorized), open PR targeting `main`, confirm remote GitHub Actions emits and passes all 5 required status checks (`Offline tests (Python 3.11)`, `Offline tests (Python 3.12)`, `Ruff lint`, `Tailwind CSS reproducibility`, `tailwind`) on the exact PR head SHA, and obtain at least 1 approving human review.
- **Pre-production:** Run `ACADEMIQ_LIVE_SMOKE=1` (noting EURAXESS transport/parse health vs actual candidate yield), run a low-risk authenticated Gmail smoke check on a test label after `pip install -e ".[gmail]"`, run `pip-audit` / CVE scan, evaluate a cross-platform lockfile (`P2-24`), and execute a separate approved operational DB change window with an encrypted WAL-inclusive backup (taken without opening the live DB in SQLite `mode=ro`), isolated restore verification, `scripts/db_preflight.py`, migration dry run, and rollback plan.

## 6. Actions Explicitly Not Taken

No push, pull request, merge, branch-protection modification, release tag, package publication, deployment, live smoke run, live Gmail OAuth/API call, or operational SQLite database access occurred.
