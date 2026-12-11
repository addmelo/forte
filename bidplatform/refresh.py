# Copyright (c) 2026 Alex Melo. Licensed only for Forte Builders LLC's internal use; see LICENSE.
"""Refresh the board: read the mailboxes (invites that came by email, GC correspondence).

Runs every morning at REFRESH_TIME (local time, default 06:30) and whenever someone clicks "Refresh bids".
One refresh at a time, and not more often than every COOLDOWN seconds.

Bid Board invites come in from the snapshot import (Settings > Imports) or the official BuildingConnected API
(sources/buildingconnected.py); add a new lead source in sources/ and call it from refresh().
"""
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from .config import get_settings

log = logging.getLogger("bidplatform.refresh")
COOLDOWN = 5 * 60

_lock = threading.Lock()
_daily: threading.Thread | None = None
status: dict = {"state": "idle", "started": None, "finished": None, "by": None, "message": "",
                "new": 0, "updated": 0, "total": 0, "needs_sign_in": False, "sign_in": "idle"}


def enabled() -> bool:
    """Refresh bids works when the shared mailbox (Settings > Email) or someone's own mailbox is set up."""
    from . import mail, mailbox
    return mail.load_account().ready or bool(mailbox.account_user_ids())


def running() -> bool:
    return status["state"] == "running"


def seconds_until_allowed(now: float | None = None) -> int:
    """0 if a refresh may start now, else how long until the cooldown ends."""
    if status["state"] == "running":
        return COOLDOWN
    if not status["finished"] or status["state"] != "ok":
        return 0
    left = COOLDOWN - ((now or time.time()) - status["finished"].timestamp())
    return max(0, int(left))


def refresh(by: str = "schedule") -> dict:
    """Read the mailboxes. Blocks; use start() from web requests."""
    if not _lock.acquire(blocking=False):
        return status
    try:
        status.update(state="running", started=datetime.now(timezone.utc), by=by, message="Reading email…",
                      new=0, updated=0, total=0)
        _read_mail(by)
        if status["state"] == "running":
            status.update(state="ok")
        status["finished"] = datetime.now(timezone.utc)
    finally:
        _lock.release()
    return status


def _read_mail(by: str):
    """Invites that came by email and GC correspondence."""
    from . import mail, mailbox
    try:
        for uid in mailbox.account_user_ids():          # everyone's own mailbox (Email section), in the background
            mailbox.sync_in_background(uid)
    except Exception:
        log.exception("Couldn't start the mailbox checks")
    status["message"] = "Checking everyone's mail in the background."
    if not mail.load_account().ready:
        return
    try:
        r = mail.sync(by)
    except Exception as e:                      # sync() catches its own problems; this is a last guard
        log.exception("Email read failed")
        status.update(state="error", message=f"Email: {e}")
        return
    status.update(state="error" if r.errors else "ok", new=r.invites, updated=0, message=r.message())


def start(by: str) -> bool:
    """Start a refresh in the background. False if one is running or it's too soon."""
    if seconds_until_allowed() > 0 or _lock.locked():
        return False
    status.update(state="running", started=datetime.now(timezone.utc), by=by, message="Starting…")
    threading.Thread(target=refresh, args=(by,), name="refresh", daemon=True).start()
    return True


def next_run(now: datetime) -> datetime:
    """The next scheduled refresh (local time)."""
    from zoneinfo import ZoneInfo
    s = get_settings()
    tz = ZoneInfo(s.timezone)
    hh, mm = (int(x) for x in s.refresh_time.split(":"))
    local = now.astimezone(tz)
    target = local.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if target <= local:
        target += timedelta(days=1)
    return target


def start_daily():
    """Refresh every day at REFRESH_TIME while the board is running."""
    global _daily
    if _daily and _daily.is_alive():
        return

    def loop():
        # Check the clock every minute rather than sleeping until 6:30: a long sleep can overrun when the PC sleeps.
        time.sleep(60)            # let the board finish starting
        done_for = None
        while True:
            try:
                from zoneinfo import ZoneInfo
                s = get_settings()
                now = datetime.now(ZoneInfo(s.timezone))
                hh, mm = (int(x) for x in s.refresh_time.split(":"))
                if enabled() and done_for != now.date() and (now.hour, now.minute) >= (hh, mm):
                    refresh("schedule")
                    done_for = now.date()
            except Exception:
                log.exception("Scheduled refresh failed")
            time.sleep(60)

    _daily = threading.Thread(target=loop, name="daily-refresh", daemon=True)
    _daily.start()
