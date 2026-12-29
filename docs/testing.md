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

Local verification on an unpublished feature branch is separate from remote
GitHub Actions CI. Do not treat local test results as remote CI results until
GitHub Actions runs against the pushed commit.

On the unpublished `feature/automatic-scholarship-internship-discovery` branch,
the historical `v0.2.0` (`07de811`) release baseline had 297 tests (284 passed,
13 skipped). Feature-branch verification at `1261e93` reported 313 tests
(300 passed, 13 skipped: 11 opt-in live tests + 2 Windows symlink skips) on
both Python 3.11.15 and Python 3.12.10 with real Chrome (`11/11` browser tests),
`ruff 0.17.8`, `compileall`, and Tailwind reproducibility passing. The separate
`ACADEMIQ_LIVE_SMOKE=1` run (`11/11`, with EURAXESS returning 0 matches for
`"machine learning"` on unfiltered pages) ran immediately prior to the final
HTML `step="0.1"` attribute edit (unrelated to `test_live_smoke.py`). Remote CI
and production DB migrations have not been run for this branch.
