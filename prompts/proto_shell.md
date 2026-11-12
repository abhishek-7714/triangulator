Build the SHELL of a working web prototype in prototype/. You are starting before the solution is decided, in parallel with it. The goal: when the solution lands, turning this shell into the real prototype is mostly a matter of editing data, plus one or two new screens.

Reference design: {{reference}}
Match its layout language: left icon sidebar, page title with a filter bar, white card sections on a light grey background, KPI tiles (label, value, goal, change versus last period with a red or green arrow, "View trend" link), donut charts with a total in the centre and a legend with counts, and tables. Match spacing, type scale and colour use closely. Do not copy logos or brand names.

Requirements:
- Files: `prototype/index.html` (markup, CSS and JS in one file) and `prototype/data.js`, which defines `window.APP_DATA`. It must open by double-clicking index.html: no build step, no server, no network, no external libraries or CDNs, and no fetch() for data (it fails on file://).
- Everything renders from APP_DATA: app name, navigation items, filters, screens and their sections. A section is `{type, title, ...props}`. Write one small render function per type: `kpiRow`, `donut` (pure SVG), `table`, `statusPills`, `timeline`, `detailPanel`, `actionBar`, `callout`.
- Hash routing (`#/overview`, `#/item/:id`) so new screens are added through data alone.
- Working interactions: filters filter tables and KPIs, clicking a table row opens the detail panel, action buttons change in-memory state and show a toast.
- **Guided walkthrough (must have).** Build a walkthrough engine driven by `APP_DATA.walkthrough`, a list of steps `{route, target, title, body, action}`. `target` is a `data-tour` attribute you put on elements; `action` (optional) is what the viewer should click or look at. It must: start automatically on first load and from a visible "Start walkthrough" button; navigate to each step's route; dim the page and spotlight the target element with a tooltip beside it showing "Step N of M", the title, the explanation and the action; have Back, Next, Skip and Esc, plus left and right arrow keys; and scroll the target into view. Every rendered section and key control gets a stable `data-tour` id.
- Seed APP_DATA with neutral placeholder content, clearly marked as placeholder, including a 3-step placeholder walkthrough.
- Write `prototype/CONTRACT.md`: the APP_DATA schema with one complete example of every section type, so the next step can fill it in without reading all the code.

Done means: index.html works offline, every section type renders from data with no console errors, the walkthrough runs end to end, it visibly follows the reference design, and CONTRACT.md matches the code exactly.

Reviewer: judge fidelity to the reference (open it), whether everything really is data-driven, whether it works offline, whether the walkthrough engine works as specified (a missing or broken walkthrough is a blocker), and whether CONTRACT.md documents both APP_DATA and the walkthrough format accurately. You may run read-only checks such as `node --check prototype/data.js`.
