"""
Drift controls: keep the build/review loop pointed at what the human asked for.

  1. Materiality  every reviewer issue says whether fixing it changes a decision;
                  issues that don't are notes and can't block approval.
  2. Rubric       the overall score is a weighted sum of per-criterion scores
                  derived from the brief, with a floor per criterion.
  3. Checks       hard constraints (slide count, words per slide, total words)
                  measured by code, injected as blockers when breached.
  4. Referee      (orchestrator) a fresh-context judge called when scores stall.

The brief is the single source of truth: the rubric and the constraints are
parsed from its text, so editing the brief edits both.
"""
from __future__ import annotations

import re
from pathlib import Path

RUBRIC_HEADING = "## Scoring rubric"

DEFAULT_RUBRIC = [
    {"name": "Answers the goal", "weight": 35, "description": "Every question the goal asks is answered with a committed position."},
    {"name": "Sound reasoning", "weight": 30, "description": "Claims rest on stated facts, quantities or labelled assumptions."},
    {"name": "Clarity", "weight": 15, "description": "A busy reader gets the point from the first lines."},
    {"name": "Fit to brief", "weight": 20, "description": "Matches the requested format, length and audience."},
]

PROTO_SHELL_RUBRIC = [
    {"name": "Fidelity to reference", "weight": 25, "description": "Visibly follows the reference design's layout, spacing and components."},
    {"name": "Data-driven", "weight": 25, "description": "Everything renders from APP_DATA; CONTRACT.md matches the code."},
    {"name": "Walkthrough engine", "weight": 30, "description": "Guided walkthrough works end to end as specified."},
    {"name": "Works offline", "weight": 20, "description": "Opens by double-click with no server, network or console errors."},
]

PROTO_FILL_RUBRIC = [
    {"name": "Matches the solution", "weight": 35, "description": "Every major element of the current solution appears, nothing contradicts it."},
    {"name": "Walkthrough", "weight": 35, "description": "6 to 10 clear steps a first-time viewer can follow alone, all targets present."},
    {"name": "Realistic scenarios", "weight": 15, "description": "Uses the case's own entities with consistent, clearly illustrative data."},
    {"name": "Works offline", "weight": 15, "description": "Still opens by double-click with no errors."},
]


DECK_RUBRIC = [
    {"name": "Template fit", "weight": 15, "description": "The chosen template suits the audience, tone and content."},
    {"name": "Content fidelity", "weight": 35, "description": "Every content slide is present and faithful; detail moved to notes, not lost."},
    {"name": "Layout match", "weight": 25, "description": "Each slide uses an archetype that fits its content, with no orphaned elements."},
    {"name": "Clean build", "weight": 25, "description": "No template text, no overflow, no build warnings; deck matches the latest content."},
]


# --------------------------------------------------------------------- rubric

def parse_rubric(brief: str) -> list[dict] | None:
    """Read '- 25% Name: description' lines under '## Scoring rubric'."""
    m = re.search(rf"^{re.escape(RUBRIC_HEADING)}\s*\n(.*?)(?=^## |\Z)", brief or "", re.M | re.S)
    if not m:
        return None
    crit = []
    for line in m.group(1).splitlines():
        lm = re.match(r"^\s*-\s*(\d+(?:\.\d+)?)\s*%\s*([^:]+?)\s*:\s*(.*)$", line)
        if lm:
            crit.append({"weight": float(lm.group(1)), "name": lm.group(2).strip(),
                         "description": lm.group(3).strip()})
    return crit or None


def normalise(criteria: list[dict]) -> list[dict]:
    clean = [c for c in criteria if c.get("name") and float(c.get("weight") or 0) > 0][:6]
    total = sum(float(c["weight"]) for c in clean) or 1
    return [{"name": str(c["name"]).strip(), "description": str(c.get("description", "")).strip(),
             "weight": round(float(c["weight"]) * 100 / total)} for c in clean]


def rubric_section(criteria: list[dict]) -> str:
    lines = [f"- {c['weight']:g}% {c['name']}: {c['description']}" for c in criteria]
    return f"{RUBRIC_HEADING}\n" + "\n".join(lines) + "\n"


def rubric_text(criteria: list[dict]) -> str:
    return "\n".join(f"- {c['name']} ({c['weight']:g}%): {c['description']}" for c in criteria)


def generate_rubric(agent, template: str, goal: str, brief: str, cwd: Path, workspace: Path,
                    find_json) -> list[dict]:
    """Ask the planner model for a rubric; fall back to the default if anything fails."""
    try:
        out = agent.run(template.replace("{{goal}}", goal).replace("{{brief}}", brief),
                        cwd, workspace, "rubric")
        obj = find_json(out, "criteria") or {}
        crit = normalise(obj.get("criteria") or [])
        if len(crit) >= 3:
            return crit
    except Exception:
        pass
    return [dict(c) for c in DEFAULT_RUBRIC]


# --------------------------------------------------------------- constraints

WORDS_PER_PAGE = 500


def parse_constraints(brief: str) -> dict:
    """Read the '- Output:' and '- Length:' lines the intake writes into the brief."""
    out: dict = {}
    m = re.search(r"^- Output:\s*([^.\n]+)", brief or "", re.M | re.I)
    if m:
        kind = m.group(1).lower()
        out["deck"] = "deck" in kind or "slide" in kind
        out["memo"] = "memo" in kind or "doc" in kind
    m = re.search(r"^- Length:\s*(.+)$", brief or "", re.M | re.I)
    length = m.group(1).lower() if m else ""
    rng = r"(\d+)(?:\s*(?:to|-|–|or)\s*(\d+))?"
    if (s := re.search(rng + r"\s*slides?", length)):
        out["slides"] = (int(s.group(1)), int(s.group(2) or s.group(1)))
    if (w := re.search(r"(\d[\d,]*)\s*words", length)):
        out["max_words"] = int(int(w.group(1).replace(",", "")) * 1.15)
    elif (p := re.search(rng + r"\s*pages?", length)):
        out["max_words"] = int(int(p.group(2) or p.group(1)) * WORDS_PER_PAGE * 1.15)
    return out


def _words(text: str) -> int:
    return len(re.findall(r"[A-Za-z0-9][\w'’%.-]*", text))


def _slides(text: str) -> list[str]:
    parts = re.split(r"^##\s+(?=Slide\b|\d)", text, flags=re.M | re.I)
    return [p for p in parts[1:]] if len(parts) > 1 else []


def _strip_notes(slide: str) -> str:
    """Body text of a slide, without speaker notes."""
    return re.split(r"^\W*(?:speaker\s+)?notes\b", slide, maxsplit=1, flags=re.M | re.I)[0]


def run_checks(cons: dict, part_dir: Path, words_per_slide: int) -> tuple[list[str], list[str]]:
    """Returns (failures, passes). Each entry is one plain sentence."""
    fails, passes = [], []
    if not cons or not part_dir.exists():
        return fails, passes
    mds = [p for p in part_dir.rglob("*.md")
           if "scratch" not in p.parts and p.name.lower() not in {"readme.md", "contract.md", "demo.md"}]
    if cons.get("deck"):
        decks = [p for p in mds if _slides(p.read_text(errors="replace"))]
        deck = next((p for p in decks if p.stem.lower().startswith("slides")), None) or \
            (max(decks, key=lambda p: p.stat().st_size) if decks else None)
        if not deck:
            fails.append("No deck found: expected slides.md with one '## Slide N: <headline>' section per slide.")
        else:
            slides = _slides(deck.read_text(errors="replace"))
            rel = deck.relative_to(part_dir)
            if "slides" in cons:
                lo, hi = cons["slides"]
                msg = f"{rel} has {len(slides)} slides; the brief asks for {lo}" + (f" to {hi}" if hi != lo else "") + "."
                (passes if lo <= len(slides) <= hi else fails).append(msg)
            heavy = [(i + 1, _words(_strip_notes(s))) for i, s in enumerate(slides)]
            over = [(n, w) for n, w in heavy if w > words_per_slide]
            if over:
                fails.append(f"{len(over)} slides exceed {words_per_slide} words of on-slide text (speaker notes "
                             "excluded): " + ", ".join(f"slide {n} has {w}" for n, w in over[:8]) + ".")
            else:
                passes.append(f"Every slide is within {words_per_slide} words of on-slide text.")
    if cons.get("memo") and "max_words" in cons:
        memos = [p for p in mds if not _slides(p.read_text(errors="replace"))]
        memo = next((p for p in memos if p.stem.lower().startswith("memo")), None) or \
            (max(memos, key=lambda p: p.stat().st_size) if memos else None)
        if not memo:
            fails.append("No memo found: expected memo.md.")
        else:
            n = _words(memo.read_text(errors="replace"))
            msg = f"{memo.relative_to(part_dir)} is {n} words; the limit from the brief is about {cons['max_words']}."
            (passes if n <= cons["max_words"] else fails).append(msg)
    return fails, passes


def checks_text(fails: list[str], passes: list[str]) -> str:
    if not fails and not passes:
        return "(no measurable constraints for this part)"
    return "\n".join([f"- FAILED: {f}" for f in fails] + [f"- passed: {p}" for p in passes])


# ------------------------------------------------------------------ scoring

def score_verdict(obj: dict, criteria: list[dict], floor: float) -> dict:
    """Weighted score over applicable criteria. Unmatched or missing criteria are
    treated as not applicable; if none match, fall back to the reviewer's own score."""
    given = {}
    for c in obj.get("criteria") or []:
        if isinstance(c, dict) and c.get("name") is not None:
            given[str(c["name"]).strip().lower()] = c.get("score")
    rows, total_w, total = [], 0.0, 0.0
    for c in criteria:
        raw = given.get(c["name"].lower())
        try:
            val = None if raw is None else max(0.0, min(10.0, float(raw)))
        except (TypeError, ValueError):
            val = None
        rows.append({"name": c["name"], "weight": c["weight"], "score": val})
        if val is not None:
            total_w += c["weight"]
            total += c["weight"] * val
    if total_w:
        score = round(total / total_w, 1)
    else:
        try:
            score = max(0.0, min(10.0, float(obj.get("score", 0))))
        except (TypeError, ValueError):
            score = 0.0
    below = [r["name"] for r in rows if r["score"] is not None and r["score"] < floor]
    return {"score": score, "criteria": rows, "below_floor": below}


# -------------------------------------------------------------- deck checks

def deck_checks(deck_dir: Path, templates_dir: Path, slides_md: Path | None) -> tuple[list[str], list[str]]:
    """Measured checks for a .pptx built with deckbuilder from a template."""
    import json
    import deckbuilder as D
    fails, passes = [], []
    spec_path, pptx = deck_dir / "spec.json", deck_dir / "deck.pptx"
    if not spec_path.exists() or not pptx.exists():
        return [f"No built deck yet: expected {deck_dir.name}/spec.json and {deck_dir.name}/deck.pptx."], []
    try:
        spec = json.loads(spec_path.read_text())
    except ValueError as e:
        return [f"{deck_dir.name}/spec.json is not valid JSON ({e})."], []
    template = templates_dir / Path(str(spec.get("template", ""))).name
    if not template.exists():
        fails.append(f"spec.json names template '{spec.get('template')}', which isn't in templates/.")
        template = None
    try:
        rep = D.check(pptx, template, spec)
    except Exception as e:
        return [f"{deck_dir.name}/deck.pptx could not be read ({str(e)[:200]}); rebuild it."], []
    if spec_path.stat().st_mtime > pptx.stat().st_mtime + 1:
        fails.append("deck.pptx is older than spec.json: rebuild it.")
    if slides_md and slides_md.exists():
        n_content = len(_slides(slides_md.read_text(errors="replace")))
        if slides_md.stat().st_mtime > pptx.stat().st_mtime + 1:
            fails.append(f"deck.pptx is older than the current {slides_md.name}: update spec.json and rebuild.")
        if n_content and abs(rep["slides"] - n_content) > 1:
            fails.append(f"deck.pptx has {rep['slides']} slides but {slides_md.name} has {n_content}.")
        elif n_content:
            passes.append(f"deck.pptx has {rep['slides']} slides for {n_content} content slides.")
    for key, label in (("leftover_template_text", "template text left in"),
                       ("lorem_ipsum", "Lorem ipsum left in"), ("likely_overflow", "text likely overflowing")):
        items = rep.get(key, [])
        if items:
            fails.append(f"{len(items)} shapes with {label}: " + "; ".join(items[:6]) + ".")
        else:
            passes.append(f"No {label.split(' left')[0].replace('text likely overflowing', 'overflowing text')}.")
    return fails, passes
