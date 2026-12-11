# Copyright (c) 2026 Alex Melo. Licensed only for Forte Builders LLC's internal use; see LICENSE.
"""Keep the board in step with the Projects folder on this PC.

Anything dropped into  Projects/<project>/Drawings  or  Projects/<project>/Bid  (or any subfolder)
shows up on that project's page. Changed files are re-read, deleted files drop off the list.

Only new or changed files are read (by size and modified time), so a scan of an unchanged
folder is just a directory listing. Files still being copied (modified in the last few seconds)
wait for the next scan.
"""
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import get_settings
from .db import session_scope
from .models import Activity, Blob, File, Project, CLOSED_STAGES
from .normalize import file_category, folder_name
from .storage import spool

log = logging.getLogger("bidplatform.folders")

SOURCE = "folder"
SETTLE_SECONDS = 10            # a file modified more recently than this may still be copying
IGNORE_NAMES = {"project_info.md", "desktop.ini", "thumbs.db", ".ds_store"}
IGNORE_SUFFIXES = (".part", ".tmp", ".crdownload", ".partial", ".download")
SUBFOLDERS = ("Drawings", "Bid")
CATEGORY_DIRS = {"specs": "Specs", "addenda": "Addenda", "reports": "Reports", "other": "Other", "bid": "Bid"}
CONTENT_TYPES = {".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                 ".gif": "image/gif", ".webp": "image/webp", ".xlsx": "application/vnd.openxmlformats-"
                 "officedocument.spreadsheetml.sheet", ".docx": "application/vnd.openxmlformats-"
                 "officedocument.wordprocessingml.document", ".dwg": "application/acad", ".zip": "application/zip"}

_lock = threading.Lock()
_thread: threading.Thread | None = None
last_scan: dict = {"at": None, "added": 0, "updated": 0, "removed": 0, "unmatched": [], "error": None}


def enabled() -> bool:
    return get_settings().storage_backend == "local"


def root() -> Path:
    return Path(get_settings().storage_dir).resolve()


def _ignored(name: str) -> bool:
    low = name.lower()
    return low.startswith((".", "~$")) or low in IGNORE_NAMES or low.endswith(IGNORE_SUFFIXES)


def category_for(parts: tuple[str, ...], name: str) -> str:
    """parts = subfolders inside the project folder, e.g. ("Drawings", "Specs")."""
    low = [p.lower() for p in parts]
    if low and low[0] == "bid":
        return "Bid"
    for p in low:
        if p in CATEGORY_DIRS:
            return CATEGORY_DIRS[p]
    return file_category(name, "/".join(parts))


def _mtime(ts: float) -> datetime:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc)


def _same_time(a: datetime | None, b: datetime) -> bool:
    if a is None:
        return False
    if a.tzinfo is None:
        a = a.replace(tzinfo=timezone.utc)
    return abs((a - b).total_seconds()) < 1


def project_folders(db: Session) -> dict[str, Project]:
    """Folder name (lowercase) -> project."""
    return {folder_name(p.name).lower(): p for p in db.scalars(select(Project)).all()}


def make_folders(db: Session, projects: list[Project]):
    """Give each open project that can still be bid a place to drop files: Projects/<name>/Drawings and /Bid."""
    from .models import utcnow
    from .scoring import score_project
    base, now = root(), utcnow()
    for p in projects:
        if p.decision in CLOSED_STAGES or not (p.decision != "new" or score_project(p, now).in_trades):
            continue
        for sub in SUBFOLDERS:
            (base / folder_name(p.name) / sub).mkdir(parents=True, exist_ok=True)


def scan(project_ids: list[int] | None = None) -> dict:
    """Bring files on disk into the database. project_ids limits the scan to those projects' folders.

    Three steps, so reading big plan sets never holds the database: (1) a quick look at what is
    recorded, (2) walk the folders and read new or changed files with no database open,
    (3) one short transaction to record the results."""
    if not enabled():
        return {"added": 0, "updated": 0, "removed": 0, "unmatched": []}
    with _lock:
        base, now = root(), time.time()
        # 1. What the database already knows
        with session_scope() as db:
            by_folder = {k: p.id for k, p in project_folders(db).items()
                         if project_ids is None or p.id in project_ids}
            upload_keys = set(db.scalars(select(Blob.storage_key).join(File, File.blob_sha256 == Blob.sha256)
                                         .where(File.source != SOURCE)).all())
            known = {f.download_ref: (f.project_id, f.size, f.modified_at)
                     for f in db.scalars(select(File).where(File.source == SOURCE)).all()}
        # 2. Walk the folders; read only new or changed files
        seen, todo, unmatched = set(), [], []
        if base.is_dir():
            for entry in sorted(os.scandir(base), key=lambda e: e.name.lower()):
                if not entry.is_dir() or _ignored(entry.name) or entry.name == "blobs":
                    continue
                pid = by_folder.get(entry.name.lower())
                if pid is None:
                    if project_ids is None:
                        unmatched.append(entry.name)
                    continue
                pdir = Path(entry.path)
                for dirpath, dirnames, filenames in os.walk(pdir):
                    dirnames[:] = [d for d in dirnames if not _ignored(d)]
                    parts = Path(dirpath).relative_to(pdir).parts
                    for name in filenames:
                        if _ignored(name):
                            continue
                        full = Path(dirpath) / name
                        rel = full.relative_to(base).as_posix()
                        seen.add(rel)
                        if rel in upload_keys:
                            continue
                        try:
                            st = full.stat()
                        except OSError:
                            continue
                        mtime = _mtime(st.st_mtime)
                        k = known.get(rel)
                        if k and k[0] == pid and k[1] == st.st_size and _same_time(k[2], mtime):
                            continue                       # unchanged
                        if now - st.st_mtime < SETTLE_SECONDS:
                            continue                       # still being copied; next scan
                        try:
                            with open(full, "rb") as fh:
                                tmp, sha, size = spool(fh)
                            os.unlink(tmp)
                        except OSError as e:
                            log.warning("Couldn't read %s: %s", full, e)
                            continue
                        todo.append((rel, pid, parts, name, mtime, sha, size, full.suffix.lower()))
        # 3. Record it
        with session_scope() as db:
            result = _record(db, base, todo, seen, set(by_folder.values()), project_ids is None)
            result["unmatched"] = unmatched
            if project_ids is None:
                make_folders(db, db.scalars(select(Project)).all())
                last_scan.update(at=datetime.now(timezone.utc), error=None, **result)
        return result


def _record(db: Session, base: Path, todo, seen, scope, whole) -> dict:
    result = {"added": 0, "updated": 0, "removed": 0}
    changes: dict[int, list[str]] = {}
    for rel, pid, parts, name, mtime, sha, size, suffix in todo:
        if db.get(Blob, sha) is None:
            db.add(Blob(sha256=sha, size=size, storage_key=rel,
                        content_type=CONTENT_TYPES.get(suffix, "application/octet-stream")))
        f = db.scalar(select(File).where(File.source == SOURCE, File.download_ref == rel))
        old_sha = f.blob_sha256 if f else None
        if f is None:
            f = File(project_id=pid, source=SOURCE, download_ref=rel, name=name)
            db.add(f)
            result["added"] += 1
            changes.setdefault(pid, []).append(name)
        else:
            result["updated"] += 1
        f.project_id, f.folder, f.size, f.modified_at = pid, "/".join(parts), size, mtime
        f.category, f.blob_sha256 = category_for(parts, name), sha
        f.deleted_at = None                      # put back by hand after a cleanup
        db.flush()
        if old_sha and old_sha != sha:
            _release(db, base, old_sha, rel)
    # Files that are gone from disk drop off the list
    for f in db.scalars(select(File).where(File.source == SOURCE)).all():
        if f.download_ref in seen or (not whole and f.project_id not in scope) or f.deleted_at:
            continue
        if (base / f.download_ref).exists():
            continue   # its folder no longer matches a project name; keep it rather than guess
        db.delete(f)
        result["removed"] += 1
    db.flush()
    _tidy_blobs(db, base)
    for pid, names in changes.items():
        shown = ", ".join(names[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else "")
        db.add(Activity(project_id=pid, user_id=None, text=f"added {shown} from the PC folder"))
    return result


def _release(db: Session, base: Path, sha: str, rel: str):
    """The file at rel was edited, so the old blob's bytes are gone from that path."""
    blob = db.get(Blob, sha)
    if blob is None or blob.storage_key != rel:
        return
    users = db.scalars(select(File).where(File.blob_sha256 == sha)).all()
    other = next((f.download_ref for f in users if f.source == SOURCE and f.download_ref != rel
                  and (base / f.download_ref).exists()), None)
    if other:
        blob.storage_key = other
    elif not users:
        db.delete(blob)
    else:  # another record (e.g. an older upload) still points here; mark it missing
        blob.storage_key = f"missing/{sha}"


def _tidy_blobs(db: Session, base: Path):
    """A blob whose file was deleted points at another copy, or goes if nothing uses it."""
    for blob in db.scalars(select(Blob)).all():
        if (base / blob.storage_key).exists():
            continue
        users = db.scalars(select(File).where(File.blob_sha256 == blob.sha256)).all()
        other = next((f.download_ref for f in users if f.source == SOURCE and (base / f.download_ref).exists()), None)
        if other:
            blob.storage_key = other
        elif not users:
            db.delete(blob)


def start_watcher():
    """Rescan the whole Projects folder every FOLDER_SCAN_SECONDS (0 turns it off)."""
    global _thread
    every = get_settings().folder_scan_seconds
    if not enabled() or every <= 0 or (_thread and _thread.is_alive()):
        return

    def loop():
        while True:
            try:
                scan()
            except Exception as e:   # keep watching; show the problem on the Imports page
                log.exception("Folder scan failed")
                last_scan["error"] = str(e)
            time.sleep(every)

    _thread = threading.Thread(target=loop, name="folder-watcher", daemon=True)
    _thread.start()
