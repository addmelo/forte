# Copyright (c) 2026 Alex Melo. Licensed only for Forte Builders LLC's internal use; see LICENSE.
"""Proposals: Forte's estimate and bid to a GC, built on the board and printed as a branded PDF.

The estimate (rebuilt 2026-10-22, simpler than the old Google Sheet):
- each line: net quantity, waste % (default 10%, charged to the GC, Forte practice), material $/unit (before
  tax) and labor $/unit. Billed quantity = net + waste, rounded up; material and labor cost use it.
- sales tax % applies to material.
- markup %: one for everything, or separate labor and material % when filled in.
- equipment (scaffold, lifts...) and job costs (mobilization, supervision, per diem, dumpster, permits) are
  cost x quantity, marked up at the general markup %.
- contingency, insurance and bond are % of the marked-up subtotal.
- the total can be rounded up (to $10, $100...). By default equipment, job costs, add-ons and rounding are
  spread across the scope lines in proportion, so the GC sees only scope lines; or shown as one
  "General conditions" line.
Costs, markups and margins show in the editor only, never on the GC's copy.
"""
import base64
import json
import math
import re
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from sqlalchemy import func, select

from .models import Proposal, ProposalDefaults, ProposalLine, aware, utcnow
from .takeoff_files import version_key

UNITS = ["SF", "LF", "EA", "SQ", "CY", "LS"]
EXTRA_UNITS = ["week", "day", "month", "each", "trip", "LS"]
ESTIMATE_FIELDS = ("tax_pct", "markup_pct", "labor_markup_pct", "material_markup_pct", "contingency_pct",
                   "insurance_pct", "bond_pct", "round_to")

DEFAULT_TERMS = """Pricing is valid for the number of days shown above from the proposal date.
Based on the plans, specifications and addenda listed above. Changes to the documents may change the price.
Work added or changed after award is priced and approved in writing (change order) before it is done.
Progress billing monthly for work completed; payment terms and retainage per the subcontract agreement.
Schedule and lead times are confirmed at award.
Forte Builders carries general liability and workers' compensation insurance; certificates on request."""

DEFAULT_ACCEPTANCE = ("Signing below accepts this proposal as written, including its inclusions, exclusions and "
                      "clarifications, and authorizes Forte Builders LLC to proceed.")

# Offered, never applied automatically: Forte has no standard list (2026-10-22). Edit, keep or drop.
STARTER_EXCLUSIONS = [
    "Payment and performance bonds",
    "Building permits, fees and special inspections",
    "Third-party testing and inspection",
    "Winter conditions: temporary heat, enclosures and heated materials",
    "Engineering or stamped design (delegated design) unless listed above",
    "Framing, sheathing and structural supports by others",
    "Roofing, roof flashings and roof drainage",
    "Sealants at windows, doors and work of other trades unless listed above",
    "Patching or repair of damage caused by other trades",
    "Overtime or premium-time work unless requested in writing",
]
STARTER_CLARIFICATIONS = [
    "Quantities include a 10% waste allowance.",
    "Work areas to be clear, accessible and ready for our work when we mobilize.",
    "One mobilization per phase; additional mobilizations billed separately.",
    "Colors and finishes from the manufacturer's standard range unless noted.",
]


COMPANY = "Forte Builders LLC"          # fixed: always printed as the company name
COMPANY_EMAIL = ""


def defaults(db) -> ProposalDefaults:
    d = db.scalar(select(ProposalDefaults).limit(1))
    if d is None:
        d = ProposalDefaults(terms=DEFAULT_TERMS, acceptance=DEFAULT_ACCEPTANCE, email=COMPANY_EMAIL)
        db.add(d)
        db.flush()
    d.company = COMPANY
    if d.starter_exclusions is None:
        d.starter_exclusions = "\n".join(STARTER_EXCLUSIONS)
    if d.starter_clarifications is None:
        d.starter_clarifications = "\n".join(STARTER_CLARIFICATIONS)
    return d


def lines_of(text: str | None) -> list[str]:
    return [x.strip() for x in (text or "").splitlines() if x.strip()]


def next_number(db, now) -> str:
    year = now.year
    used = db.scalars(select(Proposal.number).where(Proposal.number.like(f"FB-{year}-%"))).all()
    n = max((int(x.rsplit("-", 1)[1]) for x in used if x.rsplit("-", 1)[1].isdigit()), default=0) + 1
    return f"FB-{year}-{n:04d}"


def for_project(db, project, create: bool = False) -> Proposal | None:
    p = db.scalar(select(Proposal).where(Proposal.project_id == project.id))
    if p is None and create:
        from . import gcs
        d = defaults(db)
        p = Proposal(project_id=project.id, number=next_number(db, utcnow()),
                     **{f: getattr(d, f) for f in ESTIMATE_FIELDS})
        first = gcs.gcs_of(project)
        p.gc_id = first[0].id if first else None
        db.add(p)
        db.flush()
    return p


# ---------- the math ----------

def billed_quantity(qty: float | None, waste_pct: float | None) -> float | None:
    if qty is None:
        return None
    return math.ceil(qty * (1 + (waste_pct or 0) / 100) - 1e-9)      # whole units, rounded up


@dataclass
class LineCalc:
    line: ProposalLine
    billed_qty: float | None
    material: float = 0.0          # cost before tax
    tax: float = 0.0
    labor: float = 0.0
    cost: float | None = 0.0       # material + tax + labor (None for a lump sum with no costs)
    sell: float = 0.0              # cost with markup (or the lump sum)
    amount: float = 0.0            # what the GC sees for this line (after spreading)
    unit_price: float | None = None


@dataclass
class ExtraCalc:
    extra: "object"
    cost: float
    sell: float


@dataclass
class Estimate:
    lines: list
    extras: list
    material: float
    tax: float
    labor: float
    equipment: float
    job: float
    cost: float
    markup: float
    addons: dict                  # name -> $
    rounding: float
    total: float
    general_conditions: float     # shown as its own line when not spread
    margin: float                 # total - cost
    margin_pct: float | None
    complete: bool                # every priced line has costs


def pct(v) -> float:
    return (v or 0) / 100


def estimate(prop: Proposal) -> Estimate:
    tax, gm = pct(prop.tax_pct), pct(prop.markup_pct)
    lm = pct(prop.labor_markup_pct) if prop.labor_markup_pct is not None else gm
    mm = pct(prop.material_markup_pct) if prop.material_markup_pct is not None else gm
    lines = []
    complete = True
    for l in prop.lines:
        billed = billed_quantity(l.quantity, l.waste_pct)
        c = LineCalc(l, billed)
        q = billed or 0
        c.material = q * (l.material or 0)
        c.tax = c.material * tax
        c.labor = q * (l.labor or 0)
        has_cost = l.material is not None or l.labor is not None
        if l.lump_sum is not None:
            c.sell = l.lump_sum
            c.cost = (c.material + c.tax + c.labor) if has_cost else None
            if not has_cost:
                complete = False
        else:
            c.cost = c.material + c.tax + c.labor
            c.sell = (c.material + c.tax) * (1 + mm) + c.labor * (1 + lm)
        lines.append(c)
    extras = []
    for e in prop.extras:
        cost = (e.quantity or 0) * (e.rate or 0)
        extras.append(ExtraCalc(e, cost, cost * (1 + gm)))
    scope_sell = sum(c.sell for c in lines)
    extras_sell = sum(x.sell for x in extras)
    subtotal = scope_sell + extras_sell
    addons = {"Contingency": subtotal * pct(prop.contingency_pct), "Insurance": subtotal * pct(prop.insurance_pct),
              "Bond": subtotal * pct(prop.bond_pct)}
    before = subtotal + sum(addons.values())
    total = before
    if prop.round_to and before > 0:
        total = math.ceil(round(before, 2) / prop.round_to) * prop.round_to
    total = round(total, 2)
    rounding = total - before
    general = 0.0
    if prop.spread_extras and scope_sell > 0:
        factor = total / scope_sell
        for c in lines:
            c.amount = round(c.sell * factor, 2)
        if lines:                                   # pennies from rounding go on the biggest line
            big = max(lines, key=lambda c: c.amount)
            big.amount = round(big.amount + total - sum(c.amount for c in lines), 2)
    else:
        for c in lines:
            c.amount = round(c.sell, 2)
        general = round(total - sum(c.amount for c in lines), 2)
    for c in lines:
        if c.billed_qty and c.line.lump_sum is None:
            c.unit_price = c.amount / c.billed_qty
    material, tax_total, labor = (sum(c.material for c in lines), sum(c.tax for c in lines),
                                  sum(c.labor for c in lines))
    equipment = sum(x.cost for x in extras if x.extra.kind == "equipment")
    job = sum(x.cost for x in extras if x.extra.kind != "equipment")
    cost = sum(c.cost for c in lines if c.cost is not None) + equipment + job
    markup = subtotal - (sum(c.cost for c in lines if c.cost is not None) + equipment + job) \
        - sum(c.sell for c in lines if c.cost is None)
    margin = total - cost - sum(c.sell for c in lines if c.cost is None)
    return Estimate(lines, extras, material, tax_total, labor, equipment, job, cost, markup, addons,
                    rounding, total, general, margin, (margin / total * 100) if total else None, complete)


def real_addenda(value) -> str:
    """The addenda to print, or "" when there are none ("None", "none issued", "N/A" and blanks print nothing)."""
    v = " ".join(str(value or "").split())
    return "" if v.lower().strip(".") in ("", "none", "none issued", "no addenda", "n/a", "na", "-") else v


def lines_text(text: str) -> list[str]:
    return [" ".join(x.strip(" -•\t").split()) for x in (text or "").splitlines() if x.strip(" -•\t")]


# ---------- filling from the takeoff ----------

def takeoff_file(project) -> "object | None":
    """The newest takeoff hand-off file in the project's Bid\\Takeoff folder: "Proposal lines <date>.json"."""
    cands = [f for f in project.files if not f.deleted_at and f.blob_sha256 and f.category == "Bid"
             and re.match(r"(?i)proposal lines.*\.json$", f.name)]
    return max(cands, key=lambda f: (version_key(f.name), f.name, f.id)) if cands else None


def read_takeoff(f) -> dict:
    from .storage import get_storage
    path = get_storage().local_path(f.blob.storage_key)
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("lines", []), list):
        raise ValueError("That takeoff file isn't in the expected format.")
    return data


def fill_from_takeoff(db, prop: Proposal, data: dict) -> int:
    """Replace the measured quantities with the takeoff's; keep prices already entered for the same item.

    A row may carry its own final price ("lump_sum", shown as Overwrite): it replaces quantity x rate for that line."""
    old = {(l.section.lower(), l.description.lower()): l for l in prop.lines}
    keep_prices = {k: (l.labor, l.material, l.lump_sum) for k, l in old.items()}
    for l in list(prop.lines):
        db.delete(l)
    db.flush()
    n = 0
    for i, row in enumerate(data.get("lines", [])):
        section = str(row.get("section", "")).strip()[:120]
        desc = str(row.get("description", "")).strip()
        try:
            qty = float(row["quantity"]) if row.get("quantity") not in (None, "") else None
        except (TypeError, ValueError):
            qty = None
        unit = str(row.get("unit", "SF")).upper()[:10] or "SF"
        labor, material, lump = keep_prices.get((section.lower(), desc.lower()), (None, None, None))
        given = row.get("lump_sum", row.get("final_price"))
        if given not in (None, ""):
            try:
                lump = float(str(given).replace("$", "").replace(",", ""))
            except ValueError:
                pass
        db.add(ProposalLine(proposal_id=prop.id, position=i, section=section, description=desc, quantity=qty,
                            unit=unit, waste_pct=float(row.get("waste_pct", 10) if row.get("waste_pct") not in (None, "") else 10),
                            labor=labor, material=material, lump_sum=lump))
        n += 1
    for field in ("inclusions", "exclusions", "clarifications"):
        items = data.get(field)
        if items and not getattr(prop, field).strip():
            setattr(prop, field, "\n".join(str(x) for x in items))
    if data.get("plans_date") and not prop.plans_date:
        prop.plans_date = str(data["plans_date"])[:120]
    if real_addenda(data.get("addenda")) and not prop.addenda:
        prop.addenda = real_addenda(data["addenda"])[:300]
    return n


# ---------- printing ----------

def logo_data_uri() -> str:
    here = Path(__file__).parent / "web" / "static" / "brand"
    for name, mime in (("logo.svg", "image/svg+xml"), ("logo.png", "image/png")):
        p = here / name
        if p.exists():
            return f"data:{mime};base64," + base64.b64encode(p.read_bytes()).decode()
    return ""


def context(db, prop: Proposal, gc_id: int | None = None) -> dict:
    """Everything the printed proposal shows (nothing internal)."""
    from . import gcs
    from .models import Company, Contact
    d = defaults(db)
    project = prop.project
    gc = db.get(Company, gc_id) if gc_id else prop.gc
    contact = None
    if gc is not None:
        inv = next((i for i in project.invites if i.gc_id == gc.id and i.contact_id), None)
        contact = db.get(Contact, inv.contact_id) if inv else None
    est = estimate(prop)
    priced = est.lines
    sections: list[tuple[str, list]] = []
    for p in priced:
        if sections and sections[-1][0] == (p.line.section or ""):
            sections[-1][1].append(p)
        else:
            sections.append((p.line.section or "", [p]))
    issued = aware(prop.issued_at or utcnow())
    valid = prop.valid_days or d.valid_days
    due = min((aware(i.due_at) for i in project.invites if i.due_at and (gc is None or i.gc_id == gc.id)),
              default=None)
    return {"prop": prop, "project": project, "gc": gc, "contact": contact, "d": d, "sections": sections,
            "total": est.total, "general_conditions": est.general_conditions, "issued": issued, "valid_until": issued + timedelta(days=valid),
            "valid_days": valid, "bid_due": due, "logo": logo_data_uri(), "addenda": real_addenda(prop.addenda),
            "inclusions": lines_text(prop.inclusions), "exclusions": lines_text(prop.exclusions),
            "clarifications": lines_text(prop.clarifications), "alternates": lines_text(prop.alternates),
            "terms": lines_text(d.terms), "estimator": estimator_contact(project, d),
            "gcs": [c.name for c in gcs.gcs_of(project)]}


def estimator_contact(project, d) -> dict:
    """Who signs and answers questions: the project's estimator, with the company's details filling any blanks.
    No estimator assigned: the signer set in Settings > Proposals."""
    u = project.assignee
    if u is None:
        return {"name": d.signer_name, "title": d.signer_title, "phone": d.phone, "email": d.email}
    return {"name": u.name, "title": u.title or "", "phone": u.phone or d.phone, "email": u.email or d.email}


def html_to_pdf(html: str, footer: str = "") -> bytes:
    """Print HTML to a letter-size PDF with headless Chrome (Edge, then Playwright's Chromium, as fallbacks)."""
    from playwright.sync_api import sync_playwright
    from .config import get_settings
    first = get_settings().pdf_browser.strip().lower()
    last = None
    with sync_playwright() as p:
        for channel in [first] + [c for c in ("chrome", "msedge") if c != first] + [None]:
            try:
                browser = p.chromium.launch(channel=channel, headless=True) if channel else \
                    p.chromium.launch(headless=True)
            except Exception as e:
                last = e
                continue
            try:
                page = browser.new_page()
                page.set_content(html, wait_until="load")
                from html import escape
                foot = (f'<div style="width:100%;font-size:7pt;color:#5d6670;padding:0 0.6in;display:flex;'
                        f'justify-content:space-between;font-family:Segoe UI,Arial,sans-serif">'
                        f'<span>{escape(footer)}</span><span>Page <span class="pageNumber"></span> of '
                        f'<span class="totalPages"></span></span></div>')
                return page.pdf(format="A4", print_background=True, display_header_footer=True,
                                header_template="<div></div>", footer_template=foot,
                                margin={"top": "0.55in", "bottom": "0.7in", "left": "0.6in", "right": "0.6in"})
            finally:
                browser.close()
    raise RuntimeError(f"No browser available to print the PDF ({last}).")


def file_name(prop: Proposal, gc_name: str | None, internal: bool = False) -> str:
    rev = f" R{prop.revision}" if prop.revision > 1 else ""
    who = f" - {gc_name}" if gc_name else ""
    tag = " - INTERNAL" if internal else ""
    from .normalize import safe_filename
    return safe_filename(f"Proposal {prop.number}{rev}{who}{tag}.pdf")


def latest_check_packet(project):
    cands = [f for f in project.files if not f.deleted_at and f.blob_sha256 and f.category == "Bid"
             and re.match(r"(?i)internal check packet.*\.pdf$", f.name)]
    return max(cands, key=lambda f: (version_key(f.name), f.name, f.id)) if cands else None


def append_pdf(front: bytes, path) -> bytes:
    import pymupdf
    out = pymupdf.open(stream=front, filetype="pdf")
    with pymupdf.open(str(path)) as extra:
        out.insert_pdf(extra)
    data = out.tobytes(garbage=3, deflate=True)
    out.close()
    return data


def count(db) -> int:
    return db.scalar(select(func.count()).select_from(Proposal)) or 0
