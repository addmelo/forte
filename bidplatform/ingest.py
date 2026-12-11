# Copyright (c) 2026 Alex Melo. Licensed only for Forte Builders LLC's internal use; see LICENSE.
"""Bring invites and files from a source into the database. Safe to run repeatedly."""
import os
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .db import session_scope
from .models import Blob, Company, Contact, File, Invite, Project, SyncRun, utcnow
from .normalize import file_category, folder_name, project_name, safe_filename, trade_group
from .sources.base import FileRecord, InviteRecord
from .storage import get_storage, key_for, spool


def _company(db: Session, name: str | None, cache: dict) -> Company | None:
    if not name:
        return None
    if name not in cache:
        c = db.scalar(select(Company).where(Company.name == name))
        if c is None:
            c = Company(name=name)
            db.add(c)
            db.flush()
        cache[name] = c
    return cache[name]


def _contact(db: Session, gc: Company, rec: InviteRecord) -> Contact:
    """The person who sent an invite: matched by email, else by name, within the GC. Never overwrites
    what someone typed by hand; only fills blanks."""
    q = select(Contact).where(Contact.company_id == gc.id)
    c = None
    if rec.contact_email:
        c = db.scalar(q.where(func.lower(Contact.email) == rec.contact_email.lower()))
    if c is None and rec.contact_name:
        c = db.scalar(q.where(func.lower(Contact.name) == rec.contact_name.lower()))
    if c is None:
        c = Contact(company=gc, name=rec.contact_name or rec.contact_email, source="invite",
                    email="", phone="", role="")
        db.add(c)
    c.email = c.email or (rec.contact_email or "")
    c.phone = c.phone or (rec.contact_phone or "")
    c.role = c.role or (rec.contact_title or "")
    db.flush()
    return c


def _project(db: Session, rec: InviteRecord, cache: dict) -> Project:
    name = project_name(rec.invite_name)
    p = cache.get(name) or db.scalar(select(Project).where(Project.name == name))
    if p is None:
        p = Project(name=name)
        db.add(p)
        db.flush()
    cache[name] = p
    p.city = p.city or rec.city
    p.state = p.state or rec.state
    if rec.size_sf and (not p.size_sf or rec.size_sf > p.size_sf):
        p.size_sf = rec.size_sf
    return p


def upsert_invites(db: Session, source_name: str, records, run: SyncRun, now: datetime):
    gcs, projects = {}, {}
    for rec in records:
        with db.no_autoflush:
            _upsert_one(db, source_name, rec, run, now, gcs, projects)


def _upsert_one(db, source_name, rec: InviteRecord, run: SyncRun, now, gcs, projects):
    project = _project(db, rec, projects)
    gc = _company(db, rec.gc_name, gcs)   # resolve before a half-filled invite is pending
    contact = _contact(db, gc, rec) if gc is not None and (rec.contact_name or rec.contact_email) else None
    inv = db.scalar(select(Invite).where(Invite.source == source_name,
                                         Invite.source_id == rec.source_id))
    if inv is None:
        inv = Invite(source=source_name, source_id=rec.source_id, first_seen=now)
        db.add(inv)
        run.invites_new += 1
    else:
        run.invites_updated += 1
    inv.project = project
    inv.gc = gc
    if contact is not None:
        inv.contact = contact
    inv.invite_name = rec.invite_name.strip()
    inv.trade = rec.trade
    inv.trade_group = trade_group(rec.trade)
    inv.due_at = rec.due_at
    inv.request_type = rec.request_type
    inv.nda_required = rec.nda_required
    inv.closed_by_gc = rec.closed_by_gc
    inv.url = rec.url
    inv.raw = rec.raw
    inv.last_seen = now
    db.flush()
    if rec.files is not None:
        _upsert_files(db, source_name, inv, rec.files, run, now)


def _upsert_files(db, source_name, inv: Invite, files: list[FileRecord], run: SyncRun, now):
    for fr in files:
        f = db.scalar(select(File).where(File.source == source_name, File.invite_id == inv.id,
                                         File.source_file_id == fr.source_file_id))
        if f is None:
            f = File(source=source_name, source_file_id=fr.source_file_id, invite=inv,
                     project=inv.project, first_seen=now)
            db.add(f)
            run.files_new += 1
        f.name, f.folder, f.size = fr.name, fr.folder, fr.size
        f.modified_at, f.download_ref = fr.modified_at, fr.download_ref
        f.category = file_category(fr.name, fr.folder)


def readable_key(project: Project, category: str, filename: str) -> str:
    """Where a file lands in the Projects folder: <project>/Drawings/..., <project>/Bid/..."""
    sub = {"Drawings": "Drawings", "Bid": "Bid"}.get(category, f"Drawings/{category}")
    return f"{folder_name(project.name)}/{sub}/{safe_filename(filename)}"


def store_blob(db: Session, stream, content_type="application/pdf", key_hint: str | None = None) -> Blob:
    """Hash and store content once; return the (possibly existing) blob.
    key_hint puts the file at a readable path; otherwise it is stored by hash."""
    path, sha, size = spool(stream)
    try:
        blob = db.get(Blob, sha)
        if blob is None:
            storage = get_storage()
            key = key_hint or key_for(sha)
            if key_hint:  # never overwrite a different file with the same name
                stem, dot, ext = key_hint.rpartition(".")
                n = 2
                while storage.exists(key):
                    key = f"{stem} ({n}).{ext}" if dot else f"{key_hint} ({n})"
                    n += 1
            storage.put(key, path, content_type)
            blob = Blob(sha256=sha, size=size, storage_key=key, content_type=content_type)
            db.add(blob)
            db.flush()
        return blob
    finally:
        os.unlink(path)


def add_upload(db: Session, project: Project, filename: str, stream, category: str,
               content_type: str = "application/pdf") -> File:
    blob = store_blob(db, stream, content_type, readable_key(project, category, filename))
    f = File(project=project, source="upload", name=filename, size=blob.size,
             category=category, blob=blob, modified_at=utcnow())
    db.add(f)
    db.flush()
    return f


def download_missing(db: Session, source, project_ids: list[int], run: SyncRun):
    """Fetch files not stored yet. A file whose name and size match one already stored on the same
    project (the same set posted by another GC) reuses that copy instead of downloading again."""
    files = db.scalars(select(File).where(File.project_id.in_(project_ids),
                                          File.blob_sha256.is_(None),
                                          File.source == source.name)).all()
    for f in files:
        twin = db.scalar(select(File).where(File.project_id == f.project_id,
                                            File.blob_sha256.is_not(None),
                                            File.name == f.name, File.size == f.size))
        if twin:
            f.blob_sha256 = twin.blob_sha256
            continue
        fr = FileRecord(source_file_id=f.source_file_id, name=f.name, size=f.size,
                        download_ref=f.download_ref)
        f.blob = store_blob(db, source.download(fr), key_hint=readable_key(f.project, f.category, f.name))
        run.files_stored += 1


def run_sync(source, download_for_tiers: tuple[str, ...] = (), now: datetime | None = None) -> SyncRun:
    """One ingestion pass: upsert invites/files, then optionally store files for top-tier projects."""
    from .scoring import score_project
    now = now or utcnow()
    with session_scope() as db:
        run = SyncRun(source=source.name, started_at=now, invites_new=0, invites_updated=0,
                      files_new=0, files_stored=0)
        db.add(run)
        try:
            upsert_invites(db, source.name, source.fetch_invites(), run, now)
            if download_for_tiers:
                ids = [p.id for p in db.scalars(select(Project)).all()
                       if p.decision != "no_bid"
                       and (ps := score_project(p, now)).in_trades and ps.tier in download_for_tiers]
                download_missing(db, source, ids, run)
        except Exception as e:  # keep the log row; re-raise for the caller / scheduler
            run.error = f"{type(e).__name__}: {e}"
            run.finished_at = utcnow()
            db.commit()
            raise
        run.finished_at = utcnow()
        return run


def reclassify() -> int:
    """Re-sort every stored invite's trade package with the current trade settings (run at startup), so a
    settings change such as "Forte doesn't do roofing" applies to existing and hand-added invites too."""
    changed = 0
    with session_scope() as db:
        for inv in db.scalars(select(Invite)).all():
            group = trade_group(inv.trade)
            if group != inv.trade_group:
                inv.trade_group = group
                changed += 1
    return changed
