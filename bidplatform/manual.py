# Copyright (c) 2026 Alex Melo. Licensed only for Forte Builders LLC's internal use; see LICENSE.
"""Projects and invites added by hand (a bid that came by email, phone or a GC's own portal).

Each trade package becomes one invite with source "manual", so it's scored, ranked and filed like any
other. Bid Board refreshes never touch these: they only update invites from their own source.
"""
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from .config import get_settings
from .ingest import _upsert_one
from .models import Company, Project, SyncRun, utcnow
from .normalize import project_name
from .sources.base import InviteRecord

SOURCE = "manual"
# Shown as tick boxes on the form; anything else can be typed in.
COMMON_TRADES = ["Masonry", "Stone Veneer", "EIFS", "Stucco", "Siding", "Metal Panels", "Waterproofing",
                 "Air Barrier", "Sheet Metal", "Cast Stone"]   # exterior only for now (2026-10-22)


@dataclass
class ManualInvite:
    project: str
    gc: str = ""
    trades: list[str] = field(default_factory=list)
    due: str = ""                 # from <input type="datetime-local">, in Forte's time zone
    city: str = ""
    state: str = ""
    size_sf: str = ""
    contact_name: str = ""
    contact_email: str = ""
    contact_phone: str = ""
    link: str = ""


def parse_trades(ticked: list[str], typed: str) -> list[str]:
    out = []
    for t in list(ticked) + typed.replace(";", ",").split(","):
        t = " ".join(t.split())
        if t and t.lower() not in {x.lower() for x in out}:
            out.append(t)
    return out


def parse_due(value: str) -> datetime | None:
    if not value.strip():
        return None
    local = datetime.fromisoformat(value.strip())
    return local.replace(tzinfo=ZoneInfo(get_settings().timezone)).astimezone(ZoneInfo("UTC"))


def problems(m: ManualInvite) -> list[str]:
    errs = []
    if not m.project.strip():
        errs.append("Give the project a name.")
    if not m.trades:
        errs.append("Pick or type at least one trade package.")
    try:
        parse_due(m.due)
    except ValueError:
        errs.append("The bid due date isn't a valid date and time.")
    if m.size_sf.strip() and not m.size_sf.replace(",", "").strip().isdigit():
        errs.append("Size should be a whole number of square feet.")
    if m.link.strip() and not m.link.strip().lower().startswith(("http://", "https://")):
        errs.append("The link should start with http:// or https://.")
    return errs


def existing_project(db, name: str) -> Project | None:
    canonical = project_name(name)
    return db.scalar(select(Project).where(func.lower(Project.name) == canonical.lower()))


def add(db, m: ManualInvite, added_by: str, project: Project | None = None) -> tuple[Project, int]:
    """Create the invites (and the project, if new). Returns the project and how many invites were added."""
    due = parse_due(m.due)
    size = int(m.size_sf.replace(",", "")) if m.size_sf.strip() else None
    name = project.name if project is not None else m.project
    run = SyncRun(source=SOURCE, started_at=utcnow(), invites_new=0, invites_updated=0, files_new=0)  # counters only; never saved
    gc = " ".join(m.gc.split())
    known = db.scalar(select(Company).where(func.lower(Company.name) == gc.lower())) if gc else None
    gc = known.name if known else gc                      # "stoutland" joins the existing "Stoutland", no duplicate GC
    gcs, projects = {}, ({project.name: project} if project is not None else {})
    for trade in m.trades:
        rec = InviteRecord(source_id=f"manual-{uuid.uuid4().hex[:16]}", invite_name=name, trade=trade,
                           gc_name=gc or None, due_at=due, city=m.city.strip() or None,
                           state=m.state.strip().upper()[:10] or None, size_sf=size,
                           url=m.link.strip() or None, raw={"added_by": added_by},
                           contact_name=m.contact_name.strip() or None,
                           contact_email=m.contact_email.strip().lower() or None,
                           contact_phone=m.contact_phone.strip() or None)
        with db.no_autoflush:
            _upsert_one(db, SOURCE, rec, run, utcnow(), gcs, projects)
    p = projects.get(project_name(name)) or projects.get(name) or existing_project(db, name)
    return p, len(m.trades)
