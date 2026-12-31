# Testing

Run the full offline suite, lint, compilation, and CSS checks from the repository root:

```bash
pip install -e .
python -m unittest discover -s tests -v
python -m unittest -v tests.test_browser_discovery
ruff check --no-cache .
python -m compileall -q academiq tests
bash scripts/build_tailwind.sh
git diff --exit-code -- academiq/dashboard/static/tailwind.css
```

During the ordinary test run, 11 opt-in live tests in `tests/test_live_smoke.py`
skip unless `ACADEMIQ_LIVE_SMOKE=1` is set. On Windows, 2 additional tests in
`tests/test_phase3_2_gate_a.py` skip when OS/user policy disallows creating
symlinks. Skipped tests are not passes.

To run the opt-in live smoke tests separately (requires network access):

```bash
ACADEMIQ_LIVE_SMOKE=1 python -m unittest tests.test_live_smoke -v
```

In `test_reliable_sources_complete`, query-capable API sources (`ror`,
`openalex_*`, `orcid`, `crossref`) require at least 1 candidate. For `euraxess`,
which ignores `GET keywords=` upstream (verified `2026-12-29`), the test checks
transport/parse health (`status == "completed"`, `reconciled == True`,
`error_count == 0`, `items_seen >= 1`, and `rejected == items_seen` when zero
candidates match `"machine learning"`). A passing run with zero EURAXESS matches
confirms healthy parsing and filtering, not live candidate yield.

Deterministic offline tests for automatic scholarship and internship discovery
(RSS/Atom feeds, XXE rejection, `allowed_hosts`, `robots.txt`, evidence-based
opportunity status, neutral citizenship eligibility, cross-source dedup,
migration v4 to v5, scheduling, CLI, and dashboard routes) live in
`tests/test_auto_discovery_opportunities.py`.

## Browser tests

`tests/test_browser_discovery.py` drives a real headless Chromium or Chrome
through the DevTools protocol. It does not add a Python package. It checks the
discovery overview "Mark as seen" button, the queue bulk approve, reject and
defer actions against the database, and the discovery sources page.

The test finds a browser in this order:

1. `ACADEMIQ_BROWSER_PATH`: full path to a Chrome, Chromium or Edge executable.
2. Common command names on `PATH`: `google-chrome`, `google-chrome-stable`,
   `chromium`, `chromium-browser`, `microsoft-edge`, `chrome`.
3. Common install folders on Windows, macOS and Linux, including Playwright
   browser folders.

If no browser is found, the browser tests skip with a message. To install one
for local runs, use any of these:

```bash
# Debian/Ubuntu
sudo apt-get install -y google-chrome-stable

# macOS (Homebrew)
brew install --cask google-chrome

# Any OS with Node.js, Playwright browser only (no project dependency)
npx playwright install chromium

# Or point at an existing browser
export ACADEMIQ_BROWSER_PATH=/usr/bin/google-chrome
```

Note for Windows: set the variable in your shell before running tests, for
example `set ACADEMIQ_BROWSER_PATH=C:\Program Files\Google\Chrome\Application\chrome.exe`.

## CI

`.github/workflows/ci.yml` runs on every push and every pull request. The
`offline-tests` job runs on Python 3.11 and 3.12 and includes the browser
tests. It installs Chrome with the pinned action
`browser-actions/setup-chrome@v2.2.0` (`chrome-version: stable`) before the
test step, then passes its `chrome-path` output to the test process through
`ACADEMIQ_BROWSER_PATH`. The step needs no extra Python package.

The other jobs run `ruff check .` (pinned `ruff==0.17.8`) and check that the
committed Tailwind CSS matches a rebuild from `scripts/build_tailwind.sh`.

Local verification is separate from remote GitHub Actions CI. Do not treat
local test results as remote CI results unless GitHub Actions has executed
against that exact revision.

The historical `v0.2.0` (`07de811`) release baseline had 297 tests (284 passed,
13 skipped: 11 opt-in live tests and 2 Windows symlink OS-policy skips).

For the post-`v0.2.0` automatic discovery implementation, verification on
Windows was recorded against the working tree immediately before the final
documentation edit (based on `1261e93`, not attributed to any subsequent commit
that did not yet exist when the runs executed):

- **Python 3.11.15 and Python 3.12.10 offline suites:** each run reported
  313 tests, 300 passed, and 13 skipped (all 11 real Chrome browser tests in
  `tests/test_browser_discovery.py` passed in both runs), with `ruff 0.17.8`
  (`ruff check --no-cache .`), `compileall`, and Tailwind CSS rebuild/diff
  passing on that same working tree.
- **Skips (not passes):** 11 opt-in `ACADEMIQ_LIVE_SMOKE=1` tests in
  `tests/test_live_smoke.py` and 2 Windows OS-policy symlink tests in
  `tests/test_phase3_2_gate_a.py`.
- **Live smoke (separate, earlier run):** `ACADEMIQ_LIVE_SMOKE=1` reported
  `11/11` OK (with `euraxess` transport/parse healthy and 0 candidates matching
  `"machine learning"` on unfiltered upstream pages). That run executed
  immediately prior to the HTML `step="0.1"` attribute edit included in
  `1261e93` (unrelated to `test_live_smoke.py`) and was not rerun during the
  documentation edits.
- **Not executed:** remote GitHub Actions CI and production DB migrations have
  not been run for the post-`v0.2.0` discovery revision.

For the December 30, 2026 full-stack audit remediation branch
(`remediation/full-stack-audit-2026-12-30`, branched from `7d2d21d`):

- **Commit `510d1b1` (Windows, local):** `ruff check --no-cache .` (`0.17.8`),
  `python -m compileall -q academiq tests scripts`, and
  `git diff --check 7d2d21d..HEAD` all exited `0`. Full offline suites passed
  on both Python `3.12.10` (`Ran 347 tests in 148.930s`, `OK (skipped=13)`) and
  Python `3.11.15` (`Ran 347 tests in 146.423s`, `OK (skipped=13)`). The 13
  skips are the 11 opt-in `ACADEMIQ_LIVE_SMOKE=1` tests and 2 Windows OS-policy
  symlink tests (skips are not passes).
- **Commit `1f9b67f` (working tree validated before commit, CSS/template fix
  for `#htmx-error-banner` `[hidden]` specificity):** Tailwind CSS rebuild
  (`1209ms`, zero drift), `ruff check --no-cache .`,
  `tests.test_audit_remediation_2026_12_30` + `tests.test_browser_discovery`
  (`Ran 37 tests in 28.245s`, `OK`), and a 20-screenshot headless Chrome CDP
  pass (`375x812`, `768x1024`, `1280x800`, `1440x900`, light and dark) with
  zero overflows, zero console errors, and `#htmx-error-banner` hidden on load.
- **Not executed:** full 347-test suites were not re-run after `1f9b67f`
  (only the 37 targeted + Chrome browser tests and 20-screenshot CDP pass were
  re-run), remote GitHub Actions CI has not run on this unpushed branch,
  `ACADEMIQ_LIVE_SMOKE=1` was not run, and live Gmail OAuth/API calls were not
  run.

Final exact-HEAD verification pass (December 30, 2026):

- **Commit `c779fca` (initial RC check):** Ruff, `compileall`,
  `git diff --check 7d2d21d..HEAD`, and Tailwind build/drift (`712ms`) exited
  `0`. Full offline suites on both Python `3.12.10` (`207.102s`) and Python
  `3.11.15` (`229.053s`) caught **1 failure**:
  `test_sanitized_audit_and_docs_contain_no_local_paths_or_usernames` (local
  Windows path leaked into `docs/audit/FULL_STACK_AUDIT_REMEDIATION_2026-12-30.md`;
  333 passed, 1 failed, 13 skipped).
- **Commit `10134bf` (final code/test/doc fixes):** Ruff (`0.17.8`),
  `compileall`, `git diff --check 7d2d21d..HEAD`, Tailwind build/drift
  (`1415ms`), and `python -m pip check` (Python 3.12) all exited `0`. Full
  offline suites passed on Python `3.12.10` (`Ran 348 tests in 186.884s`,
  `OK (skipped=13)`) and Python `3.11.15` (`Ran 348 tests in 176.113s`,
  `OK (skipped=13)`), with 335 passed and 13 skipped (11 opt-in
  `ACADEMIQ_LIVE_SMOKE=1` tests and 2 Windows OS-policy symlink tests; skips
  are not passes). Live headless Chrome CDP verification (`21` screenshots
  across `375x812`, `768x1024`, `1280x800`, `1440x900`, light and dark) exited
  `0` with zero overflows, zero console errors, zero hidden-banner leaks, and
  verified `#htmx-error-banner` show/dismiss lifecycle on a real HTTP 404 HTMX
  POST.
- **Not executed / unavailable:** `pip` is not installed in the isolated
  Python 3.11 venv (`pip check` unavailable there); offline wheel build
  (`--no-build-isolation`) failed because `setuptools` is not installed in the
  isolated Python 3.12 venv; remote GitHub Actions CI, `ACADEMIQ_LIVE_SMOKE=1`,
  and live Gmail OAuth/API calls remain unexecuted. See
  `docs/audit/FINAL_VERIFICATION_2026-12-30.md`.

Residual findings closure pass (December 30, 2026, `62f2e5e`..`d9973a8`):

- **Commit `62f2e5e` (superseded by `fd15464`/`d9973a8`):** Full Python 3.12
  and 3.11 suites passed (`355` tests, `342` passed, `13` skipped), and Chrome
  CDP passed (`21` screenshots), but Tailwind drift check exited `1` because
  `tailwind.css` needed rebuilding after `positions.html` changed `sm:w-60` to
  `sm:w-64`.
- **Commit `d9973a8` (after Tailwind rebuild + review fixes in `fd15464`):**
  Ruff (`0.17.8`), `compileall`, `git diff --check 7d2d21d..HEAD`, Tailwind
  build/drift (`1315ms`), and `python -m pip check` (Py 3.12) all exited `0`.
  Full offline suites passed on Python `3.12.10` (`Ran 355 tests in 161.100s`,
  `OK (skipped=13)`) and Python `3.11.15` (`Ran 355 tests in 172.598s`,
  `OK (skipped=13)`). Chrome CDP (`21` screenshots, `375`/`768`/`1280`/`1440`,
  light and dark; executed on `fd15464`, differing from `d9973a8` only by a
  test `Path` import) exited `0` with zero overflows, zero console errors, zero
  hidden-banner leaks, and Select All clearing immediately on uncheck. See
  `docs/audit/FINAL_RESIDUAL_FINDINGS_2026-12-30.md`.

Final release remediation and supply-chain hardening pass (December 31, 2026,
`4a7eb4d`..`84cc8ce`):

- **Commit `ba95351` (intermediate, superseded by `84cc8ce`):** Ruff (`0.17.8`),
  `compileall -q -f`, `git diff --check 7d2d21d..ba95351`, Python `3.12`
  `pip check`, and Tailwind CSS `3.4.17` rebuild (`1237ms`, `25548` bytes,
  identical SHA-256 `9E5FFCFCA67AA7E10D68ACE66895E2ADDF3E0EAB00B3B11B7DCCF19183359652`)
  all exited `0`. Full offline suites passed on Python `3.12.10`
  (`Ran 373 tests in 261.543s`, `OK (skipped=14)`) and Python `3.11.15`
  (`Ran 373 tests in 261.474s`, `OK (skipped=14)`).
- **Commit `84cc8ce` (final code SHA after independent-review fixes):** Ruff
  (`0.17.8`), `compileall -q -f academiq tests scripts`,
  `git diff --check 7d2d21d..84cc8ce`, Python `3.12` `pip check`, and Tailwind
  CSS `3.4.17` rebuild (`1843ms`, `25548` bytes, identical SHA-256
  `9E5FFCFCA67AA7E10D68ACE66895E2ADDF3E0EAB00B3B11B7DCCF19183359652`) all exited
  `0`. Full offline suites passed on Python `3.12.10`
  (`Ran 375 tests in 314.985s`, `OK (skipped=14)`) and Python `3.11.15`
  (`Ran 375 tests in 314.022s`, `OK (skipped=14)`), with `361` passed, `0`
  failed, and `0` errors on each version. Live headless Chrome CDP verification
  (`21` screenshots across `375`/`768`/`1280`/`1440`, light and dark) exited
  `0` with zero overflows, zero console errors, zero hidden-banner leaks, and
  visual confirmation that `/positions` at `1280x800` fits the `Applied`
  dropdown chevron with no inner horizontal scrollbar.
- **Skips (`14` total, not passes):** `11` opt-in `ACADEMIQ_LIVE_SMOKE=1`
  tests in `tests/test_live_smoke.py` and `3` Windows OS-policy symlink tests
  (`2` in `tests/test_phase3_2_gate_a.py`, `1` in
  `tests/test_release_remediation_2026_12_31.py`).
- **Not executed / unavailable:** Remote GitHub Actions CI (branch unpushed),
  `ACADEMIQ_LIVE_SMOKE=1`, live Gmail OAuth/API calls, `mypy`, `pyright`,
  `bandit`, `vulture`, `pip-audit`, `safety`, `uv`, `gitleaks`, `pip` in the
  isolated Python `3.11` venv, and `setuptools` in the isolated Python `3.12`
  venv. See `docs/audit/FINAL_RELEASE_REMEDIATION_2026-12-31.md`.
