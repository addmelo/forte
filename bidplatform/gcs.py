# Copyright (c) 2026 Alex Melo. Licensed only for Forte Builders LLC's internal use; see LICENSE.
"""General contractors: track record, contacts and notes.

How the board counts a GC's track record
- Invited:  every project the GC invited Forte to.
- Bid:      those Forte took to Submitted, Won or Lost.
- Won:      projects Forte won *through this GC* (Project.awarded_gc). A project with one GC is
            credited to it automatically; with several, someone picks the GC on the project page.
- Lost:     projects marked Lost that this GC invited Forte to (Forte's price went to every GC).
            A project won through another GC is neither a win nor a loss for this one.
- Win rate: (won + past wins) / (won + lost + past bids decided), where the past numbers are the
            history typed in on the GC page for work before the board existed.
"""
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import Company, Contact, Note, Project, aware, utcnow

BID_STAGES = {"submitted", "won", "lost"}


def gcs_of(p: Project) -> list[Company]:
    seen = {}
    for i in p.invites:
        if i.gc and i.gc.id not in seen:
            seen[i.gc.id] = i.gc
    return sorted(seen.values(), key=lambda c: c.name)


def credited_gc_id(p: Project) -> int | None:
    """Which GC a won project counts for."""
    if p.awarded_gc_id:
        return p.awarded_gc_id
    gcs = gcs_of(p)
    return gcs[0].id if len(gcs) == 1 else None


def set_stage(db: Session, p: Project, stage: str, log) -> bool:
    """Change a project's stage; returns True if it changed. log(text) records the history entry."""
    from .models import STAGE_LABELS
    if p.decision == stage:
        return False
    log(f"moved it to {STAGE_LABELS[stage]}")
    p.decision = stage
    p.stage_changed_at = utcnow()
    if stage == "won" and p.awarded_gc_id is None:
        gcs = gcs_of(p)
        if len(gcs) == 1:
            p.awarded_gc_id = gcs[0].id
    if stage != "won":
        p.awarded_gc_id = None
    return True


def stage_since(p: Project) -> datetime:
    """When the project entered its current stage (older rows: from history, else when it was created)."""
    if p.stage_changed_at:
        return aware(p.stage_changed_at)
    for a in p.activity:  # newest first
        if a.text.startswith("moved it to"):
            return aware(a.at)
    return aware(p.created_at)


@dataclass
class GCStats:
    company: Company
    projects: list[Project] = field(default_factory=list)
    open_now: int = 0
    bids: int = 0
    won: int = 0
    lost: int = 0
    won_unassigned: int = 0       # won with several GCs and nobody picked which
    last_invite: datetime | None = None
    contacts: int = 0

    @property
    def decided(self) -> int:
        return self.won + self.lost + (self.company.past_bids or 0)

    @property
    def wins_total(self) -> int:
        return self.won + (self.company.past_wins or 0)

    @property
    def win_rate(self) -> float | None:
        return self.wins_total / self.decided if self.decided else None


def stats(db: Session, now: datetime, company_ids: list[int] | None = None, visible=None) -> dict[int, GCStats]:
    """visible(project) -> bool limits the counts to projects the viewer can see (estimators)."""
    from .scoring import score_project
    q = select(Company)
    if company_ids is not None:
        q = q.where(Company.id.in_(company_ids))
    out = {c.id: GCStats(company=c, contacts=sum(1 for x in c.contacts if x.active)) for c in db.scalars(q).all()}
    projects = db.scalars(select(Project)).all()
    for p in projects:
        if visible is not None and not visible(p):
            continue
        ids = {i.gc_id for i in p.invites if i.gc_id in out}
        if not ids:
            continue
        biddable = p.decision not in ("won", "lost", "no_bid") and score_project(p, now).biddable
        credited = credited_gc_id(p) if p.decision == "won" else None
        for gid in ids:
            s = out[gid]
            s.projects.append(p)
            first = min(aware(i.first_seen) for i in p.invites if i.gc_id == gid)
            s.last_invite = max(filter(None, (s.last_invite, first)))
            if biddable:
                s.open_now += 1
            if p.decision in BID_STAGES:
                s.bids += 1
            if p.decision == "lost":
                s.lost += 1
            elif p.decision == "won":
                if credited == gid:
                    s.won += 1
                elif credited is None:
                    s.won_unassigned += 1
    return out


def add_note(db: Session, company_id: int, text: str, user_id: int | None, contact_id: int | None = None) -> Note:
    n = Note(company_id=company_id, contact_id=contact_id, user_id=user_id, text=text.strip()[:5000])
    db.add(n)
    return n


def notes_for(db: Session, company_id: int, contact_id: int | None = None) -> list[Note]:
    q = select(Note).where(Note.company_id == company_id).order_by(Note.at.desc(), Note.id.desc())
    q = q.where(Note.contact_id == contact_id) if contact_id else q.where(Note.contact_id.is_(None))
    return db.scalars(q).all()


def contact_projects(c: Contact) -> list[Project]:
    seen = {}
    for i in c.invites:
        seen.setdefault(i.project_id, i.project)
    return list(seen.values())
