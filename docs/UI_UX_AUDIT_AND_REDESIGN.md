# UI/UX Audit and Redesign Report

Date: 2026-12-26. Branch: `remediation/audit-2026-12-23`.
Scope: the user-facing dashboard (`profdash/dashboard/`). Backend logic, routes,
form names, database schema, security controls and backup code are unchanged.

## A. Skill activation

| Skill | Installed | Location | Applied |
| --- | --- | --- | --- |
| ui-research | Yes, `npx skills@latest add emilkowalski/skills --skill ui-research` | `.agents/skills/ui-research/SKILL.md`, `.claude/skills/ui-research` | Research decisions use one reference per pattern, source and evidence type, one final recommendation. |
| UI/UX Pro Max | Yes, `npx ui-ux-pro-max-cli init --ai universal` (the CLI has no `--dry-run` option; it runs `--force`/`--offline` only) | `.agents/skills/ui-ux-pro-max/` plus supporting design, brand, design-system, ui-styling, banner and slides skills | Design-system query produced the institutional navy/serif direction; adapted to warm paper + deep green to avoid the common blue dashboard look. UX query confirmed visible focus and focus-not-obscured rules. |
| Taste Skill (`design-taste-frontend`) | Yes, `npx skills add https://github.com/Leonxlnx/taste-skill --skill design-taste-frontend` | `.agents/skills/design-taste-frontend/SKILL.md` | Existing-project redesign, plain copy, no decorative arrows, native scroll and reduced motion, dashboard "answers paired with evidence" rule. |
| AntiSlop | Yes, project-level via `npx skills add miqdadbadjuber/anti-slop` (the interactive installer `npx antislop-ai --mode during` needs a TTY; the skills route installs the same folders) | `.agents/skills/antislop*` (core, ui, copywriting, human, layoutmobile, pixel, code) | Applied during implementation, with `DESIGN.md` and the gate in section H. |

All four are discoverable as `SKILL.md` files under the project `.agents/skills/`
path the `skills` CLI reports as the universal target. No global agent config
was changed.

## B. Research findings

See `docs/UI_UX_RESEARCH.md`. References: Linear Triage/Inbox, GitLab merge
request review/homepage (open source), Notion databases/dashboards, Airtable
record review, two secondary table/bulk-action studies, WAI-ARIA APG.
Evidence is documented in official docs or seen in secondary captures; no
live logins were used. Adopted: single review action set, grouped queues with
counts, one filter toolbar, row-level status summary, sticky header and
action row, plain empty states. Rejected: Linear keyboard shortcuts, floating
selection bar, Notion-style view switching.

## C. Original UX audit

Observed in code and rendered pages:

| # | Severity | Finding | Evidence |
| --- | --- | --- | --- |
| 1 | High | Brand name "ProfDash"/"Professor Dashboard" appeared in the header logo (PD), base title, 27 page titles, footer | `_base.html`, `*.html` title blocks, `app.py` |
| 2 | High | Navigation was a single cramped row with 8 links plus a "More" dropdown holding 11 more routes; destinations had no grouping cue on desktop | `_base.html` |
| 3 | High | Default theme was forced dark; light was optional. Dark-only feels generic and hurts long reading | `<html class="dark">` in `_base.html` |
| 4 | Medium | Hidden-country chips had three different visual styles; toasts/banners were inline utility scraps repeated per page | `_base.html`, `discovery.html`, `discovery_candidate.html` |
| 5 | Medium | Discovery queue filters were unlabeled inline styles; bulk actions and note field were loose rows with no "selected" relationship | `discovery_queue.html` |
| 6 | Medium | Table header duplicated `tabindex`/`role` attributes; empty and error states varied between pages | `_table_content.html` |
| 7 | Medium | Light mode surface contrast in badges and score chips used text-*-600 on 15% tint, borderline at 4.5:1 | `_macros.html` |
| 8 | Low | Buttons came in many shapes: pill links, `rounded-full` chips, `rounded-lg` buttons, raw `button` elements | templates |
| 9 | Low | Arrows (`→`) decorated link endings across five templates | templates |
| 10 | Medium | Phone view had no visible text on the menu button and tables depended on swipe without a hint on most pages | `_base.html`, `_table_content.html` |
| 11 | Low | Home page had no clear page-level heading hierarchy; "Action queues" was an uppercase tiny label | `home.html` |

Hypotheses not tested with users: long queue sessions may fatigue from
repeated scroll; users may miss the "Mark as seen" banner on mobile. These
were treated as layout risks, not proven findings.

## D. New design direction

"Reading Room": warm paper background, dark ink, deep green accent, serif
headings with sans data, compact rectangular badges, outlined secondary
buttons. Full tokens, spacing and rules are in `DESIGN.md`.

## E. Rebranding

Removed from every user-facing place: header wordmark and "PD" mark, page
titles and `<title>`, footer, menu aria-label, FastAPI title, docstring.
Replaced with an abstract note-card SVG mark and the neutral descriptor
"Research workspace". The favicon uses the same abstract mark, no letter P.

Preserved on purpose (internal or technical identity): Python package
`profdash`, CLI `prof`, `profdash/dashboard/static/profdash.css` filename,
`data/profdash.sqlite`, config dirs `~/.config/profdash`, backup temp prefix
`profdash-backup-*`, historical audit reports, verification CSVs, tests and
fixtures, README/docs that describe installation and CLI, and the
`ProfDashSmoke` user-agent in live smoke tests. The README product title
("Academiq") was not changed, and no new brand name was invented.

## F. Implementation

- `tailwind-input.css`: new light/dark RGB tokens, theme-colour handling.
- `profdash.css`: rewritten interface layer: sidebar shell, serif headings,
  button/input/badge/banner/stat/toolbar components, accessible focus,
  responsive rules at 400/640/1024/1200 px, touch targets, reduced motion.
- `_base.html`: grouped sidebar (Research, Discovery, Applications, Outreach)
  at 1200 px and up, compact top bar with search and theme toggle, mobile
  drawer, hidden-country bar, skip link, neutral footer, auto theme from
  saved choice or system preference.
- `_macros.html`: new page header, cards, stat tiles, score chip colours,
  empty state.
- `home.html`: rewritten overview with stat row, action queues and lists.
- `discovery.html`: new hierarchy, six stat tiles, queue cards, collect form.
- `discovery_queue.html`: filter toolbar, sticky bulk action row, accessible
  table, explicit empty state; form action, field names and button values are
  unchanged so `test_browser_discovery.py` still passes.
- `discovery_candidate.html`, `discovery_sources.html`: banner, button and
  heading language; no form or route changes.
- `professors`, `applications`, `scholarships`, `deadlines`, `search` and
  other pages: titles rebranded, arrow suffixes removed, new components
  applied through shared CSS and macros.
- `tailwind.css`: rebuilt with `scripts/build_tailwind.sh` (Tailwind 3.4.17).
- `app.py`: FastAPI title/docstring only.

## G. Testing

Commands run from `<REPO_ROOT>` with the test env from the audit:

- `python -m unittest discover -s tests` on Python 3.12: 166 tests, OK (7 skipped).
- Same on Python 3.11: 166 tests, OK (7 skipped).
- `python -m unittest -v tests.test_browser_discovery`: 3 tests OK in real
  headless Chromium (Mark as seen, bulk approve/reject/defer with DB checks,
  sources page registry and controls).
- `ruff check .`: all checks passed.
- `python -m compileall -q profdash tests`: exit 0.
- `bash scripts/build_tailwind.sh`: rebuilt CSS cleanly.
- Browser check script (headless Chromium via DevTools), rerun after the final
  edits: 20 routes x 6 widths (320, 375, 768, 1024, 1280, 1440) = 120 loads;
  0 horizontal overflows outside the intended table scroll regions, sidebar
  shown at 1280 px and hidden at 375 px, mobile drawer opens without page
  overflow. Phone-width-only follow-up: 8 representative routes x 6 widths
  (320, 360, 375, 390, 414, 430) = 48 loads; 0 uncontained overflows.
  Screenshots were not regenerated in this pass.
- Not verified: live Gmail OAuth (no credentials), external Actions run on
  the new commits, real phone and screen-reader testing, colour-blind user
  testing, full dark/contrast audit of every legacy sub-page.

## H. AntiSlop delivery gate

Scope: full redesign (mode during).

Block 1, Hard Gate: **PASS**
- No em dash in templates or CSS (grep count 0 for templates and CSS).
- No horizontal overflow at 320 to 1440 px (120 route/width loads).
- No fake data, no invented metrics, no placeholder buttons; every control
  maps to an existing route or form.
- Brand removal complete in user-facing surface.

Block 2, Purpose-Gate: **PASS**
- No gradient, glow or background pattern.
- Icons: only the abstract note-card mark, search glass, menu, theme and the
  existing empty-state box, all single-colour inline SVG with a purpose.
- Large mono: only run IDs, record IDs and raw payloads.
- Arrows removed from five template link endings; a few remaining `→` are
  review-history status transitions ("old → new") inside data, not button
  decoration.
- Badges are compact rectangular status chips with real function.

Block 3, Liveliness: **PASS (scoped)**. Dials: density 7, motion 2, variance 5.
No entrance animation; feedback is colour and border transitions only.

Block 4, Craftsmanship and Quality Locks: **PASS with notes**
- C-2 functional completeness: loading/empty/error/success states are covered
  by existing server flows and new banners; no JS-only controls added.
- R-05 layout: deliberate sidebar plus work column, not a card mosaic.
- R-15/R-16 copy: plain verbs, no hype words.
- Unresolved: legacy sub-page templates still mix some raw Tailwind colour
  utilities for status chips (green/red/amber utility classes). They are
  readable in both themes and share the badge shape from CSS, but are not
  full token references.

## I. Remaining risks

- No replacement product name was supplied; "Research workspace" is a
  descriptor, not a brand. A future name decision only needs changes in
  `_base.html`, favicon, title suffix and `DESIGN.md`.
- Phone tables still scroll sideways inside their region. This is deliberate
  data density; a card-per-row mobile pattern for professors and queue was
  not built.
- Some legacy pages (scholarships detail, university detail, applications)
  keep their original inner layouts and gain only the new shell, tokens and
  shared component styling.
- `README.md` still contains the package name `profdash` and the pre-existing
  product title "Academiq". It is developer documentation, not served UI.
- Skill folders (`.agents/`, `.claude/`, `skills-lock.json`) are ignored by
  `.gitignore`, so they no longer appear as untracked repository files.
- No commit or push was made. Historical audit folders are unchanged.

## J. Git state

Branch: `remediation/audit-2026-12-23`. HEAD before this work: `abcdf8d`.
`tests/test_browser_discovery.py` is tracked and was extended with the
sources-page browser test; it now contains 3 browser tests.

Modified: `profdash/dashboard/app.py`, `.gitignore` (ignore project-local skill
folders), `profdash/dashboard/static/tailwind-input.css`,
`profdash/dashboard/static/profdash.css`, `profdash/dashboard/static/tailwind.css`,
and the dashboard templates (`_base.html`, `_macros.html`, `_table_content.html`,
`home.html`, `discovery.html`, `discovery_queue.html`,
`discovery_candidate.html`, `discovery_sources.html`, plus title and copy updates
in 22 other templates). `tests/test_browser_discovery.py` gained the sources-page
browser test, so the suite now has 3 browser tests.

Added: `DESIGN.md`, `docs/UI_UX_RESEARCH.md`,
`docs/UI_UX_AUDIT_AND_REDESIGN.md`. The skill folders remain local-only and are
ignored by `.gitignore`.

Removed: no files.
