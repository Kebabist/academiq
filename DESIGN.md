# Design Direction

This file defines the visual direction for the **Academiq** web UI
(the FastAPI + Jinja2 + HTMX + Alpine dashboard in `academiq/dashboard/`).
It extends the Reading Room direction with cohesive Academiq branding:
the serif `A` monogram mark with a warm brass bookmark bar, the `Academiq`
wordmark (`research workspace` subtitle), and the `{Page} · Academiq` title
pattern.

Dial: **`ENERGY 1 / RHYTHM 2 / MOTION 1`**.

## Brand identity

- **Product name:** `Academiq` (matches the `academiq` package, CLI, and default `academiq.sqlite` database).
- **Mark:** Architectural serif `A` monogram inside a rounded ink-green square (`#144e48`, dark mode sage `#7ec7b8` with dark `#181d20` glyph) plus a single warm bookmark bar (`#e0a458` in light/favicon, `#144e48` in dark).
- **Sidebar lockup:** Mark + `Academiq` (`pd-brand-name`) + `research workspace` (`pd-brand-sub`). The mobile drawer repeats the lockup; the mobile top bar stays compact with the mark only.
- **Browser title:** `{Page} · Academiq` (fallback `Academiq`).
- **Footer:** `Academiq · Local research workspace` on the left, timezone notice on the right.
- **Internal identifiers:** `.pd-*` / `--pd-*` CSS prefixes remain unchanged internally to avoid unnecessary template churn.

## Visual direction: "Reading Room"

The product is a working archive of people, programs, deadlines and
decisions. The interface should feel like a well-kept research desk: warm
paper background, crisp dark ink, a deep green ink accent, serif headings and
quiet data tables. It should look deliberate on a long work session, not like
a marketing landing page.

Principles:

1. **The work is on the page first.** Navigation sits in a narrow sidebar.
   Content is not boxed twice. Cards appear only when they group one action
   queue or one record.
2. **Reading before clicking.** Serif headings make sections easy to scan.
   Data uses sans-serif at 13 to 15 px with tabular numbers.
3. **Quiet surfaces, strong state.** State is carried by border and text
   colour on compact rectangular badges. No glow, no gradient, no pill soup.
4. **One path per action.** Primary actions use the ink-green fill. Secondary
   actions are outlined. Destructive review actions use brick red, and that
   colour appears only on irreversible or negative actions.
5. **Evidence stays visible.** Source, confidence, review state and notes stay
   next to the candidate or record, in the same order on every screen.

## Typography

- Headings: local serif stack (`Iowan Old Style`, `Palatino Linotype`,
  `Book Antiqua`, Palatino, Georgia). No web font request, so the app works
  offline and in self-hosted installs.
- Body and controls: system sans stack (see `--pd-sans`).
- Identifiers, run IDs and raw payloads: system monospace.
- Scale: page title `clamp(1.55rem, 1rem + 1.6vw, 2.1rem)`, section headings
  `1.06rem`, body `0.9375rem`, labels `0.72rem` to `0.74rem`.
- Numbers use `font-variant-numeric: tabular-nums` so table columns align.

## Colour tokens

Tokens are RGB triplets in `academiq/dashboard/static/tailwind-input.css` so
Tailwind alpha classes keep working. Light is the default theme; dark follows
the saved preference or the system setting.

| Token | Light | Dark | Use |
| --- | --- | --- | --- |
| `--c-bg` | 244 242 236 | 17 21 23 | Page background |
| `--c-surface` | 255 255 253 | 24 29 32 | Cards, inputs, sidebar |
| `--c-surface-2` | 235 232 223 | 33 40 43 | Table headers, hovers, chips |
| `--c-line` | 205 199 186 | 58 68 72 | Decorative dividers and card borders |
| `--c-border-control` | 132 126 114 | 112 126 132 | Form control and focusable input borders (non-text 3:1+ target) |
| `--c-ink` | 28 36 44 | 233 233 226 | Primary text |
| `--c-muted` | 84 94 102 | 168 178 179 | Secondary text, labels |
| `--c-accent` | 20 78 72 | 126 199 184 | Links, primary buttons, focus |

Semantic colours live in `academiq.css`: `--pd-ok` (green, approved and open),
`--pd-warn` (ochre, needs review), `--pd-danger` (brick red, reject, failed,
overdue). Measured contrast ratios on `--c-bg` (light theme): ink 14.02:1,
muted 5.92:1, accent 8.48:1; white text on accent 9.49:1, `--c-surface` on
accent 9.48:1. Control borders (`--c-border-control`) against `--c-surface`
measure 4.03:1 (light) and 4.05:1 (dark), meeting WCAG 2.2 SC 1.4.11.

## Spacing and layout

- Sidebar 236 px on screens 1200 px and wider. Below that, a 56 px top bar
  with a labelled menu button opens the grouped mobile drawer.
- Main column max width 86 rem. Page padding: 0.65 rem at 400 px and below,
  0.75 rem on phones, 1.25 rem on tablets, 1.75 rem on desktop.
- Spacing scale follows Tailwind 4 px base. Page header block separates title
  and actions from content with a single rule.
- Stat tiles: 2 columns on phones, 3 on tablets, 6 on desktop.
- Two-column work areas collapse to one column below 1024 px.
- Wide tables scroll inside a bordered region with `tabindex="0"` and an
  accessible region label. The page itself never scrolls sideways.

## Components

- **Buttons**: `.pd-btn` (outlined), `.pd-btn-primary` (ink accent),
  `.pd-btn-ok`, `.pd-btn-danger`, `.pd-btn-sm`, `.pd-btn-quiet`. Minimum
  height 36 px, 44 px on touch and narrow screens.
- **Inputs**: 36 px high, 7 px radius, surface fill, 1 px line border, focus
  ring from the accent token. 16 px font on phones to stop zoom on iOS.
- **Badges**: `.pd-badge`, 4 px radius, 1 px border, 70% size. Status colour
  is a border and tint, not a saturated pill.
- **Banners**: `.pd-banner` with `-error`, `-ok` and `-info` variants, with
  `role="alert"` or `role="status"` where they report results.
- **Cards**: `.bg-surface.border.border-line.rounded-xl`, 10 px radius, no
  shadow. `_macros.html` provides `page_header`, `card`, `stat_tile`,
  `empty_state`, `status_badge`, `rec_badge` and `score_chip`.
- **Navigation**: grouped sidebar links with `aria-current="page"` and a 2 px
  accent inset rule. Mobile drawer groups match the sidebar.
- **Tables**: sticky header, muted uppercase-free header labels, generous row
  padding, hover tint, status control on the row.

## Motion

Motion is limited to 90 to 120 ms colour, border and transform feedback. The
skip link slides in. `prefers-reduced-motion: reduce` disables transitions,
animations and smooth scrolling. No entrance animations, no parallax.

## Accessibility (WCAG 2.2 AA target)

- Skip link to `#main-content`; first Tab stop on every page.
- Visible 2 px focus outline on all links, buttons, inputs, selects,
  textareas, summaries and focusable scroll regions.
- Semantic landmarks: `aside` navigation, `nav aria-label`, `main`, `footer`.
- Form controls have labels or `aria-label`; tables have captions in
  professors table and region labels on scroll containers.
- Touch targets 44 px on coarse pointers and narrow screens.
- Sticky top bar offsets `scroll-padding-top` so focused items are not hidden.
- `prefers-contrast: more` strengthens borders.
- Colour is never the only signal; badges carry text.

## Anti-patterns to avoid

- No gradients, glass blur panels, glows or decorative background patterns.
- No capsule badge stacks, pill clusters or sparkle icons.
- No arrows on every link or button.
- No nested bordered cards for one piece of content.
- No invented metrics, screenshots, or decorative illustrations.
- No emoji glyphs as UI icons; use crisp inline vector SVGs matching `_base.html`.
- No em dash in user-facing copy.
- No hidden-only mobile navigation: the menu has a visible icon and
  `aria-expanded` state; the drawer shows every destination.
- No purged dynamic Tailwind color classes in Python dicts; use `.pd-badge-*`
  semantic tokens in `academiq.css`.
- No `bg-accent text-white` primary buttons (white fails contrast on dark-mode
  `#7ec7b8`); use `.pd-btn .pd-btn-primary` or `text-surface`.
- Internal `.pd-*` CSS prefixes stay unchanged for stability.

## AntiSlop delivery gate

Historical result for the initial Reading Room redesign: see
`docs/UI_UX_AUDIT_AND_REDESIGN.md`, section H. Subsequent remediation results
are recorded in `docs/audit/FULL_STACK_AUDIT_REMEDIATION_2026-12-30.md`.
