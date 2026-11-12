#!/usr/bin/env python3
"""
deckbuilder: build a .pptx by cloning slides from a template and replacing their text.

Works with templates whose slides are free text boxes (Canva exports) as well as
placeholder-based ones, because it addresses every text shape by its id.

    python3 deckbuilder.py inspect TEMPLATE.pptx            # catalog of slides and text shapes
    python3 deckbuilder.py build TEMPLATE.pptx SPEC.json OUT.pptx
    python3 deckbuilder.py check OUT.pptx TEMPLATE.pptx [SPEC.json]   # leftover template text, overflow
    python3 deckbuilder.py render OUT.pptx                   # PDF preview, if LibreOffice is installed

SPEC.json:
    {"template": "name.pptx",
     "slides": [
        {"from": 2,                                  # 1-based slide number in the template
         "texts": {"12": "New title",                # shape id -> text, or a list of paragraphs
                   "15": ["First point", "Second point"],
                   "18": ""},                        # "" blanks a shape
         "hide": ["21"],                             # delete shapes (e.g. an unused third column)
         "notes": "Speaker notes for this slide"}],
     "autofit": true}                                # shrink fonts (to 50% at most) when text won't fit

Every text shape on a cloned slide must be either given new text, blanked or hidden;
shapes left out are blanked and reported, so no template text survives by accident.
Speaker notes are written to speaker-notes.md next to OUT (Canva templates have no notes master).

Stdlib only. Slide XML is edited with ElementTree; each part's original root tag is
restored on save so every namespace declaration PowerPoint relies on is preserved.
"""
from __future__ import annotations

import copy
import json
import re
import sys
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

NS = {
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "p": "http://schemas.openxmlformats.org/presentationml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
}
A, P = "{%s}" % NS["a"], "{%s}" % NS["p"]
EMU_PER_PT = 12700
SLIDE_TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide"
NOTES_TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/notesSlide"
SLIDE_CT = "application/vnd.openxmlformats-officedocument.presentationml.slide+xml"
LOREM = re.compile(r"lorem ipsum|consectetur adipiscing|dolor sit amet", re.I)


# ------------------------------------------------------------------ xml io

def _parse(data: bytes):
    """Parse keeping prefixes; return (root, original root start tag)."""
    text = data.decode("utf-8")
    for _, (prefix, uri) in ET.iterparse(__import__("io").StringIO(text), events=["start-ns"]):
        try:
            ET.register_namespace(prefix, uri)
        except ValueError:
            pass
    root_tag = re.search(r"<(?!\?)[^>]+>", text).group(0)
    return ET.fromstring(text), root_tag


def _serialise(root, root_tag: str) -> bytes:
    """ElementTree hoists every namespace it uses onto the root and drops the rest.
    Restore the original root tag (keeps declarations referenced only by attributes,
    e.g. mc:Ignorable) plus any declaration ElementTree added for nested elements."""
    body = ET.tostring(root, encoding="unicode")
    et_root = re.match(r"<[^>]+>", body).group(0)
    tag = root_tag[:-2] + ">" if root_tag.endswith("/>") else root_tag
    have = set(re.findall(r'xmlns(?::([\w.-]+))?="', tag))
    extra = [d for d in re.findall(r'\sxmlns(?::[\w.-]+)?="[^"]*"', et_root)
             if (re.match(r'\sxmlns(?::([\w.-]+))?=', d).group(1) or "") not in have]
    tag = tag[:-1] + "".join(extra) + ">"
    body = tag + body[len(et_root):]
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n' + body).encode("utf-8")


class Package:
    def __init__(self, path: Path):
        with zipfile.ZipFile(path) as z:
            self.parts = {n: z.read(n) for n in z.namelist()}
            self.order = z.namelist()

    def text(self, name: str) -> str:
        return self.parts[name].decode("utf-8")

    def slide_names(self) -> list[str]:
        """Slide part names in presentation order."""
        pres = self.text("ppt/presentation.xml")
        rels = self.text("ppt/_rels/presentation.xml.rels")
        targets = {}
        for rel in re.findall(r"<Relationship\b[^>]*>", rels):
            rid = re.search(r'Id="([^"]+)"', rel).group(1)
            tgt = re.search(r'Target="([^"]+)"', rel).group(1)
            targets[rid] = tgt.lstrip("/") if tgt.startswith("/") else "ppt/" + tgt
        ids = re.findall(r'<p:sldId [^>]*r:id="([^"]+)"', pres)
        return [targets[i] for i in ids]

    def save(self, path: Path) -> None:
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            names = [n for n in self.order if n in self.parts] + \
                    [n for n in self.parts if n not in self.order]
            if "[Content_Types].xml" in names:            # must come first
                names.remove("[Content_Types].xml")
                names.insert(0, "[Content_Types].xml")
            for n in names:
                z.writestr(n, self.parts[n])


# ---------------------------------------------------------------- shapes

def _xfrm(el):
    for path in (f"{P}spPr/{A}xfrm", f"{P}grpSpPr/{A}xfrm"):
        x = el.find(path)
        if x is not None:
            return x
    return None


def _box(x):
    off, ext = x.find(f"{A}off"), x.find(f"{A}ext")
    if off is None or ext is None:
        return None
    return [int(off.get("x", 0)), int(off.get("y", 0)), int(ext.get("cx", 0)), int(ext.get("cy", 0))]


def _walk(tree, transform=(0, 0, 1, 1, 0, 0)):
    """Yield (sp, absolute box) for every shape, applying group transforms."""
    ox, oy, sx, sy, cx0, cy0 = transform
    for el in tree:
        if el.tag == f"{P}sp":
            x = _xfrm(el)
            b = _box(x) if x is not None else None
            if b:
                b = [ox + (b[0] - cx0) * sx, oy + (b[1] - cy0) * sy, b[2] * sx, b[3] * sy]
            yield el, b
        elif el.tag == f"{P}grpSp":
            x = _xfrm(el)
            t = transform
            if x is not None:
                b, ch_off, ch_ext = _box(x), x.find(f"{A}chOff"), x.find(f"{A}chExt")
                if b and ch_off is not None and ch_ext is not None and int(ch_ext.get("cx", 0)) and int(ch_ext.get("cy", 0)):
                    gx, gy = ox + (b[0] - cx0) * sx, oy + (b[1] - cy0) * sy
                    nsx = b[2] * sx / int(ch_ext.get("cx")); nsy = b[3] * sy / int(ch_ext.get("cy"))
                    t = (gx, gy, nsx, nsy, int(ch_off.get("x", 0)), int(ch_off.get("y", 0)))
            yield from _walk(el, t)


def _shape_id(sp) -> str:
    c = sp.find(f"{P}nvSpPr/{P}cNvPr")
    return c.get("id") if c is not None else ""


def _paragraphs(sp) -> list[str]:
    tx = sp.find(f"{P}txBody")
    if tx is None:
        return []
    return ["".join(t.text or "" for t in p.iter(f"{A}t")) for p in tx.findall(f"{A}p")]


def _font_pt(sp) -> float | None:
    sizes = [int(r.get("sz")) for r in sp.iter() if r.tag in (f"{A}rPr", f"{A}defRPr", f"{A}endParaRPr")
             and r.get("sz")]
    return max(sizes) / 100 if sizes else None


def text_shapes(slide_root, slide_w: int, slide_h: int) -> list[dict]:
    tree = slide_root.find(f"{P}cSld/{P}spTree")
    out = []
    for sp, box in _walk(tree):
        paras = _paragraphs(sp)
        text = "\n".join(paras).strip()
        if not text:
            continue
        pt = _font_pt(sp) or 18
        info = {"id": _shape_id(sp), "text": text, "font_pt": round(pt, 1)}
        if box:
            w_pt, h_pt = box[2] / EMU_PER_PT, box[3] / EMU_PER_PT
            info["pos"] = {k: round(v * 100) for k, v in zip(
                ("x%", "y%", "w%", "h%"), (box[0] / slide_w, box[1] / slide_h, box[2] / slide_w, box[3] / slide_h))}
            lines = max(1, int(h_pt / (pt * 1.25)))
            per_line = max(4, int(w_pt / (pt * 0.52)))
            info["capacity_chars"] = per_line * max(lines, len(paras))
        info["role"] = ("number" if re.fullmatch(r"[\d$%+.,KMk\s-]{1,8}", text)
                        else "title" if pt >= 40 else "heading" if pt >= 24
                        else "footer/caption" if pt <= 13 else "body")
        out.append(info)
    return out


def _slide_size(pkg: Package) -> tuple[int, int]:
    m = re.search(r'<p:sldSz[^>]*cx="(\d+)"[^>]*cy="(\d+)"', pkg.text("ppt/presentation.xml"))
    return (int(m.group(1)), int(m.group(2))) if m else (12192000, 6858000)


# --------------------------------------------------------------- inspect

def inspect(path: Path) -> dict:
    pkg = Package(path)
    w, h = _slide_size(pkg)
    slides = []
    for i, name in enumerate(pkg.slide_names(), 1):
        root, _ = _parse(pkg.parts[name])
        shapes = text_shapes(root, w, h)
        pics = len(list(root.iter(f"{P}pic")))
        slides.append({"slide": i, "pictures": pics, "text_shapes": shapes})
    fonts = sorted(set(re.findall(r'typeface="([^"+][^"]*)"', " ".join(
        pkg.text(n) for n in pkg.slide_names()))))
    return {"template": path.name, "slide_count": len(slides), "aspect": f"{w / h:.2f}",
            "fonts": fonts, "has_thumbnail": "docProps/thumbnail.jpeg" in pkg.parts, "slides": slides}


def catalog_markdown(info: dict) -> str:
    lines = [f"## {info['template']}", "",
             f"{info['slide_count']} slides, aspect {info['aspect']}, fonts: {', '.join(info['fonts'][:6]) or '?'}", ""]
    for s in info["slides"]:
        heads = [t["text"].split("\n")[0][:40] for t in s["text_shapes"] if t["role"] in ("title", "heading")]
        lines.append(f"### Slide {s['slide']}: {' / '.join(heads[:2]) or '(no heading)'}"
                     + (f"  [{s['pictures']} picture(s)]" if s["pictures"] else ""))
        for t in s["text_shapes"]:
            pos = t.get("pos", {})
            where = f"x{pos.get('x%', '?')} y{pos.get('y%', '?')} w{pos.get('w%', '?')} h{pos.get('h%', '?')}" if pos else ""
            sample = t["text"].replace("\n", " / ")[:70]
            lines.append(f"- id {t['id']} · {t['role']} · {t['font_pt']:g}pt · ~{t.get('capacity_chars', '?')} chars · "
                         f"{where} · \"{sample}\"")
        lines.append("")
    return "\n".join(lines)


# ----------------------------------------------------------------- build

def _set_text(sp, value) -> None:
    tx = sp.find(f"{P}txBody")
    if tx is None:
        return
    paras = tx.findall(f"{A}p")
    new = value if isinstance(value, list) else ([] if value == "" else str(value).split("\n"))
    styles = []
    for p in paras or [ET.Element(f"{A}p")]:
        ppr = p.find(f"{A}pPr")
        r = p.find(f"{A}r")
        rpr = r.find(f"{A}rPr") if r is not None else None
        end = p.find(f"{A}endParaRPr")
        styles.append((ppr, rpr if rpr is not None else end, end))
    for p in paras:
        tx.remove(p)
    if not new:                                   # blank: keep one empty paragraph
        ppr, rpr, end = styles[0]
        p = ET.SubElement(tx, f"{A}p")
        if ppr is not None:
            p.append(copy.deepcopy(ppr))
        if end is not None or rpr is not None:
            e = copy.deepcopy(end if end is not None else rpr)
            e.tag = f"{A}endParaRPr"
            p.append(e)
        return
    for i, line in enumerate(new):
        ppr, rpr, end = styles[min(i, len(styles) - 1)]
        p = ET.SubElement(tx, f"{A}p")
        if ppr is not None:
            p.append(copy.deepcopy(ppr))
        r = ET.SubElement(p, f"{A}r")
        if rpr is not None:
            rp = copy.deepcopy(rpr)
            rp.tag = f"{A}rPr"
            r.append(rp)
        t = ET.SubElement(r, f"{A}t")
        t.text = str(line)


def _capacity(box, pt: float, n_paras: int) -> int:
    w_pt, h_pt = box[2] / EMU_PER_PT, box[3] / EMU_PER_PT
    return max(4, int(w_pt / (pt * 0.52))) * max(1, int(h_pt / (pt * 1.25)), n_paras)


def _fit(sp, box) -> float | None:
    """Scale font sizes down (to at most 50%) until the text fits the box estimate."""
    if not box:
        return None
    pt = _font_pt(sp) or 18
    text = "\n".join(_paragraphs(sp))
    n = len(_paragraphs(sp))
    words = text.split()
    longest = max((len(w_) for w_ in words), default=0)
    scale = 1.0
    while scale > 0.5:
        size = pt * scale
        per_line = box[2] / EMU_PER_PT / (size * 0.52)
        if len(text) <= _capacity(box, size, n) and longest <= per_line:
            break
        scale -= 0.05
    if scale >= 0.999:
        return None
    for el in sp.iter():
        if el.tag in (f"{A}rPr", f"{A}defRPr", f"{A}endParaRPr") and el.get("sz"):
            el.set("sz", str(max(800, int(int(el.get("sz")) * scale))))
    return scale


def _remove(tree, sid: str) -> bool:
    for parent in tree.iter():
        for child in list(parent):
            c = child.find(f"{P}nvSpPr/{P}cNvPr") if child.tag == f"{P}sp" else \
                child.find(f"{P}nvGrpSpPr/{P}cNvPr") if child.tag == f"{P}grpSp" else \
                child.find(f"{P}nvPicPr/{P}cNvPr") if child.tag == f"{P}pic" else None
            if c is not None and c.get("id") == sid:
                parent.remove(child)
                return True
    return False


def build(template: Path, spec: dict, out: Path) -> list[str]:
    """Returns warnings."""
    pkg = Package(template)
    w, h = _slide_size(pkg)
    originals = pkg.slide_names()
    warnings = []

    # remove old slides (and any notes slides) from every index
    rels_name = "ppt/_rels/presentation.xml.rels"
    rels = pkg.text(rels_name)
    rels = re.sub(r'<Relationship[^>]*Type="%s"[^>]*/>' % re.escape(SLIDE_TYPE), "", rels)
    ct = pkg.text("[Content_Types].xml")
    ct = re.sub(r'<Override[^>]*PartName="/ppt/(slides|notesSlides)/[^"]+"[^>]*/>', "", ct)
    for n in list(pkg.parts):
        if re.match(r"ppt/(slides|notesSlides)/(_rels/)?(slide|notesSlide)\d+\.xml(\.rels)?$", n):
            del pkg.parts[n]

    sld_ids, notes = [], []
    for k, s in enumerate(spec.get("slides", []), 1):
        src_idx = int(s["from"])
        if not 1 <= src_idx <= len(originals):
            raise SystemExit(f"Slide {k}: 'from' {src_idx} is outside 1..{len(originals)}")
        src = originals[src_idx - 1]
        src_pkg = Package(template)
        root, root_tag = _parse(src_pkg.parts[src])
        tree = root.find(f"{P}cSld/{P}spTree")
        for sid in s.get("hide", []):
            if not _remove(tree, str(sid)):
                warnings.append(f"slide {k}: hide id {sid} not found")
        texts = {str(kk): v for kk, v in (s.get("texts") or {}).items()}
        seen = set()
        for sp, _ in _walk(tree):
            sid = _shape_id(sp)
            if sid in texts:
                _set_text(sp, texts[sid])
                seen.add(sid)
            elif "\n".join(_paragraphs(sp)).strip():
                was = " ".join(_paragraphs(sp)).strip()[:40]
                _set_text(sp, "")
                warnings.append(f"slide {k} (from {src_idx}): shape {sid} wasn't mapped, so it was blanked "
                                f"(was \"{was}\"). Map it, blank it with \"\", or hide it.")
        for sid in texts:
            if sid not in seen:
                warnings.append(f"slide {k}: text given for shape {sid}, which isn't on template slide {src_idx}")
        if spec.get("autofit", True):
            for sp, box in _walk(tree):
                if _shape_id(sp) in texts:
                    shrunk = _fit(sp, box)
                    if shrunk:
                        warnings.append(f"slide {k}: shape {_shape_id(sp)} text shrunk to {shrunk:.0%} of "
                                        "the template size to fit; consider shorter text")
        for t in text_shapes(root, w, h):
            cap = t.get("capacity_chars")
            if cap and len(t["text"]) > cap * 1.15:
                warnings.append(f"slide {k}: shape {t['id']} may overflow ({len(t['text'])} chars, "
                                f"room for about {cap}); shorten it or pick a slide with a bigger box")
        name = f"ppt/slides/slide{k}.xml"
        pkg.parts[name] = _serialise(root, root_tag)
        src_rels = src.replace("slides/", "slides/_rels/") + ".rels"
        if src_rels in src_pkg.parts:
            r = src_pkg.text(src_rels)
            r = re.sub(r'<Relationship[^>]*Type="%s"[^>]*/>' % re.escape(NOTES_TYPE), "", r)
            pkg.parts[f"ppt/slides/_rels/slide{k}.xml.rels"] = r.encode("utf-8")
        rid = f"rIdTri{k}"
        rels = rels.replace("</Relationships>",
                            f'<Relationship Id="{rid}" Type="{SLIDE_TYPE}" Target="slides/slide{k}.xml"/></Relationships>')
        ct = ct.replace("</Types>", f'<Override PartName="/ppt/slides/slide{k}.xml" ContentType="{SLIDE_CT}"/></Types>')
        sld_ids.append(f'<p:sldId id="{255 + k}" r:id="{rid}"/>')
        if s.get("notes"):
            notes.append(f"## Slide {k}\n\n{s['notes'].strip()}\n")

    pres = pkg.text("ppt/presentation.xml")
    pres = re.sub(r"<p:sldIdLst>.*?</p:sldIdLst>|<p:sldIdLst/>",
                  "<p:sldIdLst>" + "".join(sld_ids) + "</p:sldIdLst>", pres, flags=re.S)
    pkg.parts["ppt/presentation.xml"] = pres.encode("utf-8")
    pkg.parts[rels_name] = rels.encode("utf-8")
    pkg.parts["[Content_Types].xml"] = ct.encode("utf-8")
    # app.xml carries a slide count and titles; drop stale titles rather than mislead
    pkg.save(out)
    if notes:
        (out.parent / "speaker-notes.md").write_text("# Speaker notes\n\n" + "\n".join(notes))
    return warnings


# ----------------------------------------------------------------- check

def check(out: Path, template: Path | None, spec: dict | None = None) -> dict:
    pkg = Package(out)
    w, h = _slide_size(pkg)
    names = pkg.slide_names()
    tmpl_texts = set()
    if template:
        tp = Package(template)
        for n in tp.slide_names():
            r, _ = _parse(tp.parts[n])
            for t in text_shapes(r, w, h):
                for line in t["text"].split("\n"):
                    line = line.strip()
                    if len(line) >= 8 and not re.fullmatch(r"[\d\s$%+.,:/-]+", line):
                        tmpl_texts.add(line.lower())
    intended = set()
    for s in (spec or {}).get("slides", []):
        for v in (s.get("texts") or {}).values():
            for line in (v if isinstance(v, list) else str(v).split("\n")):
                intended.add(str(line).strip().lower())
    tmpl_texts -= intended
    leftovers, lorem, overflow = [], [], []
    for i, n in enumerate(names, 1):
        root, _ = _parse(pkg.parts[n])
        for t in text_shapes(root, w, h):
            for line in t["text"].split("\n"):
                if line.strip().lower() in tmpl_texts:
                    leftovers.append(f"slide {i}, shape {t['id']}: \"{line.strip()[:50]}\"")
            if LOREM.search(t["text"]):
                lorem.append(f"slide {i}, shape {t['id']}")
            cap = t.get("capacity_chars")
            if cap and len(t["text"]) > cap * 1.3:
                overflow.append(f"slide {i}, shape {t['id']}: {len(t['text'])} chars, room for about {cap}")
    return {"slides": len(names), "leftover_template_text": leftovers, "lorem_ipsum": lorem,
            "likely_overflow": overflow}


# ---------------------------------------------------------------- render

def render(pptx: Path) -> str:
    """PDF preview via LibreOffice, if installed. Claude can open the PDF to look at the slides."""
    import shutil, subprocess
    soffice = shutil.which("soffice") or shutil.which("libreoffice") or next(
        (c for c in ("/Applications/LibreOffice.app/Contents/MacOS/soffice",) if Path(c).exists()), None)
    if not soffice:
        return ("LibreOffice isn't installed, so no preview. Install it with `brew install --cask libreoffice` "
                "to get PDF previews; until then rely on the build warnings.")
    out = subprocess.run([soffice, "--headless", "--convert-to", "pdf", "--outdir", str(pptx.parent),
                          str(pptx)], capture_output=True, text=True, timeout=180)
    pdf = pptx.with_suffix(".pdf")
    return f"Preview written to {pdf}" if pdf.exists() else f"Render failed: {out.stderr[-500:]}"


# ------------------------------------------------------------------- cli

def main(argv: list[str]) -> None:
    if len(argv) < 2 or argv[0] not in {"inspect", "build", "check", "render"}:
        sys.exit(__doc__)
    cmd = argv[0]
    if cmd == "inspect":
        info = inspect(Path(argv[1]))
        print(json.dumps(info, indent=1) if "--json" in argv else catalog_markdown(info))
    elif cmd == "build":
        if len(argv) < 4:
            sys.exit("usage: build TEMPLATE.pptx SPEC.json OUT.pptx")
        warnings = build(Path(argv[1]), json.loads(Path(argv[2]).read_text()), Path(argv[3]))
        report = check(Path(argv[3]), Path(argv[1]), json.loads(Path(argv[2]).read_text()))
        print(f"Built {argv[3]} with {report['slides']} slides.")
        for wn in warnings:
            print("warning:", wn)
        for key in ("leftover_template_text", "lorem_ipsum", "likely_overflow"):
            for item in report[key]:
                print(f"{key.replace('_', ' ')}: {item}")
    elif cmd == "render":
        print(render(Path(argv[1])))
    else:
        spec = json.loads(Path(argv[3]).read_text()) if len(argv) > 3 else None
        print(json.dumps(check(Path(argv[1]), Path(argv[2]) if len(argv) > 2 else None, spec), indent=1))


if __name__ == "__main__":
    main(sys.argv[1:])
