"""
Intake: turn a case file into a goal and a brief by asking the human first.

    python3 orchestrator.py case.pdf

  1. Extract the case to markdown (workspace/input/case.md) so both models
     read identical text.
  2. Ask fixed questions every case needs (deliverable, length, audience).
  3. Ask how to reason: pick a lens from lenses/*.md or write your own.
  4. Claude and ChatGPT read the case in parallel and each ask their own
     questions: Claude about ambiguities in the problem, ChatGPT about where
     it should aim its attacks.
  5. Compose the brief, show it, let the human edit it, save the answers to
     intakes/<case>.json so the same case can be rerun without re-asking.

Design rules: the brief is assembled deterministically from the answers (no
hidden model rewrite of what you said); lenses are data files, so adding a
reasoning style never touches code; extraction is stdlib-first with explicit
fallbacks.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import zipfile
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parent
LENS_DIR = ROOT / "lenses"
INTAKE_DIR = ROOT / "intakes"
PROMPTS = ROOT / "prompts"
INLINE_CASE_LIMIT = 25000      # chars of case text inlined into every prompt

FIXED_QUESTIONS = [
    {"key": "deliverable", "q": "What should the final output be?",
     "options": ["deck", "memo", "deck + memo"], "default": "deck"},
    {"key": "length", "q": "How long should it be?", "default": "10 to 12 slides"},
    {"key": "audience", "q": "Who is it for?", "default": "a PM interviewer at a product company"},
    {"key": "criteria", "q": "Paste how the case says it will be evaluated (grading criteria, rules), if it does.",
     "default": ""},
    {"key": "constraints", "q": "Any constraints, data you already have, or things to avoid?",
     "default": ""},
]

DELIVERABLE_NOTES = {
    "deck": "Write slides.md with one `## Slide N: <headline>` section per slide: the "
            "headline states the takeaway, then the body, then speaker notes.",
    "memo": "Write memo.md: thesis first, then the supporting argument.",
    "deck + memo": "Write memo.md (thesis first) and slides.md (one `## Slide N: <headline>` "
                   "section per slide, headline states the takeaway, then body and speaker notes).",
}


# ------------------------------------------------------------- extraction

W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
A_NS = "{http://schemas.openxmlformats.org/drawingml/2006/main}"


def _docx_text(path: Path) -> str:
    with zipfile.ZipFile(path) as z:
        root = ET.fromstring(z.read("word/document.xml"))
    paras = ["".join(t.text or "" for t in p.iter(W_NS + "t")) for p in root.iter(W_NS + "p")]
    return "\n\n".join(p for p in paras if p.strip())


def _pptx_text(path: Path) -> str:
    with zipfile.ZipFile(path) as z:
        slides = sorted((n for n in z.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)),
                        key=lambda n: int(re.search(r"(\d+)", n.rsplit("/", 1)[1]).group(1)))
        out = []
        for i, name in enumerate(slides, 1):
            root = ET.fromstring(z.read(name))
            lines = ["".join(t.text or "" for t in p.iter(A_NS + "t")) for p in root.iter(A_NS + "p")]
            out.append(f"## Slide {i}\n\n" + "\n".join(l for l in lines if l.strip()))
    return "\n\n".join(out)


def extract_text(src: Path, scratch: Path, claude_agent, workspace: Path) -> str:
    ext = src.suffix.lower()
    if ext in {".md", ".txt", ".markdown"}:
        return src.read_text(errors="replace")
    if ext == ".docx":
        return _docx_text(src)
    if ext == ".pptx":
        return _pptx_text(src)
    if ext == ".pdf" and shutil.which("pdftotext"):
        out = subprocess.run(["pdftotext", "-layout", str(src), "-"],
                             capture_output=True, text=True)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout
    if ext in {".rtf", ".doc", ".odt", ".html", ".htm", ".webarchive"} and shutil.which("textutil"):
        out = subprocess.run(["textutil", "-convert", "txt", "-stdout", str(src)],
                             capture_output=True, text=True)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout
    # Fallback (e.g. PDF without pdftotext): Claude Code can read the file itself.
    scratch.mkdir(parents=True, exist_ok=True)
    local = scratch / src.name
    shutil.copy2(src, local)
    text = claude_agent.run(
        f"Read the file {local.name} in the current directory and reproduce its full text "
        "as markdown, including tables and figures described in words. Output only the text.",
        scratch, workspace, "intake")
    if not text.strip():
        raise SystemExit(f"Could not extract text from {src}. Convert it to .md and retry.")
    return text


# ----------------------------------------------------------------- lenses

def load_lenses() -> dict:
    """lenses/<id>.md: '# Title', a one-line summary, '## Builder' and '## Reviewer' sections."""
    lenses = {}
    for path in sorted(LENS_DIR.glob("*.md")):
        text = path.read_text()
        title = (re.search(r"^#\s+(.+)$", text, re.M) or [None, path.stem])[1].strip()
        summary = next((l.strip() for l in text.splitlines()[1:]
                        if l.strip() and not l.startswith("#")), "")
        build = re.search(r"^## Builder\s*\n(.*?)(?=^## |\Z)", text, re.M | re.S)
        review = re.search(r"^## Reviewer\s*\n(.*?)(?=^## |\Z)", text, re.M | re.S)
        lenses[path.stem] = {"id": path.stem, "title": title, "summary": summary,
                             "build": build.group(1).strip() if build else text,
                             "review": review.group(1).strip() if review else ""}
    return lenses


# --------------------------------------------------------------- asking

def ask_choice(console, question: str, options: list[str], default: str) -> str:
    menu = "\n".join(f"  {i}. {o}" for i, o in enumerate(options, 1))
    shown = str(options.index(default) + 1) if default in options else default
    ans = console.ask(f"{question}\n{menu}\n  (number, or Enter for {shown})")
    if not ans:
        return default
    if ans.isdigit() and 1 <= int(ans) <= len(options):
        return options[int(ans) - 1]
    return ans


def ask_text(console, question: str, default: str) -> str:
    hint = f"  (Enter for: {default})" if default else "  (Enter to skip)"
    return console.ask(f"{question}\n{hint}") or default


def model_questions(agent, template: str, case_text: str, answers: dict, lens_title: str,
                    cwd: Path, workspace: Path, results: dict, key: str) -> None:
    prompt = (template.replace("{{case}}", case_text[:INLINE_CASE_LIMIT])
              .replace("{{answers}}", json.dumps(answers, indent=2))
              .replace("{{lens}}", lens_title))
    try:
        from orchestrator import find_json
        out = agent.run(prompt, cwd, workspace, f"intake:{agent.label}")
        qs = (find_json(out, "questions") or {}).get("questions", [])
        results[key] = [q for q in qs if isinstance(q, dict) and q.get("q")][:4]
    except Exception as e:                       # questions are optional, never fatal
        results[key] = []
        results[key + "_error"] = str(e)


# ---------------------------------------------------------------- brief

def compose_brief(answers: dict, lens: dict, claude_qa: list, chatgpt_qa: list) -> str:
    def qa_lines(items):
        return "\n".join(
            f"- **Q:** {i['q']}\n  **A:** {i['a'] or 'No preference. Decide, and state the assumption explicitly.'}"
            for i in items)

    deliverable = answers["deliverable"]
    parts = [
        "## Deliverable",
        f"- Output: {deliverable}. {DELIVERABLE_NOTES.get(deliverable, '')}".rstrip(),
        f"- Length: {answers['length']}",
        f"- Audience: {answers['audience']}",
    ]
    if answers.get("constraints"):
        parts.append(f"- Constraints: {answers['constraints']}")
    if answers.get("criteria"):
        parts += ["", "## How it will be judged (from the case)", answers["criteria"]]
    parts += ["", f"## How to reason: {lens['title']}", lens["build"]]
    if claude_qa:
        parts += ["", "## Clarifications (asked by Claude)", qa_lines(claude_qa)]
    if chatgpt_qa:
        parts += ["", "## Where the reviewer will attack (asked by ChatGPT)",
                  "The builder should pre-empt these; the reviewer should press hardest here.",
                  qa_lines(chatgpt_qa)]
    if lens["review"]:
        parts += ["", "## Review checklist (the reviewer applies this every round)", lens["review"]]
    return "\n".join(parts).strip() + "\n"


def edit_in_editor(text: str) -> str:
    editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "nano"
    with tempfile.NamedTemporaryFile("w+", suffix=".md", delete=False) as f:
        f.write(text)
        path = f.name
    try:
        subprocess.run(editor.split() + [path])
        return Path(path).read_text()
    finally:
        os.unlink(path)


# ------------------------------------------------------------------ main

def precheck(case_file: Path, answers_file: Path | None, lens_id: str | None,
             interactive: bool) -> None:
    """Fail before anything in the workspace is touched."""
    if not case_file.is_file():
        raise SystemExit(f"File not found: {case_file}")
    if answers_file and not answers_file.is_file():
        raise SystemExit(f"Answers file not found: {answers_file}")
    lenses = load_lenses()
    if lens_id and lens_id not in lenses:
        raise SystemExit(f"Unknown lens '{lens_id}'. Available: {', '.join(lenses)}")
    if not answers_file and not interactive:
        raise SystemExit("Intake needs a terminal to ask questions. "
                         "Use --answers intakes/<case>.json to reuse saved answers.")


def ask_run_options(console, prototype: str | None, deadline: float | None) -> dict:
    """Prototype track and time box. Values given as CLI flags skip the question."""
    if prototype is None:
        ans = console.ask("Also build a working prototype in parallel?\n"
                          "  Path to a reference screenshot, 'y' for no reference, or Enter to skip.")
        prototype = None if not ans else ("" if ans.lower() in {"y", "yes"} else
                                          ans.strip().strip("'\"").replace("\\ ", " "))
        if prototype and not Path(prototype).expanduser().is_file():
            console.info(f"Couldn't find {prototype}; building the prototype without a reference.")
            prototype = ""
    if deadline is None:
        ans = console.ask("Time box in minutes? (Enter for none)")
        try:
            deadline = float(ans) if ans else None
        except ValueError:
            deadline = None
    return {"prototype": prototype, "deadline": deadline}


def run_intake(case_file: Path, workspace: Path, run, console,
               answers_file: Path | None = None, lens_id: str | None = None,
               prototype: str | None = None, deadline: float | None = None) -> tuple[str, str, dict]:
    """Returns (goal, brief, extras). `run` supplies the agents. Writes workspace/input/."""
    case_file = case_file.resolve()
    if not case_file.exists():
        raise SystemExit(f"File not found: {case_file}")
    lenses = load_lenses()
    if lens_id and lens_id not in lenses:
        raise SystemExit(f"Unknown lens '{lens_id}'. Available: {', '.join(lenses)}")

    # 1. extract
    input_dir = workspace / "input"
    input_dir.mkdir(parents=True, exist_ok=True)
    if case_file != (input_dir / case_file.name).resolve():
        shutil.copy2(case_file, input_dir / case_file.name)
    console.info(f"Reading {case_file.name}")
    case_text = extract_text(case_file, workspace / ".triangulator" / "extract",
                             run.agents["planner"], workspace).strip()
    (input_dir / "case.md").write_text(case_text + "\n")
    console.info(f"Extracted {len(case_text):,} characters to input/case.md")

    saved = json.loads(answers_file.read_text()) if answers_file else None
    if saved:
        answers, claude_qa, chatgpt_qa = saved["answers"], saved["claude_qa"], saved["chatgpt_qa"]
        lens = lenses.get(lens_id or saved["lens"]["id"], saved["lens"])
        # keep a hand-edited brief unless the lens was changed
        brief = saved["brief"] if not lens_id or lens_id == saved["lens"]["id"] else \
            compose_brief(answers, lens, claude_qa, chatgpt_qa)
        console.info(f"Reusing answers from {answers_file} (lens: {lens['title']})")
        saved_opts = saved.get("run_options", {})
        extras = {"prototype": prototype if prototype is not None else saved_opts.get("prototype"),
                  "deadline": deadline if deadline is not None else saved_opts.get("deadline")}
    else:
        if not run.interactive:
            raise SystemExit("Intake needs a terminal to ask questions. "
                             "Use --answers intakes/<case>.json to reuse saved answers.")
        console.header("intake", "planner", "a few questions before we start")

        # 2. fixed questions
        answers = {}
        for fq in FIXED_QUESTIONS:
            answers[fq["key"]] = (ask_choice(console, fq["q"], fq["options"], fq["default"])
                                  if fq.get("options") else ask_text(console, fq["q"], fq["default"]))

        # 3. lens
        if lens_id:
            lens = lenses[lens_id]
        else:
            ids = list(lenses)
            labels = [f"{lenses[i]['title']}: {lenses[i]['summary']}" for i in ids] + ["Write my own"]
            pick = ask_choice(console, "How do you want the models to reason?", labels, labels[0])
            if pick == "Write my own":
                own = console.ask("Describe how you want them to reason:")
                lens = {"id": "custom", "title": "Custom", "summary": "", "build": own, "review": ""}
            elif pick in labels:
                lens = lenses[ids[labels.index(pick)]]
            else:   # typed free text at the menu
                lens = {"id": "custom", "title": "Custom", "summary": "", "build": pick, "review": ""}

        # 4. both models read the case and ask, in parallel
        console.info("Claude and ChatGPT are reading the case to prepare their questions...")
        results: dict = {}
        jobs = [
            threading.Thread(target=model_questions, args=(
                run.agents["planner"], (PROMPTS / "intake_claude.md").read_text(), case_text,
                answers, lens["title"], workspace / ".triangulator", workspace, results, "claude")),
            threading.Thread(target=model_questions, args=(
                run.agents["reviewer"], (PROMPTS / "intake_chatgpt.md").read_text(), case_text,
                answers, lens["title"], workspace, workspace, results, "chatgpt")),
        ]
        for j in jobs:
            j.start()
        for j in jobs:
            j.join()
        for who in ("claude", "chatgpt"):
            if results.get(who + "_error"):
                console.info(f"{who} could not prepare questions ({results[who + '_error'][:200]}); skipping.")

        def ask_model_qs(who: str, label: str) -> list:
            qa = []
            for i, q in enumerate(results.get(who, []), 1):
                why = f"\n  ({q['why']})" if q.get("why") else ""
                a = console.ask(f"[{label} asks {i}/{len(results[who])}] {q['q']}{why}\n"
                                "  (Enter: no preference, let the models decide)")
                qa.append({"q": q["q"], "a": a})
            return qa

        claude_qa = ask_model_qs("claude", "Claude")
        chatgpt_qa = ask_model_qs("chatgpt", "ChatGPT, as the adversary,")
        brief = compose_brief(answers, lens, claude_qa, chatgpt_qa)
        extras = ask_run_options(console, prototype, deadline)

    inline = case_text if len(case_text) <= INLINE_CASE_LIMIT else \
        "(The case is too long to include here. Read input/case.md in the workspace.)"
    goal = (f"Solve the case below. The original file is input/{case_file.name} and its text "
            f"is in input/case.md in the workspace.\n\n<case>\n{inline}\n</case>")

    # the scoring rubric goes into the brief, so you see it and can edit it
    brief, _ = run.ensure_rubric(goal, brief)

    # 5. confirm
    if run.interactive:
        while True:
            console.header("intake", "planner", "brief")
            print(brief)
            opts = []
            if extras.get("prototype") is not None:
                opts.append("prototype in parallel" + (f" (reference: {extras['prototype']})"
                                                       if extras["prototype"] else ""))
            if extras.get("deadline"):
                opts.append(f"time box {extras['deadline']:g} min")
            if opts:
                console.info("Run options: " + ", ".join(opts))
            choice = console.ask("Enter to start, 'e' to edit the brief, 'q' to save and quit.").lower()
            if choice == "e":
                brief = edit_in_editor(brief)
                continue
            break
    else:
        choice = ""

    INTAKE_DIR.mkdir(exist_ok=True)
    saved_path = INTAKE_DIR / f"{case_file.stem}.json"
    saved_path.write_text(json.dumps({
        "case_file": str(case_file), "saved": datetime.now().isoformat(timespec="seconds"),
        "answers": answers, "lens": lens, "claude_qa": claude_qa,
        "chatgpt_qa": chatgpt_qa, "brief": brief, "run_options": extras}, indent=2))
    (workspace / "intake.md").write_text(brief)
    console.info(f"Answers saved to {saved_path.relative_to(ROOT)} (rerun with --answers)")
    if choice == "q":
        raise SystemExit(0)
    return goal, brief, extras
