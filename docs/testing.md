# Testing

Run the full suite from the repository root:

```bash
pip install -e .
python -m unittest discover -s tests -v
ruff check .
python -m compileall -q academiq tests
```

The live smoke tests in `tests/test_live_smoke.py` skip unless
`ACADEMIQ_LIVE_SMOKE=1` is set. They also need network access to the public
provider APIs.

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

The other jobs run `ruff check .` and check that the committed Tailwind CSS
matches a rebuild from `scripts/build_tailwind.sh`.
