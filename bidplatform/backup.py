# Copyright (c) 2026 Alex Melo. Licensed only for Forte Builders LLC's internal use; see LICENSE.
"""Daily database backups: one copy in bid_platform/backups and, optionally, one in an off-site folder
(for example a Google Drive or OneDrive folder that syncs to the cloud).

Copies are made with SQLite's backup API, which gives a consistent snapshot even while people are
using the board, unlike copying the file. Only the database is backed up (a few MB): it holds the
stages, notes, contacts, history and accounts. Plan sets stay in the Projects folder.
"""
import logging
import sqlite3
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path

from sqlalchemy import text

from .config import get_settings
from .db import engine

log = logging.getLogger("bidplatform.backup")
KEEP_LOCAL, KEEP_OFFSITE = 14, 30
META_KEY = "backup_offsite_dir"
_lock = threading.Lock()
_thread: threading.Thread | None = None
status: dict = {"at": None, "error": None, "offsite_error": None}


def db_path() -> Path | None:
    url = get_settings().database_url
    if not url.startswith("sqlite:///"):
        return None   # Postgres etc.: the host's own backups apply
    return Path(url.removeprefix("sqlite:///")).resolve()


def local_dir() -> Path:
    return Path(get_settings().backup_dir).resolve()


def offsite_dir() -> Path | None:
    """The off-site folder: set on the Backups page (stored in the database) or BACKUP_OFFSITE_DIR."""
    with engine().begin() as conn:
        row = conn.execute(text("SELECT value FROM app_meta WHERE key = :k"), {"k": META_KEY}).first()
    value = (row[0] if row else "") or get_settings().backup_offsite_dir
    return Path(value) if value else None


def set_offsite_dir(path: str | None):
    with engine().begin() as conn:
        conn.execute(text("DELETE FROM app_meta WHERE key = :k"), {"k": META_KEY})
        if path:
            conn.execute(text("INSERT INTO app_meta (key, value) VALUES (:k, :v)"), {"k": META_KEY, "v": path})


def check_folder(path: str) -> str | None:
    """Problem with a proposed off-site folder, or None if it can be used."""
    p = Path(path.strip().strip('"'))
    if not path.strip():
        return "Enter a folder."
    if not p.is_absolute():
        return "Use the full path, for example G:\\My Drive\\Forte backups."
    if not p.is_dir():
        return "That folder doesn't exist on this PC. Create it first (and check Google Drive is running)."
    probe = p / ".forte-write-test"
    try:
        probe.write_text("ok")
        probe.unlink()
    except OSError:
        return "The board can't write to that folder."
    return None


def _name(day: date) -> str:
    return f"bidplatform-{day.isoformat()}.db"


def backup_now() -> dict:
    """Write today's backup (replacing an earlier one from today) and prune old ones.
    Never raises: problems come back as {"ok": False, "error": ...} for the page to show."""
    try:
        return _backup_now()
    except OSError as e:
        log.exception("Backup failed")
        status["error"] = str(e)
        return {"ok": False, "error": f"Backup failed: {e}"}


def _backup_now() -> dict:
    src = db_path()
    if src is None or not src.exists():
        return {"ok": False, "error": "Backups here only apply to the local SQLite database."}
    with _lock:
        dest_dir = local_dir()
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / _name(date.today())
        tmp = dest.with_suffix(".tmp")
        tmp.unlink(missing_ok=True)
        # Close both connections before renaming: "with sqlite3.connect()" only commits, and
        # Windows refuses to rename a file that is still open.
        source, target = sqlite3.connect(src), sqlite3.connect(tmp)
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()
        tmp.replace(dest)
        _prune(dest_dir, KEEP_LOCAL)
        status.update(at=datetime.now(timezone.utc), error=None, offsite_error=None)
        off = offsite_dir()
        if off is not None:
            try:
                if not off.is_dir():
                    raise OSError(f"{off} isn't available (is Google Drive running?)")
                (off / dest.name).write_bytes(dest.read_bytes())
                _prune(off, KEEP_OFFSITE)
            except OSError as e:
                status["offsite_error"] = str(e)
                log.warning("Off-site backup failed: %s", e)
        return {"ok": True, "file": str(dest), "offsite": str(off) if off else None,
                "offsite_error": status["offsite_error"]}


def _prune(folder: Path, keep: int):
    for old in sorted(folder.glob("bidplatform-*.db"))[:-keep]:
        try:
            old.unlink()
        except OSError:
            pass


def listing(folder: Path | None) -> list[dict]:
    if folder is None or not folder.is_dir():
        return []
    out = []
    for f in sorted(folder.glob("bidplatform-*.db"), reverse=True):
        st = f.stat()
        out.append({"name": f.name, "size": st.st_size,
                    "at": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)})
    return out


def start_daily():
    """Make today's backup if there isn't one, then check again every hour."""
    global _thread
    if db_path() is None or (_thread and _thread.is_alive()) or not get_settings().backup_daily:
        return

    def loop():
        while True:
            try:
                if not (local_dir() / _name(date.today())).exists():
                    backup_now()
            except Exception as e:
                log.exception("Daily backup failed")
                status["error"] = str(e)
            time.sleep(3600)

    _thread = threading.Thread(target=loop, name="daily-backup", daemon=True)
    _thread.start()
