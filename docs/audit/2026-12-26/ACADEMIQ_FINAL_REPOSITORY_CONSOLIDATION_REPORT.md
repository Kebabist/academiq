# Academiq — Final Repository Consolidation Report

**Final Decision:** `INTEGRATED WITH QUALIFICATIONS — SPECIFIED RISKS REMAIN`  
**Date:** 2026-12-26  
**Authoritative Branch:** `main` (synchronized with `origin/main`)  
**PR #6 Merge Commit:** `27e89b9a557165e50292e32175b948b2e0c54e33` (`https://github.com/Kebabist/academiq/pull/6`)

*(Why `INTEGRATED WITH QUALIFICATIONS` instead of unconditional `FULL INTEGRATION SUCCESS`: all Git, branch, local test, and CI gates passed completely, including real Linux symlink tests, while `11` live/authenticated tests self-skip offline, the upstream `euraxess` GET `keywords=` limitation remains open, and Phase 4 schema decisions remain intentionally unimplemented pending owner sign-off.)*

---

## A. Initial State

Before consolidation:
- **Local branches:** `fix/discovery-tracks-and-apis` @ `ad29634` (active HEAD), `main` @ `f88f1da` (`26` commits behind `origin/main`, `0` unique commits), `rename/academiq` @ `c74e8bf` (`0` unique commits vs `origin/main`, `tree(c74e8bf) == tree(e653eac)`).
- **Remote refs (via `ls-remote`):** `refs/heads/main` @ `e653eac8fe68132fccfbcb1836d36de1e8785773`, `refs/heads/fix/discovery-tracks-and-apis` @ `ad29634b62805f2cb352dda1f58f53b2e0c54e33` (`rename/academiq` already deleted on GitHub after PR #5 merged; local `origin/rename/academiq` was stale).
- **Stash:** `stash@{0}` (`80d67cf`, `On main: pre-origin-main-rename`) — preserved untouched.
- **Working tree:** `44` modified tracked files, `0` staged files, `11` untracked entries (`5` unredacted root audit reports, `docs/audit/2026-12-26/data_integrity_extension_manifest.md`, `scripts/db_preflight.py`, and `4` new test modules).

---

## B. Commit Selection

- **Kept & integrated:** Existing commits `c71497f` (MSc/PhD discovery tracks and API/route/aggregation fixes) and `ad29634` (clean merge of PR #5 source commit `c74e8bf`), plus all verified Phases 1–3.2 local remediation files (`44` modified tracked files), `scripts/db_preflight.py`, all `4` new regression test files (`test_audit_regressions.py`, `test_remediation_phase2.py`, `test_phase3_schema_and_deliverables.py`, `test_phase3_2_gate_a.py`), the sanitized `data_integrity_extension_manifest.md`, and the sanitized `ACADEMIQ_FINAL_ENGINEERING_AND_INTEGRATION_REPORT.md`.
- **Excluded from Git:** All `5` unredacted root-level intermediate reports (contained local references/paths; archived byte-identically outside the repository with verified SHA-256 hashes).
- **No production data committed:** Zero SQLite databases, WAL/SHM files, credentials, tokens, emails, or real record identifiers entered Git.

---

## C. Duplicate and Superseded Change Analysis

- `c74e8bf` (`rename/academiq`) had an identical Git tree (`4af54a19ec11b194e8cb6f1cde6eeb03dbffb3aa`) to PR #5's merge commit `e653eac` on `origin/main`, and was already an ancestor of `ad29634`. Merging via PR #6 introduced zero duplicated commits or diffs.
- Local `main` (`f88f1da`) had `0` unique commits relative to `origin/main` and was updated strictly via fast-forward (`--ff-only`).
- Recursive `_reject_lone_surrogates()` in `academiq/scholarships_import.py` was replaced by an iterative depth-bounded implementation (`MAX_DELIVERABLES_JSON_DEPTH = 64`) after Ubuntu Python 3.12 CI caught a `RecursionError` on 3,000-deep JSON.
- `scrollIntoView({block: 'center', inline: 'center'})` in `tests/test_browser_discovery.py` was replaced with `behavior: 'instant'` after Ubuntu Python 3.11 CI caught a smooth-scroll CDP click race against `html { scroll-behavior: smooth }`.

---

## D. Gate A Verification

All 15 Gate A verification areas were confirmed implemented and regression-tested:
1. `_funding_level_from_glorno()` precedence & negation/conditional/stipend-scoping.
2. Accurate HTTP `400` / `404` error handling on `applications_create`/`update`.
3. `deliverables.json` v1 fail-closed dirs, symlinks (incl. real POSIX symlinks on Linux CI), loops, `PermissionError`, `10 MiB` single-fd bounded read, depth limit `64`, lone UTF-16 surrogates, strict URL checks, and relative provenance.
4. Indexed vs uncached canonical OpenAlex/ROR/S2 normalization and semantic precedence parity (`8.70×`–`11.98×` benchmark speedup).
5. `_rebuild_table()` `PRAGMA foreign_keys=ON` refusal, single-pass SQL lexer, quote-aware `UPDATE OF` parsing, `table_xinfo()` hidden/generated column guard, expression-default rejection, dependent view/external trigger refusal, stale `sqlite_sequence` cleanup, and `sqlite3.Row`-safe `PRAGMA quick_check`.
6. Pre-migration backup encryption when `ACADEMIQ_BACKUP_PASSPHRASE` is set and `.pre-restore.tmp` cleanup on restore failure.
7. `cmd_serve()` migrating before opening the browser; read-only `_pending_migration_steps()` and `_discovery_db(..., read_only=True)` skipping unnecessary migrations/seeding.
8. `scripts/db_preflight.py` verified read-only (`query_only == 1`), zero PII, UNC URI handling, extension/trigger inventory, `migrations_diff`, and normalized DDL drift (`0`).
9. Preservation of the `7`-table (`2,286`-row), `7`-index, `24`-`trg_cl_*`-trigger legacy `data-integrity-hardening` extension and `scholarships_db.py`'s opportunistic `change_log` writer.

---

## E. Historical Evidence

All `5` unredacted root-level reports (`AUDIT_REPORT.md`, `ACADEMIQ_CRITICAL_REMEDIATION_REPORT.md`, `ACADEMIQ_PHASE3_SCHEMA_AND_INTEGRATION_REPORT.md`, `ACADEMIQ_PHASE3_1_INDEPENDENT_REVIEW_AND_PREFLIGHT.md`, `ACADEMIQ_PHASE3_2_GATE_A_REMEDIATION_REPORT.md`) were copied byte-identically into a private external safety checkpoint outside the repository (alongside a verified `all_refs.bundle` covering all `9` refs including `refs/stash`, full binary tracked diff, and SHA-256 manifest) before removal from the repository root:

| Archived Report | Bytes | SHA-256 |
|---|---:|---|
| `AUDIT_REPORT.md` | `55,556` | `7135f634e30b8c3ed2eee093cc671c96b7233845d9c553e945f3b9592846aa97` |
| `ACADEMIQ_CRITICAL_REMEDIATION_REPORT.md` | `51,694` | `eeccadc923ded367ca904f1ff0d21449e51da374ffbcd5827101cb7a1f479575` |
| `ACADEMIQ_PHASE3_SCHEMA_AND_INTEGRATION_REPORT.md` | `31,437` | `d7fed0a5f84381cf2963a09cc83c58b4b1684bcb4fbff65997e701d9b6949928` |
| `ACADEMIQ_PHASE3_1_INDEPENDENT_REVIEW_AND_PREFLIGHT.md` | `33,559` | `64c38183ec5640a966761807bf9f5a410b883ef2e10a494f82f19baaf376e520` |
| `ACADEMIQ_PHASE3_2_GATE_A_REMEDIATION_REPORT.md` | `22,654` | `c622f5ae2c7ec585b11c3937d3e541888af3516c610a79751ee0f48edb99aff5` |

---

## F. Commit History Integrated via PR #6

| SHA | Message | Purpose |
|---|---|---|
| `c71497f` | Add MSc/PhD discovery tracks and fix API connector, route, and aggregation bugs | Pre-existing discovery tracks and API remediation |
| `ad29634` | Merge PR #5 remediation commit c74e8bf into fix/discovery-tracks-and-apis | Clean ancestry integration of PR #5 |
| `bcac22f` | Harden migrations, schema parity, backup encryption, and CLI entry points | 4 files (`+565` / `-60`) |
| `0b4c42f` | Fix security, aggregation, dedup parity, deliverables JSON, and UI safety | 39 files (`+1,593` / `-538`) |
| `9893094` | Add read-only SQLite preflight tool and Phases 1-3.2 regression tests | 6 files (`+2,961`) |
| `7a1c76d` | Document sanitized Phases 1-3.2 report and protected DB extension manifest | 2 files (`+263`) |
| `9db52aa` | Fix iterative JSON depth/surrogate check and browser test smooth-scroll race | 2 files (`+21` / `-12`, resolved Ubuntu CI failures) |
| `27e89b9` | Merge pull request #6 from Kebabist/fix/discovery-tracks-and-apis | Normal merge commit into `main` |

---

## G. Pull Request and Integration

- **PR:** `#6` — [https://github.com/Kebabist/academiq/pull/6](https://github.com/Kebabist/academiq/pull/6)
- **Direction:** `fix/discovery-tracks-and-apis` → `main`
- **Merge strategy:** Normal merge commit (`gh pr merge 6 --merge`; zero force pushes, zero history rewrites)
- **Merge commit on `main`:** `27e89b9a557165e50292e32175b948b2e0c54e33` (tree identical to `9db52aa`)
- **Post-merge CI on `main`:** Run `52002399702` (`CI`: **success**) and `52002399722` (`Tailwind CSS check`: **success**)
- **PR #6 CI checks (`9db52aa`):** `Offline tests (Python 3.11)` pass, `Offline tests (Python 3.12)` pass, `Ruff lint` pass, `Tailwind CSS reproducibility` pass, `tailwind` pass.

---

## H. Final Tests (on Merged `main` `27e89b9`)

| Check | Result | Notes |
|---|---|---|
| `ruff check .` | **Passed** | Exit 0 |
| `python -B -m compileall -q academiq tests scripts/db_preflight.py` | **Passed** | Exit 0 |
| Local Windows full suite (`discover -s tests -q`) | **`284` ran: `271` passed, `13` skipped, `0` failed, `0` errors** (`106.259s`) | `11` live skips (NOT counted as passed) + `2` Windows symlink OS-policy skips; GPG encrypted round-trip & Chrome E2E passed |
| Ubuntu CI (`Python 3.11` & `3.12`) | **Passed** (`52002399702`) | Includes real POSIX symlink tests (`11` live skips only) |
| Tailwind CSS reproducibility | **Passed** (`52002399722`) | Zero diff against `academiq/dashboard/static/tailwind.css` |

---

## I. Branch Cleanup

| Branch | Scope | Action | Evidence |
|---|---|---|---|
| `main` | Local & `origin/main` | **Retained** | Sole authoritative branch at `27e89b9` (fast-forwarded cleanly) |
| `rename/academiq` | Local (`c74e8bf`) | **Deleted (`git branch -d`)** | PR #5 `MERGED`, `0` unique commits, remote already removed |
| `origin/rename/academiq` | Remote-tracking ref | **Pruned (`git fetch --prune`)** | Already deleted on GitHub |
| `fix/discovery-tracks-and-apis` | Local & remote (`9db52aa`) | **Deleted (`git branch -d` & `push --delete`)** | PR #6 `MERGED`, all commits reachable from `main` |
| `stash@{0}` | Local stash (`80d67cf`) | **Preserved** | Never dropped; backed up in external safety bundle |

---

## J. Repository Cleanup

- **Archived externally (SHA-256 verified) & removed from repo root:** All `5` unredacted root-level audit reports.
- **Committed in `docs/audit/2026-12-26/`:** `data_integrity_extension_manifest.md`, `ACADEMIQ_FINAL_ENGINEERING_AND_INTEGRATION_REPORT.md`, and this consolidation report.
- **Removed safely (non-destructive):** Stale `__pycache__`, `.ruff_cache`, and `.pytest_cache` directories only (no `git clean`).
- **Preserved untouched:** `.agents/`, `.claude/`, `skills-lock.json`, local research files, local SQLite databases/backups, and the `7`-table / `2,286`-row / `24`-trigger legacy database extension.

---

## K. Remaining Risks

- **Upstream provider issue:** `euraxess` GET endpoint ignores `keywords=` (filtered client-side); live smoke failure remains documented and unmasked.
- **Unverified live/authenticated integrations:** `11` live tests skip offline (Gmail OAuth, key-backed Semantic Scholar, live API smoke).
- **Deferred Phase 4 schema decisions:** Gmail message ID uniqueness, programme deadline FK deletion policy, additive four-state `coverage_status`, selective FK constraints, redundant index cleanup, and formal ownership/adoption decision for the `data-integrity-hardening` extension.
- **Minor LOW polish items:** `/professor/{{ id }}` `|urlencode` consistency across remaining templates, structured JSON `notes` for promoted universities, per-restore unique temporary filename, incremental single-batch `dedup_index` updates, `safe_mailto` apostrophe/IDN support, and `days_left` UTC-vs-local midnight alignment.

---

## L. Final Decision

**`INTEGRATED WITH QUALIFICATIONS — SPECIFIED RISKS REMAIN`**
