"""His plan, easy to open anywhere: the workout plan and the eating plan as
PDFs at the top of his Fitness folder (iCloud, so the Files app on his phone
has them), next to his body scans.

Each PDF is rebuilt from the plan document he and Jarvis edit
(Training/program.md, Nutrition/eating-plan.md) plus live numbers: where he
is against his goal, this week's sessions and his working weights, his
targets by kind of day. Rebuilt nightly and whenever he asks, rewritten only
when something in it changed. 📄 Plan in 🏋 Train, or /plan, sends them on
Telegram with his latest body scan. Chrome (headless) prints them.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from markdown_it import MarkdownIt

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
SCANS = "Body Scans"
SCAN_TYPES = (".pdf", ".jpg", ".jpeg", ".png", ".heic")
DOCS = (  # (PDF title, source document in the Fitness folder, live section)
    ("Workout plan", "Training/program.md", "workout"),
    ("Eating plan", "Nutrition/eating-plan.md", "eating"),
)
DAY_KINDS = (("rest", "Rest day"), ("train", "Gym or interval day"), ("hard", "Long run or football day"))

CSS = """
@page { size: A5; margin: 12mm 11mm 13mm; }
* { box-sizing: border-box; }
body { font: 10.5pt/1.45 -apple-system, "Helvetica Neue", Helvetica, Arial, sans-serif; color: #1b1b1a; margin: 0; }
h1 { font-size: 19pt; margin: 0 0 2pt; letter-spacing: -0.2pt; }
.meta { color: #7a7974; font-size: 8.5pt; margin: 0 0 10pt; }
h2 { font-size: 12.5pt; margin: 14pt 0 5pt; padding-bottom: 3pt; border-bottom: 1.5pt solid #2a78d6;
     break-after: avoid; }
h3 { font-size: 11pt; margin: 10pt 0 4pt; break-after: avoid; }
p { margin: 4pt 0; }
ul, ol { margin: 4pt 0; padding-left: 15pt; }
li { margin: 1.5pt 0; }
strong { color: #000; }
table { width: 100%; border-collapse: collapse; margin: 5pt 0 7pt; font-size: 9.5pt; break-inside: avoid; }
th { text-align: left; font-size: 8.5pt; color: #52514e; border-bottom: 1pt solid #c3c2b7; padding: 3pt 4pt; }
td { border-bottom: 0.5pt solid #e1e0d9; padding: 3.5pt 4pt; vertical-align: top; }
th[style*="right"], td[style*="right"] { white-space: nowrap; }
tr:last-child td { border-bottom: 0; }
code { font: inherit; }
.live { background: #eef4fc; border-radius: 6pt; padding: 2pt 9pt 5pt; margin: 6pt 0 4pt; break-inside: avoid; }
.live h2 { border-bottom-color: #9cc0ec; margin-top: 7pt; }
"""

_md = MarkdownIt("commonmark", {"html": False, "typographer": False}).enable("table")


def _keep_number(self, tokens, idx, options, env):
    """Lists keep his numbers ("2. Bench ⟷ 3. Pull-up", then "4. ..."),
    so "Short on time: 1-4" still points at the right lifts."""
    t = tokens[idx]
    if t.info:
        t.attrSet("value", t.info)
    return self.renderToken(tokens, idx, options, env)


_md.add_render_rule("list_item_open", _keep_number)


# ---------------------------------------------------------------- live sections


def workout_live(coach, lean) -> str:
    """Where he is, this week's sessions and the weights he's lifting."""
    out = []
    p = lean.progress() if lean is not None and lean.active() else None
    if p:
        scan = lean.scans()[-1]
        out += ["## Where you are",
                f"- Body fat about **{p['bf']:g}%** now, target **{p['target_bf']:g}%** "
                f"(about {p['target_weight']:g} kg if you keep your muscle).",
                f"- **{p['remaining']:g} kg** of fat to go: {p['pct']:g}% of the way.",
                f"- Last scan {_day(scan['date'])}: {scan['weight_kg']:g} kg, {scan['body_fat_pct']:g}% body fat.", ""]
    if coach is not None and coach.profile():
        first, *days = coach.week_text(0).splitlines()
        out += ["## This week", f"{first}.", ""] + [f"- {d}" for d in days] + [""]
        lifts = _working_weights(coach)
        if lifts:
            out += ["## Your working weights", "| Lift | Weight | Next |", "|---|---:|---:|"]
            out += [f"| {name} | {load:g} kg | {reps} reps |" for name, load, reps in lifts] + [""]
    return "\n".join(out)


def _working_weights(coach) -> list[tuple[str, float, int]]:
    from .coach import LIB

    with coach.store._db() as c:
        rows = c.execute("select exercise, load, reps from coach_lifts where load is not null order by exercise").fetchall()
    return [(LIB[r["exercise"]].name if r["exercise"] in LIB else r["exercise"], r["load"], r["reps"]) for r in rows]


def eating_live(lean) -> str:
    """His targets by kind of day, from his latest scan and weigh-ins."""
    if lean is None or not lean.active():
        return ""
    rows = [(label, lean.targets(kind)) for kind, label in DAY_KINDS]
    rows = [(label, t) for label, t in rows if t]
    if not rows:
        return ""
    out = ["## Your numbers right now", "| Day | kcal | Protein | Carbs | Fat |", "|---|---:|---:|---:|---:|"]
    out += [f"| {label} | {t['kcal']:,} | {t['protein_g']} g | {t['carbs_g']} g | {t['fat_g']} g |" for label, t in rows]
    timing = next((t.get("timing") for _, t in rows if t.get("timing")), None)
    if timing:
        out += ["", f"Around training: {timing}."]
    out += ["", "From your latest scan and weigh-ins; they update as you lean out.", ""]
    return "\n".join(out)


def _day(iso: str) -> str:
    from datetime import date

    return f"{date.fromisoformat(iso):%-d %b %Y}"


# ---------------------------------------------------------------- the document


def compose(title: str, source: str, live: str, updated: str) -> str:
    """The PDF's markdown: title, when it last changed, the live numbers
    (shaded), then the plan document without its own title."""
    lines = source.strip().splitlines()
    if lines and lines[0].startswith("# "):
        lines = lines[1:]
    body = "\n".join(lines).strip()
    meta = f"Updated {updated} · change anything by texting Jarvis"
    return f"# {title}\n\n{meta}\n\n" + (f"<<live>>\n\n{live.strip()}\n\n<</live>>\n\n" if live.strip() else "") + body + "\n"


def to_html(title: str, md: str) -> str:
    html = _md.render(md)
    html = html.replace("<p>&lt;&lt;live&gt;&gt;</p>", '<div class="live">').replace("<p>&lt;&lt;/live&gt;&gt;</p>", "</div>")
    html = html.replace("</h1>\n<p>", '</h1>\n<p class="meta">', 1)
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{_esc(title)}</title>'
            f"<style>{CSS}</style></head><body>{html}</body></html>")


def _esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def print_pdf(html: str, out: Path, chrome: str = CHROME, timeout: int = 90) -> None:
    """HTML to PDF with headless Chrome, in a throwaway profile (so it never
    touches his own Chrome), then moved into place in one step (so iCloud
    never syncs half a file)."""
    if not Path(chrome).exists():
        raise RuntimeError("Google Chrome isn't installed on this Mac; it prints the PDFs")
    with tempfile.TemporaryDirectory(prefix="jarvis-plan-") as tmp:
        page, pdf = Path(tmp) / "page.html", Path(tmp) / "out.pdf"
        page.write_text(html, encoding="utf-8")
        subprocess.run(
            [chrome, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
             f"--user-data-dir={tmp}/profile", "--no-pdf-header-footer", "--print-to-pdf-no-header",
             f"--print-to-pdf={pdf}", page.as_uri()],
            capture_output=True, timeout=timeout, check=False)
        if not pdf.exists() or pdf.read_bytes()[:4] != b"%PDF":
            raise RuntimeError("Chrome didn't produce the PDF")
        part = out.with_name(out.name + ".part")
        shutil.copyfile(pdf, part)
        os.replace(part, out)


class PlanDocs:
    def __init__(self, folder: Path, store, clock, coach=None, lean=None, printer=None):
        self.folder = Path(folder)
        self.store, self.clock, self.coach, self.lean = store, clock, coach, lean
        self.printer = printer or print_pdf

    def build(self, force: bool = False) -> list[Path]:
        """Rebuild each PDF whose content changed; returns the ones there are."""
        done = self.store.get_setting("plan_docs") or {}
        out = []
        for title, rel, kind in DOCS:
            src = self.folder / rel
            if not src.exists():
                continue
            live = workout_live(self.coach, self.lean) if kind == "workout" else eating_live(self.lean)
            source = src.read_text(encoding="utf-8")
            digest = hashlib.sha256(f"{source}\0{live}\0{CSS}".encode()).hexdigest()[:16]
            pdf = self.folder / f"{title}.pdf"
            if force or not pdf.exists() or done.get(title) != digest:
                updated = f"{self.clock.today():%a %-d %b %Y}"
                self.printer(to_html(title, compose(title, source, live, updated)), pdf)
                done[title] = digest
                self.store.set_setting("plan_docs", done)
            out.append(pdf)
        return out

    def latest_scan(self) -> Path | None:
        """The newest body scan (files are named by date, so newest sorts last)."""
        folder = self.folder / SCANS
        if not folder.is_dir():
            return None
        scans = sorted((f for f in folder.iterdir() if f.suffix.lower() in SCAN_TYPES and not f.name.startswith(".")),
                       key=lambda f: (f.name, f.stat().st_mtime))
        return scans[-1] if scans else None

    def files(self) -> list[Path]:
        """What 📄 Plan sends: the two plans, then the latest scan."""
        scan = self.latest_scan()
        return self.build() + ([scan] if scan else [])
