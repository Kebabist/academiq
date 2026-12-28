# Independent Re-Audit Report (r3) — Release Decision After R-16 Fix

**Release decision: GO**

- Repository: `<REPO_ROOT>`
- Branch: `remediation/audit-2026-12-23`
- Code reviewed: `c6045bc7025c9467b4c350c542dc33af5b75e115` (clean working tree)
- Audit date: 2026-12-26 (local)
- Audit folder: `audit/independent-reaudit-2026-12-26-r3/`
- Prior audits: `audit/independent-reaudit-2026-12-26/` and `...-r2/` (left unchanged; decisions were NO-GO limited to R-16, then GO)

## 1. Decision and gate result

| Gate item | Result | Evidence |
|---|---|---|
| All former NO-GO P2 risks fixed | **PASS** | 13/13 P2 risks VERIFIED FIXED (`NOGO_FINDINGS_VERIFICATION.csv`) |
| All former NO-GO P3 risks fixed | **PASS** | 7/7 P3 risks VERIFIED FIXED, including R-16 (abrupt-kill plaintext) |
| All 3 P1 findings verified fixed | **PASS** | ACAD-01 fixed (NEW-01 fixed); ACAD-02 and ACAD-03 verified |
| Accounting verified | **PASS** | harness item 9 and items 14-22 pass |
| No identity duplication / incorrect merging | **PASS** | harness items 0-4, 11, 12 |
| Core workflow and tests | **PASS** | 162 tests OK on Python 3.11 and 3.12 (7 live tests skipped; live smoke 7/7 OK) |
| Both Python versions working | **PASS** | 3.11.15 and 3.12.10: 162 tests OK; compileall and ruff exit 0 |
| No unexplained regression | **PASS** | no new regression found |
| Unverified environment items | NOTED | live Gmail, remote CI, POSIX file mode, CVE scan, coverage, browser review stay unverified and are not release blockers for this local tool (see RISK_REGISTER.md) |

Decision: **GO**. All prior NO-GO reasons are fixed and verified in this fresh audit.

## 2. Scope and controls

- The real repository was not modified by this audit. All execution used an extracted copy at `<TEMP_AUDIT_DIR>/src`.
- Existing audit evidence was not modified. The original `audit/e2e-2026-12-23.sha256` still passes all 13 files (`EVIDENCE/original_e2e_sha256_check.log`).
- No packages were installed. No real Gmail tokens were used. No messages were sent. No push or deploy.
- Live network use was bounded: one API contract probe (5 providers) and one live smoke run (7 tests).

## 3. Checks observed

| Check | Result | Evidence |
|---|---|---|
| Python 3.12.10 offline tests | 162 tests, OK (skipped=7), exit 0 | `EVIDENCE/independent_tests_py312.log` |
| Python 3.11.15 offline tests | 162 tests, OK (skipped=7), exit 0 | `EVIDENCE/independent_tests_py311.log` |
| Live smoke `PROF_LIVE_SMOKE=1` | 7/7 OK in 31.5s | `EVIDENCE/independent_live_smoke_py312.log` |
| Ruff | All checks passed, exit 0 | `EVIDENCE/ruff.log` |
| compileall 3.11 and 3.12 | both exit 0 | `EVIDENCE/compileall_py311.log`, `compileall_py312.log` |
| CSS rebuild twice (offline copy) | both builds and repo match SHA-256 `ea9c61c9...15009` | `EVIDENCE/css_build1.sha256`, `css_build2.sha256`, `css_repo.sha256` |
| Discovery harness | 27 checks: 22 pass, 5 observations, 0 fail, 0 error | `EVIDENCE/discovery_harness_results.json`, `discovery_harness.log` |
| Operations harness | 15 checks: 12 pass, 1 fail, 2 observations, 0 error | `EVIDENCE/ops_harness_results.json`, `ops_harness.log` |
| DNS probe | `127.0.0.1.nip.io` blocked by validation and fetch | `EVIDENCE/dns_probe.json` |
| Live API probe | all 12 requests HTTP 200; OpenAlex `per_page`, ROR v2 valid | `EVIDENCE/live_api_probe.json` |
| Abrupt-kill probe | no plaintext in destination after kill | `EVIDENCE/abrupt_kill_probe.json` |
| Real gpg backup/restore probe | gpg 2.4.9: only `.gpg` in destination, restore rows match, integrity ok, wrong passphrase rejected | `EVIDENCE/real_gpg_backup_restore.json` |

Notes:

- The one ops harness fail is the stale ACAD-10 fixture. It expects success when a fake `gpg` exits 0 without writing a file. The code raises `RuntimeError` and leaves no files. This is the NEW-15 fix.
- The 7 observations are unasserted recordings. Their output shows fixed behavior.

## 4. R-16 verification

- `profdash/backup.py`: when encryption is on, the plaintext SQLite snapshot and `.sqlite.gz` are built in a private temp directory created with `tempfile.mkdtemp(prefix="profdash-backup-")`. The backup destination receives only the final `.gpg` file. The temp directory is removed in a `finally` block on every normal or failed exit.
- `EVIDENCE/abrupt_kill_probe.json`: a child process is killed while fake `gpg` sleeps. `files_after_kill: []`, `plaintext_left_after_kill: false`.
- Regression tests in HEAD `c6045bc`: `test_acad10_encryption_keeps_plaintext_out_of_destination` and `test_acad10_abrupt_kill_during_encryption_leaves_no_plaintext_in_destination`. Both pass in the 162-test suite.
- Residual note: a hard kill can leave the plaintext file in the OS temp directory until cleanup. It is never in the backup folder. Temp directory has private permissions (`mkdtemp`).

## 5. NO-GO findings result

Full table: **NOGO_FINDINGS_VERIFICATION.csv** (20 rows, all 20 VERIFIED FIXED).

- P2: R-01..R-05, R-08, R-09, R-11..R-15, R-17 fixed.
- P3: R-06, R-07, R-10, R-16, R-18..R-20 fixed.

Full ACAD table: **REMEDIATION_VERIFICATION.csv** (28 rows). All ACAD-01..28 are VERIFIED FIXED, including ACAD-25 (naming aligned in README) and ACAD-26 (offline coverage added; live Gmail remains unverified).

## 6. Risks and unverified items

See **RISK_REGISTER.md**.

- All prior unaccepted P2 and P3 risks are closed.
- Accepted low risks remain: R-21 heuristic reply classifier, R-22 heuristic funding/eligibility labels (human confirmation required).
- Unverified environment items remain: live Gmail OAuth, remote GitHub Actions, POSIX token file mode on Windows, dependency CVE scan, coverage percentage, browser review, live provider behavior at scale.

## 7. Evidence index

All files are under `audit/independent-reaudit-2026-12-26-r3/EVIDENCE/`:

- Repo state: `git_head.txt`, `git_status.txt`, `uncommitted.diff`, `remediation_commit.diff`
- Tests/lint/runtime: `independent_tests_py312.log`, `independent_tests_py311.log`, `independent_live_smoke_py312.log`, `ruff.log`, `compileall_py312.log`, `compileall_py311.log`
- CSS: `css_build1.log`, `css_build2.log`, `css_build1.sha256`, `css_build2.sha256`, `css_repo.sha256`
- Harnesses: `harness_discovery.py`, `harness_ops.py`, `discovery_harness_results.json`, `discovery_harness.log`, `ops_harness_results.json`, `ops_harness.log`
- Probes: `dns_probe.py`, `dns_probe.json`, `live_api_probe.py`, `live_api_probe.json`, `probe_abrupt_kill.py`, `abrupt_kill_probe.json`, `probe_real_gpg_backup_restore.py`, `real_gpg_backup_restore.json`
- Controls: `original_e2e_sha256_check.log`
- CSV builder: `update_deliverables.py`

**Final decision: GO.**
