# Copyright (c) 2026 Alex Melo. Licensed only for Forte Builders LLC's internal use; see LICENSE.
"""Free disk space by deleting plan files for old projects, keeping everything else.

What is deleted: stored plan files (drawings, specs, addenda, reports, other) of the chosen projects.
What stays: the project, its invites, stage, notes, history, GC links, the Bid folder (Forte's own
proposal files), and a record of every deleted file (name, folder, size, when), so a project's plans
can be downloaded again from BuildingConnected if it comes back.

A file's bytes are only removed from disk when no other project still uses them.
"""
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from .models import Activity, Blob, File, Project, aware, utcnow
from .storage import get_storage

KEEP_CATEGORIES = {"Bid"}          # Forte's own bid files are small and worth keeping
OLD_AFTER_DAYS = 60                # a New project this many days past its bid date was never picked up
DONE_STAGES = {"lost", "no_bid"}   # finished and not ours: safe to clear
PROTECTED = {"won", "takeoff", "pricing", "reviewing", "submitted"}   # won jobs and work in progress


def is_old(p: Project, due: datetime | None, now: datetime) -> bool:
    """Suggested for clearing: lost or no-bid, or still New long after its bid date.
    Won projects and anything being worked on are never suggested."""
    if p.decision in DONE_STAGES:
        return True
    return p.decision == "new" and due is not None and due < now - timedelta(days=OLD_AFTER_DAYS)


def last_bid_date(p: Project) -> datetime | None:
    dates = [aware(i.due_at) for i in p.invites if i.due_at]
    return max(dates) if dates else None


def deletable(f: File) -> bool:
    return f.blob_sha256 is not None and f.deleted_at is None and f.category not in KEEP_CATEGORIES


def overview(db, now: datetime | None = None) -> list[dict]:
    """Every project with stored files: size, dates and whether it looks safe to clear."""
    now = now or utcnow()
    blobs = {b.sha256: b.size or 0 for b in db.scalars(select(Blob)).all()}
    rows = []
    for p in db.scalars(select(Project)).all():
        plan = [f for f in p.files if deletable(f)]
        kept = [f for f in p.files if f.blob_sha256 and f.category in KEEP_CATEGORIES and not f.deleted_at]
        deleted = [f for f in p.files if f.deleted_at]
        if not plan and not deleted:
            continue
        due = last_bid_date(p)
        last = max((aware(a.at) for a in p.activity), default=aware(p.created_at))
        unique = {f.blob_sha256 for f in plan}
        old = is_old(p, due, now)
        rows.append({"p": p, "due": due, "last": last, "files": len(plan), "bytes": sum(blobs.get(s, 0) for s in unique),
                     "kept": len(kept), "deleted": len(deleted),
                     "deleted_at": max((aware(f.deleted_at) for f in deleted), default=None), "old": old})
    far = datetime.max.replace(tzinfo=timezone.utc)
    rows.sort(key=lambda r: (r["due"] or far, r["p"].name.lower()))
    return rows


def by_month(rows: list[dict]) -> list[tuple[str, list[dict]]]:
    groups: dict[str, list] = defaultdict(list)
    for r in rows:
        groups[r["due"].strftime("%B %Y") if r["due"] else "No bid date"].append(r)
    return list(groups.items())


def plan(db, project_ids: list[int]) -> dict:
    """What deleting these projects' plans would do, without doing it."""
    blobs = {b.sha256: b.size or 0 for b in db.scalars(select(Blob)).all()}
    files = [f for f in db.scalars(select(File).where(File.project_id.in_(project_ids))).all() if deletable(f)]
    shas = {f.blob_sha256 for f in files}
    # bytes also used by a project that isn't being cleared stay on disk
    shared = {f.blob_sha256 for f in db.scalars(select(File).where(File.blob_sha256.in_(shas),
                                                                   File.project_id.not_in(project_ids))).all()
              if f.deleted_at is None}
    protected = sorted(p.name for p in db.scalars(select(Project).where(Project.id.in_(project_ids))).all()
                       if p.decision in PROTECTED)
    return {"files": len(files), "bytes": sum(blobs.get(s, 0) for s in shas - shared),
            "projects": len({f.project_id for f in files}), "protected": protected}


def purge(db, project_ids: list[int], user_id: int | None) -> dict:
    """Delete the plan files of these projects. Returns counts and bytes freed."""
    storage = get_storage()
    now = utcnow()
    files = [f for f in db.scalars(select(File).where(File.project_id.in_(project_ids))).all() if deletable(f)]
    per_project: dict[int, list] = defaultdict(list)
    shas = set()
    for f in files:
        shas.add(f.blob_sha256)
        per_project[f.project_id].append(f.size or 0)
        f.blob_sha256 = None
        f.deleted_at = now
    db.flush()
    freed = 0
    for sha in shas:
        still_used = db.scalar(select(File.id).where(File.blob_sha256 == sha).limit(1))
        if still_used:
            continue
        blob = db.get(Blob, sha)
        if blob is not None:
            freed += storage.delete(blob.storage_key)
            db.delete(blob)
    for pid, sizes in per_project.items():
        db.add(Activity(project_id=pid, user_id=user_id,
                        text=f"deleted {len(sizes)} plan file{'s' if len(sizes) != 1 else ''} "
                             f"({sum(sizes) / 1e6:.0f} MB) to free space"))
    return {"files": len(files), "bytes": freed, "projects": len(per_project)}


def restore_records(db, project_id: int) -> int:
    """Clear the 'deleted' mark on a project's BuildingConnected files so they download again."""
    n = 0
    for f in db.scalars(select(File).where(File.project_id == project_id, File.deleted_at.is_not(None),
                                           File.source == "buildingconnected")).all():
        f.deleted_at = None
        n += 1
    return n
