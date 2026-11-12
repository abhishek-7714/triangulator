# Triangulator

Claude builds, ChatGPT reviews, and both write to one `ledger.md` in a shared folder. An orchestrator splits the problem into parts and runs one builder/reviewer loop per part, in parallel where dependencies allow, then merges the approved parts in a final integration pass.

## Why the CLIs and not the desktop apps

The Claude and ChatGPT Mac apps have no interface that lets a script drive them, so wiring them together would mean screen automation, which breaks easily. Their command-line versions use the same accounts and can read and write a folder directly:

| Role | Tool | Account |
|---|---|---|
| Planner, builder | Claude Code (`claude -p`) | your Claude subscription |
| Reviewer | Codex CLI (`codex exec`) | your ChatGPT login |

The desktop apps stay useful as a window into the run: open `workspace/` in either one to read the ledger or ask questions about the work in progress.

## Setup (about 5 minutes)

```bash
# 1. Install both CLIs (skip any you already have)
npm install -g @anthropic-ai/claude-code @openai/codex

# 2. Sign in once each
claude          # follow the login, then /exit
codex login     # choose "Sign in with ChatGPT"

# 3. Check the flags in config.json match your installed versions
claude --help | grep -E "permission-mode|add-dir"
codex exec --help | grep -E "sandbox|output-last-message|skip-git"

# 4. Dry run with fake agents (no tokens spent)
cd ~/Projects/triangulator
python3 orchestrator.py --mock run "test goal"
python3 orchestrator.py --mock run --new "test goal"   # rerun over it
```

## Start from a case file

```bash
python3 orchestrator.py case.pdf                 # asks questions, then runs
python3 orchestrator.py case.pdf --lens issue-tree   # skip the reasoning question
python3 orchestrator.py case.pdf --answers intakes/case.json             # rerun, no questions
python3 orchestrator.py case.pdf --answers intakes/case.json --lens metrics-first   # same answers, new lens
```

Add `alias tri="python3 ~/Projects/triangulator/orchestrator.py"` to `~/.zshrc` and it becomes `tri case.pdf`.

What happens:

1. **The case is converted to text** in `workspace/input/case.md`, so both models read exactly the same thing. `.docx`, `.pptx`, `.md` and `.txt` are handled directly. `.pdf` uses `pdftotext` if installed (`brew install poppler`), otherwise Claude reads the PDF itself.
2. **Fixed questions:** deliverable (deck, memo or both), length, audience, constraints.
3. **Reasoning style:** pick a lens from `lenses/` or write your own.
4. **Claude and ChatGPT read the case in parallel and ask their own questions.** Claude asks about ambiguities that would change its approach. ChatGPT, as the adversary, asks how you want it to aim its attacks. Press Enter on any question to let the models decide; they're then told to state that assumption explicitly.
5. **You see the brief** built from your answers: Enter to start, `e` to edit it in your editor, `q` to save and quit. Answers are saved to `intakes/<case>.json`.

If a run already exists, you're asked before it's archived to `.triangulator/archive/`.

### Lenses

Each file in `lenses/` is a reasoning style: a `# Title`, a one-line summary, a `## Builder` section (how Claude should reason) and a `## Reviewer` section (the checklist ChatGPT applies every round). Included: first principles, issue tree, jobs to be done, metrics first. To add one, copy a file and edit it; it appears in the menu automatically.

## Use without a case file

```bash
python3 orchestrator.py run "Build a CLI that converts bank statement CSVs into a monthly budget report"
python3 orchestrator.py run --goal-file brief.md          # longer briefs
python3 orchestrator.py run --no-plan "Tighten this spec"  # one loop, no decomposition
python3 orchestrator.py status
python3 orchestrator.py resume                             # after Ctrl-C, a crash, or an escalation
python3 orchestrator.py run --new "..."                    # archive the old run, start fresh
```

Options on `run` and `resume`: `--brief`, `--brief-file`, `--stall 3`, `--max-rounds 0`, `--parallel 2`, `--min-score 9`. Global options (before the command): `--quiet` shows only verdicts, `--full` stops truncating long thinking.

## Rounds

There is no round limit by default (`max_rounds: 0`). A part ends when the reviewer approves it at or above `min_score`. If the best score hasn't improved for `stall_rounds` rounds (default 3), the run pauses and asks you in the terminal:

- type guidance: it is saved to `steer.md` and both models follow it from the next round
- press Enter: keep going
- `a`: accept the current work as done
- `s`: stop this part (parts that depend on it are blocked)

Without a terminal attached (for example when piped or scheduled), a stall escalates instead, and you continue with `resume`. Ctrl-C is always safe.

## Live output

Each line in the terminal is tagged with the part and the model:

```
━━ framing · round 2 · BUILDER (claude) ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
framing claude thinking  The real job is falling asleep without losing the place...
framing claude does      Write: parts/framing/memo.md
framing claude says      Memo rewritten around the rewind prompt.
━━ framing · round 2 · REVIEWER (chatgpt) ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
framing chatgpt thinking **Checking whether the metric isolates timer stops**
framing chatgpt does     $ cat parts/framing/memo.md
┃ framing verdict  REVISE 7/10   scores: 5 → 7  (bar 8)
┃ [major] The comparison is confounded by who uses the timer...
┃ next prompt for builder: ...
```

"thinking" is Claude's extended-thinking output and ChatGPT's reasoning summaries. Both are what the models choose to show, not the full internal reasoning. Claude's thinking budget is set by `MAX_THINKING_TOKENS` in `config.json`; ChatGPT's by `model_reasoning_effort` and `model_reasoning_summary`.

## The brief

The goal says what to solve. The brief says how you want the models to think about it: the lens, the constraints, what a good answer looks like.

```bash
python3 orchestrator.py run --goal-file case.md --brief-file brief.md
python3 orchestrator.py resume --brief-file brief-v2.md     # change direction mid-run
```

Claude is told to use the brief as a direction, and to say so openly when the evidence points elsewhere. ChatGPT checks that the work follows the brief, and also challenges the brief itself if the evidence contradicts it. Describe the reasoning you want, not the answer: a brief that states the conclusion turns the reviewer into an enforcer and removes the adversarial check.

## What happens

```
goal ──► PLANNER (Claude) ──► parts with dependencies
                                   │
            ┌──────────────────────┼──────────────────────┐
            ▼                      ▼                      ▼
     part A loop             part B loop            part C loop (waits for A, B)
  BUILDER (Claude) writes parts/<id>/
  REVIEWER (ChatGPT, read-only) reads files, returns JSON verdict + next prompt
  REVISE ─► next prompt goes back to the builder (pauses for you if scores stall)
  APPROVE (score ≥ min_score) ─► done
            └──────────────────────┼──────────────────────┘
                                   ▼
                  INTEGRATION part merges into final/, same loop
```

## Prototype in parallel, with a time box

```bash
python3 orchestrator.py cases/ethos.docx --no-plan --prototype cases/dashboard-reference.png --deadline 60
```

The intake also asks about both, so you can leave the flags off. `--prototype` with no path builds a prototype in a neutral style.

| Part | Starts | Does |
|---|---|---|
| solution (`main` or the planned parts) | now | the deck or memo, as usual |
| `proto-shell` | now | a working, data-driven dashboard in `prototype/`, modelled on the reference: sidebar, filters, KPI tiles, donuts, tables, detail panel, plus a guided walkthrough engine and `CONTRACT.md` (the data schema) |
| `proto-fill` | when the shell and the solution both reach 6/10 (`draft_score`) | maps the solution onto the shell, mostly by editing `prototype/data.js`; writes the walkthrough steps; re-reads the solution every round as it keeps improving |
| `integration` | when all of the above are done | merges the deliverable into `final/` and makes the deck and prototype agree on names, rules and numbers |

- **Handover:** once the shell is good enough to build on, it stops and the fill takes over the same folder, fixing the shell's open issues as it goes. A strict reviewer can't hold up the prototype waiting for a perfect shell.
- **Time box:** with `--deadline 60`, parts stop starting new rounds 12 minutes before the end (`--reserve` changes that) and keep their latest work. Integration then gets the remaining time. A round already in progress always finishes, so expect to run a few minutes over.
- **Walkthrough (required):** the prototype opens with a guided tour, 6 to 10 steps that spotlight each element, explain it and say what to click next, with Back, Next, Skip and the arrow keys. The reviewer treats a missing or broken walkthrough as a blocker. The same steps are in `prototype/DEMO.md` for presenting.
- Both models see the reference image: Claude opens it with its Read tool; ChatGPT receives it with `-i`.

Open the result by double-clicking `workspace/prototype/index.html`. It needs no server and no internet.

## Decks from your templates

When the deliverable includes a deck and `Presentation templates/` (set by `templates_dir` in config.json) contains `.pptx` files, the run adds a `deck-build` part. It doesn't change how the content is argued: the solution part still writes `slides.md`, and the deck build turns it into a PowerPoint.

- At start, each template is copied to `workspace/templates/` with a filename-safe name, a thumbnail of its first slide, and `catalog.md`: every slide's text shapes with id, role, font size, rough capacity, position and sample text.
- `deck-build` starts once the content reaches the draft score (6/10) and follows it as it improves. Claude picks the best-fitting template (rationale in `deck/template-choice.md`), maps each content slide to the template slide whose layout fits (three points to a three-column slide, a process to numbered steps), and writes `deck/spec.json`.
- `deckbuilder.py` clones those slides and replaces their text by shape id. It keeps the template's design and embedded fonts, shrinks text that won't fit (to 50% at most), and blanks and reports any template text left unmapped. Speaker notes go to `speaker-notes.md`, because these templates have no notes master.
- Measured checks block approval until the deck is clean: deck built from the current content, slide count matches, no template text, no Lorem ipsum, no overflowing text. ChatGPT also sees the chosen template's thumbnail.
- Integration rebuilds `final/deck.pptx` from the final content with the same template.
- If LibreOffice is installed (`brew install --cask libreoffice`), Claude renders a PDF preview and looks at the slides before handing over. Without it, the build warnings and checks still catch overflow and leftovers, but nobody sees the slides until you open them.

You can use the builder on its own:

```bash
python3 deckbuilder.py inspect "Presentation templates/<file>.pptx"
python3 deckbuilder.py build TEMPLATE.pptx spec.json out.pptx
python3 deckbuilder.py render out.pptx
```

## Keeping the loop on target

Four mechanisms stop the debate drifting into detail the goal doesn't need. All of them come from the brief, so they work for any kind of task.

1. **Material issues vs notes.** Every reviewer issue says whether fixing it would change a decision (`changes_decision`) and which part of the goal it serves (`goal_link`). Issues that wouldn't change a decision are notes: shown dimmed, logged separately, and never able to block approval.
2. **Rubric scoring.** The intake turns the brief into 4 to 6 weighted criteria and adds them to the brief under `## Scoring rubric`, where you can edit them before starting. ChatGPT scores each criterion. The orchestrator computes the overall score and decides approval itself: weighted score at or above `min_score` (8), no criterion below `criterion_floor` (6), and no open material blocker. The terminal shows which criterion is holding things back.
3. **Measured checks.** Slide count, on-slide words per slide (`words_per_slide`, default 120, speaker notes excluded) and memo length are measured in code after every build, based on the `Output:` and `Length:` lines in the brief. A failed check is a blocker, shown in red, and is sent to Claude as a fix-first item.
4. **Referee at a stall.** When scores stop improving, a fresh model call (no debate history, read-only) reads the goal, brief, rubric, current work, check results and last three verdicts, and recommends one of three things: accept, steer (with a note it writes), or continue. Its recommendation becomes the default at the stall prompt: press Enter to follow it, or override. With no one at the terminal, it follows the referee up to two times, then escalates. The referee can never accept work that fails a measured check.

## Clearing everything

```bash
python3 orchestrator.py clear            # asks you to type 'clear' to confirm
python3 orchestrator.py clear --yes      # no confirmation
```

Permanently deletes the whole workspace (current run, ledger, prototype, final deliverable, archived runs), `intakes/`, and the Claude Code and Codex session transcripts recorded for this workspace (in `~/.claude/projects/` and `~/.codex/sessions/`). Transcripts from your other projects are left alone. It keeps the tool itself and `cases/`. `--keep-intakes` keeps saved answers; `--keep-history` keeps the transcripts. It refuses to run while a run is in progress.

Runs never carry memory between each other anyway: every model call starts a fresh session, and the only shared context is what's in the workspace. Clearing the transcripts is housekeeping, not something the next run depends on.

## The debate

The two models are set up as collaborators who argue, not as a worker and a boss. Both are told they want the same thing, the best answer, and that the evidence decides, not either model.

- **Claude doesn't just comply.** Each round it answers every reviewer point with ACCEPTED, DISPUTED (with counter-evidence) or PARTLY ACCEPTED, and it opens and checks every fact and link ChatGPT cites before using it.
- **ChatGPT must engage with disputes.** For each point Claude disputed, it either concedes (shown in green as `[conceded]` in the terminal and logged in the ledger) or rebuts with stronger evidence. Repeating a point without new evidence is not allowed, and points Claude won don't count against the score.
- **Both see the whole debate**, not just the last message.
- **Both research the web** when unsure, and look past official sources to Reddit, forums, app store reviews, blogs, GitHub issues and discussions, and how others solved the same problem. Every sourced claim carries an inline link.

Web access: Claude uses `--allowedTools WebSearch,WebFetch`. ChatGPT uses `-c web_search="live"`. If your Codex version rejects that, replace it with `--search`, or set `web_search = "live"` in `~/.codex/config.toml`.

## The shared folder

```
workspace/
  input/                    the case file and case.md, its extracted text
  intake.md                 the brief from your intake answers
  ledger.md                 every plan, builder report and verdict, append-only
  steer.md                  your notes, injected into every next prompt
  parts/<id>/               each part's files
  final/                    merged deliverable
  .triangulator/state.json  run state for resume and status
```

**Steering mid-run.** Write in `steer.md` at any time. From the next round, both models see it and are told it overrides everything else. `resume` retries every part that isn't approved.

## Configuration

Everything lives in `config.json`. Each agent is an argv template, with the prompt sent on stdin. Placeholders: `{cwd}`, `{workspace}`, `{out_file}`.

- **Swap roles** (ChatGPT builds, Claude reviews): exchange the `cmd` and `label` of `builder` and `reviewer`. Give the Codex builder `--sandbox workspace-write` and the Claude reviewer no edit permissions.
- **Stricter review:** raise `min_score` to 9.
- **Let the builder run code:** add `"--allowedTools", "Bash(python3:*)"` (or similar) to the builder `cmd`.
- **Change behaviour:** edit the files in `prompts/`. They use `{{name}}` placeholders.

## Guarantees

- The reviewer runs in a read-only sandbox and cannot change files.
- Each builder writes inside its own `parts/<id>/` folder and can read the rest of the workspace for context.
- The ledger has a single writer behind a lock, so parallel parts never interleave entries.
- State is saved atomically after every step; an interrupted run resumes from the last completed round.
- A reviewer reply without valid JSON counts as REVISE with score 0, and the raw text is logged, so a malformed reply never approves anything.
