Turn the shell in prototype/ into the prototype of the solution being designed in: {{solution_dirs}}.

The shell may have been handed to you before its reviewer fully approved it; check the ledger for its open issues and fix them as you go. The solution may still be changing while you work. Read its current files at the start of every round and keep the prototype in sync with the latest version.

- Read `prototype/CONTRACT.md` first. Prefer changing `prototype/data.js`. Add a section type or screen only when the solution needs something the shell lacks, and update CONTRACT.md when you do. Keep the reference design ({{reference}}) intact.
- Show what is to be built, not a slide: the screens a real user of the solution would work in, populated with the case's own entities, scenarios and names. Data must be realistic, consistent with the case and the solution, and clearly illustrative; don't present invented figures as real data.
- Make the solution's key decisions visible and clickable: every core rule, state, threshold and action in the solution maps to something on screen.
- **Guided walkthrough (must have).** Replace the placeholder steps in `APP_DATA.walkthrough` with a walkthrough of the solution, 6 to 10 steps, that a first-time viewer can follow alone in about two minutes. Each step points at a real element (`data-tour` id), says in plain language what the viewer is looking at and why it matters in the solution, and tells them exactly what to click or notice next. Order the steps as a story: the problem, the rules, then each key scenario (use the case's own entities), ending on the outcome. Mirror the steps in `prototype/DEMO.md` so a presenter can follow them too.
- It must still work offline by double-clicking index.html.

Done means: every major element of the current solution appears in the prototype, the walkthrough runs end to end with every target present, and nothing on screen contradicts the solution files.

Reviewer: open the solution files and check the prototype against them element by element. Flag anything in the solution missing from the prototype, anything on screen that contradicts it, and check every walkthrough step: its `data-tour` target exists on that step's route, its text matches the solution, and its instruction is something a viewer can actually do. A missing, broken or vague walkthrough is a blocker.
