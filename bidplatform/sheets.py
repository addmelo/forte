# Copyright (c) 2026 Alex Melo. Licensed only for Forte Builders LLC's internal use; see LICENSE.
"""Which plan files and pages matter to Forte (exterior work), from names, folders and the PDFs' own text.

Two steps, no AI:
1. Names and folders. Drawing sheets follow standard numbering (A-201, S-101, M-001...) and titles, and
   spec sections are numbered by division (04 = masonry, 07 = thermal and moisture protection).
2. What's inside. Each stored PDF is read once in the background: for drawings, the sheet number and
   title in each page's title block; for spec books, the "SECTION 04 2000" header or footer. That catches
   files with unhelpful names ("Bid Set.pdf") and points to the right pages inside big combined sets.
   Scanned PDFs with no text are marked so someone checks them by hand.

Groups, most important first: addenda, key for Forte, worth a look, not ours, check by hand.
"""
import logging
import re
import threading
import time
from dataclasses import dataclass
from datetime import timedelta

log = logging.getLogger("bidplatform.sheets")

GROUPS = [("addenda", "Addenda"), ("key", "Key for Forte"), ("look", "Worth a look"),
          ("check", "Check by hand"), ("not", "Not ours")]
GROUP_RANK = {g: i for i, (g, _) in enumerate(GROUPS)}
NEW_DAYS = 14

# kind -> (label, group). Order here is the order shown inside a group.
KINDS = {
    "elevations": ("Exterior elevations", "key"),
    "wall_sections": ("Wall sections", "key"),
    "building_sections": ("Building sections", "key"),
    "details": ("Exterior details", "key"),
    "roof_plan": ("Roof plan (parapets & walls)", "key"),
    "floor_plans": ("Floor plans", "key"),
    "spec_07": ("Specs: Div 07 thermal & moisture", "key"),
    "spec_04": ("Specs: Div 04 masonry", "key"),
    "cover": ("Cover & sheet index", "look"),
    "general": ("General notes & code", "look"),
    "site": ("Site plan", "look"),
    "schedules": ("Door & window schedules", "look"),
    "enlarged": ("Enlarged plans", "look"),
    "spec_general": ("Specs: Div 00-01 general", "look"),
    "spec_toc": ("Specs: table of contents", "look"),
    "spec_other": ("Specs: other divisions", "not"),
    "interior": ("Interior", "not"),
    "structural": ("Structural", "not"),
    "mep": ("Mechanical, plumbing, electrical", "not"),
    "fire": ("Fire protection & alarm", "not"),
    "civil": ("Civil & landscape", "not"),
    "other_trades": ("Other trades", "not"),
    "addenda": ("Addendum", "addenda"),
    "unknown": ("Not sorted", "check"),
}
KIND_ORDER = {k: i for i, k in enumerate(KINDS)}

# Title words -> kind, checked in order (first match wins). Lowercase.
TITLE_RULES = [
    ("interior", r"interior|finish plan|reflected ceiling|ceiling plan|furniture|casework|millwork|"
                 r"toilet|restroom|signage|equipment plan|finish schedule"),
    ("fire", r"fire protection|fire alarm|sprinkler|fire suppression"),
    ("mep", r"mechanical|hvac|plumbing|electrical|lighting|power plan|photometric|low voltage|telecom|"
            r"technology|security|audio ?visual"),
    ("structural", r"structural|foundation|framing plan|roof framing|footing|shear wall|steel"),
    ("civil", r"civil|grading|utility|erosion|storm|landscape|irrigation|planting|paving plan"),
    ("other_trades", r"food service|kitchen equipment|laundry"),
    ("wall_sections", r"wall section|skin section|typical wall|envelope section"),
    ("building_sections", r"building section|bldg\.? section"),
    ("elevations", r"elevation"),
    ("roof_plan", r"roof plan"),
    ("details", r"exterior detail|envelope detail|wall detail|parapet|flashing|window detail|storefront detail|"
                r"veneer|masonry detail|eifs|cladding|details"),
    ("cover", r"cover|title sheet|sheet index|drawing index|sheet list|index of drawings"),
    ("general", r"general notes|code (analysis|plan|review)|life safety|abbreviation|symbols|legend|egress"),
    ("site", r"site plan|architectural site"),
    ("schedules", r"door schedule|window schedule|opening schedule|storefront|window types|door types"),
    ("enlarged", r"enlarged"),
    ("floor_plans", r"floor plan|level \d+ plan|overall plan|\bplan\b"),
]
TITLE_RES = [(k, re.compile(p)) for k, p in TITLE_RULES]

# Sheet number: discipline letters, optional separator, number (A-201, A2.01, S101, FP-1, A-501A).
SHEET_RE = re.compile(r"^(?P<d>[A-Z]{1,3})[-. ]?(?P<n>\d{1,3}(?:\.\d{1,3})?)[A-Z]?$")
SHEET_IN_NAME = re.compile(r"(?<![A-Za-z0-9])(?P<d>[A-Za-z]{1,3})[-_. ]?(?P<n>\d{1,3}(?:\.\d{1,3})?)[A-Za-z]?(?![0-9])")
DISCIPLINE = {
    "A": "arch", "AS": "site", "AD": "interior", "G": "general", "GI": "general", "LS": "general", "CS": "cover",
    "S": "structural", "SD": "structural", "M": "mep", "MD": "mep", "P": "mep", "PD": "mep", "E": "mep",
    "ED": "mep", "EL": "mep", "T": "mep", "TC": "mep", "FP": "fire", "FA": "fire", "FS": "fire",
    "C": "civil", "L": "civil", "LA": "civil", "I": "interior", "ID": "interior", "Q": "other_trades",
    "K": "other_trades",
}
NOT_ARCH = {"structural": "structural", "mep": "mep", "fire": "fire", "civil": "civil",
            "interior": "interior", "other_trades": "other_trades"}
# US National CAD Standard: A-0 general, 1 plans, 2 elevations, 3 sections, 4 enlarged, 5 details, 6 schedules
ARCH_SERIES = {"0": "general", "1": "floor_plans", "2": "elevations", "3": "building_sections",
               "4": "enlarged", "5": "details", "6": "schedules", "7": "interior", "8": "interior", "9": "interior"}

# Spec sections: "SECTION 04 2000" / footer "04 2000 - 3" (MasterFormat 2004+), or the older five-digit
# "SECTION 04200" / "04200 - 14" (MasterFormat 1995). The first two digits are the division either way.
SPEC_SECTION = re.compile(r"\bSECTION\s+(\d{2})\s?(\d{2})\s?(\d{2})\b|\bSECTION\s+(\d{2})(\d{3})\b", re.I)
SPEC_FOOTER = re.compile(r"\b(\d{2}) ?(\d{2}) ?(\d{2}) ?[-–] ?\d{1,3}\b|\b(\d{2})(\d{3}) ?[-–] ?\d{1,3}\b")
SPEC_IN_NAME = re.compile(r"(?:^|[^0-9])(\d{2})[ _.-]?(\d{2})[ _.-]?(\d{2})(?:[^0-9]|$)")
DIV_IN_NAME = re.compile(r"\bdiv(?:ision)?[ _.-]*0?(\d{1,2})\b", re.I)


def spec_kind(division: int) -> str:
    return {4: "spec_04", 7: "spec_07", 0: "spec_general", 1: "spec_general"}.get(division, "spec_other")


def sheet_parts(sheet: str) -> tuple[str, str] | None:
    m = SHEET_RE.match(sheet.strip().upper())
    return (m["d"], m["n"]) if m and m["d"] in DISCIPLINE else None


def classify_sheet(sheet: str = "", title: str = "") -> str:
    """Kind of one drawing page from its sheet number and title."""
    parts = sheet_parts(sheet) if sheet else None
    disc = DISCIPLINE.get(parts[0]) if parts else None
    if disc in NOT_ARCH:
        return NOT_ARCH[disc]                 # S-201 "Framing elevations" is still structural
    t = " ".join((title or "").lower().split())
    for kind, rx in TITLE_RES:
        if rx.search(t):
            if kind == "floor_plans" and disc not in (None, "arch") and parts:
                continue
            return kind
    if disc == "site":
        return "site"
    if disc in ("general", "cover"):
        return "cover" if disc == "cover" else "general"
    if disc == "arch":
        head = parts[1].split(".")[0]
        return ARCH_SERIES.get(head[0], "unknown")     # A-201 / A2.01 -> 2 (elevations)
    return "unknown"


def classify_name(name: str, folder: str = "", category: str = "") -> str:
    """Kind of a whole file from its name, folder and category (before, or instead of, reading it)."""
    if category == "Addenda":
        return "addenda"
    stem = name.rsplit(".", 1)[0]
    text = f"{folder} {stem}".replace("_", " ").lower()
    is_spec = category == "Specs" or "spec" in text or "project manual" in text
    if is_spec:
        m = DIV_IN_NAME.search(text) or None
        if m:
            return spec_kind(int(m.group(1)))
        m = SPEC_IN_NAME.search(stem)
        if m and int(m.group(1)) <= 49:
            return spec_kind(int(m.group(1)))
        return "spec_general" if "project manual" in text or "spec" in stem.lower() else "unknown"
    for m in SHEET_IN_NAME.finditer(stem):
        sheet = f"{m['d'].upper()}-{m['n']}"
        if sheet_parts(sheet):
            kind = classify_sheet(sheet, text)
            if kind != "unknown":
                return kind
    kind = classify_sheet("", text)
    if kind != "unknown":
        return kind
    for word, k in (("structural", "structural"), ("mechanical", "mep"), ("electrical", "mep"),
                    ("plumbing", "mep"), ("mep", "mep"), ("civil", "civil"), ("landscape", "civil"),
                    ("interior", "interior"), ("architectural", "unknown")):
        if word in text:
            return k
    return "unknown"


# ---------- reading PDFs ----------

def _lines(page, clip=None):
    """Text lines on a page: (text, font size, bbox)."""
    out = []
    for blk in page.get_text("dict", clip=clip).get("blocks", []):
        for line in blk.get("lines", []):
            text = " ".join(s["text"] for s in line["spans"]).strip()
            if text:
                out.append((text, max(s["size"] for s in line["spans"]), line["bbox"]))
    return out


def _is_title(text: str) -> bool:
    letters = [c for c in text if c.isalpha()]
    return len(letters) >= 4 and sum(c.isupper() for c in letters) >= 0.7 * len(letters) and not text[:1].isdigit()


def sheet_index(page) -> dict[str, str]:
    """A cover sheet's drawing index: {sheet number: title}. Empty unless the page lists 8+ sheets.

    The title sits next to each sheet number; which side depends on how the sheet is drawn and rotated,
    so every side is tried and the side that gives the most title-like results wins."""
    words = page.get_text("words")
    hits = [w for w in words if sheet_parts(w[4])]
    if len(hits) < 8:
        return {}

    def run(h, axis):
        cx, cy = (h[0] + h[2]) / 2, (h[1] + h[3]) / 2
        if axis == "right":
            ws = sorted((w for w in words if abs((w[1] + w[3]) / 2 - cy) < 3 and h[2] < w[0] < h[2] + 450), key=lambda w: w[0])
        elif axis == "left":
            ws = sorted((w for w in words if abs((w[1] + w[3]) / 2 - cy) < 3 and h[0] - 450 < w[2] < h[0]), key=lambda w: -w[0])
        elif axis == "down":
            ws = sorted((w for w in words if abs((w[0] + w[2]) / 2 - cx) < 3 and h[3] < w[1] < h[3] + 450), key=lambda w: w[1])
        else:
            ws = sorted((w for w in words if abs((w[0] + w[2]) / 2 - cx) < 3 and h[1] - 450 < w[3] < h[1]), key=lambda w: -w[1])
        out = []
        for w in ws:
            if sheet_parts(w[4]) or (out and w[4].endswith(":")):
                break
            out.append(w[4])
        if axis == "left":
            out.reverse()
        return " ".join(out)[:80]

    best = {}
    for axis in ("right", "up", "down", "left"):
        got = {h[4].upper(): run(h, axis) for h in hits}
        got = {k: v for k, v in got.items() if _is_title(v)}
        if len(got) > len(best):
            best = got
    return best if len(best) >= 5 else {}


def read_page(page, index: dict | None = None) -> tuple[str, str, str]:
    """(sheet number, title, kind) for one page; ("", "", "") when there's no text at all."""
    import pymupdf
    # Text positions come in the page's unrotated coordinates, so the edge strips do too.
    c = page.cropbox
    r = pymupdf.Rect(0, 0, c.width, c.height)
    w, h = r.width, r.height
    is_drawing = max(w, h) >= 1000            # larger than 13.9 in: a drawing sheet, not a letter-size spec page
    lines = _lines(page)
    if not lines:
        return "", "", ""
    if not is_drawing:
        edge = [t for t, _, bb in lines if bb[1] < h * 0.12 or bb[3] > h * 0.88]
        text = " ".join(edge)
        if "table of contents" in " ".join(t for t, _, _ in lines[:12] + lines[-6:]).lower():
            return "", "", "spec_toc"
        m = SPEC_SECTION.search(text) or SPEC_FOOTER.search(text)
        if m:
            div, rest = (m.group(1), m.group(2) + m.group(3)) if m.group(1) else (m.group(4), m.group(5))
            if int(div) <= 49:
                return (f"{div} {rest}" if len(rest) == 4 else f"{div}{rest}"), "", spec_kind(int(div))
        return "", "", "unknown"
    # Title blocks sit on an edge (usually the right side or bottom); check all four so rotated sheets work.
    f = 0.2

    def on_edge(bb):
        return bb[0] > w * (1 - f) or bb[1] > h * (1 - f) or bb[2] < w * f or bb[3] < h * f
    edge = [ln for ln in lines if on_edge(ln[2])]
    candidates = [(size, text) for text, size, _ in edge if len(text) <= 9 and sheet_parts(text.replace(" ", ""))]
    sheet = max(candidates)[1].replace(" ", "").upper() if candidates else ""
    if index and sheet in index:
        title = index[sheet]
    else:
        # No index entry: the largest line on the sheet that names a kind of drawing (title block or view titles)
        titled = sorted(((size, text) for text, size, _ in lines
                         if len(text) <= 80 and any(rx.search(text.lower()) for _, rx in TITLE_RES)), reverse=True)
        title = " ".join(titled[0][1].split()) if titled else ""
    kind = classify_sheet(sheet, title)
    title = title.title() if title.isupper() else title
    return sheet, title, kind


def read_pdf(path) -> tuple[str, list]:
    """Read a PDF's pages. Returns (state, [[page, sheet, title, kind], ...])."""
    import pymupdf
    try:
        doc = pymupdf.open(str(path))
    except Exception:
        return "error", []
    try:
        if doc.needs_pass:
            return "error", []
        index: dict[str, str] = {}
        index_pages = set()
        for n, page in enumerate(list(doc)[:4], start=1):   # the drawing index is on the cover or next few
            try:
                found = sheet_index(page)
            except Exception:
                found = {}
            if found:
                index.update(found)
                index_pages.add(n)
        pages, with_text = [], 0
        for i, page in enumerate(doc, start=1):
            try:
                sheet, title, kind = read_page(page, index)
            except Exception:
                sheet, title, kind = "", "", "unknown"
            if i in index_pages:
                sheet, title, kind = "", "Cover & sheet index", "cover"
            # Spec books: pages with no section header (product data, a section's back pages) belong to the
            # section before them.
            if kind == "spec_toc" and i > 12:
                kind = "unknown"                   # a product sheet's own contents list, not the book's
            if kind in ("", "unknown") and pages and pages[-1][3].startswith("spec_") and pages[-1][3] != "spec_toc" and max(page.rect.width,
                                                                                        page.rect.height) < 1000:
                sheet, kind = pages[-1][1], pages[-1][3]
            if kind:
                with_text += 1
            pages.append([i, sheet, title, kind or "unknown"])
        if not pages:
            return "error", []
        return ("ok" if with_text else "no_text"), pages
    finally:
        doc.close()


def index_blob(sha: str) -> str:
    from .db import session_scope
    from .models import Blob
    from .storage import get_storage
    with session_scope() as db:
        b = db.get(Blob, sha)
        if b is None:
            return "gone"
        key, ctype = b.storage_key, b.content_type
    if ctype != "application/pdf" and not key.lower().endswith(".pdf"):
        state, pages = "not_pdf", []
    else:
        storage = get_storage()
        path = storage.local_path(key) if hasattr(storage, "local_path") else None
        state, pages = read_pdf(path) if path else ("error", [])
    with session_scope() as db:
        b = db.get(Blob, sha)
        if b is not None:
            b.read_state, b.page_index = state, pages
    return state


_lock = threading.Lock()
_thread: threading.Thread | None = None
status = {"pending": 0, "done": 0, "current": ""}


def pending() -> list[str]:
    from sqlalchemy import select
    from .db import session_scope
    from .models import Blob
    with session_scope() as db:
        return list(db.scalars(select(Blob.sha256).where(Blob.read_state.is_(None))
                               .order_by(Blob.stored_at.desc())).all())


def run_pending(limit: int | None = None) -> int:
    """Read every stored file not read yet. Returns how many were read."""
    if not _lock.acquire(blocking=False):
        return 0
    try:
        todo = pending()[:limit] if limit else pending()
        status.update(pending=len(todo), done=0)
        for sha in todo:
            status["current"] = sha
            try:
                index_blob(sha)
            except Exception:
                log.exception("Couldn't read %s", sha)
            status["done"] += 1
        status["current"] = ""
        return len(todo)
    finally:
        _lock.release()


def start_reader(every: int = 60):
    """Read new PDFs in the background (after downloads, uploads and files dropped on the PC)."""
    global _thread
    if _thread and _thread.is_alive():
        return
    try:
        import pymupdf  # noqa: F401
    except ImportError:
        log.warning("PyMuPDF isn't installed; files are sorted by name only. Restart the board to install it.")
        return

    def loop():
        time.sleep(20)
        while True:
            try:
                run_pending()
            except Exception:
                log.exception("Reading PDFs failed")
            time.sleep(every)
    _thread = threading.Thread(target=loop, name="pdf-reader", daemon=True)
    _thread.start()


# ---------- sorting a project's files ----------

@dataclass
class Entry:
    group: str
    kind: str
    label: str
    file: object                 # the File row to open
    first_page: int | None = None
    pages: str = ""              # "42-45"
    sheets: str = ""             # "A-201 to A-204"
    count: int = 0               # pages in this entry
    note: str = ""
    new: bool = False
    manual: str | None = None
    only: bool = False           # this GC posted it and no other GC did


def _ranges(pages: list) -> list[tuple[str, list]]:
    """Consecutive pages of the same kind -> [(kind, [pages...]), ...]."""
    out = []
    for p in pages:
        if out and out[-1][0] == p[3] and out[-1][1][-1][0] == p[0] - 1:
            out[-1][1].append(p)
        else:
            out.append((p[3], [p]))
    return out


def entries_for(f, stored, now) -> list[Entry]:
    """How one file shows up in the sorted list: one entry, or several for a combined set's sections."""
    from .models import aware
    blob = stored.blob if stored is not None else None
    new = f.category == "Addenda" and f.first_seen is not None and aware(f.first_seen) >= now - timedelta(days=NEW_DAYS)
    target = stored or f
    if f.relevance in ("key", "not"):
        kind = classify_name(f.name, f.folder or "", f.category)
        label = KINDS[kind][0] if kind not in ("unknown", "addenda") else ("Marked important" if f.relevance == "key"
                                                                           else "Marked not ours")
        return [Entry(f.relevance, kind, label, target, new=new, manual=f.relevance,
                      note="marked by hand")]
    name_kind = classify_name(f.name, f.folder or "", f.category)
    pages = (blob.page_index or []) if blob is not None and blob.read_state == "ok" else []
    known = [p for p in pages if p[3] != "unknown"]
    if f.category == "Addenda":
        e = Entry("addenda", "addenda", "Addendum", target, new=new)
        hits = [p for p in known if KINDS[p[3]][1] == "key"]
        if hits:
            e.note = "changes " + ", ".join(sorted({KINDS[p[3]][0].lower() for p in hits},
                                                    key=lambda s: s))[:120]
            e.first_page = hits[0][0]
        return [e]
    if blob is not None and blob.read_state == "no_text":
        kind = name_kind
        note = "scanned: no text to read, check it by hand"
        group = KINDS[kind][1] if kind != "unknown" else "check"
        return [Entry(group, kind, KINDS[kind][0], target, note=note, count=len(blob.page_index or []))]
    if len(known) >= 2 or (known and len(pages) > 1):
        out = []
        for kind, run in _ranges(pages):
            if kind == "unknown":
                kind = name_kind if name_kind not in ("unknown",) else "unknown"
            group = KINDS[kind][1]
            first, last = run[0][0], run[-1][0]
            sheets = list(dict.fromkeys(p[1] for p in run if p[1]))   # unique, in page order
            out.append(Entry(group, kind, KINDS[kind][0], target, first_page=first,
                             pages=f"{first}" if first == last else f"{first}-{last}",
                             sheets=(sheets[0] if len(sheets) == 1 else f"{sheets[0]} to {sheets[-1]}") if sheets else "",
                             count=len(run)))
        return _merge_small(out)
    if known:
        kind = known[0][3]
        return [Entry(KINDS[kind][1], kind, KINDS[kind][0], target, sheets=known[0][1], count=len(pages))]
    group = KINDS[name_kind][1]
    note = "not read yet" if blob is not None and blob.read_state is None and (f.name.lower().endswith(".pdf")) else ""
    return [Entry(group, name_kind, KINDS[name_kind][0], target, note=note)]


def _merge_small(entries: list[Entry]) -> list[Entry]:
    """In a combined set, show each kind once: its page runs joined ("pages 4, 9, 20-21"), and 'not ours'
    kinds as a page count, so the list stays short."""
    merged: dict[str, Entry] = {}
    runs: dict[str, list[Entry]] = {}
    for e in entries:
        runs.setdefault(e.kind, []).append(e)
    for kind, es in runs.items():
        first = es[0]
        m = Entry(first.group, kind, first.label, first.file, first_page=first.first_page, count=sum(e.count for e in es))
        if first.group == "not":
            m.note = f"{m.count} page{'s' if m.count != 1 else ''}"
        else:
            m.pages = ", ".join(e.pages for e in es)
            sheets = [e.sheets for e in es if e.sheets]
            m.sheets = ", ".join(sheets) if len(sheets) <= 3 else f"{sheets[0]} ... {sheets[-1]}"
        merged[kind] = m
    return list(merged.values())


def sort_project(files, stored_by_print: dict, now) -> list[tuple[str, str, list[Entry]]]:
    """[(group, label, entries)] for a project's live files, one entry per distinct file (or section)."""
    seen, entries = set(), []
    for f in files:
        if f.deleted_at or f.category == "Bid" or f.fingerprint in seen:
            continue
        seen.add(f.fingerprint)
        twins = [x for x in files if x.fingerprint == f.fingerprint and not x.deleted_at]
        marked = next((x.relevance for x in twins if x.relevance), None)
        if marked and not f.relevance:
            f = next(x for x in twins if x.relevance)
        entries += entries_for(f, stored_by_print.get(f.fingerprint), now)
    out = []
    for g, label in GROUPS:
        es = sorted((e for e in entries if e.group == g),
                    key=lambda e: (not e.new, KIND_ORDER.get(e.kind, 99), e.sheets or "~", e.file.name.lower(),
                                   e.first_page or 0))
        if es:
            out.append((g, label, es))
    return out


def file_identity(f, stored_by_print: dict) -> str:
    """Same content = same identity: the stored copy's hash when downloaded, else name and size."""
    st = stored_by_print.get(f.fingerprint)
    return st.blob_sha256 if st is not None and st.blob_sha256 else f.fingerprint


def _sheets_of(files, stored_by_print) -> set:
    """Sheet numbers on the exterior-relevant pages (key or worth a look) of these files."""
    out = set()
    for f in files:
        st = stored_by_print.get(f.fingerprint)
        b = st.blob if st is not None else None
        if b is None or b.read_state != "ok":
            continue
        for page, sheet, _title, kind in b.page_index or []:
            if sheet and KINDS.get(kind, ("", "check"))[1] in ("key", "look"):
                out.add(sheet)
    return out


def sort_by_gc(files, stored_by_print: dict, now) -> list[dict]:
    """"What to look at" once per GC (plus one for files the team added), so each list shows only that GC's files.

    A file only one GC posted is flagged when other GCs posted plans too; so are sheets that appear in
    one GC's sets and not in any other GC's."""
    live = [f for f in files if not f.deleted_at and f.category != "Bid"]
    by_gc: dict = {}
    for f in live:
        key = f.invite.gc_id if f.invite is not None else None
        by_gc.setdefault(key, []).append(f)
    gc_ids = [k for k in by_gc if k is not None]
    posted: dict[str, set] = {}
    for k in gc_ids:
        for f in by_gc[k]:
            posted.setdefault(file_identity(f, stored_by_print), set()).add(k)
    compare = len(gc_ids) > 1
    sheets = {k: _sheets_of(by_gc[k], stored_by_print) for k in gc_ids} if compare else {}
    out = []
    for k, fs in by_gc.items():
        groups = sort_project(fs, stored_by_print, now)
        only = 0
        if compare and k is not None:
            for _g, _l, es in groups:
                for e in es:
                    if posted.get(file_identity(e.file, stored_by_print)) == {k}:
                        e.only = True
            only = len({file_identity(f, stored_by_print) for f in fs if posted.get(file_identity(f, stored_by_print)) == {k}})
        extra = []
        if compare and k is not None and sheets.get(k):
            others = set().union(*(sheets[o] for o in gc_ids if o != k and sheets.get(o)))
            if others:
                extra = sorted(sheets[k] - others)
        gc = next((f.invite.gc for f in fs if f.invite is not None and f.invite.gc is not None), None)
        out.append({"gc_id": k, "gc": gc, "name": gc.name if gc else ("Added by the team" if k is None else "Unknown GC"),
                    "groups": groups, "only": only, "only_sheets": extra,
                    "counts": {g: len(es) for g, _l, es in groups}})
    out.sort(key=lambda d: (d["gc_id"] is None, d["name"].lower()))
    return out
