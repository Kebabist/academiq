# UI Research Notes

Date: 2026-12-26. Research question: how should a local research outreach
workspace organise a sidebar, dense records, a human review queue and bulk
actions so daily work stays fast on desktop and readable on a phone?

Each finding below names the source and how it was checked. Most evidence is
"documented" (official product documentation) because the products need
accounts to inspect directly. The table-pattern evidence is "seen in a
secondary capture" from a public study of real screens.

## References

1. **Linear: Triage and Inbox** (https://linear.app/docs/triage ,
   https://linear.app/docs/inbox). Documented in product docs, plus
   https://linear.app/blog/how-we-redesigned-the-linear-ui (design notes).
2. **GitLab: Merge request reviews and homepage**
   (https://docs.gitlab.com/user/project/merge_requests/reviews/ ,
   https://docs.gitlab.com/tutorials/merge_requests/homepage/). Documented;
   GitLab is open source, so this is the open-source reference.
3. **Notion: Database views and dashboards**
   (https://www.notion.com/help/dashboards). Documented.
4. **Airtable: Interface record review**
   (https://support.airtable.com/articles/4384405105-airtable-interface-layout-record-review).
   Documented.
5. **Data-table and bulk-action pattern studies** (secondary):
   https://screenrove.com/blog/data-table-ui-design (325 table views measured)
   and https://thegetg.com/studies/bulk-actions-ui (26 bulk-action examples
   from 16 products). Seen in secondary capture, not live.
6. **WAI-ARIA Authoring Practices**: keyboard focus visible, focus not
   obscured, touch targets (https://www.w3.org/WAI/ARIA/apg/). Accessibility
   pattern reference; also checked with the local automated run below.

## Observations

| Pattern | Who does it | Evidence | Fit for this app |
| --- | --- | --- | --- |
| A single decision is one key or one obvious button in a triage queue | Linear Triage: accept, decline, duplicate, snooze (docs) | Documented | Adopt the single clear action set for review detail, not global keyboard shortcuts (this app has no command palette yet). |
| Review items are grouped by why the reviewer is needed | GitLab homepage groups "Review requested", "Your merge requests", "Returned to you" | Documented | Adopt: the discovery page already has saved queues (possible matches, duplicates, evidence required); make them plain links with counts. |
| List rows carry status, title, owner and a compact check summary in one line group | GitLab merge request rows | Documented | Adopt for the queue table: candidate, type, match confidence, review state and discovered date stay together. |
| Filters and views sit above the table in a toolbar; the active filters stay visible | Notion database views and dashboards; Airtable record review | Documented | Adopt: one filter toolbar above the queue, with a Clear action and visible active state. |
| Counts on filter controls tell the user what is hidden | Airtable "2 hidden fields" pattern in table study | Secondary capture | Adopt: hidden-country chip and review counts on entity tiles. |
| Bulk action bar appears only when rows are selected | Linear floats a bar with selected count; GitLab and GitHub put actions above rows | Secondary capture | Adopt above-row action row as the primary, because the existing queue form posts `action` with checked checkboxes in one submit. No new client-side selection store was added to the queue, which keeps the tested POST behaviour intact. |
| Empty state names the next step | GitLab, Notion, Airtable empty views | Documented | Adopt: queue empty state links to collection and filter clear. |
| Sticky headers keep context while scrolling long tables | Common table pattern in the measured sample | Secondary capture | Adopt on table headers and the queue action bar. |

## Rejected patterns and why

- **Keyboard-only triage shortcuts (Linear 1/2/3/4/H)**: powerful for a team
  inbox with high daily volume. Here the queue is visited in bursts and the
  existing forms are plain POST buttons. Adding a global key handler risks
  breaking form typing and adds a hidden contract. Keep native keyboard access
  and visible focus instead.
- **Floating bottom selection bar on the queue**: the existing queue POST
  submits checkboxes from one form. A floating bar would need selection state
  in JS and a new endpoint or enabled-control trick. The tested form stays an
  always-visible toolbar above the table.
- **Notion-style flexible board/grid views**: the app's data is fixed-schema
  and tested route by route. Adding view switching is a product change, not a
  redesign.
- **Marketing hero, cards, large illustration**: this is a local tool opened
  to do work. The home page stays a work overview.

## Recommendation

Keep the server-rendered Jinja2 + HTMX + Alpine stack and the existing URLs
and form contracts. Add a persistent grouped sidebar on screens 1200 px and
wider, a compact top bar with search and theme toggle, paper-and-ink colour
tokens, serif headings, one button system, a unified badge and banner
language, filter toolbars above tables, and a sticky bulk action row on the
discovery queue. Use an abstract note-card mark with the neutral descriptor
"Research workspace" until a product name exists.

Evidence limit: no paid or account-gated product was inspected live. Linear,
GitLab, Notion and Airtable findings come from their official docs and from
the public secondary studies linked above. Local behaviour was verified in
headless Chromium (see the redesign report).
