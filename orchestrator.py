#!/usr/bin/env python3
"""
Triangulator: Claude builds, ChatGPT reviews, a shared ledger.md keeps the record.

Flow
  1. PLAN      Claude splits the goal into parts (with dependencies).
  2. BUILD     Each part gets its own builder/reviewer loop, run in parallel
               where dependencies allow. Builder writes into workspace/parts/<id>/.
  3. REVIEW    ChatGPT (via Codex CLI, read-only sandbox) inspects the files,
               returns a JSON verdict and the exact next prompt for the builder.
  4. INTEGRATE When every part is approved, an integration part merges them
               into workspace/final/ and goes through the same loop.

Rounds are unlimited by default. A part stops when it is approved, or pauses
when its best score has not improved for `stall_rounds` rounds, so a loop that
has stopped making progress asks you for direction instead of burning tokens.

Both models stream their reasoning, messages and tool calls to the terminal
while they work. Everything durable goes to workspace/ledger.md.

Design rules
  - Agents are pure adapters (argv template + stdin prompt + stream parser).
    Swapping models or roles is a config change, never a code change.
  - The ledger is append-only with a single writer behind a lock.
  - State is written atomically after every transition, so a crash or Ctrl-C
    loses at most the round in flight.
  - The reviewer can never write files (read-only sandbox).
  - Stdlib only. Python 3.9+.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import zipfile
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import quality as Q

ROOT = Path(__file__).resolve().parent
PROMPTS = ROOT / "prompts"
INTEGRATION_ID = "integration"

DONE = "approved"
STOP = threading.Event()            # set on Ctrl-C: no new agent calls start
ACTIVE: set = set()                 # running agent processes, killed on Ctrl-C
ACTIVE_LOCK = threading.Lock()
TERMINAL_BAD = {"escalated", "failed", "blocked", "stopped"}


# ----------------------------------------------------------------- utilities

def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def render(template: str, **values) -> str:
    """{{name}} substitution. Avoids str.format so braces in goals/code are safe."""
    out = template
    for key, val in values.items():
        out = out.replace("{{" + key + "}}", str(val))
    return out


def truncate(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[:limit] + f" [... +{len(text) - limit} chars]"


def list_files(directory: Path, base: Path) -> list[str]:
    if not directory.exists():
        return []
    return sorted(
        str(p.relative_to(base))
        for p in directory.rglob("*")
        if p.is_file() and ".triangulator" not in p.parts
    )


def find_json(text: str, required_key: str) -> dict | None:
    """Return the last JSON object in text that contains required_key."""
    decoder = json.JSONDecoder()
    for i in range(len(text) - 1, -1, -1):
        if text[i] != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(text[i:])
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and required_key in obj:
            return obj
    return None


# ------------------------------------------------------------------ console

class Console:
    """Thread-safe live terminal output. Every line is tagged with part and agent."""

    ROLE_COLOR = {"planner": "35", "builder": "36", "reviewer": "33"}
    KIND_STYLE = {          # (marker, ansi style)
        "think": ("thinking", "2;3"),
        "say":   ("says    ", "0"),
        "tool":  ("does    ", "2"),
        "error": ("error   ", "31"),
    }

    def __init__(self, stream: bool = True, full: bool = False):
        self.stream = stream
        self.full = full
        self.color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
        self.lock = threading.RLock()
        self.width = max(60, min(shutil.get_terminal_size((110, 20)).columns, 140))

    def _c(self, code: str, text: str) -> str:
        return f"\033[{code}m{text}\033[0m" if self.color else text

    def _ts(self) -> str:
        return self._c("90", datetime.now().strftime("%H:%M:%S"))

    def info(self, msg: str) -> None:
        with self.lock:
            print(f"{self._ts()} {msg}", flush=True)

    def header(self, tag: str, role: str, text: str) -> None:
        bar = f"━━ {tag} · {text} "
        bar += "━" * max(0, self.width - len(bar))
        with self.lock:
            print("\n" + self._c("1;" + self.ROLE_COLOR.get(role, "37"), bar), flush=True)

    def event(self, tag: str, role: str, label: str, kind: str, text: str) -> None:
        if not self.stream or not text.strip():
            return
        marker, style = self.KIND_STYLE.get(kind, ("        ", "0"))
        limit = None if self.full else (900 if kind == "think" else 1500)
        if limit and kind != "tool":
            text = truncate(text, limit)
        prefix = f"{tag} {label}"
        lead = f"{self._c(self.ROLE_COLOR.get(role, '37'), prefix)} {self._c('90', marker)} "
        indent = " " * (len(prefix) + len(marker) + 2)
        body_width = max(30, self.width - len(indent))
        lines: list[str] = []
        for para in text.strip().splitlines():
            lines.extend(textwrap.wrap(para, body_width) or [""])
        with self.lock:
            for i, line in enumerate(lines):
                print((lead if i == 0 else indent) + self._c(style, line), flush=True)

    def verdict(self, tag: str, v: dict, scores: list, min_score: float, floor: float) -> None:
        trend = " → ".join(f"{s:g}" for s in scores)
        head = self._c("1;32" if v["approved"] else "1;31",
                       f"{'APPROVED' if v['approved'] else 'REVISE'} {v['score']:g}/10")
        bar = lambda: self._c("33", "┃ ")
        def lines(text: str, style: str = "0") -> None:
            for i, line in enumerate(textwrap.wrap(text, self.width - 4)):
                print(bar() + ("" if i == 0 else "  ") + self._c(style, line))
        with self.lock:
            print(f"\n{self._c('1;33', '┃ ' + tag + ' verdict')}  {head}   "
                  f"{self._c('90', 'scores: ' + trend + f'  (bar {min_score:g}, floor {floor:g})')}")
            crit = [f"{c['name']} {c['score']:g}" + (" (below floor)" if c["score"] < floor else "")
                    for c in v.get("criteria", []) if c["score"] is not None]
            if crit:
                lines("criteria: " + " · ".join(crit), "36")
            for c in v.get("concessions", []):
                lines(f"[conceded] {c}", "32")
            for issue in v["issues"]:
                if issue.get("check"):
                    lines(f"[check failed] {issue['detail']}", "1;31")
                elif issue.get("changes_decision", True):
                    lines(f"[{issue.get('severity', '?')}] {issue.get('detail', '')}")
                else:
                    lines(f"[note] {issue.get('detail', '')}", "2")
            if v["next_prompt"]:
                print(bar() + self._c("1", "next prompt for builder:"))
                for line in textwrap.wrap(v["next_prompt"], self.width - 4):
                    print(bar() + "  " + line)
            print(flush=True)

    def ask(self, question: str) -> str:
        """Blocking prompt. Holds the lock so parallel parts don't print over it."""
        with self.lock:
            print("\n" + self._c("1;35", question), flush=True)
            try:
                return input(self._c("35", "> ")).strip()
            except EOFError:
                return ""


# ------------------------------------------------------- stream parsers

def _tool_summary(name: str, args: dict) -> str:
    for key in ("file_path", "path", "command", "query", "url", "pattern", "description"):
        if key in args:
            return f"{name}: {str(args[key])[:200]}"
    return f"{name} {json.dumps(args)[:200]}"


def parse_claude(evt: dict, seen: set):
    """claude -p --output-format stream-json --verbose.
    Assistant events can repeat earlier blocks (cumulative snapshots), so dedupe
    by (message id, block index)."""
    etype = evt.get("type")
    if etype == "assistant":
        msg = evt.get("message", {})
        for i, block in enumerate(msg.get("content", []) or []):
            key = (msg.get("id"), i)
            if key in seen:
                continue
            seen.add(key)
            btype = block.get("type")
            if btype == "thinking":
                yield "think", block.get("thinking", "")
            elif btype == "text":
                yield "say", block.get("text", "")
            elif btype == "tool_use":
                yield "tool", _tool_summary(block.get("name", "tool"), block.get("input") or {})
    elif etype == "user":
        for block in (evt.get("message", {}).get("content") or []):
            if isinstance(block, dict) and block.get("is_error"):
                content = block.get("content")
                yield "error", str(content if isinstance(content, str) else content)[:300]
    elif etype == "result":
        yield "final", evt.get("result", "") or ""


def parse_codex(evt: dict, seen: set):
    """codex exec --json. Accepts both current (item.type) and pre-0.44 (item_type)."""
    etype = evt.get("type")
    if etype == "item.completed":
        item = evt.get("item", {})
        itype = item.get("type") or item.get("item_type")
        if itype == "reasoning":
            yield "think", item.get("text", "")
        elif itype in ("agent_message", "assistant_message"):
            yield "say", item.get("text", "")
        elif itype == "command_execution":
            code = item.get("exit_code")
            suffix = f"  (exit {code})" if code not in (None, 0) else ""
            yield "tool", f"$ {item.get('command', '')}{suffix}"
        elif itype == "web_search":
            yield "tool", f"web search: {item.get('query', '')}"
        elif itype == "file_change":
            yield "tool", "file change: " + ", ".join(c.get("path", "") for c in item.get("changes", []))
        elif itype == "mcp_tool_call":
            yield "tool", f"{item.get('server', '')}.{item.get('tool', '')}"
        elif itype == "error":
            yield "error", item.get("message", "")
    elif etype in ("turn.failed", "error"):
        err = evt.get("error") or evt.get("message") or evt
        yield "error", err.get("message", str(err)) if isinstance(err, dict) else str(err)


PARSERS = {"claude": parse_claude, "codex": parse_codex}


# -------------------------------------------------------------------- agents

class AgentError(RuntimeError):
    pass


class Interrupted(RuntimeError):
    pass


@dataclass
class Agent:
    role: str
    label: str
    cmd: list
    timeout: int = 900
    retries: int = 1
    stream: str | None = None          # "claude" | "codex" | None (plain text)
    env: dict = field(default_factory=dict)
    image_args: list = field(default_factory=list)   # expands "{image_args}" when an image is passed
    mock: bool = False
    console: Console | None = None

    def run(self, prompt: str, cwd: Path, workspace: Path, tag: str,
            image: Path | None = None) -> str:
        cwd.mkdir(parents=True, exist_ok=True)
        if STOP.is_set():
            raise Interrupted("stopped")
        if self.mock:
            return mock_agent(self, prompt, cwd, tag)
        last_err: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                return self._invoke(prompt, cwd, workspace, tag, image)
            except AgentError as e:
                if STOP.is_set():
                    raise Interrupted("stopped")
                last_err = e
                self.console.event(tag, self.role, self.label, "error",
                                   f"attempt {attempt + 1} failed: {e}")
        raise last_err  # type: ignore[misc]

    def _invoke(self, prompt: str, cwd: Path, workspace: Path, tag: str,
                image: Path | None = None) -> str:
        with tempfile.TemporaryDirectory() as td:
            out_file = Path(td) / "last_message.txt"
            subst = lambda a: (a.replace("{cwd}", str(cwd)).replace("{workspace}", str(workspace))
                                .replace("{out_file}", str(out_file)).replace("{image}", str(image)))
            argv: list[str] = []
            for a in self.cmd:
                if a == "{image_args}":
                    if image:
                        argv.extend(subst(x) for x in self.image_args)
                else:
                    argv.append(subst(a))
            try:
                proc = subprocess.Popen(
                    argv, cwd=cwd, text=True, bufsize=1,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    env={**os.environ, **{k: str(v) for k, v in self.env.items()}},
                )
            except FileNotFoundError:
                raise AgentError(f"command not found: {argv[0]} (is it installed and on PATH?)")

            with ACTIVE_LOCK:
                ACTIVE.add(proc)
            timed_out = threading.Event()

            def kill() -> None:
                timed_out.set()
                proc.kill()

            timer = threading.Timer(self.timeout, kill)
            timer.start()
            err_tail: list[str] = []
            err_thread = threading.Thread(
                target=lambda: err_tail.extend(proc.stderr), daemon=True)  # drain stderr
            err_thread.start()

            final, last_say, raw = "", "", []
            parser, seen = PARSERS.get(self.stream or ""), set()
            try:
                proc.stdin.write(prompt)
                proc.stdin.close()
                for line in proc.stdout:
                    raw.append(line)
                    if not parser:
                        continue
                    try:
                        evt = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    for kind, text in parser(evt, seen):
                        if kind == "final":
                            final = text
                            continue
                        if kind == "say":
                            last_say = text
                        self.console.event(tag, self.role, self.label, kind, text)
                proc.wait()
            finally:
                timer.cancel()
                err_thread.join(timeout=2)
                with ACTIVE_LOCK:
                    ACTIVE.discard(proc)

            if STOP.is_set():
                raise Interrupted("stopped")

            if timed_out.is_set():
                raise AgentError(f"timed out after {self.timeout}s")
            if proc.returncode != 0:
                detail = ("".join(err_tail).strip() or "".join(raw).strip() or "(no output)")[-1500:]
                raise AgentError(f"{argv[0]} exit {proc.returncode}: {detail}")
            if out_file.exists() and out_file.read_text().strip():
                return out_file.read_text().strip()
            if parser:
                if not (final or last_say).strip():
                    raise AgentError("ended without producing a result")
                return (final or last_say).strip()
            return "".join(raw).strip()


def mock_agent(agent: Agent, prompt: str, cwd: Path, tag: str) -> str:
    """Offline stand-in so the whole pipeline, including streaming, runs without tokens."""
    show = lambda kind, text: agent.console.event(tag, agent.role, agent.label, kind, text)
    if "INTAKE-QUESTIONS" in prompt:
        who = "Claude" if agent.role == "planner" else "ChatGPT"
        show("think", f"{who} scanning the case for what it needs to know.")
        return json.dumps({"questions": [
            {"q": f"{who}: is the objective growth or retention?", "why": "changes the metric"},
            {"q": f"{who}: India only, or global?", "why": "changes sizing"},
        ]})
    if "reproduce its full text" in prompt:
        return "Mock extracted case text."
    if "RUBRIC-REQUEST" in prompt:
        return json.dumps({"criteria": [
            {"name": "Clear recommendation", "weight": 30, "description": "Leads with a committed call."},
            {"name": "Trade-offs", "weight": 25, "description": "States what is given up."},
            {"name": "Scenario calls", "weight": 25, "description": "Each named case handled for the right reason."},
            {"name": "Fit to brief", "weight": 20, "description": "Format, length, audience."}]})
    if "REFEREE-REQUEST" in prompt:
        show("think", "Open issues are refinements; no decision would change.")
        return json.dumps({"decision": "accept", "reason": "Remaining issues change no decision.",
                           "steer": ""})
    if agent.role == "planner":
        show("think", "The goal has a research half and a writing half; the draft needs both.")
        return json.dumps({"parts": [
            {"id": "research", "title": "Research", "spec": "Collect facts.", "depends_on": []},
            {"id": "outline", "title": "Outline", "spec": "Structure.", "depends_on": []},
            {"id": "draft", "title": "Draft", "spec": "Write it.", "depends_on": ["research", "outline"]},
        ]})
    m = re.search(r"Round (\d+)", prompt, re.I)
    rnd = int(m.group(1)) if m else 1
    stuck = "STALL-TEST" in prompt
    if agent.role == "builder" and "DECK-BUILD" in prompt:
        import deckbuilder as D
        tdir = Path(re.search(r"^Templates: (.+)$", prompt, re.M).group(1))
        tmpl = sorted(tdir.glob("*.pptx"))[0]
        first = D.inspect(tmpl)["slides"][0]
        src = re.search(r"Turn the deck content in (\S+?slides\.md)", prompt)
        n = len(re.findall(r"^## Slide", Path(src.group(1)).read_text(), re.M)) if src and Path(src.group(1)).exists() else 1
        spec = {"template": tmpl.name, "slides": [{"from": 1, "texts": {s["id"]: f"Mock {k} {s['id']}" for s in
                                                                     first["text_shapes"]}} for k in range(n)]}
        (cwd / "spec.json").write_text(json.dumps(spec))
        (cwd / "template-choice.md").write_text(f"Chose {tmpl.name}.")
        D.build(tmpl, spec, cwd / "deck.pptx")
        show("tool", f"Bash: python3 deckbuilder.py build {tmpl.name} spec.json deck.pptx")
        return f"Built deck.pptx from {tmpl.name}."
    if agent.role == "builder":
        show("think", f"Round {rnd}. Start from the user need, then check the reviewer's points.")
        show("tool", f"Write: {cwd / f'round-{rnd}.md'}")
        (cwd / f"round-{rnd}.md").write_text(f"mock output, round {rnd}\n")
        if re.search(r"^- Output: deck", prompt, re.M):
            (cwd / "slides.md").write_text("\n\n".join(
                f"## Slide {i}: Headline {i}\n\nShort body text.\n\n**Speaker notes:** detail" for i in range(1, 12)))
        show("say", f"Wrote round-{rnd}.md.")
        return f"Wrote round-{rnd}.md with a first pass."
    show("tool", f"$ cat {cwd}/parts/*/round-{rnd}.md")
    show("think", "Checking every claim against the files rather than the report.")
    names = re.findall(r"^- (.+?) \(\d+%\):", prompt, re.M)
    if rnd >= 2 and not stuck:
        return json.dumps({"criteria": [{"name": n, "score": 9} for n in names], "next_prompt": "",
                           "issues": [{"severity": "minor", "changes_decision": False,
                                       "goal_link": "clarity", "detail": "Slide 3 title could be punchier."}],
                           "concessions": ["Sources were already in the appendix; my point was wrong."]})
    return json.dumps({
        "criteria": [{"name": n, "score": 6} for n in names],
        "issues": [{"severity": "major", "changes_decision": True, "goal_link": "recommendation",
                    "detail": "Missing sources."},
                   {"severity": "minor", "changes_decision": False, "goal_link": "rigour",
                    "detail": "Confidence interval method could be more precise."}],
        "next_prompt": "Add sources for every claim and tighten the summary.",
    })


# ----------------------------------------------------------- ledger + state

class Ledger:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()

    def init(self, goal: str, brief: str, run_id: str) -> None:
        if self.path.exists():
            return
        text = f"# Ledger\n\n**Run:** {run_id}  \n**Started:** {now()}\n\n## Goal\n\n{goal.strip()}\n"
        if brief:
            text += f"\n## Brief\n\n{brief.strip()}\n"
        self.path.write_text(text)

    def append(self, heading: str, body: str) -> None:
        block = f"\n---\n\n### {now()} · {heading}\n\n{body.strip()}\n"
        with self._lock, open(self.path, "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.write(block)
            f.flush()
            fcntl.flock(f, fcntl.LOCK_UN)

    def excerpt(self, part_id: str, limit: int) -> str:
        if not self.path.exists():
            return ""
        blocks = self.path.read_text().split("\n---\n")
        mine = [b.strip() for b in blocks if f"part `{part_id}`" in b]
        return ("\n\n---\n\n".join(mine))[-limit:] or "(no entries yet)"


class State:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()
        self.data: dict = json.loads(path.read_text()) if path.exists() else {}

    @property
    def parts(self) -> dict:
        return self.data["parts"]

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, indent=2))
            os.replace(tmp, self.path)

    def update_part(self, pid: str, **fields) -> None:
        with self._lock:
            self.parts[pid].update(fields, updated=now())
            self.save()


# ----------------------------------------------------------------- the run

class Run:
    def __init__(self, config: dict, workspace: Path, console: Console, mock: bool):
        self.cfg = config
        self.ws = workspace.resolve()
        self.meta = self.ws / ".triangulator"
        self.console = console
        self.ledger = Ledger(self.ws / "ledger.md")
        self.state = State(self.meta / "state.json")
        self.steer_path = self.ws / "steer.md"
        self.interactive = sys.stdin.isatty()
        self.agents = {
            role: Agent(role=role, mock=mock, console=console, **spec)
            for role, spec in config["agents"].items()
        }
        self.tpl = {name: (PROMPTS / f"{name}.md").read_text()
                    for name in ("planner", "builder", "reviewer", "integration",
                                 "integration_prototype", "proto_shell", "proto_fill",
                                 "rubric", "referee", "deck_build")}

    # ---- setup

    def start(self, goal: str, brief: str, plan: bool,
              prototype: str | None = None, deadline_min: float | None = None) -> None:
        """prototype: None = no prototype track; "" = prototype without a reference
        image; otherwise the path of a reference screenshot."""
        self.ws.mkdir(parents=True, exist_ok=True)
        self.meta.mkdir(parents=True, exist_ok=True)
        run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
        brief, rubric = self.ensure_rubric(goal, brief)
        self.state.data = {"run_id": run_id, "goal": goal, "brief": brief,
                           "rubric": rubric, "constraints": Q.parse_constraints(brief),
                           "created": now(), "parts": {}, "prototype": prototype is not None}
        if deadline_min:
            self.set_deadline(deadline_min)
        reference = None
        if prototype:
            src = Path(prototype).expanduser().resolve()
            if not src.is_file():
                raise SystemExit(f"Reference image not found: {src}")
            (self.ws / "input").mkdir(parents=True, exist_ok=True)
            reference = f"input/reference{src.suffix.lower()}"
            shutil.copy2(src, self.ws / reference)
        self.state.data["reference"] = reference
        self.ledger.init(goal, brief, run_id)
        if not self.steer_path.exists():
            self.steer_path.write_text(
                "<!-- Write notes here at any time. They are injected into every\n"
                "     builder and reviewer prompt from the next round onward. -->\n"
            )
        parts = self._plan(goal, brief) if plan else [
            {"id": "main", "title": "Main", "spec": goal, "depends_on": []}
        ]
        solution_ids = [p["id"] for p in parts]
        solution_dirs = ", ".join(f"parts/{s}/" for s in solution_ids)
        ref_text = (f"{reference} in the workspace (open it with the Read tool)" if reference
                    else "none provided; use a clean, neutral admin-dashboard style")
        if prototype is not None:
            draft = self.cfg.get("draft_score", 6)
            parts.append({"id": "proto-shell", "title": "Prototype shell", "dir": "prototype",
                          "spec": render(self.tpl["proto_shell"], reference=ref_text),
                          "depends_on": [], "handover_to": "proto-fill",
                          "rubric": Q.PROTO_SHELL_RUBRIC, "deliverable": False})
            parts.append({"id": "proto-fill", "title": "Prototype of the solution", "dir": "prototype",
                          "spec": render(self.tpl["proto_fill"], reference=ref_text,
                                         solution_dirs=solution_dirs),
                          "depends_on": ["proto-shell"],
                          "soft_deps": {s: draft for s in solution_ids},
                          "rubric": Q.PROTO_FILL_RUBRIC, "deliverable": False})
        for p in parts:
            if p["id"] in solution_ids:
                p["deliverable"] = len(solution_ids) == 1
        deck_part = False
        if self.state.data["constraints"].get("deck") and self._setup_templates():
            deck_part = True
            single = len(solution_ids) == 1
            source = (f"{self.ws / 'parts' / solution_ids[0] / 'slides.md'}" if single else
                      "the slides.md files in " + ", ".join(str(self.ws / 'parts' / s) for s in solution_ids))
            parts.append({"id": "deck-build", "title": "Deck from template", "dir": "deck",
                          "spec": render(self.tpl["deck_build"], slides_source=source,
                                         templates_dir=self.ws / "templates", part_dir=self.ws / "deck"),
                          "depends_on": [], "soft_deps": {s: self.cfg.get("draft_score", 6) for s in solution_ids},
                          "rubric": Q.DECK_RUBRIC, "deliverable": False, "deck": True,
                          "slides_md": f"parts/{solution_ids[0]}/slides.md" if single else None})
        if len(parts) > 1:
            tpl = "integration_prototype" if prototype is not None else "integration"
            parts.append({
                "id": INTEGRATION_ID, "title": "Integration",
                "spec": render(self.tpl[tpl], solution_dirs=solution_dirs) + (
                    "\n\nThe deck: final/slides.md holds the final content. Then rebuild the PowerPoint from it with "
                    f"the template chosen in {self.ws / 'deck' / 'template-choice.md'}: copy deck/spec.json to "
                    "final/spec.json, update it to the final content, and run "
                    f"`python3 {self.ws / 'templates' / 'deckbuilder.py'} build {self.ws / 'templates'}/<template>.pptx "
                    f"{self.ws / 'final' / 'spec.json'} {self.ws / 'final' / 'deck.pptx'}`. Fix every warning."
                    if deck_part else ""),
                "depends_on": [p["id"] for p in parts], "deliverable": True,
                "deck": deck_part, "slides_md": "final/slides.md" if deck_part else None,
            })
        for p in parts:
            self.state.parts[p["id"]] = {**p, "status": "pending", "round": 0,
                                         "next_prompt": "", "scores": []}
        self.state.save()
        table = "\n".join(f"| `{p['id']}` | {p['title']} | {self._deps_text(p)} |" for p in parts)
        self.ledger.append("PLAN", f"| id | title | depends on |\n|---|---|---|\n{table}")
        self.console.header("plan", "planner", f"{len(parts)} parts")
        for p in parts:
            deps = self._deps_text(p)
            self.console.info(f"  {p['id']}: {p['title']}" + (f"  (starts after {deps})" if deps != "-" else "  (starts now)"))
        if self.state.data.get("deadline_ts"):
            self.console.info(f"  time box: {self._time_left()} left; parts stop starting new rounds "
                              f"{self.cfg.get('deadline_reserve', 12):g} min before the end, "
                              "then integration runs")

    def ensure_rubric(self, goal: str, brief: str) -> tuple[str, list]:
        """The rubric lives in the brief. Generate one if the brief has none."""
        crit = Q.parse_rubric(brief)
        if crit:
            return brief, crit
        self.console.info("Deriving a scoring rubric from the goal and brief...")
        crit = Q.generate_rubric(self.agents["planner"], self.tpl["rubric"], goal,
                                 brief or "(none)", self.meta, self.ws, find_json)
        return (brief.rstrip() + "\n\n" if brief else "") + Q.rubric_section(crit), crit

    def _setup_templates(self) -> bool:
        """Copy the human's .pptx templates into the workspace with a catalog and thumbnails."""
        import deckbuilder as D
        src = ROOT / self.cfg.get("templates_dir", "Presentation templates")
        files = sorted(src.glob("*.pptx")) if src.is_dir() else []
        if not files:
            return False
        dst = self.ws / "templates"
        dst.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / "deckbuilder.py", dst / "deckbuilder.py")
        catalog = ["# Template catalog", "",
                   "Each template's slides with their text shapes: id · role · font size · rough capacity · "
                   "position (% of slide) · sample text. A thumbnail of each first slide is <template>.jpg.", ""]
        for f in files:
            slug = re.sub(r"[^a-z0-9]+", "-", f.stem.lower()).strip("-")[:60]
            try:
                shutil.copy2(f, dst / f"{slug}.pptx")
                with zipfile.ZipFile(f) as z:
                    if "docProps/thumbnail.jpeg" in z.namelist():
                        (dst / f"{slug}.jpg").write_bytes(z.read("docProps/thumbnail.jpeg"))
                catalog.append(D.catalog_markdown(D.inspect(dst / f"{slug}.pptx")))
            except Exception as e:
                self.console.info(f"Skipping template {f.name}: {str(e)[:150]}")
                (dst / f"{slug}.pptx").unlink(missing_ok=True)
        if not list(dst.glob("*.pptx")):
            return False
        (dst / "catalog.md").write_text("\n".join(catalog))
        self.console.info(f"Found {len(list(dst.glob('*.pptx')))} presentation templates; "
                          "the deck will be built from the best fit.")
        return True

    def _rubric_for(self, pid: str) -> list:
        p, d = self.state.parts[pid], self.state.data
        return p.get("rubric") or d.get("rubric") or Q.parse_rubric(d.get("brief", "")) \
            or Q.DEFAULT_RUBRIC

    def _checks_for(self, pid: str) -> tuple[list, list]:
        p, d = self.state.parts[pid], self.state.data
        fails, passes = [], []
        if p.get("deck"):
            src = self.ws / p["slides_md"] if p.get("slides_md") else None
            f, s = Q.deck_checks(self._dir(pid), self.ws / "templates", src)
            fails += f
            passes += s
        if p.get("deliverable", pid in ("main", INTEGRATION_ID)):
            cons = d.get("constraints") or Q.parse_constraints(d.get("brief", ""))
            f, s = Q.run_checks(cons, self._dir(pid), self.cfg.get("words_per_slide", 120))
            fails += f
            passes += s
        return fails, passes

    @staticmethod
    def _deps_text(p: dict) -> str:
        items = list(p.get("depends_on", []))
        items += [f"{d} reaches {s}/10" for d, s in p.get("soft_deps", {}).items()]
        return ", ".join(items) or "-"

    def set_deadline(self, minutes: float) -> None:
        self.state.data["deadline_ts"] = time.time() + minutes * 60

    def _time_left(self) -> str:
        left = self.state.data.get("deadline_ts", 0) - time.time()
        return f"{int(left // 60)} min" if left > 0 else "none"

    def _cutoff(self, pid: str) -> float | None:
        dl = self.state.data.get("deadline_ts")
        if not dl:
            return None
        reserve = 0 if pid == INTEGRATION_ID else self.cfg.get("deadline_reserve", 12) * 60
        return dl - reserve

    def _soft_met(self, pid: str) -> bool:
        parts = self.state.parts
        return all(parts[d]["status"] == DONE or max(parts[d].get("scores") or [0]) >= s
                   for d, s in parts[pid].get("soft_deps", {}).items())

    def _dep_state(self, pid: str) -> str:
        """'ready', 'wait' or 'blocked'. Soft deps are met once the dependency's best
        score reaches the threshold, so dependents start while it keeps improving."""
        parts, p = self.state.parts, self.state.parts[pid]
        hard, soft = p.get("depends_on", []), p.get("soft_deps", {})
        if any(parts[d]["status"] in TERMINAL_BAD for d in list(hard) + list(soft)):
            return "blocked"
        hard_ok = all(parts[d]["status"] == DONE for d in hard)
        soft_ok = all(parts[d]["status"] == DONE or max(parts[d].get("scores") or [0]) >= s
                      for d, s in soft.items())
        return "ready" if hard_ok and soft_ok else "wait"

    def _plan(self, goal: str, brief: str) -> list[dict]:
        planner = self.agents["planner"]
        self.console.header("plan", "planner", f"PLANNER ({planner.label})")
        out = planner.run(
            render(self.tpl["planner"], goal=goal, brief=brief or "(none)",
                   max_parts=self.cfg["max_parts"]),
            self.meta, self.ws, "plan",
        )
        plan = find_json(out, "parts")
        if not plan or not plan["parts"]:
            raise SystemExit(f"Planner did not return a usable plan:\n{out[:2000]}")
        parts, seen = [], set()
        for raw in plan["parts"][: self.cfg["max_parts"]]:
            pid = re.sub(r"[^a-z0-9-]", "-", str(raw.get("id", "")).lower()).strip("-")
            if not pid or pid in seen or pid == INTEGRATION_ID:
                pid = f"part-{len(parts) + 1}"
            seen.add(pid)
            parts.append({"id": pid, "title": raw.get("title", pid),
                          "spec": raw.get("spec", ""), "depends_on": raw.get("depends_on", [])})
        ids = {p["id"] for p in parts}
        for p in parts:
            p["depends_on"] = [d for d in p["depends_on"] if d in ids and d != p["id"]]
        self._check_acyclic(parts)
        return parts

    @staticmethod
    def _check_acyclic(parts: list[dict]) -> None:
        deps = {p["id"]: set(p["depends_on"]) for p in parts}
        done: set = set()
        while deps:
            free = [k for k, v in deps.items() if v <= done]
            if not free:
                raise SystemExit(f"Planner produced a dependency cycle among: {sorted(deps)}")
            for k in free:
                done.add(k)
                deps.pop(k)

    # ---- scheduling

    def execute(self) -> None:
        parts = self.state.parts
        for p in parts.values():
            p.setdefault("scores", [])
            if p["status"] in {"building", "in_review"}:
                p["round"] = max(0, p["round"] - 1)   # redo the round that was cut off
            if p["status"] != DONE:          # resume: retry anything unfinished
                p["status"] = "pending"
                p["stall_mark"] = len(p["scores"])
        pending = {pid for pid, p in parts.items() if p["status"] != DONE}
        self.state.save()
        lock = self.meta / "run.lock"
        lock.write_text(str(os.getpid()))
        try:
            self._schedule(parts, pending)
        finally:
            lock.unlink(missing_ok=True)
        self.print_status()

    def _schedule(self, parts: dict, pending: set) -> None:

        with ThreadPoolExecutor(max_workers=self.cfg["max_parallel"]) as pool:
            running: dict = {}
            while pending or running:
                for pid in sorted(pending):
                    dep = self._dep_state(pid)
                    if dep == "blocked":
                        self.state.update_part(pid, status="blocked")
                        self.ledger.append(f"part `{pid}` · BLOCKED",
                                           "A dependency did not get approved.")
                        pending.discard(pid)
                    elif dep == "ready":
                        running[pool.submit(self._loop, pid)] = pid
                        pending.discard(pid)
                if not running:
                    break
                try:
                    # poll: soft dependencies can become ready mid-run
                    finished, _ = wait(running, timeout=5, return_when=FIRST_COMPLETED)
                except KeyboardInterrupt:
                    STOP.set()
                    with ACTIVE_LOCK:
                        for proc in list(ACTIVE):
                            proc.terminate()
                    pool.shutdown(wait=True, cancel_futures=True)
                    raise
                for fut in finished:
                    pid = running.pop(fut)
                    exc = fut.exception()
                    if isinstance(exc, Interrupted):
                        continue
                    if exc:
                        self.state.update_part(pid, status="failed", error=str(exc))
                        self.ledger.append(f"part `{pid}` · FAILED", f"```\n{exc}\n```")
                        self.console.info(f"{pid}: FAILED ({exc})")

    # ---- the builder/reviewer loop for one part

    def _loop(self, pid: str) -> None:
        part = self.state.parts[pid]
        out_dir = self._dir(pid)
        ref = self.state.data.get("reference")
        image = self.ws / ref if ref and (pid.startswith("proto-") or pid == INTEGRATION_ID) else None
        builder, reviewer = self.agents["builder"], self.agents["reviewer"]
        feedback = part.get("next_prompt") or "(first round, no feedback yet)"
        cap = self.cfg.get("max_rounds") or 0          # 0 = unlimited
        cap_round = part["round"] + cap if cap else None
        rnd = part["round"]

        while True:
            rnd += 1
            cutoff = self._cutoff(pid)
            if cutoff and time.time() > cutoff and part["scores"]:
                self.state.update_part(pid, status=DONE, next_prompt="", timeboxed=True)
                self.ledger.append(f"part `{pid}` · TIME-BOXED",
                                   f"Time box reached; kept as is at {part['scores'][-1]}/10.")
                self.console.info(f"{pid}: TIME-BOXED at {part['scores'][-1]}/10")
                return
            target = part.get("handover_to")
            if (target and part["scores"] and max(part["scores"]) >= self.cfg.get("draft_score", 6)
                    and self._soft_met(target)):
                self.state.update_part(pid, status=DONE, next_prompt="", handed_over=True)
                self.ledger.append(f"part `{pid}` · HANDED OVER",
                                   f"Good enough to build on ({max(part['scores'])}/10); `{target}` "
                                   f"takes over the same files and keeps improving them. Open issues:\n\n"
                                   + (part.get("next_prompt") or "-"))
                self.console.info(f"{pid}: handed over to {target} at {max(part['scores'])}/10")
                return
            if cap_round and rnd > cap_round:
                self._escalate(pid, f"No approval within the {cap}-round cap.")
                return
            round_label = f"Round {rnd} of {cap_round}" if cap_round else f"Round {rnd} (no fixed limit)"
            criteria = self._rubric_for(pid)
            floor = self.cfg.get("criterion_floor", 6)
            pre_fail, pre_pass = self._checks_for(pid)
            common = dict(
                goal=self.state.data["goal"], brief=self.state.data.get("brief") or "(none)",
                part_id=pid, part_title=part["title"], part_spec=part["spec"],
                round=rnd, round_label=round_label, part_dir=out_dir, workspace=self.ws,
                steer=self._steer(), parts_overview=self._overview(pid),
                rubric=Q.rubric_text(criteria), floor=floor,
            )

            # -- build
            self.console.header(pid, "builder", f"round {rnd} · BUILDER ({builder.label})")
            self.state.update_part(pid, status="building", round=rnd)
            history = self.ledger.excerpt(pid, self.cfg["ledger_excerpt_chars"])
            report = builder.run(render(self.tpl["builder"], feedback=feedback, ledger=history,
                                        checks=Q.checks_text(pre_fail, pre_pass), **common),
                                 out_dir, self.ws, pid)
            files = list_files(out_dir, self.ws)
            check_fail, check_pass = self._checks_for(pid)
            self.ledger.append(
                f"part `{pid}` · round {rnd} · BUILDER ({builder.label})",
                truncate(report, self.cfg["ledger_entry_chars"])
                + "\n\n**Files:** " + (", ".join(f"`{f}`" for f in files) or "none"),
            )

            # -- review
            if part.get("deck") and not image:
                try:
                    chosen = json.loads((out_dir / "spec.json").read_text()).get("template", "")
                    thumb = self.ws / "templates" / (Path(chosen).stem + ".jpg")
                    image = thumb if thumb.exists() else None
                except (OSError, ValueError):
                    pass
            self.console.header(pid, "reviewer", f"round {rnd} · REVIEWER ({reviewer.label})")
            self.state.update_part(pid, status="in_review")
            raw = reviewer.run(
                render(self.tpl["reviewer"],
                       ledger=self.ledger.excerpt(pid, self.cfg["ledger_excerpt_chars"]),
                       files="\n".join(files) or "(none)",
                       checks=Q.checks_text(check_fail, check_pass),
                       min_score=self.cfg["min_score"], **common),
                self.ws, self.ws, pid, image=image,
            )
            v = self._verdict(raw, criteria, floor, check_fail)
            scores = part["scores"] + [v["score"]]
            self.state.update_part(pid, scores=scores)
            self.console.verdict(pid, v, scores, self.cfg["min_score"], floor)
            material = [i for i in v["issues"] if i.get("changes_decision", True)]
            notes = [i for i in v["issues"] if not i.get("changes_decision", True)]
            fmt = lambda i: (f"- **{i.get('severity', '?')}**"
                             + (f" ({i['goal_link']})" if i.get("goal_link") else "") + f": {i.get('detail', '')}")
            crit_line = " · ".join(f"{c['name']} {c['score']:g}" for c in v["criteria"] if c["score"] is not None)
            self.ledger.append(
                f"part `{pid}` · round {rnd} · REVIEWER ({reviewer.label}) · "
                f"**{'APPROVED' if v['approved'] else 'REVISE'}** ({v['score']:g}/10)",
                (f"**Criteria:** {crit_line}\n\n" if crit_line else "")
                + (("**Conceded to builder:**\n" + "\n".join(f"- {c}" for c in v["concessions"]) + "\n\n")
                   if v["concessions"] else "")
                + "**Material issues:**\n" + ("\n".join(map(fmt, material)) or "- none")
                + ("\n\n**Notes (don't block approval):**\n" + "\n".join(map(fmt, notes)) if notes else "")
                + "\n\n**Next prompt:**\n\n> " + (v["next_prompt"] or "-").replace("\n", "\n> "),
            )

            if v["approved"]:
                self.state.update_part(pid, status=DONE, score=v["score"], next_prompt="")
                self.console.info(f"{pid}: APPROVED in round {rnd} ({v['score']:g}/10)")
                return
            feedback = v["next_prompt"] or "\n".join(map(fmt, material)) or "Address the reviewer's concerns."
            if check_fail:
                feedback += "\n\nAutomated checks failed (measured by code, fix these first):\n" + \
                    "\n".join(f"- {f}" for f in check_fail)
            if not material and v["below_floor"]:
                feedback += "\n\nThese rubric criteria are below the floor: " + ", ".join(v["below_floor"]) + "."
            self.state.update_part(pid, status="revising", next_prompt=feedback, score=v["score"])

            # -- stall check: no new best score for `stall_rounds` rounds
            if self._stalled(part):
                if not self._on_stall(pid, part):
                    return

    def _stalled(self, part: dict) -> bool:
        n = self.cfg.get("stall_rounds") or 0
        recent = part["scores"][part.get("stall_mark", 0):]
        if not n or len(recent) <= n:
            return False
        return max(recent[-n:]) <= max(recent[:-n])

    def _referee(self, pid: str, part: dict) -> dict | None:
        """Fresh-context judgement: sees the goal, brief, rubric, current work and the
        last few verdicts, but none of the debate's back-and-forth."""
        agent = self.agents.get("referee") or self.agents["planner"]
        blocks = self.ledger.excerpt(pid, 10**9).split("\n\n---\n\n")
        verdicts = [b for b in blocks if "REVIEWER" in b.splitlines()[0]][-3:]
        self.console.header(pid, "planner", f"REFEREE ({agent.label}), fresh context")
        try:
            out = agent.run(render(
                self.tpl["referee"], goal=self.state.data["goal"],
                brief=self.state.data.get("brief") or "(none)", part_id=pid,
                part_title=part["title"], part_spec=part["spec"],
                rubric=Q.rubric_text(self._rubric_for(pid)),
                scores=" → ".join(f"{s:g}" for s in part["scores"]),
                part_dir=self._dir(pid), workspace=self.ws, checks=Q.checks_text(*self._checks_for(pid)),
                verdicts="\n\n---\n\n".join(verdicts) or "(none)"), self.ws, self.ws, pid)
        except Exception as e:
            self.console.info(f"Referee failed ({str(e)[:200]}); no recommendation.")
            return None
        obj = find_json(out, "decision") or {}
        decision = str(obj.get("decision", "")).lower()
        if decision not in {"accept", "steer", "continue"}:
            return None
        ref = {"decision": decision, "reason": str(obj.get("reason", "")).strip(),
               "steer": str(obj.get("steer", "")).strip()}
        fails = self._checks_for(pid)[0]
        if fails and decision == "accept":       # measured constraints are not negotiable
            ref = {"decision": "steer",
                   "reason": ref["reason"] + " But automated checks still fail, so it can't be accepted yet.",
                   "steer": "Fix these measured constraint failures before anything else: "
                            + " ".join(fails)}
        self.ledger.append(f"part `{pid}` · REFEREE · **{ref['decision'].upper()}**",
                           ref["reason"] + (f"\n\n**Steer note:** {ref['steer']}" if ref["steer"] else ""))
        return ref

    def _apply_steer(self, pid: str, part: dict, note: str, source: str) -> None:
        with open(self.steer_path, "a") as f:
            f.write(f"\n- [{pid}, after round {part['round']}, {source}] {note}\n")
        self.ledger.append(f"part `{pid}` · {source.upper()} GUIDANCE", note)

    def _accept(self, pid: str, part: dict, who: str) -> None:
        self.state.update_part(pid, status=DONE, next_prompt="")
        self.ledger.append(f"part `{pid}` · ACCEPTED BY {who.upper()}",
                           f"Accepted at {part['scores'][-1]:g}/10 without reviewer approval.")
        self.console.info(f"{pid}: accepted by {who} at {part['scores'][-1]:g}/10")

    def _on_stall(self, pid: str, part: dict) -> bool:
        """Returns True to keep going, False when the part was finished or stopped."""
        n, best = self.cfg["stall_rounds"], max(part["scores"])
        msg = f"No improvement on best score ({best:g}/10) for {n} rounds."
        self.ledger.append(f"part `{pid}` · STALLED", msg)
        ref = self._referee(pid, part)

        if not self.interactive:                 # unattended: follow the referee, at most twice
            if ref and ref["decision"] == "accept":
                self._accept(pid, part, "referee")
                return False
            used = part.get("referee_interventions", 0)
            if not ref or used >= self.cfg.get("max_referee_interventions", 2):
                self._escalate(pid, msg + (f" The referee already intervened {used} times." if used else ""))
                return False
            if ref["decision"] == "steer" and ref["steer"]:
                self._apply_steer(pid, part, ref["steer"], "referee")
            self.state.update_part(pid, referee_interventions=used + 1,
                                   stall_mark=len(part["scores"]))
            return True

        if ref:
            rec = f"  Referee recommends: {ref['decision'].upper()}. {ref['reason']}"
            if ref["steer"]:
                rec += f"\n  Steer note: {ref['steer']}"
            default = {"accept": "accept the work", "steer": "apply the steer note and continue",
                       "continue": "keep going"}[ref["decision"]]
        else:
            rec, default = "  (No referee recommendation.)", "keep going"
        answer = self.console.ask(
            f"[{pid}] {msg}\n{rec}\n"
            f"  Enter: {default}.  Or type your own guidance (saved to steer.md),\n"
            "  'c' to keep going, 'a' to accept the current work, or 's' to stop this part.")
        choice = answer.lower()
        if choice == "s":
            self.state.update_part(pid, status="stopped")
            self.ledger.append(f"part `{pid}` · STOPPED", "Stopped by the human.")
            return False
        if choice == "a" or (not answer and ref and ref["decision"] == "accept"):
            self._accept(pid, part, "human" if choice == "a" else "human, on the referee's advice")
            return False
        if not answer and ref and ref["decision"] == "steer" and ref["steer"]:
            self._apply_steer(pid, part, ref["steer"], "referee")
        elif answer and choice != "c":
            self._apply_steer(pid, part, answer, "human")
        self.state.update_part(pid, stall_mark=len(part["scores"]))
        return True

    def _escalate(self, pid: str, why: str) -> None:
        self.state.update_part(pid, status="escalated")
        self.ledger.append(f"part `{pid}` · ESCALATED",
                           f"{why} Add guidance to `steer.md`, then run `resume`.")
        self.console.info(f"{pid}: ESCALATED. {why}")

    def _verdict(self, raw: str, criteria: list, floor: float, check_fail: list) -> dict:
        """Approval is decided here, not by the reviewer: weighted score at or above the
        bar, no applicable criterion below the floor, and no open material blocker."""
        obj = find_json(raw, "criteria") or find_json(raw, "issues") or find_json(raw, "verdict")
        checks = [{"severity": "blocker", "changes_decision": True, "goal_link": "automated check",
                   "detail": f, "check": True} for f in check_fail]
        if obj is None:
            return {"approved": False, "score": 0.0, "criteria": [], "below_floor": [],
                    "concessions": [], "next_prompt": "",
                    "issues": checks + [{"severity": "meta", "changes_decision": True,
                                         "detail": "Reviewer returned no JSON verdict. Raw: "
                                                   + truncate(raw, 1500)}]}
        scored = Q.score_verdict(obj, criteria, floor)
        issues = []
        for i in (obj.get("issues") or []):
            if not isinstance(i, dict):
                i = {"severity": "major", "detail": str(i)}
            cd = i.get("changes_decision", True)
            i["changes_decision"] = cd if isinstance(cd, bool) else str(cd).lower() != "false"
            issues.append(i)
        issues = checks + sorted(issues, key=lambda i: not i["changes_decision"])
        blockers = [i for i in issues if i["changes_decision"] and i.get("severity") == "blocker"]
        conceded = obj.get("concessions") or []
        approved = (scored["score"] >= self.cfg["min_score"] and not scored["below_floor"]
                    and not blockers)
        return {"approved": approved, "score": scored["score"], "criteria": scored["criteria"],
                "below_floor": scored["below_floor"], "issues": issues,
                "concessions": [str(c) for c in (conceded if isinstance(conceded, list) else [conceded])],
                "next_prompt": str(obj.get("next_prompt") or "").strip()}

    def _steer(self) -> str:
        if not self.steer_path.exists():
            return "(none)"
        text = re.sub(r"<!--.*?-->", "", self.steer_path.read_text(), flags=re.S).strip()
        return text or "(none)"

    def _dir(self, pid: str) -> Path:
        p = self.state.parts[pid]
        return self.ws / (p.get("dir") or ("final" if pid == INTEGRATION_ID else f"parts/{pid}"))

    def _overview(self, current: str) -> str:
        return "\n".join(
            f"- {pid} ({p['status']}): {p['title']}, files in "
            f"{self._dir(pid).relative_to(self.ws)}/"
            + ("  <- you" if pid == current else "")
            for pid, p in self.state.parts.items()
        )

    def print_status(self) -> None:
        left = f"  ·  time left: {self._time_left()}" if self.state.data.get("deadline_ts") else ""
        print(f"\nRun {self.state.data.get('run_id')}  ·  ledger: {self.ledger.path}{left}")
        for pid, p in self.state.parts.items():
            trend = " → ".join(f"{s:g}" for s in p.get("scores", [])) or "-"
            print(f"  {pid:<16} {p['status']:<10} round {p['round']:<3} scores {trend}")


# ----------------------------------------------------------------------- cli

def _claude_project_name(path: Path) -> str:
    """Claude Code stores sessions in ~/.claude/projects/<path with every non-alphanumeric as '->."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def clear_all(ws: Path, console: Console, assume_yes: bool, keep_intakes: bool,
              keep_history: bool) -> None:
    """Delete everything the triangulator has produced or remembered for this workspace."""
    ws = ws.resolve()
    lock = ws / ".triangulator" / "run.lock"
    if lock.exists():
        try:
            pid = int(lock.read_text().strip())
            os.kill(pid, 0)
            sys.exit(f"A run is still in progress (pid {pid}). Stop it with Ctrl-C first.")
        except (ValueError, ProcessLookupError, PermissionError):
            pass   # stale lock from a crashed run

    targets: list[Path] = []
    if ws.exists():
        targets += sorted(ws.iterdir())                       # ledger, parts, prototype, archives...
    intakes = ROOT / "intakes"
    if not keep_intakes and intakes.exists():
        targets.append(intakes)
    claude_dirs, codex_files = [], []
    if not keep_history:
        projects = Path.home() / ".claude" / "projects"
        prefix = _claude_project_name(ws)
        if projects.is_dir():
            claude_dirs = [d for d in projects.iterdir() if d.is_dir() and d.name.startswith(prefix)]
        sessions = Path.home() / ".codex" / "sessions"
        if sessions.is_dir():
            needle = str(ws)
            for f in sessions.rglob("rollout-*.jsonl"):
                try:
                    with open(f, errors="replace") as fh:
                        head = fh.readline(20000)      # first line holds the session's cwd
                except OSError:
                    continue
                if needle in head or needle.replace("/", "\\/") in head:
                    codex_files.append(f)

    if not (targets or claude_dirs or codex_files):
        console.info("Nothing to clear.")
        return
    print("This permanently deletes:")
    if targets:
        print(f"  workspace and saved runs: {len(targets)} items in {ws}"
              + (" and intakes/" if intakes in targets else ""))
    if claude_dirs:
        print(f"  Claude Code session history for this workspace: {len(claude_dirs)} "
              f"folder{'s' if len(claude_dirs) != 1 else ''} in ~/.claude/projects")
    if codex_files:
        print(f"  Codex session history for this workspace: {len(codex_files)} "
              f"file{'s' if len(codex_files) != 1 else ''} in ~/.codex/sessions")
    print("  Kept: the tool itself (code, config, prompts, lenses) and cases/.")
    if not assume_yes:
        if console.ask("Type 'clear' to confirm.") != "clear":
            sys.exit("Cancelled. Nothing was deleted.")
    for path in targets + claude_dirs + codex_files:
        try:
            shutil.rmtree(path) if path.is_dir() and not path.is_symlink() else path.unlink()
        except OSError as e:
            console.info(f"Could not delete {path}: {e}")
    console.info("Cleared. The next run starts from a blank slate.")


def read_text_arg(inline: str | None, path: Path | None) -> str:
    return path.read_text() if path else (inline or "")


def main() -> None:
    ap = argparse.ArgumentParser(description="Claude builds, ChatGPT reviews, ledger.md records.")
    ap.add_argument("--config", type=Path, default=ROOT / "config.json")
    ap.add_argument("--workspace", type=Path, help="shared folder (default from config)")
    ap.add_argument("--mock", action="store_true", help="fake agents, no tokens spent")
    ap.add_argument("--quiet", action="store_true", help="hide live model output, show verdicts only")
    ap.add_argument("--full", action="store_true", help="don't truncate long thinking or messages")
    sub = ap.add_subparsers(dest="cmd", required=True)

    run = sub.add_parser("run", help="start a new run")
    run.add_argument("goal", nargs="?", help="the problem, in quotes")
    run.add_argument("--goal-file", type=Path, help="read the goal from a file")
    run.add_argument("--no-plan", action="store_true", help="single part, no decomposition")
    run.add_argument("--new", action="store_true", help="archive any existing run first")
    resume = sub.add_parser("resume", help="continue the existing run")
    intake = sub.add_parser("intake", help="start from a case file: ask questions, then run")
    intake.add_argument("file", type=Path, help="the case (.pdf, .docx, .pptx, .md, .txt)")
    intake.add_argument("--answers", type=Path, help="reuse saved answers from intakes/<case>.json")
    intake.add_argument("--lens", help="reasoning style from lenses/ (skips that question)")
    intake.add_argument("--no-plan", action="store_true", help="single part, no decomposition")
    for p in (run, resume, intake):
        if p is not intake:
            p.add_argument("--brief", help="the direction you want the models to think toward")
            p.add_argument("--brief-file", type=Path, help="read the brief from a file")
        p.add_argument("--max-rounds", dest="max_rounds", type=int, help="0 = unlimited")
        p.add_argument("--stall", dest="stall_rounds", type=int,
                       help="pause after this many rounds without a new best score (0 = never)")
        p.add_argument("--parallel", dest="max_parallel", type=int)
        p.add_argument("--min-score", dest="min_score", type=int)
        p.add_argument("--deadline", type=float, metavar="MIN",
                       help="time box in minutes; integration gets the last --reserve minutes")
        p.add_argument("--reserve", dest="deadline_reserve", type=float, metavar="MIN",
                       help="minutes kept for integration at the end (default 12)")
        if p is not resume:
            p.add_argument("--prototype", nargs="?", const="", metavar="IMAGE",
                           help="also build a working prototype in parallel, "
                                "optionally modelled on a reference screenshot")
    sub.add_parser("status", help="show part statuses")
    clear = sub.add_parser("clear", help="delete all runs, saved answers and model session history")
    clear.add_argument("--yes", action="store_true", help="skip the confirmation")
    clear.add_argument("--keep-intakes", action="store_true", help="keep intakes/ (saved answers)")
    clear.add_argument("--keep-history", action="store_true",
                       help="keep Claude and Codex session transcripts")

    # `orchestrator.py case.pdf` is shorthand for `orchestrator.py intake case.pdf`
    argv = sys.argv[1:]
    commands = {"run", "resume", "status", "intake", "clear"}
    if not commands & set(argv):
        for i, a in enumerate(argv):
            if not a.startswith("-") and Path(a).is_file() and (i == 0 or argv[i - 1] not in
                                                                ("--config", "--workspace")):
                argv.insert(i, "intake")
                break
    args = ap.parse_args(argv)
    cfg = json.loads(args.config.read_text())
    for key in ("max_rounds", "stall_rounds", "max_parallel", "min_score", "deadline_reserve"):
        if getattr(args, key, None) is not None:
            cfg[key] = getattr(args, key)
    ws = args.workspace or (ROOT / cfg["workspace"])
    console = Console(stream=not args.quiet, full=args.full)
    r = Run(cfg, ws, console, mock=args.mock)

    if args.cmd == "clear":
        clear_all(ws, console, args.yes, args.keep_intakes, args.keep_history)
        return

    if args.cmd == "status":
        if not r.state.data:
            sys.exit("No run found in " + str(ws))
        r.print_status()
        return

    if args.cmd == "resume":
        if not r.state.data:
            sys.exit("Nothing to resume in " + str(ws))
        if not r.state.data.get("rubric"):              # run started before rubrics existed
            b, rubric = r.ensure_rubric(r.state.data["goal"], r.state.data.get("brief", ""))
            r.state.data.update(brief=b, rubric=rubric, constraints=Q.parse_constraints(b))
            r.ledger.append("RUBRIC ADDED", Q.rubric_section(rubric))
        brief = read_text_arg(args.brief, args.brief_file)
        if brief:
            brief, rubric = r.ensure_rubric(r.state.data["goal"], brief)
            r.state.data.update(brief=brief, rubric=rubric, constraints=Q.parse_constraints(brief))
            r.ledger.append("BRIEF UPDATED", brief)
        if args.deadline:
            r.set_deadline(args.deadline)
            r.ledger.append("TIME BOX", f"{args.deadline:g} minutes from resume.")
        r.execute()
        return

    if args.cmd == "intake":
        from intake import precheck, run_intake
        precheck(args.file, args.answers, args.lens, r.interactive)
        if r.state.data:
            unfinished = [pid for pid, p in r.state.parts.items() if p["status"] != DONE]
            note = f", unfinished parts: {', '.join(unfinished)}" if unfinished else ""
            if r.interactive and console.ask(
                    f"A run already exists ({r.state.data.get('run_id')}{note}).\n"
                    "  Archive it and start a new one? (Y/n)").lower().startswith("n"):
                sys.exit("Kept the existing run. Use `resume` to continue it.")
            console.info(f"Archived the previous run to .triangulator/archive/"
                         f"{r.state.data.get('run_id')}/")
            r = archive_run(r, cfg, ws, console, args.mock)
        goal, brief, extras = run_intake(args.file, r.ws, r, console,
                                         answers_file=args.answers, lens_id=args.lens,
                                         prototype=args.prototype, deadline=args.deadline)
        args.prototype, args.deadline = extras["prototype"], extras["deadline"]
    else:
        goal = read_text_arg(args.goal, args.goal_file)
        brief = read_text_arg(args.brief, args.brief_file)
        if not goal:
            sys.exit("Give a goal in quotes or use --goal-file.")
        if r.state.data:
            if not args.new:
                sys.exit("A run already exists here. Use `resume`, or `run --new` to archive it.")
            r = archive_run(r, cfg, ws, console, args.mock)
    r.start(goal, brief, plan=not args.no_plan, prototype=args.prototype, deadline_min=args.deadline)
    r.execute()


def archive_run(r: "Run", cfg: dict, ws: Path, console: Console, mock: bool) -> "Run":
    """Move the current run into .triangulator/archive/<run_id>/ and return a fresh Run."""
    base = r.meta / "archive" / r.state.data.get("run_id", "old")
    archive, n = base, 1
    while archive.exists():
        n += 1
        archive = base.with_name(f"{base.name}-{n}")
    archive.mkdir(parents=True)
    for name in ("ledger.md", "steer.md", "intake.md", "input", "parts", "final"):
        if (ws / name).exists():
            shutil.move(str(ws / name), str(archive / name))
    shutil.move(str(r.state.path), str(archive / "state.json"))
    return Run(cfg, ws, console, mock=mock)

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nInterrupted. State is saved; run `resume` to continue.")
        sys.exit(130)
