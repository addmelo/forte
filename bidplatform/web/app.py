# Copyright (c) 2026 Alex Melo. Licensed only for Forte Builders LLC's internal use; see LICENSE.
"""Web app: team sign-in, bid board, project pages (stage, estimator, notes, files, history), team admin."""
import html
import logging
import os
import re
import secrets
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

from fastapi import Depends, FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, or_, select
from zoneinfo import ZoneInfo

from .. import auth
from ..auth import CurrentUser
from ..config import get_settings
from ..db import init_db, session_scope
from .. import backup, cleanup, folders, gcs, mail, manual, proposals, refresh, sheets, takeoff_files
from ..ingest import add_upload, reclassify
from ..normalize import folder_name
from ..models import (CLOSED_STAGES, ROLES, STAGE_LABELS, STAGES, Activity, Company, Contact, EmailMessage, File, Note,
                      PriceItem, Proposal, ProposalExtra, ProposalLine,
                      OAuthToken, Project,
                      SyncRun, User, aware, utcnow)
from ..scoring import explain as explain_score, score_project
from ..storage import get_storage

HERE = Path(__file__).parent
CATEGORIES = ["Drawings", "Specs", "Addenda", "Reports", "Bid", "Other"]
INLINE_TYPES = {"application/pdf", "image/png", "image/jpeg", "image/gif", "image/webp"}
SNAPSHOT = Path(__file__).resolve().parents[2] / "data" / "raw_invites.psv"


@asynccontextmanager
async def lifespan(_app):
    init_db()
    try:
        reclassify()          # apply the current trade settings to invites already on the board
    except Exception:
        log_.exception("Couldn't re-sort trade packages")
    try:
        from ..mail import repair_email_projects
        repair_email_projects()   # projects older email rules made from Procore reminders and addenda
    except Exception:
        log_.exception("Couldn't tidy email-made projects")
    folders.start_watcher()   # picks up plans dropped into the Projects folder on this PC
    sheets.start_reader()     # reads new PDFs' sheet numbers and titles to sort what matters to Forte
    backup.start_daily()      # today's database backup, then a check every hour
    refresh.start_daily()     # read the mailboxes every morning
    from .. import mailbox
    mailbox.start_background()   # each team member's mailbox, every few minutes
    yield


app = FastAPI(title="Forte Bid Platform", lifespan=lifespan, docs_url=None, redoc_url=None,
              openapi_url=None)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")
log_ = logging.getLogger("bidplatform.web")


# ---------- install as an app (Add to Home Screen) ----------

MANIFEST = {
    "id": "/", "name": "Forte Builders", "short_name": "Forte", "description": "Forte Builders bid board and email.",
    "start_url": "/", "scope": "/", "display": "standalone", "orientation": "any",
    "background_color": "#0f151b", "theme_color": "#0f151b",
    "icons": [
        {"src": "/static/brand/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
        {"src": "/static/brand/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
        {"src": "/static/brand/icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
    ],
}


@app.get("/manifest.webmanifest", include_in_schema=False)
def web_manifest():
    return JSONResponse(MANIFEST, media_type="application/manifest+json", headers={"Cache-Control": "no-cache"})


@app.get("/sw.js", include_in_schema=False)
def service_worker():
    # served from the root so it can look after every page; no-cache so phones pick up a new version at once
    return FileResponse(HERE / "static" / "sw.js", media_type="text/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


@app.get("/offline", response_class=HTMLResponse, include_in_schema=False)
def offline_page(request: Request):
    return templates.TemplateResponse(request, "offline.html", {})


# ---------- security plumbing ----------

class NeedLogin(Exception):
    pass


@app.exception_handler(NeedLogin)
async def _need_login(request: Request, _exc):
    if request.method == "GET":
        nxt = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse(f"/login?next={quote(nxt)}", status_code=303)
    return JSONResponse({"detail": "Sign in required"}, status_code=401)


@app.middleware("http")
async def _guard(request: Request, call_next):
    if request.method not in ("GET", "HEAD", "OPTIONS") and not auth.same_origin(request):
        return JSONResponse({"detail": "Request came from another site"}, status_code=403)
    response = await call_next(request)
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    if auth.is_https(request):
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response


def current_user(request: Request) -> CurrentUser:
    u = auth.user_from_request(request)
    if u is None:
        raise NeedLogin()
    request.state.user = u
    return u


def admin_user(user: CurrentUser = Depends(current_user)) -> CurrentUser:
    if not user.is_admin:
        raise HTTPException(403, "Only admins can do that.")
    return user


def owner_user(user: CurrentUser = Depends(current_user)) -> CurrentUser:
    """System tasks (restart, backups, API connection) are for owners only."""
    if not user.is_owner:
        raise HTTPException(403, "Only the technical owner can do that.")
    return user


def lead_user(user: CurrentUser = Depends(current_user)) -> CurrentUser:
    if not user.sees_all:
        raise HTTPException(403, "Only lead estimators and admins can do that.")
    return user


# ---------- who can see what ----------
# Owners, admins and lead estimators see everything. Estimators see only the projects assigned to
# them, and only the GCs (and their contacts) that invited Forte to one of those projects.
# A project or GC someone can't see answers 404, as if it didn't exist.

def can_see(user: CurrentUser, p: Project) -> bool:
    return user.sees_all or p.assignee_id == user.id


def project_for(db, pid: int, user: CurrentUser) -> Project:
    p = db.get(Project, pid)
    if p is None or not can_see(user, p):
        raise HTTPException(404)
    return p


def visible_gc_ids(db, user: CurrentUser) -> set[int] | None:
    """None = every GC; otherwise the GCs on this estimator's projects."""
    if user.sees_all:
        return None
    from ..models import Invite
    return set(db.scalars(select(Invite.gc_id).join(Project, Invite.project_id == Project.id)
                          .where(Project.assignee_id == user.id, Invite.gc_id.is_not(None))).all())


def css_version() -> str:
    """Changes whenever style.css changes, so browsers (Safari especially) never keep an old copy."""
    try:
        return str(int((HERE / "static" / "style.css").stat().st_mtime))
    except OSError:
        return "0"


def render(request: Request, name: str, ctx: dict, status: int = 200):
    ctx.setdefault("css_v", css_version())
    ctx.setdefault("refresh", refresh.status)
    ctx.setdefault("refresh_on", refresh.enabled())
    ctx.setdefault("user", getattr(request.state, "user", None))
    ctx.setdefault("mail_defaults", get_settings())
    if "board_mail" not in ctx:
        ctx["board_mail"] = _board_mail_ready(ctx["user"])
    return templates.TemplateResponse(request, name, ctx, status_code=status)


def _board_mail_ready(user) -> bool:
    """Whether this person has a mailbox connected, so email links can open the board's own compose page."""
    if user is None:
        return False
    try:
        from .. import mailbox
        with session_scope() as db:
            return bool(mailbox.ready(_my_account(db, user)))
    except Exception:
        return False


def safe_next(nxt: str) -> str:
    return nxt if nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt else "/"


# ---------- template helpers ----------

def _tz():
    return ZoneInfo(get_settings().timezone)


def local(dt: datetime | None) -> str:
    """'Mon Oct 19, 2026, 3:00 PM' in Forte's time zone (built by hand: Windows lacks %-d / %-I)."""
    if not dt:
        return "—"
    t = aware(dt).astimezone(_tz())
    hour = t.hour % 12 or 12
    return f"{t:%a %b} {t.day}, {t.year}, {hour}:{t:%M} {'AM' if t.hour < 12 else 'PM'}"


def mail_when(dt: datetime | None) -> str:
    """Email list dates: the time for today's mail, otherwise 'Oct 28, 2026'."""
    if not dt:
        return ""
    t, now = aware(dt).astimezone(_tz()), datetime.now(_tz())
    if t.date() == now.date():
        return f"{t.hour % 12 or 12}:{t:%M} {'AM' if t.hour < 12 else 'PM'}"
    return f"{t:%b} {t.day}, {t.year}"


def name_hue(text: str) -> int:
    """A steady colour for a sender's initials, from their address."""
    import zlib
    return zlib.crc32((text or "").lower().encode()) % 360


def day_label(dt: datetime | None) -> str:
    """'Mon Nov 9, 2026'."""
    if not dt:
        return "—"
    t = aware(dt).astimezone(_tz())
    return f"{t:%a %b} {t.day}, {t.year}"


def time_label(dt: datetime | None) -> str:
    """'5:00 PM'."""
    if not dt:
        return ""
    t = aware(dt).astimezone(_tz())
    return f"{t.hour % 12 or 12}:{t:%M} {'AM' if t.hour < 12 else 'PM'}"


def date_short(dt: datetime | None) -> str:
    """'Oct 19, 2026' in Forte's time zone."""
    if not dt:
        return "—"
    t = aware(dt).astimezone(_tz())
    return f"{t:%b} {t.day}, {t.year}"


def days_left(d: float | None) -> str:
    if d is None:
        return "—"
    if d < 0:
        return "past due"
    if d < 1 / 24:
        return "under 1h"
    if d < 1:
        return f"{int(d * 24)}h"
    return f"{d:.1f} days"


def sf(n) -> str:
    return f"{n:,} SF" if n else "—"


def mb(n) -> str:
    if not n:
        return "—"
    return f"{n / 1e6:.1f} MB" if n >= 1e6 else f"{n / 1e3:.0f} KB"


def initials(name: str) -> str:
    parts = [w for w in (name or "").split() if w]
    return ((parts[0][0] + (parts[-1][0] if len(parts) > 1 else "")) if parts else "?").upper()


def hue(uid: int | None) -> int:
    return ((uid or 0) * 67) % 360


def brand_logo() -> str | None:
    """Drop Forte's logo into web/static/brand/ (logo.svg or logo.png) and it replaces the placeholder mark."""
    for name in ("logo.svg", "logo.png"):
        if (HERE / "static" / "brand" / name).exists():
            return f"/static/brand/{name}"
    return None


OPEN_STAGES = [(k, v) for k, v in STAGES if k not in CLOSED_STAGES]
CLOSED_LIST = [(k, v) for k, v in STAGES if k in CLOSED_STAGES]   # Won, Lost, No bid in that order
CLOSED_VIEWS = {"closed", *CLOSED_STAGES}


# Bid board columns people can sort by: key -> (label, direction on first click)
SORTS = {"tier": ("Tier", "asc"), "project": ("Project", "asc"), "due": ("Due", "asc"), "size": ("Size", "desc"),
         "packages": ("Packages", "desc"), "gcs": ("GCs", "desc"), "stage": ("Stage", "asc"),
         "estimator": ("Estimator", "asc"), "score": ("Score", "desc")}
_STAGE_ORDER = {k: i for i, (k, _) in enumerate(STAGES)}


def sort_rows(rows, sort: str, direction: str):
    """Sort board rows by one column. Blank values (no size, no estimator) always go last;
    ties fall back to score, then the earliest due date."""
    value = {
        "tier": lambda s: s.tier,
        "project": lambda s: s.project.name.lower(),
        "due": lambda s: s.first_due,
        "size": lambda s: s.project.size_sf,
        "packages": lambda s: len(s.envelope) + len(s.other),
        "gcs": lambda s: len(s.gcs),
        "stage": lambda s: _STAGE_ORDER.get(s.project.decision, 99),
        "estimator": lambda s: s.assignee.lower() if s.assignee else None,
        "score": lambda s: s.score,
    }[sort]
    far = datetime.max.replace(tzinfo=timezone.utc)
    tie = sorted(rows, key=lambda s: (-s.score, aware(s.first_due) if s.first_due else far))   # stable base order
    filled = [s for s in tie if value(s) is not None]
    blank = [s for s in tie if value(s) is None]
    return sorted(filled, key=value, reverse=direction == "desc") + blank


def file_counts(db) -> dict[int, int]:
    """Stored files per project (copies of one set count once)."""
    from sqlalchemy import func
    rows = db.execute(select(File.project_id, func.count(func.distinct(File.blob_sha256)))
                      .where(File.blob_sha256.is_not(None)).group_by(File.project_id)).all()
    return dict(rows)


def closed_event(p):
    """When the project reached its current closed stage and who moved it there (from History)."""
    text = f"moved it to {STAGE_LABELS[p.decision]}"
    for a in sorted(p.activity, key=lambda a: a.at, reverse=True):
        if a.text.startswith(text):
            return a.at, (a.user.name if a.user else None)
    return None, None

def size(b: int | float | None) -> str:
    """Bytes as "850 MB" or "12.4 GB"."""
    b = b or 0
    return f"{b / 1e9:.1f} GB" if b >= 1e9 else f"{b / 1e6:.0f} MB" if b >= 1e6 or not b else f"{b / 1e3:.0f} KB"


def money(v) -> str:
    return "—" if v is None else (f"-${-v:,.2f}" if v < 0 else f"${v:,.2f}")


def long_date(dt) -> str:
    """'October 22, 2026' in Forte's time zone."""
    if not dt:
        return ""
    t = aware(dt).astimezone(_tz())
    return f"{t:%B} {t.day}, {t.year}"


templates.env.globals.update(money=money, date=long_date, date_short=date_short, day_label=day_label, mail_when=mail_when, name_hue=name_hue, time_label=time_label, size=size, local=local, days_left=days_left, sf=sf, mb=mb, STAGES=STAGES,
                             STAGE_LABELS=STAGE_LABELS, ROLES=ROLES, ROLE_LABELS=dict(ROLES), OPEN_STAGES=OPEN_STAGES, CLOSED_LIST=CLOSED_LIST,
                             initials=initials, hue=hue, brand_logo=brand_logo(), aware=aware,
                             stage_order={k: i for i, (k, _) in enumerate(STAGES)})


def log(db, project_id: int, user: CurrentUser | None, text: str):
    db.add(Activity(project_id=project_id, user_id=user.id if user else None, text=text))


# ---------- sign-in ----------

@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/"):
    if auth.user_count() == 0:
        return RedirectResponse("/setup", status_code=303)
    return render(request, "login.html", {"next": safe_next(next), "error": None, "username": ""})


@app.post("/login", response_class=HTMLResponse)
def login(request: Request, username: str = Form(...), password: str = Form(...), next: str = Form("/")):
    uname, ip = auth.normalize_username(username), auth.client_ip(request)
    if auth.locked(uname, ip):
        return render(request, "login.html", {"next": safe_next(next), "username": username,
                      "error": "Too many attempts. Wait 15 minutes, or ask an admin to reset your password."}, 429)
    u = auth.authenticate(uname, password)
    if u is None:
        auth.record_failure(uname, ip)
        return render(request, "login.html", {"next": safe_next(next), "username": username,
                      "error": "That username and password don't match."}, 401)
    auth.clear_failures(uname)
    resp = RedirectResponse(safe_next(next), status_code=303)
    auth.set_session_cookie(resp, request, auth.start_session(u.id))
    return resp


@app.post("/logout")
def logout(request: Request):
    auth.end_session(request.cookies.get(auth.COOKIE))
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(auth.COOKIE, path="/")
    return resp


@app.get("/setup", response_class=HTMLResponse)
def setup_page(request: Request):
    if auth.user_count() > 0:
        return RedirectResponse("/login", status_code=303)
    return render(request, "setup.html", {"local": auth.is_local_request(request), "error": None, "form": {}})


@app.post("/setup", response_class=HTMLResponse)
def setup(request: Request, name: str = Form(...), username: str = Form(...), password: str = Form(...),
          password2: str = Form(...)):
    if auth.user_count() > 0:
        return RedirectResponse("/login", status_code=303)
    if not auth.is_local_request(request):
        raise HTTPException(403, "The first admin can only be created on the PC running the platform.")
    uname = auth.normalize_username(username)
    form = {"name": name, "username": username}
    err = (None if uname and name.strip() else "Enter your name and a username.") \
        or auth.password_problem(password, uname) \
        or (None if password == password2 else "The two passwords don't match.")
    if err:
        return render(request, "setup.html", {"local": True, "error": err, "form": form}, 400)
    with session_scope() as db:
        u = User(username=uname, name=name.strip(), role="owner", password_hash=auth.hash_password(password),
                 last_login=utcnow())
        db.add(u)
        db.flush()
        uid = u.id
    resp = RedirectResponse("/", status_code=303)
    auth.set_session_cookie(resp, request, auth.start_session(uid))
    return resp


def _account(request, user, status=200, **extra):
    with session_scope() as db:
        u = db.get(User, user.id)
        d = proposals.defaults(db)
        ctx = {"error": None, "done": False, "saved": False, "company_phone": d.phone, "company_email": d.email,
               "me": {"name": u.name or "", "title": u.title or "", "phone": u.phone or "", "email": u.email or ""}}
    ctx.update(extra)
    return render(request, "account.html", ctx, status)


@app.get("/account", response_class=HTMLResponse)
def account_page(request: Request, saved: str = "", user: CurrentUser = Depends(current_user)):
    return _account(request, user, saved=bool(saved))


@app.post("/account/details")
def account_details(title: str = Form(""), phone: str = Form(""), email: str = Form(""), name: str = Form(""),
                    user: CurrentUser = Depends(current_user)):
    with session_scope() as db:
        u = db.get(User, user.id)
        if " ".join(name.split()):
            u.name = " ".join(name.split())[:120]   # blank keeps the old name
        u.title, u.phone, u.email = title.strip()[:120], phone.strip()[:60], email.strip().lower()[:200]
    return RedirectResponse("/account?saved=1", status_code=303)


@app.post("/account", response_class=HTMLResponse)
def change_password(request: Request, current: str = Form(...), new: str = Form(...), new2: str = Form(...),
                    user: CurrentUser = Depends(current_user)):
    with session_scope() as db:
        u = db.get(User, user.id)
        err = (None if auth.verify_password(current, u.password_hash) else "Your current password is wrong.") \
            or auth.password_problem(new, u.username) \
            or (None if new == new2 else "The two new passwords don't match.")
        if not err:
            u.password_hash = auth.hash_password(new)
    if err:
        return _account(request, user, 400, error=err)
    auth.end_all_sessions(user.id)  # sign out other devices
    resp = _account(request, user, done=True)
    auth.set_session_cookie(resp, request, auth.start_session(user.id))
    return resp


# ---------- board ----------

@app.get("/", response_class=HTMLResponse)
def today(request: Request, user: CurrentUser = Depends(current_user)):
    """What needs attention today: my bids due this week, rush bids, unclaimed invites, stuck projects."""
    now, s = utcnow(), get_settings()
    with session_scope() as db:
        projects = [p for p in db.scalars(select(Project)).all() if can_see(user, p)]
        rows = []
        for p in projects:
            if p.decision in CLOSED_STAGES:
                continue
            ps = score_project(p, now)
            [i.gc for i in p.invites]
            ps.assignee = p.assignee.name if p.assignee else None
            ps.since = gcs.stage_since(p)
            ps.days_in_stage = (now - ps.since).total_seconds() / 86400
            ps.newest = max((aware(i.first_seen) for i in p.invites), default=None)
            rows.append(ps)
        working = {"takeoff", "pricing", "reviewing"}
        mine = sorted([r for r in rows if r.project.assignee_id == user.id and r.biddable
                       and r.project.decision != "submitted" and r.days_left is not None and r.days_left <= 7], key=lambda r: r.first_due)
        rush = sorted([r for r in rows if r.biddable and r.rush and r.project.decision != "submitted"],
                      key=lambda r: r.first_due)
        unclaimed = sorted([r for r in rows if user.sees_all and r.biddable and r.project.decision == "new"
                            and r.project.assignee_id is None],
                           key=lambda r: (r.newest is None, -(r.newest.timestamp() if r.newest else 0)))
        stuck = []
        for r in rows:
            st = r.project.decision
            if st in working and (r.days_in_stage >= s.stuck_days or not r.biddable):
                r.why = "bid date has passed" if not r.biddable else f"in {STAGE_LABELS[st]} for {int(r.days_in_stage)} days"
                stuck.append(r)
            elif st == "submitted" and r.days_in_stage >= s.follow_up_days:
                r.why = f"submitted {int(r.days_in_stage)} days ago with no result: follow up with the GC"
                stuck.append(r)
        stuck.sort(key=lambda r: (r.project.assignee_id != user.id, -r.days_in_stage))
        last = db.scalar(select(SyncRun).order_by(SyncRun.started_at.desc()))
        new_since = sum(1 for r in unclaimed if r.newest and last and r.newest >= aware(last.started_at))
    hour = now.astimezone(_tz()).hour
    greeting = "Good morning" if hour < 12 else "Good afternoon" if hour < 18 else "Good evening"
    return render(request, "today.html", {
        "mine": mine, "rush": rush, "unclaimed": unclaimed[:8], "unclaimed_total": len(unclaimed),
        "stuck": stuck[:10], "stuck_total": len(stuck), "greeting": greeting, "first": user.name.split()[0],
        "today_label": now.astimezone(_tz()).strftime("%A, %B ") + str(now.astimezone(_tz()).day) + ", " + str(now.astimezone(_tz()).year),
        "new_since": new_since, "last_sync": last, "stuck_days": s.stuck_days})


@app.get("/board", response_class=HTMLResponse)
def board(request: Request, show: str = "open", who: str = "all", stage: str = "",
          sort: str = "score", dir: str = "", assigned: str = "", user: CurrentUser = Depends(current_user)):
    if sort not in SORTS:
        sort = "score"
    if dir not in ("asc", "desc"):
        dir = SORTS[sort][1]
    now = utcnow()
    with session_scope() as db:
        projects = [p for p in db.scalars(select(Project)).all() if can_see(user, p)]
        team = db.scalars(select(User).where(User.active.is_(True)).order_by(User.name)).all()
        scored = []
        for p in projects:
            ps = score_project(p, now)
            [i.gc for i in p.invites]
            ps.assignee = p.assignee.name if p.assignee else None
            scored.append(ps)
        open_ = [s for s in scored if s.biddable and s.project.decision not in CLOSED_STAGES]
        stage_counts = {k: sum(1 for s in open_ if s.project.decision == k) for k, _ in STAGES}

        def keep(s):
            if who == "me" and s.project.assignee_id != user.id:
                return False
            if who == "none" and s.project.assignee_id is not None:
                return False
            if who.isdigit() and s.project.assignee_id != int(who):
                return False
            return not stage or s.project.decision == stage

        def keep_who(p):
            if who == "me":
                return p.assignee_id == user.id
            if who == "none":
                return p.assignee_id is None
            if who.isdigit():
                return p.assignee_id == int(who)
            return True

        active = sort_rows([s for s in open_ if keep(s)], sort, dir)
        closed_rows = None
        if stage in CLOSED_VIEWS:
            want = CLOSED_STAGES if stage == "closed" else {stage}
            closed_rows = []
            for s in scored:
                p = s.project
                if p.decision not in want or not keep_who(p):
                    continue
                when, by = closed_event(p)
                closed_rows.append({"p": p, "when": when, "by": by, "gcs": len({i.gc_id for i in p.invites}),
                                    "assignee": s.assignee})
            closed_rows.sort(key=lambda r: (r["when"] is None, -(r["when"].timestamp() if r["when"] else 0), r["p"].name))
        inactive = [s for s in scored if s not in open_]
        why_off = {}
        for s_ in inactive:
            p = s_.project
            sts = {i.status(now) for i in p.invites}
            if p.decision in CLOSED_STAGES:
                why_off[p.id] = f"Closed by Forte ({STAGE_LABELS[p.decision]})"
            elif not p.invites:
                why_off[p.id] = "No invites"
            elif sts == {"Closed by GC"}:
                why_off[p.id] = "Closed by the GC"
            else:
                last_due = max((aware(i.due_at) for i in p.invites if i.due_at), default=None)
                why_off[p.id] = "Bid date passed" + (f" ({local(last_due)})" if last_due else "")
        last = db.scalar(select(SyncRun).order_by(SyncRun.started_at.desc()))
        nfiles = file_counts(db)
        counts = {t: sum(1 for s in active if s.tier == t) for t in "ABC"}
        mine = sum(1 for s in open_ if s.project.assignee_id == user.id)
        team = [(u.id, u.name) for u in team]
        past = sum(1 for p in projects if keep_who(p) and past_due_info(p, now)
                   and (now - past_due_info(p, now)[0]).days <= 90)
        won = sum(1 for p in projects if p.decision == "won")
        lost = sum(1 for p in projects if p.decision == "lost")
        kpis = {
            "due_week": sum(1 for s in open_ if s.days_left is not None and s.days_left <= 7),
            "due_48": sum(1 for s in open_ if s.days_left is not None and s.days_left <= 2),
            "open": len(open_),
            "tier_a": sum(1 for s in open_ if s.tier == "A"),
            "unassigned": sum(1 for s in open_ if s.project.assignee_id is None),
            "win_rate": (won / (won + lost)) if (won + lost) else None, "won": won, "lost": lost,
            "past_due": past,
        }
    return render(request, "board.html", {
        "active": active, "inactive": inactive, "why_off": why_off, "show": show, "counts": counts, "last_sync": last,
        "who": who, "stage": stage, "sort": sort, "dir": dir, "SORTS": SORTS, "team": team, "stage_counts": stage_counts, "mine": mine,
        "total_open": len(open_), "kpis": kpis, "closed_rows": closed_rows, "nfiles": nfiles,
        "closed_counts": {k: sum(1 for p in projects if p.decision == k) for k in CLOSED_STAGES},
        "assigned_msg": (f"Estimator changed on {assigned} project{'s' if assigned != '1' else ''}."
                         if assigned.isdigit() and assigned != "0" else
                         "Nothing changed: those projects already had that estimator." if assigned == "0" else ""),
        "here": f"/board?show={quote(show)}&who={quote(who)}&stage={quote(stage)}&sort={quote(sort)}&dir={quote(dir)}"})


def past_due_info(p: Project, now):
    """(last bid date, its GCs) when every Forte invite on the project is past due and the bid never went out."""
    if p.decision in CLOSED_STAGES or p.decision == "submitted":
        return None
    q = [i for i in p.invites if i.qualifies and i.due_at]
    if not q or any(aware(i.due_at) >= now for i in q):
        return None
    last = max(aware(i.due_at) for i in q)
    return last, sorted({i.gc.name for i in q if i.gc})


def claimed(p: Project) -> bool:
    """Someone took it on: an estimator was assigned or it moved past New."""
    return p.assignee_id is not None or p.decision != "new"


PAST_DUE_RANGES = {"30": 30, "90": 90, "365": 365, "all": None}


@app.get("/past-due", response_class=HTMLResponse)
def past_due(request: Request, who: str = "", days: str = "all", taken: str = "",
             user: CurrentUser = Depends(current_user)):
    """Bids whose due date has passed but were never marked Submitted (or closed)."""
    now = utcnow()
    who = who or ("all" if user.sees_all else "me")
    if days not in PAST_DUE_RANGES:
        days = "all"
    limit = PAST_DUE_RANGES[days]
    with session_scope() as db:
        team = [(u.id, u.name) for u in db.scalars(select(User).where(User.active.is_(True)).order_by(User.name)).all()]
        rows, skipped = [], 0
        for p in db.scalars(select(Project)).all():
            if not can_see(user, p):
                continue
            if (who == "me" and p.assignee_id != user.id) or (who == "none" and p.assignee_id is not None) \
                    or (who.isdigit() and p.assignee_id != int(who)):
                continue
            info = past_due_info(p, now)
            if info is None:
                continue
            if taken and not claimed(p):
                skipped += 1
                continue
            last, gc_names = info
            ago = (now - last).total_seconds() / 86400
            if limit is not None and ago > limit:
                continue
            rows.append({"p": p, "due": last, "ago": int(ago), "gcs": gc_names,
                         "assignee": p.assignee.name if p.assignee else None,
                         "worked": p.decision in ("takeoff", "pricing", "reviewing")})
        rows.sort(key=lambda r: (not r["worked"], -r["due"].timestamp()))
    return render(request, "past_due.html", {"rows": rows, "who": who, "days": days, "team": team,
                                             "taken": taken, "skipped": skipped,
                                             "worked": sum(1 for r in rows if r["worked"])})


@app.get("/pipeline", response_class=HTMLResponse)
def pipeline(request: Request, who: str = "all", user: CurrentUser = Depends(current_user)):
    """Kanban: every project in a working stage, plus New projects that can still be bid."""
    now = utcnow()
    with session_scope() as db:
        projects = [p for p in db.scalars(select(Project)).all() if can_see(user, p)]
        team = [(u.id, u.name) for u in db.scalars(select(User).where(User.active.is_(True))
                                                   .order_by(User.name)).all()]
        cols = {k: [] for k, _ in OPEN_STAGES}
        closed = {k: 0 for k in CLOSED_STAGES}
        nfiles = file_counts(db)
        for p in projects:
            if who == "me" and p.assignee_id != user.id:
                continue
            if who.isdigit() and p.assignee_id != int(who):
                continue
            if who == "none" and p.assignee_id is not None:
                continue
            if p.decision in CLOSED_STAGES:
                closed[p.decision] += 1
                continue
            ps = score_project(p, now)
            if p.decision == "new" and not ps.biddable:
                continue  # stale leads stay off the board
            cols[p.decision].append({
                "id": p.id, "name": p.name, "city": p.city, "tier": ps.tier if ps.biddable else None,
                "due": ps.first_due, "days": ps.days_left, "gcs": len(ps.gcs), "score": ps.score, "rush": ps.rush,
                "assignee": p.assignee.name if p.assignee else None, "assignee_id": p.assignee_id,
                "files": nfiles.get(p.id, 0)})
        for k in cols:
            cols[k].sort(key=lambda c: (c["days"] is None, c["days"] if c["days"] is not None else 0, -c["score"]))
    return render(request, "pipeline.html", {"cols": cols, "closed": closed, "who": who, "team": team})


@app.post("/projects/{pid}/stage")
def move_stage(pid: int, stage: str = Form(...), user: CurrentUser = Depends(current_user)):
    """Drag-and-drop on the Pipeline page."""
    if stage not in STAGE_LABELS:
        raise HTTPException(400, "Unknown stage")
    with session_scope() as db:
        p = project_for(db, pid, user)
        gcs.set_stage(db, p, stage, lambda text: log(db, p.id, user, text))
        name = p.name
        pick_gc = stage == "won" and p.awarded_gc_id is None
    return {"ok": True, "stage": stage, "label": STAGE_LABELS[stage], "name": name, "pick_gc": pick_gc}


def _new_form(request, user, m=None, errors=None, project=None, status=200, email_id=None):
    with session_scope() as db:
        allowed = visible_gc_ids(db, user)
        q = select(Company.name).order_by(Company.name)
        if allowed is not None:
            q = q.where(Company.id.in_(allowed))
        gc_names = list(db.scalars(q).all())
        team = [(u.id, u.name) for u in db.scalars(select(User).where(User.active.is_(True))
                                                   .order_by(User.name)).all()]
        proj = None
        if project is not None:
            p = project_for(db, project, user)
            proj = {"id": p.id, "name": p.name, "gcs": [c.name for c in gcs.gcs_of(p)]}
    return render(request, "project_new.html", {"m": m or manual.ManualInvite(project=""), "errors": errors or [],
        "trades": manual.COMMON_TRADES, "gc_names": gc_names, "team": team, "proj": proj, "email_id": email_id}, status)


@app.get("/projects/new", response_class=HTMLResponse)
def new_project_form(request: Request, project: int | None = None, email: int | None = None,
                     user: CurrentUser = Depends(current_user)):
    m = None
    if email is not None and user.sees_all:
        with session_scope() as db:
            row = db.get(EmailMessage, email)
            if row is not None:
                d = row.parsed or {}
                due = ""
                if d.get("due"):
                    due = datetime.fromisoformat(d["due"]).astimezone(ZoneInfo(get_settings().timezone)).strftime("%Y-%m-%dT%H:%M")
                m = manual.ManualInvite(project=d.get("project", "") or row.subject, gc=d.get("gc", ""),
                                        trades=list(d.get("trades") or []), due=due, city=d.get("city", ""),
                                        state=d.get("state", ""), contact_name=row.from_name, contact_email=row.from_email,
                                        link=(row.links or [""])[0])
    return _new_form(request, user, m, project=project, email_id=email if m else None)


@app.post("/projects/new")
async def new_project(request: Request, user: CurrentUser = Depends(current_user)):
    form = await request.form()
    pid = form.get("project_id", "")
    m = manual.ManualInvite(project=form.get("name", ""), gc=form.get("gc", ""),
                            trades=manual.parse_trades(form.getlist("trade"), form.get("other_trades", "")),
                            due=form.get("due", ""), city=form.get("city", ""), state=form.get("state", ""),
                            size_sf=form.get("size_sf", ""), contact_name=form.get("contact_name", ""),
                            contact_email=form.get("contact_email", ""), contact_phone=form.get("contact_phone", ""),
                            link=form.get("link", ""))
    target = int(pid) if str(pid).isdigit() else None
    if target is not None:
        with session_scope() as db:
            m.project = project_for(db, target, user).name
    email_id = int(form["email_id"]) if str(form.get("email_id", "")).isdigit() else None
    errors = manual.problems(m)
    if errors:
        return _new_form(request, user, m, errors, target, 400, email_id=email_id)
    assign = form.get("assignee", "")
    notes = (form.get("notes", "") or "").strip()
    with session_scope() as db:
        existing = db.get(Project, target) if target is not None else manual.existing_project(db, m.project)
        if existing is not None and not can_see(user, existing):
            return _new_form(request, user, m, [f"A project called \u201c{existing.name}\u201d is already on the "
                             "board. Ask a lead estimator to assign it to you, or add your invite to it."],
                             None, 400)
        is_new = existing is None
        p, n = manual.add(db, m, user.name, existing)
        db.flush()
        if is_new:
            if user.can_assign and assign.isdigit() and db.get(User, int(assign)):
                p.assignee_id = int(assign)
            elif not user.sees_all:
                p.assignee_id = user.id              # estimators only see their own projects
            if notes:
                p.notes = notes
        elif notes:
            p.notes = (p.notes + "\n\n" if p.notes else "") + notes
        who = f" from {m.gc.strip()}" if m.gc.strip() else ""
        log(db, p.id, user, (f"added the project by hand{who} ({', '.join(m.trades)})" if is_new else
                             f"added {n} invite{'s' if n != 1 else ''} by hand{who} ({', '.join(m.trades)})"))
        pid_out = p.id
        queued = 0
        if email_id is not None and (row := db.get(EmailMessage, email_id)) is not None:
            queued = mail.add_from_review(db, row, p)
            log(db, p.id, user, f"added it from the email “{row.subject[:120]}”" + (f"; saving {queued} plan file{'s' if queued != 1 else ''}" if queued else ""))
        try:
            for sub in folders.SUBFOLDERS:           # a place to drop its plans, even if the date has passed
                (folders.root() / folder_name(p.name) / sub).mkdir(parents=True, exist_ok=True)
        except Exception:
            log_.exception("Couldn't make folders for %s", p.name)
    if email_id is not None and queued:
        mail.save_now_in_background()
    return RedirectResponse(f"/projects/{pid_out}?added={'project' if is_new else n}", status_code=303)


@app.get("/projects/{pid}", response_class=HTMLResponse)
def project_page(request: Request, pid: int, user: CurrentUser = Depends(current_user), msg: str = "",
                 added: str = "", emsg: str = ""):
    now = utcnow()
    with session_scope() as db:
        project_for(db, pid, user)
    try:
        folders.scan([pid])   # show files added on the PC since the last scan
    except Exception:
        log_.exception("Folder scan for project %s failed", pid)
    with session_scope() as db:
        p = project_for(db, pid, user)
        ps = score_project(p, now)
        invites = sorted(p.invites, key=lambda i: ((i.gc.name if i.gc else ""), i.trade))
        rows = [{"inv": i, "gc": i.gc.name if i.gc else "—", "status": i.status(now), "contact": i.contact}
                for i in invites]
        companies = by_company(p, rows)
        live = [f for f in p.files if not f.deleted_at]
        stored_by_print = {}
        for f in live:
            if f.blob_sha256:
                stored_by_print.setdefault(f.fingerprint, f)
        sorted_files = sheets.sort_by_gc(live, stored_by_print, now)
        prop = proposals.for_project(db, p)
        prop_info = ({"number": prop.number, "revision": prop.revision, "issued": prop.issued_at,
                      "total": proposals.estimate(prop).total,
                      "lines": len(prop.lines)} if prop else None)
        reading = len({f.blob_sha256 for f in stored_by_print.values() if f.blob.read_state is None
                       and f.name.lower().endswith(".pdf")})
        team = [(u.id, u.name) for u in db.scalars(select(User).where(User.active.is_(True))
                                                   .order_by(User.name)).all()]
        history = [{"at": a.at, "who": a.user.name if a.user else "System", "text": a.text}
                   for a in p.activity[:50]]
        assignee = p.assignee.name if p.assignee else None
        project_gcs = [(c.id, c.name) for c in gcs.gcs_of(p)]
        removed = [f for f in p.files if f.deleted_at]
        removed_info = {"count": len(removed), "bytes": sum(f.size or 0 for f in removed),
                        "at": max((aware(f.deleted_at) for f in removed), default=None)}
        has_plans = any(cleanup.deletable(f) for f in p.files)
        emails = [{"at": e.received_at, "from": mail.split_sender(e.from_name or "", e.from_email or "")[0], "addr": e.from_email,
                   "gc": e.company.name if e.company else "", "subject": e.subject, "snippet": e.snippet, "kind": e.kind,
                   "mid": e.message_id}
                  for e in db.scalars(select(EmailMessage).where(EmailMessage.project_id == p.id)
                                      .order_by(EmailMessage.received_at.desc()).limit(40)).all()]
        links = mail.plan_link_groups(p)
        from ..models import MailMessage, MailThreadLink
        tmap = {}
        for mm in db.scalars(select(MailMessage).where(MailMessage.project_id == p.id).order_by(MailMessage.date.asc())).all():
            tmap.setdefault((mm.user_id, mm.thread_key or mm.message_id), []).append(mm)
        # one row per conversation: Procore's daily reminders for one package fold into a single row
        convs = {}
        for (owner_id, _k), ms in tmap.items():
            last = ms[-1]
            title = mail.short_subject(last.subject or "", p.name)
            g = convs.setdefault((owner_id, title.lower(), (last.from_email or "").lower()), {"keys": [], "ms": [], "title": title})
            g["keys"].append(_k)
            g["ms"].extend(ms)
        threads = []
        shown_ids = set()
        for (owner_id, _t, _f), g in convs.items():
            ms = sorted(g["ms"], key=lambda x: x.date or datetime.min.replace(tzinfo=timezone.utc))
            last = ms[-1]
            shown_ids.update(x.message_id for x in ms if x.message_id)
            owner = db.get(User, owner_id)
            manual = all(db.scalar(select(MailThreadLink.id).where(MailThreadLink.user_id == owner_id, MailThreadLink.thread_key == k))
                         is not None for k in g["keys"])
            who, org = mail.split_sender(last.from_name or "", last.from_email or "")
            threads.append({"subject": g["title"], "full": last.subject or "(no subject)", "date": last.date, "count": len(ms),
                            "mine": owner_id == user.id, "open": last.id, "owner": owner.name if owner else "",
                            "from": who, "org": org if org.lower() != who.lower() else "",
                            "owner_id": owner_id, "thread_keys": g["keys"], "manual": manual,
                            "can_remove": owner_id == user.id or user.sees_all,
                            "msgs": [{"from": mail.split_sender(x.from_name or "", x.from_email or "")[0], "date": x.date,
                                      "subject": x.subject, "text": mail.tidy_text(x.body_text[:20000])} for x in reversed(ms)]})
        threads.sort(key=lambda t: t["date"] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
        emails = [e for e in emails if e.get("mid") not in shown_ids]     # the same email already shows as a thread
    added_msg = ("Project added. It's scored and on the board like any other; add its plans below." if added == "project"
                 else f"{added} invite{'s' if added != '1' else ''} added to this project." if added.isdigit() else "")
    return render(request, "project.html", {"why": explain_score(ps), "emails": emails, "plan_links": links, "threads": threads, "emsg": emsg, "project_gcs": project_gcs, "msg": msg, "removed": removed_info,
        "added_msg": added_msg, "sorted_files": sorted_files, "reading": reading, "prop_info": prop_info,
        "has_plans": has_plans,
        "p": p, "ps": ps, "rows": rows, "companies": companies, "categories": CATEGORIES,
        "team": team, "history": history, "assignee": assignee,
        "folder": f"{folders.root()}{os.sep}{folder_name(p.name)}" if folders.enabled() else None})


def by_company(p, rows: list[dict]) -> list[dict]:
    """The project's invites and files grouped by GC, plus one group for files added by the team.

    Each GC gets its own invites (trade packages) and the files it posted. A file several GCs posted is
    stored once; each GC's list still shows it, marked as shared, and links to the stored copy."""
    live = [f for f in p.files if not f.deleted_at]
    stored_by_print = {}
    for f in live:
        if f.blob_sha256:
            stored_by_print.setdefault(f.fingerprint, f)
    gcs_by_print: dict[str, set] = {}
    for f in live:
        if f.invite is not None:
            gcs_by_print.setdefault(f.fingerprint, set()).add(f.invite.gc_id)

    def order(f):
        return (CATEGORIES.index(f.category) if f.category in CATEGORIES else 99, f.folder or "", f.name.lower())

    def entries(fs, gc_id=None):
        out, seen = [], set()
        for f in sorted(fs, key=order):
            if f.fingerprint in seen:               # same file twice under one GC (two trade packages)
                continue
            seen.add(f.fingerprint)
            others = len(gcs_by_print.get(f.fingerprint, set()) - {gc_id}) if gc_id is not None else 0
            out.append({"file": f, "stored": stored_by_print.get(f.fingerprint), "shared": others})
        return out

    groups: dict = {}
    for r in rows:
        i = r["inv"]
        g = groups.setdefault(i.gc_id, {"gc": i.gc, "name": r["gc"], "invites": [], "files": [], "contacts": []})
        g["invites"].append(r)
        if r["contact"] and r["contact"] not in g["contacts"]:
            g["contacts"].append(r["contact"])
    for f in live:
        if f.invite is not None and f.invite.gc_id in groups:
            groups[f.invite.gc_id]["files"].append(f)
    out = []
    for gc_id, g in groups.items():
        g["files"] = entries(g["files"], gc_id)
        g["bytes"] = sum(e["file"].size or 0 for e in g["files"])
        g["missing"] = sum(1 for e in g["files"] if not e["stored"])
        g["shared"] = sum(1 for e in g["files"] if e["shared"])
        out.append(g)
    out.sort(key=lambda g: (min((r["inv"].due_at or datetime.max for r in g["invites"]), default=datetime.max)
                            .replace(tzinfo=None), g["name"].lower()))
    team_all = entries([f for f in live if f.invite is None])
    if team_all:
        # Bid\Takeoff: only the newest Takeoff report and Internal check packet show; the rest sit under "Hidden"
        hide = takeoff_files.hidden_ids([e["file"] for e in team_all])
        out.append({"gc": None, "name": "Added by the team", "invites": [], "contacts": [],
                    "files": [e for e in team_all if e["file"].id not in hide],
                    "hidden": [e for e in team_all if e["file"].id in hide],
                    "bytes": sum(e["file"].size or 0 for e in team_all), "missing": 0, "shared": 0})
    return out


@app.post("/projects/{pid}/update")
def update_project(pid: int, stage: str = Form(...), assignee: str = Form(""), notes: str = Form(""),
                   awarded_gc: str = Form(""), user: CurrentUser = Depends(current_user)):
    if stage not in STAGE_LABELS:
        raise HTTPException(400, "Unknown stage")
    with session_scope() as db:
        p = project_for(db, pid, user)
        gcs.set_stage(db, p, stage, lambda text: log(db, p.id, user, text))
        if p.decision == "won" and awarded_gc.isdigit():
            gid = int(awarded_gc)
            if gid not in {c.id for c in gcs.gcs_of(p)}:
                raise HTTPException(400, "That GC didn't invite Forte to this project")
            if gid != p.awarded_gc_id:
                p.awarded_gc_id = gid
                log(db, p.id, user, f"recorded the win through {db.get(Company, gid).name}")
        new_assignee = int(assignee) if assignee.isdigit() else None
        if not user.can_assign:
            new_assignee = p.assignee_id      # estimators can't reassign; the form doesn't offer it
        _assign(db, p, new_assignee, user)
        if notes != p.notes:
            log(db, p.id, user, "edited the notes")
            p.notes = notes
    return RedirectResponse(f"/projects/{pid}", status_code=303)


def _assign(db, p, new_assignee: int | None, user: CurrentUser) -> bool:
    """Set a project's estimator and log it. Returns True if it changed."""
    if new_assignee == p.assignee_id:
        return False
    if new_assignee is not None:
        u = db.get(User, new_assignee)
        if u is None or not u.active:
            raise HTTPException(400, "Unknown estimator")
    name = db.get(User, new_assignee).name if new_assignee else None
    log(db, p.id, user, f"assigned it to {name}" if name else "removed the estimator")
    p.assignee_id = new_assignee
    return True


@app.post("/projects/{pid}/assign")
def assign_one(pid: int, assignee: str = Form(""), user: CurrentUser = Depends(lead_user)):
    """Change one project's estimator straight from the bid board (no page reload)."""
    with session_scope() as db:
        p = project_for(db, pid, user)
        _assign(db, p, int(assignee) if assignee.isdigit() else None, user)
        name = p.assignee.name if p.assignee_id and db.get(User, p.assignee_id) else None
    return JSONResponse({"ok": True, "name": name})


@app.post("/projects/assign")
async def assign_many(request: Request, user: CurrentUser = Depends(lead_user)):
    """Assign (or unassign) several projects at once from the bid board's checkboxes."""
    form = await request.form()
    ids = [int(x) for x in form.getlist("project") if str(x).isdigit()]
    assignee = str(form.get("assignee", ""))
    nxt = safe_next(str(form.get("next", "/board")))
    if assignee not in ("", "none") and not assignee.isdigit():
        raise HTTPException(400, "Pick an estimator")
    new = int(assignee) if assignee.isdigit() else None
    changed = 0
    with session_scope() as db:
        for pid in ids:
            changed += _assign(db, project_for(db, pid, user), new, user)
    sep = "&" if "?" in nxt else "?"
    return RedirectResponse(f"{nxt}{sep}assigned={changed}", status_code=303)


@app.post("/projects/{pid}/files")
async def upload(pid: int, files: list[UploadFile], category: str = Form("Drawings"),
                 user: CurrentUser = Depends(current_user)):
    if category not in CATEGORIES:
        raise HTTPException(400, "Unknown category")
    with session_scope() as db:
        p = project_for(db, pid, user)
        names = []
        for up in files:
            if up.filename:
                add_upload(db, p, up.filename, up.file, category,
                           up.content_type or "application/octet-stream")
                names.append(up.filename)
        if names:
            log(db, p.id, user, f"uploaded {', '.join(names)} ({category})")
    return RedirectResponse(f"/projects/{pid}#files", status_code=303)


@app.post("/files/{fid}/relevance")
def set_relevance(fid: int, value: str = Form(...), user: CurrentUser = Depends(current_user)):
    """Mark a file important (key) or not ours by hand, or hand it back to the automatic sorting."""
    if value not in ("key", "not", "auto"):
        raise HTTPException(400, "Unknown choice")
    with session_scope() as db:
        f = db.get(File, fid)
        if f is None:
            raise HTTPException(404)
        p = project_for(db, f.project_id, user)
        for twin in p.files:
            if twin.fingerprint == f.fingerprint:
                twin.relevance = None if value == "auto" else value
        log(db, p.id, user, {"key": f"marked {f.name} as key for Forte", "not": f"marked {f.name} as not ours",
                             "auto": f"put {f.name} back to automatic sorting"}[value])
        pid = p.id
    return RedirectResponse(f"/projects/{pid}#sorted", status_code=303)


@app.get("/files/{fid}")
def download(fid: int, user: CurrentUser = Depends(current_user)):
    with session_scope() as db:
        f = db.get(File, fid)
        if f is None or f.blob is None or not can_see(user, f.project):
            raise HTTPException(404, "File not stored yet")
        key, name, ctype, size = f.blob.storage_key, f.name, f.blob.content_type, f.blob.size
    inline = ctype in INLINE_TYPES   # anything else downloads instead of opening in the browser
    media = ctype if inline else "application/octet-stream"
    disposition = f"{'inline' if inline else 'attachment'}; filename*=UTF-8''{quote(name)}"
    storage = get_storage()
    local_path = storage.local_path(key) if hasattr(storage, "local_path") else None
    if local_path is not None:
        # Sends the size (so the browser shows progress) and answers range requests, so Chrome's PDF
        # viewer can show the first pages of a "fast web view" PDF before the rest has arrived.
        return FileResponse(local_path, media_type=media, headers={"Content-Disposition": disposition,
                                                                   "Cache-Control": "private, max-age=3600"})
    headers = {"Content-Disposition": disposition}
    if size:
        headers["Content-Length"] = str(size)
    return StreamingResponse(storage.open(key), media_type=media, headers=headers)


# ---------- general contractors ----------

GC_SORTS = {"name": ("GC", "asc"), "projects": ("Invited", "desc"), "open": ("Open now", "desc"),
            "bids": ("Bid", "desc"), "won": ("Won", "desc"), "rate": ("Win rate", "desc"),
            "last": ("Last invite", "desc"), "contacts": ("Contacts", "desc")}


@app.get("/gcs", response_class=HTMLResponse)
def gc_list(request: Request, sort: str = "open", dir: str = "", q: str = "",
            user: CurrentUser = Depends(current_user)):
    if sort not in GC_SORTS:
        sort = "open"
    if dir not in ("asc", "desc"):
        dir = GC_SORTS[sort][1]
    with session_scope() as db:
        allowed = visible_gc_ids(db, user)
        # an estimator's GC list counts only their own projects
        rows = list(gcs.stats(db, utcnow(), None if allowed is None else list(allowed),
                              visible=None if allowed is None else (lambda p: can_see(user, p))).values())
        if q.strip():
            rows = [r for r in rows if q.strip().lower() in r.company.name.lower()]
        value = {"name": lambda r: r.company.name.lower(), "projects": lambda r: len(r.projects),
                 "open": lambda r: r.open_now, "bids": lambda r: r.bids + (r.company.past_bids or 0),
                 "won": lambda r: r.wins_total, "rate": lambda r: r.win_rate, "last": lambda r: r.last_invite,
                 "contacts": lambda r: r.contacts}[sort]
        base = sorted(rows, key=lambda r: r.company.name.lower())
        filled = [r for r in base if value(r) is not None]
        rows = sorted(filled, key=value, reverse=dir == "desc") + [r for r in base if value(r) is None]
        total = db.scalar(select(func.count()).select_from(Company)) if allowed is None else len(allowed)
    return render(request, "gcs.html", {"rows": rows, "sort": sort, "dir": dir, "q": q, "SORTS": GC_SORTS,
                                        "total": total})


def _gc_or_404(db, gid: int, user: CurrentUser) -> Company:
    c = db.get(Company, gid)
    allowed = visible_gc_ids(db, user)
    if c is None or (allowed is not None and gid not in allowed):
        raise HTTPException(404)
    return c


@app.get("/gcs/{gid}", response_class=HTMLResponse)
def gc_page(request: Request, gid: int, user: CurrentUser = Depends(current_user), msg: str = ""):
    now = utcnow()
    with session_scope() as db:
        c = _gc_or_404(db, gid, user)
        st = gcs.stats(db, now, [gid], visible=None if user.sees_all else (lambda p: can_see(user, p)))[gid]
        projects = []
        for p in st.projects:
            if not can_see(user, p):
                continue
            mine = [i for i in p.invites if i.gc_id == gid]
            due = min((aware(i.due_at) for i in mine if i.due_at), default=None)
            first = min(aware(i.first_seen) for i in mine)
            result = ""
            if p.decision == "won":
                credited = gcs.credited_gc_id(p)
                result = "won with this GC" if credited == gid else ("won, GC not picked" if credited is None
                                                                      else "won through another GC")
            projects.append({"p": p, "due": due, "first": first, "trades": sorted({i.trade for i in mine}),
                             "assignee": p.assignee.name if p.assignee else None, "result": result})
        projects.sort(key=lambda r: r["first"], reverse=True)
        contacts = [x for x in c.contacts if x.active]
        notes = [{"at": n.at, "who": n.user.name if n.user else "System", "text": n.text}
                 for n in gcs.notes_for(db, gid)]
        counts = {x.id: len(gcs.contact_projects(x)) for x in contacts}
        emails = [{"at": e.received_at, "from": e.from_name or e.from_email, "subject": e.subject,
                   "project": e.project if (e.project and can_see(user, e.project)) else None}
                  for e in db.scalars(select(EmailMessage).where(EmailMessage.company_id == gid)
                                      .order_by(EmailMessage.received_at.desc()).limit(25)).all()]
    return render(request, "gc.html", {"c": c, "st": st, "projects": projects, "contacts": contacts,
                                       "notes": notes, "counts": counts, "msg": msg, "emails": emails})


@app.post("/gcs/{gid}/notes")
def gc_add_note(gid: int, text: str = Form(...), user: CurrentUser = Depends(current_user)):
    if not text.strip():
        return RedirectResponse(f"/gcs/{gid}#notes", status_code=303)
    with session_scope() as db:
        _gc_or_404(db, gid, user)
        gcs.add_note(db, gid, text, user.id)
    return RedirectResponse(f"/gcs/{gid}#notes", status_code=303)


@app.post("/gcs/{gid}/history")
def gc_history(gid: int, past_bids: str = Form("0"), past_wins: str = Form("0"), past_note: str = Form(""),
               user: CurrentUser = Depends(lead_user)):
    try:
        bids, wins = int(past_bids or 0), int(past_wins or 0)
    except ValueError:
        return RedirectResponse(f"/gcs/{gid}?msg={quote('Use whole numbers for bids and wins.')}#history", status_code=303)
    if bids < 0 or wins < 0 or wins > bids or bids > 100000:
        return RedirectResponse(f"/gcs/{gid}?msg={quote('Wins can’t be more than bids decided.')}#history",
                                status_code=303)
    with session_scope() as db:
        c = _gc_or_404(db, gid, user)
        if (bids, wins, past_note.strip()) != (c.past_bids, c.past_wins, c.past_note):
            c.past_bids, c.past_wins, c.past_note = bids, wins, past_note.strip()[:500]
            gcs.add_note(db, gid, f"Set past history to {wins} won of {bids} bids decided"
                         + (f" ({c.past_note})" if c.past_note else "") + ".", user.id)
    return RedirectResponse(f"/gcs/{gid}#history", status_code=303)


@app.post("/gcs/{gid}/contacts")
def gc_add_contact(gid: int, name: str = Form(...), role: str = Form(""), email: str = Form(""),
                   phone: str = Form(""), user: CurrentUser = Depends(current_user)):
    if not name.strip():
        return RedirectResponse(f"/gcs/{gid}?msg={quote('Enter the contact’s name.')}#contacts", status_code=303)
    with session_scope() as db:
        _gc_or_404(db, gid, user)
        x = Contact(company_id=gid, name=name.strip()[:200], role=role.strip()[:120], email=email.strip()[:200],
                    phone=phone.strip()[:60], source="manual")
        db.add(x)
        db.flush()
        gcs.add_note(db, gid, f"Added contact {x.name}" + (f" ({x.role})" if x.role else "") + ".", user.id)
    return RedirectResponse(f"/gcs/{gid}#contacts", status_code=303)


def _contact_or_404(db, cid: int, user: CurrentUser) -> Contact:
    x = db.get(Contact, cid)
    allowed = visible_gc_ids(db, user)
    if x is None or (allowed is not None and x.company_id not in allowed):
        raise HTTPException(404)
    return x


@app.get("/contacts/{cid}", response_class=HTMLResponse)
def contact_page(request: Request, cid: int, user: CurrentUser = Depends(current_user)):
    with session_scope() as db:
        x = _contact_or_404(db, cid, user)
        c = x.company
        notes = [{"at": n.at, "who": n.user.name if n.user else "System", "text": n.text}
                 for n in gcs.notes_for(db, c.id, cid)]
        projects = sorted([p for p in gcs.contact_projects(x) if can_see(user, p)], key=lambda p: p.name)
    return render(request, "contact.html", {"x": x, "c": c, "notes": notes, "projects": projects})


@app.post("/contacts/{cid}")
def contact_update(cid: int, name: str = Form(...), role: str = Form(""), email: str = Form(""),
                   phone: str = Form(""), user: CurrentUser = Depends(current_user)):
    with session_scope() as db:
        x = _contact_or_404(db, cid, user)
        new = (name.strip()[:200] or x.name, role.strip()[:120], email.strip()[:200], phone.strip()[:60])
        old = (x.name, x.role, x.email, x.phone)
        if new != old:
            changed = [label for label, a, b in zip(("name", "role", "email", "phone"), old, new) if a != b]
            x.name, x.role, x.email, x.phone = new
            gcs.add_note(db, x.company_id, f"Updated {', '.join(changed)}.", user.id, contact_id=cid)
    return RedirectResponse(f"/contacts/{cid}", status_code=303)


@app.post("/contacts/{cid}/notes")
def contact_add_note(cid: int, text: str = Form(...), user: CurrentUser = Depends(current_user)):
    with session_scope() as db:
        x = _contact_or_404(db, cid, user)
        if text.strip():
            gcs.add_note(db, x.company_id, text, user.id, contact_id=cid)
    return RedirectResponse(f"/contacts/{cid}#notes", status_code=303)


@app.post("/contacts/{cid}/remove")
def contact_remove(cid: int, user: CurrentUser = Depends(current_user)):
    """Hide a contact (e.g. they left the company). Their notes and history are kept."""
    with session_scope() as db:
        x = _contact_or_404(db, cid, user)
        if x.active:
            x.active = False
            gcs.add_note(db, x.company_id, f"Removed contact {x.name}.", user.id)
        gid = x.company_id
    return RedirectResponse(f"/gcs/{gid}#contacts", status_code=303)


@app.post("/contacts/{cid}/restore")
def contact_restore(cid: int, user: CurrentUser = Depends(current_user)):
    with session_scope() as db:
        x = _contact_or_404(db, cid, user)
        if not x.active:
            x.active = True
            gcs.add_note(db, x.company_id, f"Restored contact {x.name}.", user.id)
    return RedirectResponse(f"/contacts/{cid}", status_code=303)


# ---------- Email section: each person's own mailbox ----------

def _my_account(db, user):
    from ..models import MailAccount
    return db.scalar(select(MailAccount).where(MailAccount.user_id == user.id))


def _own_message(db, user, mid: int):
    from ..models import MailMessage
    m = db.get(MailMessage, mid)
    if m is None or m.user_id != user.id:
        raise HTTPException(404)
    return m


def _people(lst):
    return ", ".join((n or a) for n, a in (lst or []))


def _mail_nav(db, user, acct, unread: dict | None = None) -> dict:
    """What the Email folder menu needs: folders in the person's order, the GCs group, counts."""
    from .. import mailbox
    from ..models import EmailMessage, MailMessage
    folders = acct.folders or [["INBOX", "inbox"]]
    if unread is None:
        unread = dict(db.execute(select(MailMessage.folder, func.count(MailMessage.id))
                                 .where(MailMessage.user_id == user.id, MailMessage.seen.is_(False))
                                 .group_by(MailMessage.folder)).all())
    review = db.scalar(select(func.count(EmailMessage.id)).where(EmailMessage.kind == "review", EmailMessage.dismissed.is_(False))) if user.sees_all else 0
    bids = db.scalar(select(func.count(func.distinct(MailMessage.thread_key))).where(MailMessage.user_id == user.id, MailMessage.project_id.is_not(None)))
    gc_root = next((n for n, r in folders if not r and n.split("/")[-1].split(".")[-1] == mailbox.GC_PARENT), None)
    is_gc = lambda n: bool(gc_root) and (n.startswith(gc_root + ".") or n.startswith(gc_root + "/"))
    flist = [{"name": n, "role": r, "label": (r.title() if r else n.split("/")[-1].split(".")[-1]), "unread": unread.get(n, 0)}
             for n, r in folders if n != gc_root and not is_gc(n)]
    gc_list = sorted(({"name": n, "label": n.split("/")[-1].split(".")[-1], "unread": unread.get(n, 0)}
                      for n, r in folders if is_gc(n)), key=lambda f: f["label"].lower())
    order = acct.folder_order or {}
    def arrange(lst, group):              # the order set by dragging; folders not placed yet keep their usual spot
        pos = {n: i for i, n in enumerate(order.get(group) or [])}
        return [f for _, f in sorted(enumerate(lst), key=lambda t: (pos.get(t[1]["name"], len(pos) + t[0]), t[0]))]
    if gc_root and gc_list:               # the GCs group sits in the main list, right under the Inbox unless moved
        at = next((i + 1 for i, f in enumerate(flist) if f["role"] == "inbox" or f["name"].upper() == "INBOX"), 0)
        flist.insert(at, {"name": gc_root, "role": "", "label": mailbox.GC_PARENT, "unread": 0, "gc_group": True})
    flist, gc_list = arrange(flist, "main"), arrange(gc_list, "gc")
    return {"folders": flist, "gc_folders": gc_list, "gc_root": gc_root, "review": review, "bids": bids}


def _mail_list_ctx(db, user, acct, folder: str = "", q: str = "", view: str = "", page: int = 1, show: str = "", msg: str = "") -> dict:
    """Everything the folder menu and the message list need (shared by the list and an open email)."""
    from .. import mailbox
    from ..models import EmailMessage, MailMessage
    per = 50
    page = max(1, int(page or 1))
    folders = acct.folders or [["INBOX", "inbox"]]
    if not folder and view != "bids":
        folder = next((n for n, r in folders if r == "inbox"), folders[0][0])
    unread = dict(db.execute(select(MailMessage.folder, func.count(MailMessage.id))
                             .where(MailMessage.user_id == user.id, MailMessage.seen.is_(False))
                             .group_by(MailMessage.folder)).all())
    base = select(MailMessage).where(MailMessage.user_id == user.id)
    if view == "bids":
        base = base.where(MailMessage.project_id.is_not(None))
    elif view == "starred":
        base = base.where(MailMessage.flagged.is_(True))
    else:
        base = base.where(MailMessage.folder == folder)
    if q.strip():
        like = f"%{q.strip()}%"
        base = select(MailMessage).where(MailMessage.user_id == user.id, or_(
            MailMessage.subject.ilike(like), MailMessage.from_email.ilike(like), MailMessage.from_name.ilike(like),
            MailMessage.body_text.ilike(like)))
    if show == "unread":
        base = base.where(MailMessage.seen.is_(False))
    rows = db.scalars(base.order_by(MailMessage.date.desc()).limit(2000)).all()
    threads, seen_keys = [], set()
    for m in rows:                                     # newest message per thread
        key = m.thread_key or m.message_id or str(m.id)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        threads.append(m)
    total = len(threads)
    threads = threads[(page - 1) * per: page * per]
    counts = dict(db.execute(select(MailMessage.thread_key, func.count(MailMessage.id))
                             .where(MailMessage.user_id == user.id, MailMessage.thread_key.in_([t.thread_key for t in threads]))
                             .group_by(MailMessage.thread_key)).all())
    unread_threads = {k for (k,) in db.execute(select(MailMessage.thread_key).where(
        MailMessage.user_id == user.id, MailMessage.seen.is_(False), MailMessage.thread_key.in_([t.thread_key for t in threads]))).all()}
    from ..models import MailDraft
    role = next((r for n, r in folders if n == folder), "")
    board_drafts = []
    if role == "drafts" and not q and not view:
        drs = db.scalars(select(MailDraft).where(MailDraft.user_id == user.id).order_by(MailDraft.updated_at.desc())).all()
        hide = {d.server_mid for d in drs if d.server_mid} | {d.replaces_mid for d in drs if d.replaces_mid}
        threads = [t for t in threads if t.message_id not in hide]
        board_drafts = [{"id": d.id, "to": d.to or "(no recipients)", "subject": d.subject or "(no subject)", "date": d.updated_at,
                         "project": (db.get(Project, d.project_id).name if d.project_id and db.get(Project, d.project_id) else "")} for d in drs]
    items = [{"id": t.id, "from": (("To: " + _people(t.to)) if t.outgoing else mail.split_sender(t.from_name or "", t.from_email or "")[0]),
              "addr": ((t.to[0][1] if t.to else "") if t.outgoing else (t.from_email or "")), "key": t.thread_key or t.message_id or str(t.id),
              "subject": t.subject or "(no subject)",
              "snippet": html.unescape(t.snippet or ""), "date": t.date, "unread": t.thread_key in unread_threads, "flagged": t.flagged,
              "count": counts.get(t.thread_key, 1), "attach": bool(t.attachments), "project": t.project.name if t.project else "",
              "project_id": t.project_id, "draft": role == "drafts"} for t in threads]
    nav = _mail_nav(db, user, acct, unread)
    gc_root = nav["gc_root"]
    ctx = nav | {
           "folder": folder, "view": view, "q": q, "items": items, "page": page, "pages": max(1, -(-total // per)), "total": total,
           "acct": {"email": acct.email, "last_sync": acct.last_sync, "error": acct.last_error},
           "msg": msg, "status": mailbox.status.get(user.id, {}), "role": role, "board_drafts": board_drafts,
           "can_manage": bool(folder) and role not in mailbox.SPECIAL and folder.upper() != "INBOX" and not view and not q,
           "move_to": [(n, (r.title() if r else n.split("/")[-1].split(".")[-1])) for n, r in folders
                       if r not in ("sent", "drafts") and n != gc_root],
           "list_url": "/mail?" + "&".join(f"{k}={quote(str(v), safe='')}" for k, v in
                                       (("folder", folder), ("view", view), ("q", q), ("show", show), ("page", page if page > 1 else "")) if v),
           "show": show, "unread_here": unread.get(folder, 0)}
    return ctx


@app.get("/mail", response_class=HTMLResponse)
def mail_home(request: Request, folder: str = "", q: str = "", view: str = "", page: int = 1, msg: str = "", show: str = "",
              user: CurrentUser = Depends(current_user)):
    from .. import mailbox
    with session_scope() as db:
        acct = _my_account(db, user)
        if not mailbox.ready(acct):
            return render(request, "mail_setup_needed.html", {"acct": acct})
        ctx = _mail_list_ctx(db, user, acct, folder, q, view, page, show, msg)
    return render(request, "mail.html", ctx)


@app.post("/mail/sync")
async def mail_sync(request: Request, user: CurrentUser = Depends(current_user)):
    from .. import mailbox
    form = await request.form()
    mailbox.sync_in_background(user.id)
    return RedirectResponse(safe_next(form.get("back", "/mail")) + ("&" if "?" in form.get("back", "") else "?") + "msg=" + quote("Checking for new mail…"), status_code=303)


@app.get("/mail/status")
def mail_status(user: CurrentUser = Depends(current_user)):
    """Where this person's mail check is, for the Email page to watch."""
    from .. import mailbox
    from ..models import MailAccount
    st = dict(mailbox.status.get(user.id) or {})
    with session_scope() as db:
        acct = db.scalar(select(MailAccount).where(MailAccount.user_id == user.id))
        last = acct.last_sync if acct else None
    iso = lambda d: d.isoformat() if d else None
    return JSONResponse({"state": st.get("state") or "idle", "message": st.get("message") or "",
                         "finished": iso(st.get("finished")), "new": st.get("new") or 0, "last_sync": iso(last)},
                        headers={"Cache-Control": "no-store"})


def _mail_back(v: str | None) -> str:
    """The list a thread was opened from (an Email folder, search, Bid threads, or a project page), if it's safe."""
    v = (v or "").strip()
    if not v or safe_next(v) != v or v.startswith("/mail/t/") or not (v.startswith("/mail") or v.startswith("/projects/")):
        return ""
    return v


def _thread_url(mid: int, back: str = "", msg: str = "", **extra) -> str:
    q = {k: v for k, v in {"msg": msg, "back": _mail_back(back), **extra}.items() if v}
    return f"/mail/t/{mid}" + ("?" + "&".join(f"{k}={quote(str(v), safe='')}" for k, v in q.items()) if q else "")


def _back_label(back: str, labels: dict) -> str:
    from urllib.parse import parse_qs, urlsplit
    u = urlsplit(back)
    if u.path.startswith("/projects/"):
        return "Project"
    qs = {k: v[0] for k, v in parse_qs(u.query).items()}
    if qs.get("q"):
        return "Search results"
    if qs.get("view") == "bids":
        return "Bid threads"
    if qs.get("view") == "starred":
        return "Starred"
    return labels.get(qs.get("folder") or "INBOX", qs.get("folder") or "Inbox")


@app.get("/mail/t/{mid}", response_class=HTMLResponse)
def mail_thread(request: Request, mid: int, images: int = 0, msg: str = "", back: str = "",
                user: CurrentUser = Depends(current_user)):
    from .. import mailbox
    from ..models import MailMessage
    with session_scope() as db:
        m = _own_message(db, user, mid)
        key = m.thread_key or m.message_id
        msgs = db.scalars(select(MailMessage).where(MailMessage.user_id == user.id, MailMessage.thread_key == key)
                          .order_by(MailMessage.date.asc())).all() if key else [m]
        unseen = [x.id for x in msgs if not x.seen]
        pid = next((x.project_id for x in msgs if x.project_id), None)
        projects = [(p.id, p.name) for p in db.scalars(select(Project).order_by(Project.name)).all() if can_see(user, p)]
        items = [{"id": x.id, "from": x.from_name or x.from_email, "addr": x.from_email, "to": _people(x.to), "cc": _people(x.cc),
                  "date": x.date, "text": x.body_text, "html": bool(x.body_html), "remote": mailbox.has_remote_images(x),
                  "atts": [a for a in (x.attachments or []) if not (a[4] and str(a[3]).startswith("image/") and a[4] in (x.body_html or ""))],
                  "flagged": x.flagged, "folder": x.folder, "outgoing": x.outgoing, "pending": x.uid < 0} for x in msgs]
        acct = _my_account(db, user)
        move_to = [n for n, r in (acct.folders or []) if r not in ("sent", "drafts")]
        manual = mailbox.is_manual(db, user.id, key) if key else False
        labels = {n: (r.title() if r else n.split("/")[-1].split(".")[-1]) for n, r in (acct.folders or [])}
        home = next((x.folder for x in reversed(msgs) if not x.outgoing), m.folder)   # a reply's thread lives in the Inbox, not Sent
        back = _mail_back(back) or "/mail?folder=" + quote(home or "INBOX", safe="")
        from urllib.parse import parse_qs, urlsplit
        bq = {k: v[0] for k, v in parse_qs(urlsplit(back).query).items()} if back.startswith("/mail") else {}
        lst = _mail_list_ctx(db, user, acct, bq.get("folder") or ("" if bq.get("view") or bq.get("q") else home),
                             bq.get("q", ""), bq.get("view", ""), bq.get("page", 1) if str(bq.get("page", "1")).isdigit() else 1,
                             bq.get("show", ""), msg)
        for it in lst["items"]:                        # the open conversation reads as read in the list already
            if it["key"] == (key or ""):
                it["unread"] = False
        ctx = lst | {"check_back": back, "open_key": key or "",
                     "subject": msgs[-1].subject or "(no subject)", "msgs_view": items, "last": msgs[-1].id, "project_id": pid,
                     "thread_move_to": move_to, "manual": manual, "cur_folder": msgs[-1].folder, "back": back,
                     "back_label": _back_label(back, labels), "project_name": db.get(Project, pid).name if pid else "",
                     "projects": projects, "images": images, "flagged": items[-1]["flagged"],
                     "can_see_project": bool(pid and can_see(user, db.get(Project, pid)))}
    for x in unseen:                                   # opening a thread marks it read (on the server too)
        threading.Thread(target=mailbox.set_flag, args=(user.id, x, "seen", True), daemon=True).start()
    return render(request, "mail_thread.html", ctx)


@app.get("/mail/m/{mid}/html", response_class=HTMLResponse)
def mail_html(mid: int, images: int = 0, user: CurrentUser = Depends(current_user)):
    from .. import mailbox
    with session_scope() as db:
        m = _own_message(db, user, mid)
        body = mailbox.safe_html(m, bool(images))
    return HTMLResponse(body, headers={"Content-Security-Policy": "default-src 'none'; img-src 'self' data:" + (" https: http:" if images else "")
                                       + "; style-src 'unsafe-inline'; font-src data:; sandbox allow-popups allow-popups-to-escape-sandbox allow-same-origin",
                                       "X-Frame-Options": "SAMEORIGIN", "Referrer-Policy": "no-referrer"})


@app.get("/mail/m/{mid}/att/{part}")
def mail_attachment(mid: int, part: int, user: CurrentUser = Depends(current_user)):
    from fastapi.responses import Response
    from .. import mailbox
    try:
        name, ctype, data = mailbox.attachment(user.id, mid, part)
    except PermissionError:
        raise HTTPException(404)
    except Exception as e:
        raise HTTPException(502, f"Couldn't get the attachment from the mail server: {e}")
    return Response(data, media_type="application/octet-stream",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}", "X-Content-Type-Options": "nosniff"})


@app.get("/mail/m/{mid}/cid/{cid}")
def mail_inline_image(mid: int, cid: str, user: CurrentUser = Depends(current_user)):
    from fastapi.responses import Response
    from .. import mailbox
    try:
        ctype, data = mailbox.attachment_by_cid(user.id, mid, cid)
    except PermissionError:
        raise HTTPException(404)
    except Exception:
        raise HTTPException(404)
    if not ctype.startswith("image/") or ctype == "image/svg+xml":
        raise HTTPException(404)
    return Response(data, media_type=ctype, headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=86400"})


@app.post("/mail/m/{mid}/att/{part}/save")
def mail_attachment_save(request: Request, mid: int, part: int, user: CurrentUser = Depends(current_user)):
    import io as _io
    from .. import mailbox
    from ..normalize import file_category
    with session_scope() as db:
        m = _own_message(db, user, mid)
        if not m.project_id:
            raise HTTPException(400, "Link the thread to a project first.")
        project = project_for(db, m.project_id, user)
        pid, subject = project.id, m.subject
    name, ctype, data = mailbox.attachment(user.id, mid, part)
    with session_scope() as db:
        project = project_for(db, pid, user)
        cat = file_category(name)
        add_upload(db, project, name, _io.BytesIO(data), cat if cat in CATEGORIES else "Other", ctype or "application/octet-stream")
        log(db, pid, user, f"saved {name} from the email “{subject[:100]}”")
    return RedirectResponse(_thread_url(mid, request.query_params.get("back", ""), name + " saved to the project."), status_code=303)


@app.post("/mail/m/{mid}/flag")
async def mail_flag(request: Request, mid: int, user: CurrentUser = Depends(current_user)):
    from .. import mailbox
    form = await request.form()
    flag = form.get("flag", "flagged")
    if flag not in ("flagged", "seen"):
        raise HTTPException(400)
    try:
        mailbox.set_flag(user.id, mid, flag, form.get("on") == "1")
    except PermissionError:
        raise HTTPException(404)
    back = _mail_back(form.get("back"))
    if form.get("leave") == "1":                    # Mark unread: back to the list it came from
        return RedirectResponse(back or "/mail", status_code=303)
    return RedirectResponse(_thread_url(mid, back), status_code=303)


@app.post("/mail/m/{mid}/move")
async def mail_move(request: Request, mid: int, user: CurrentUser = Depends(current_user)):
    from .. import mailbox
    form = await request.form()
    role, folder = form.get("role", ""), form.get("folder", "")
    if not folder and role not in ("trash", "archive", "inbox"):
        raise HTTPException(400)
    try:
        if not folder:
            with session_scope() as db:
                folder = mailbox.folder_for(_my_account(db, user), role) or ""
            if not folder:
                raise RuntimeError(f"No {role} folder was found in this mailbox.")
        dest = mailbox.move_thread(user.id, mid, folder)
    except PermissionError:
        raise HTTPException(404)
    except Exception as e:
        return RedirectResponse(_thread_url(mid, form.get("back", ""), str(e)), status_code=303)
    back = _mail_back(form.get("back")) or "/mail"
    return RedirectResponse(back + ("&" if "?" in back else "?") + "msg=" + quote("Moved to " + dest + "."), status_code=303)


@app.post("/mail/m/{mid}/link")
async def mail_link(request: Request, mid: int, user: CurrentUser = Depends(current_user)):
    from .. import mailbox
    form = await request.form()
    raw = form.get("project_id", "")
    with session_scope() as db:
        m = _own_message(db, user, mid)
        pid = None
        if str(raw).isdigit():
            pid = project_for(db, int(raw), user).id
        old = m.project_id
        mailbox.link_thread(db, user.id, m.thread_key or m.message_id, pid, set_by=user.id)
        if pid:
            log(db, pid, user, f"linked the email thread “{m.subject[:100]}”")
        if old and old != pid:
            log(db, old, user, f"removed the email thread “{m.subject[:100]}” from this project")
    msg = ("Linked to the project. Later replies in this thread stay linked." if pid else
           "Not linked to any project. Automatic linking won't add it back.")
    return RedirectResponse(_thread_url(mid, form.get("back", ""), msg), status_code=303)


@app.post("/projects/{pid}/threads/remove")
async def project_thread_remove(request: Request, pid: int, user: CurrentUser = Depends(current_user)):
    """Take an email thread off a project (from the project page). The mailbox owner, or a lead and up, can do it."""
    from .. import mailbox
    from ..models import MailMessage
    form = await request.form()
    owner = int(form.get("owner", "0") or 0)
    keys = [k for k in form.getlist("thread") if k]      # a row can hold several threads (repeated reminders)
    with session_scope() as db:
        project_for(db, pid, user)
        if owner != user.id and not user.sees_all:
            raise HTTPException(403, "Only the mailbox owner or a lead estimator can remove someone's email from a project.")
        subject = None
        for key in keys:
            m = db.scalar(select(MailMessage).where(MailMessage.user_id == owner, MailMessage.thread_key == key,
                                                    MailMessage.project_id == pid).limit(1))
            if m is None:
                continue
            subject = subject or m.subject
            mailbox.link_thread(db, owner, key, None, set_by=user.id)
        if subject is None:
            raise HTTPException(404)
        log(db, pid, user, f"removed the email thread “{subject[:100]}” from this project")
    return RedirectResponse(f"/projects/{pid}?emsg={quote('Email thread removed from this project. It stays in the mailbox.')}#email",
                            status_code=303)


def _compose_defaults(db, user, reply: int | None, all_: bool, forward: int | None, project: int | None, gc: int | None):
    """Starting values for a new email. The body is HTML for the rich-text editor."""
    from .. import mailbox
    acct = _my_account(db, user)
    d = {"to": "", "cc": "", "bcc": "", "subject": "", "body": "", "reply_to": "", "forward_of": "", "project_id": project or "",
         "company_id": gc or "", "proposal_gc": "", "fwd_atts": [], "proposal": None, "attach_proposal": True,
         "project_files": [], "uploads": [], "draft_id": "", "replaces_mid": ""}
    sig = mailbox.signature_html(acct)
    if reply:
        o = _own_message(db, user, reply)
        me = (acct.email or acct.username).lower() if acct else ""
        d["to"] = ", ".join(a for _, a in (o.to or [])) if o.outgoing else o.from_email
        if all_:
            others = [a for _, a in (o.to or []) + (o.cc or []) if a.lower() not in (me, o.from_email)]
            d["cc"] = ", ".join(dict.fromkeys(others))
        subj = o.subject or ""
        d["subject"] = subj if re.match(r"(?i)^re:", subj) else f"Re: {subj}"
        d["body"] = "<p><br></p>" + sig + mailbox.quote_html(o)
        d["reply_to"] = o.id
        d["project_id"] = o.project_id or d["project_id"]
    elif forward:
        o = _own_message(db, user, forward)
        subj = o.subject or ""
        d["subject"] = subj if re.match(r"(?i)^fwd?:", subj) else f"Fwd: {subj}"
        d["body"] = "<p><br></p>" + sig + mailbox.forward_html(o)
        d["forward_of"] = o.id
        d["fwd_atts"] = [[a[0], a[1], True] for a in (o.attachments or [])]
        d["project_id"] = o.project_id or d["project_id"]
    else:
        d["body"] = "<p><br></p>" + sig
    if project and gc:            # a proposal for one GC
        p = project_for(db, project, user)
        prop = proposals.for_project(db, p)
        company = db.get(Company, gc)
        if prop is not None and company is not None:
            invs = [i for i in p.invites if i.gc_id == gc]
            emails = list(dict.fromkeys(i.contact.email for i in invs if i.contact and i.contact.email))
            first = next((i.contact.name.split()[0] for i in invs if i.contact and i.contact.name), "")
            trades = ", ".join(sorted({i.trade for i in invs if i.trade_group in ("Envelope", "Site")})) or "exterior"
            e = html.escape
            d.update(to=", ".join(emails), subject=f"Proposal {prop.number} – {p.name} – {proposals.COMPANY}",
                     body=(f"<p>Hi {e(first or 'there')},</p><p>Attached is {e(proposals.COMPANY)}'s proposal for {e(trades)} on {e(p.name)}. "
                           "Let me know if you have any questions or need anything else for your bid.</p><p>Thank you,</p>"
                           + (sig or f"<p>{e(user.name)}</p>")),
                     proposal_gc=gc, company_id=gc, project_id=p.id,
                     proposal={"number": prop.number, "gc": company.name, "file": proposals.file_name(prop, company.name)})
    return d


def _draft_values(db, user, draft) -> dict:
    o = db.get(Company, draft.proposal_gc) if draft.proposal_gc else None
    prop = None
    if draft.project_id and draft.proposal_gc and o is not None:
        pr = proposals.for_project(db, project_for(db, draft.project_id, user))
        if pr is not None:
            prop = {"number": pr.number, "gc": o.name, "file": proposals.file_name(pr, o.name)}
    fwd = []
    if draft.forward_of:
        from ..models import MailMessage
        om = db.get(MailMessage, draft.forward_of)
        if om is not None and om.user_id == user.id:
            kept = set(draft.fwd_atts or [])
            fwd = [[a[0], a[1], a[0] in kept] for a in (om.attachments or [])]
    from .. import mailbox
    return {"to": draft.to, "cc": draft.cc, "bcc": draft.bcc, "subject": draft.subject, "body": mailbox.from_cid(draft.body_html),
            "reply_to": draft.reply_to or "", "forward_of": draft.forward_of or "", "project_id": draft.project_id or "",
            "company_id": draft.company_id or "", "proposal_gc": draft.proposal_gc or "", "fwd_atts": fwd, "proposal": prop,
            "attach_proposal": draft.attach_proposal, "project_files": draft.project_files or [], "uploads": draft.uploads or [],
            "draft_id": draft.id, "replaces_mid": draft.replaces_mid}


@app.get("/mail/compose", response_class=HTMLResponse)
def mail_compose(request: Request, reply: int | None = None, all: int = 0, forward: int | None = None, project: int | None = None,
                 gc: int | None = None, draft: int | None = None, edit: int | None = None, msg: str = "",
                 to: str = "", subject: str = "", user: CurrentUser = Depends(current_user)):
    from .. import mailbox
    from ..models import MailDraft
    # "to" comes from clicking an email address anywhere on the board; keep only address characters
    to = ", ".join(m.group(0) for m in (re.search(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)+", x) for x in to.replace(";", ",").split(",")) if m)[:500]
    subject = " ".join(subject.split())[:300]
    with session_scope() as db:
        acct = _my_account(db, user)
        if not mailbox.ready(acct):
            return render(request, "mail_setup_needed.html", {"acct": acct})
        if draft is not None:
            dr = db.get(MailDraft, draft)
            if dr is None or dr.user_id != user.id:
                raise HTTPException(404)
            d = _draft_values(db, user, dr)
        elif edit is not None:                  # a draft started in another mail app: continue it here
            o = _own_message(db, user, edit)
            d = _compose_defaults(db, user, None, False, None, o.project_id, None)
            d.update(to=", ".join(a for _, a in (o.to or [])), cc=", ".join(a for _, a in (o.cc or [])), subject=o.subject,
                     body=mailbox.from_cid(mailbox.sanitize(o.body_html)) if o.body_html else mailbox.text_to_html(o.body_text or ""),
                     replaces_mid=o.message_id)
        else:
            d = _compose_defaults(db, user, reply, bool(all), forward, project, gc)
            if to and not (reply or forward):
                d["to"] = to
                if subject:
                    d["subject"] = subject
        pfiles = []
        if d["project_id"]:
            p = project_for(db, int(d["project_id"]), user)
            pfiles = [(f.id, f.name, f.category) for f in sorted(p.files, key=lambda f: (f.category != "Bid", f.name))
                      if f.blob_sha256 and not f.deleted_at][:200]
        projects = [(p.id, p.name) for p in db.scalars(select(Project).order_by(Project.name)).all() if can_see(user, p)]
        ctx = {"d": d, "pfiles": pfiles, "projects": projects, "from": f"{acct.display_name} <{acct.email}>", "msg": msg}
    return render(request, "mail_compose.html", ctx)


async def _read_compose(request: Request, user) -> tuple[dict, list, list, list]:
    form = await request.form()
    uploads = []
    for f in form.getlist("files"):
        if getattr(f, "filename", ""):
            data = await f.read()
            if data:
                uploads.append((f.filename, f.content_type or "application/octet-stream", data))
    if sum(len(u[2]) for u in uploads) > 25 * 1024 * 1024:
        raise HTTPException(400, "Attachments are over 25 MB; most mail servers refuse that. Share a link instead.")
    vals = {k: form.get(k, "") for k in ("to", "cc", "bcc", "subject", "body_html", "body", "reply_to", "forward_of", "project_id",
                                         "company_id", "proposal_gc", "attach_proposal", "draft_id", "replaces_mid", "action")}
    if not vals["body_html"] and vals["body"]:            # no JavaScript: the plain text box
        from .. import mailbox
        vals["body_html"] = mailbox.text_to_html(vals["body"])
    return vals, form.getlist("project_files"), form.getlist("fwd_atts"), uploads, form.getlist("keep_uploads")


def _num_or_none(v):
    return int(v) if str(v or "").isdigit() else None


def _save_draft(user, vals, project_files, fwd_atts, uploads, keep_uploads) -> int:
    from .. import mailbox
    from ..models import MailDraft
    with session_scope() as db:
        did = _num_or_none(vals["draft_id"])
        dr = db.get(MailDraft, did) if did else None
        if dr is not None and dr.user_id != user.id:
            raise HTTPException(404)
        if dr is None:
            dr = MailDraft(user_id=user.id)
            db.add(dr)
        pid = _num_or_none(vals["project_id"])
        if pid is not None:
            project_for(db, pid, user)
        dr.to, dr.cc, dr.bcc, dr.subject = vals["to"], vals["cc"], vals["bcc"], vals["subject"][:500]
        dr.body_html = mailbox.sanitize(mailbox.to_cid(vals["body_html"]))
        dr.reply_to, dr.forward_of, dr.project_id = _num_or_none(vals["reply_to"]), _num_or_none(vals["forward_of"]), pid
        dr.company_id, dr.proposal_gc = _num_or_none(vals["company_id"]), _num_or_none(vals["proposal_gc"])
        dr.attach_proposal = vals["attach_proposal"] == "1"
        dr.project_files = [int(x) for x in project_files if str(x).isdigit()]
        dr.fwd_atts = [int(x) for x in fwd_atts if str(x).isdigit()]
        kept = [u for u in (dr.uploads or []) if u[3] in keep_uploads]
        for name, ctype, data in uploads:
            kept.append([name, ctype, len(data), mailbox.store_upload(user.id, name, data)])
        dr.uploads = kept
        if vals["replaces_mid"] and not dr.replaces_mid and not dr.server_mid:
            dr.replaces_mid = vals["replaces_mid"]
        dr.updated_at = utcnow()
        db.flush()
        return dr.id


@app.post("/mail/draft")
async def mail_draft(request: Request, user: CurrentUser = Depends(current_user)):
    """Save a draft: auto-save (in the board) every few seconds, or "Save draft" (also into the mailbox's Drafts folder)."""
    from starlette.concurrency import run_in_threadpool
    from .. import mailbox
    vals, pf, fa, ups, keep = await _read_compose(request, user)
    did = await run_in_threadpool(_save_draft, user, vals, pf, fa, ups, keep)
    if vals["action"] == "autosave":
        return JSONResponse({"draft_id": did, "saved": local(utcnow())})
    try:
        atts = await run_in_threadpool(_draft_attachments, user, did, False)
        await run_in_threadpool(mailbox.save_draft_to_server, user.id, did, atts)
        msg = "Draft saved, also in your mailbox's Drafts folder."
    except Exception as e:
        log_.warning("Couldn't put the draft on the server: %s", e)
        msg = f"Draft saved in the board (the copy in your mailbox's Drafts folder failed: {e})."
    return RedirectResponse(f"/mail/compose?draft={did}&msg={quote(msg)}", status_code=303)


@app.post("/mail/draft/{did}/discard")
def mail_draft_discard(did: int, user: CurrentUser = Depends(current_user)):
    from .. import mailbox
    from ..models import MailDraft
    with session_scope() as db:
        dr = db.get(MailDraft, did)
        if dr is None or dr.user_id != user.id:
            raise HTTPException(404)
        mids = [dr.server_mid, dr.replaces_mid]
        db.delete(dr)
    mailbox.discard_server_draft(user.id, mids)
    return RedirectResponse(f"/mail?msg={quote('Draft discarded.')}", status_code=303)


def _draft_attachments(user, did, with_proposal: bool):
    """[(name, type, bytes)] for a saved draft: uploads, project files, forwarded attachments (and the proposal PDF)."""
    from .. import mailbox
    from ..models import MailDraft
    atts = []
    with session_scope() as db:
        dr = db.get(MailDraft, did)
        for name, ctype, size, key in dr.uploads or []:
            atts.append((name, ctype, mailbox.read_upload(user.id, key)))
        if dr.project_id:
            project_for(db, dr.project_id, user)
            for fid in dr.project_files or []:
                f = db.get(File, fid)
                if f is not None and f.project_id == dr.project_id and f.blob_sha256 and not f.deleted_at:
                    atts.append((f.name, f.blob.content_type or "application/octet-stream",
                                 Path(get_storage().local_path(f.blob.storage_key)).read_bytes()))
        fwd, parts = dr.forward_of, list(dr.fwd_atts or [])
    for part in parts:
        try:
            atts.append(mailbox.attachment(user.id, fwd, part))
        except Exception as e:
            log_.warning("Couldn't include a forwarded attachment: %s", e)
    return atts


@app.post("/mail/send")
async def mail_send(request: Request, user: CurrentUser = Depends(current_user)):
    from starlette.concurrency import run_in_threadpool
    vals, pf, fa, ups, keep = await _read_compose(request, user)
    did = await run_in_threadpool(_save_draft, user, vals, pf, fa, ups, keep)     # what's sent is exactly the saved draft
    return await run_in_threadpool(_send_now, user, did)


def _send_now(user, did):
    import io as _io
    from .. import mailbox
    from ..models import MailDraft
    with session_scope() as db:
        dr = db.get(MailDraft, did)
        vals = {"to": dr.to, "cc": dr.cc, "bcc": dr.bcc, "subject": dr.subject, "body": dr.body_html}
        pid, gc_id, company_id, reply_to = dr.project_id, dr.proposal_gc, dr.company_id, dr.reply_to
        attach_prop, mids = dr.attach_proposal, [dr.server_mid, dr.replaces_mid]
    atts = _draft_attachments(user, did, False)
    printed = None
    if pid is not None and gc_id is not None and attach_prop:
        with session_scope() as db:
            project = project_for(db, pid, user)
            prop = proposals.for_project(db, project)
            if prop is None or gc_id not in [c.id for c in gcs.gcs_of(project)]:
                raise HTTPException(400, "No proposal for that GC.")
            if prop.printed_edits != prop.edits:
                prop.revision += 1
                prop.issued_at = utcnow()
                prop.printed_edits = prop.edits
            db.flush()
            name, data = _render_pdfs(db, project, prop, [gc_id], False)[0]
            atts.append((name, "application/pdf", data))
            printed = (name, data)
    try:
        new_id = mailbox.send(user.id, vals["to"], vals["cc"], vals["bcc"], vals["subject"].strip(), vals["body"], atts,
                              reply_to_id=reply_to, project_id=pid, company_id=company_id or gc_id, is_html=True)
    except ValueError as e:
        return RedirectResponse(f"/mail/compose?draft={did}&msg={quote(str(e) + ' Your draft is saved.')}", status_code=303)
    except Exception as e:
        log_.exception("Sending failed")
        return RedirectResponse(f"/mail/compose?draft={did}&msg={quote('The mail server did not accept the message: ' + str(e)[:200] + '. Your draft is saved.')}",
                                status_code=303)
    with session_scope() as db:
        dr = db.get(MailDraft, did)
        if dr is not None:
            db.delete(dr)
        if pid is not None:
            from ..models import MailMessage
            sent = db.get(MailMessage, new_id)
            if sent is not None:
                mailbox.link_thread(db, user.id, sent.thread_key or sent.message_id, pid, set_by=user.id)
    mailbox.discard_server_draft(user.id, mids)
    if pid is not None:
        with session_scope() as db:
            project = project_for(db, pid, user)
            if printed and not any(f.name == printed[0] and not f.deleted_at for f in project.files):
                add_upload(db, project, printed[0], _io.BytesIO(printed[1]), "Bid", "application/pdf")
            what = f"emailed {printed[0]}" if printed else "sent an email"
            log(db, pid, user, f"{what} to {vals['to'].strip()[:150]}: “{vals['subject'][:100]}”")
    return RedirectResponse(f"/mail/t/{new_id}?msg={quote('Sent.')}", status_code=303)


@app.post("/mail/bulk")
async def mail_bulk(request: Request, user: CurrentUser = Depends(current_user)):
    """Actions on threads picked in the list: read, unread, star, unstar, archive, trash, move to a folder.
    A row's read dot posts here too, with toggle=<id>."""
    from starlette.concurrency import run_in_threadpool
    from .. import mailbox
    form = await request.form()
    back = _mail_back(form.get("back")) or "/mail"
    action = form.get("action", "")
    if form.get("move_to"):                      # picked from the Move menu
        action = "move"
    ids = [int(x) for x in form.getlist("t") if str(x).isdigit()]
    quick = str(form.get("quick", ""))
    if ":" in quick and quick.split(":", 1)[1].isdigit():     # a row's hover button acts on that row only
        action, ids = quick.split(":", 1)[0], [int(quick.split(":", 1)[1])]
    if form.get("toggle", "").isdigit():
        tid = int(form["toggle"])
        with session_scope() as db:
            all_ids = mailbox.thread_message_ids(db, user.id, [tid])
            from ..models import MailMessage
            unread = any(not m.seen for m in db.scalars(select(MailMessage).where(MailMessage.id.in_(all_ids))).all())
        await run_in_threadpool(mailbox.set_flag_many, user.id, all_ids, "seen", unread)
        return RedirectResponse(back, status_code=303)
    if not ids:
        return RedirectResponse(back + ("&" if "?" in back else "?") + "msg=" + quote("Pick at least one email first."), status_code=303)
    with session_scope() as db:
        all_ids = mailbox.thread_message_ids(db, user.id, ids)
        acct = _my_account(db, user)
        folders = {n: r for n, r in (acct.folders or [])}
    n = len(ids)
    what = f"{n} conversation{'s' if n != 1 else ''}"
    try:
        if action in ("read", "unread"):
            await run_in_threadpool(mailbox.set_flag_many, user.id, all_ids, "seen", action == "read")
            msg = f"Marked {what} {action}."
        elif action in ("star", "unstar"):
            await run_in_threadpool(mailbox.set_flag_many, user.id, ids, "flagged", action == "star")
            msg = f"{'Starred' if action == 'star' else 'Unstarred'} {what}."
        elif action in ("archive", "trash", "move"):
            dest = (form.get("move_to") or form.get("folder") or "") if action == "move" else next((k for k, r in folders.items() if r == action), "")
            if not dest or dest not in folders:
                raise RuntimeError("Pick a folder to move to." if action == "move" else f"No {action} folder was found in this mailbox.")
            for i in ids:
                await run_in_threadpool(mailbox.move_thread, user.id, i, dest)
            label = dest.split("/")[-1].split(".")[-1]
            msg = f"Moved {what} to {folders[dest].title() if folders[dest] else label}."
        else:
            raise HTTPException(400)
    except PermissionError:
        raise HTTPException(404)
    except (RuntimeError, ValueError) as e:
        msg = str(e)
    return RedirectResponse(back + ("&" if "?" in back else "?") + "msg=" + quote(msg), status_code=303)


@app.post("/mail/folder-read")
async def mail_folder_read(request: Request, user: CurrentUser = Depends(current_user)):
    from starlette.concurrency import run_in_threadpool
    from .. import mailbox
    form = await request.form()
    folder = form.get("read_folder", "")
    back = _mail_back(form.get("back")) or "/mail"
    try:
        n = await run_in_threadpool(mailbox.mark_folder_read, user.id, folder)
        msg = f"Marked {n} email{'s' if n != 1 else ''} read." if n else "Everything here was already read."
    except ValueError as e:
        msg = str(e)
    return RedirectResponse(back + ("&" if "?" in back else "?") + "msg=" + quote(msg), status_code=303)


@app.post("/mail/folders/order")
async def mail_folders_order(request: Request, user: CurrentUser = Depends(current_user)):
    """Save the folder menu order after a drag. Only the board's menu changes; the mail server isn't touched."""
    data = await request.json()
    group, names = data.get("group"), data.get("names")
    if group not in ("main", "gc") or not isinstance(names, list):
        raise HTTPException(400)
    with session_scope() as db:
        acct = _my_account(db, user)
        if acct is None:
            raise HTTPException(404)
        known = {n for n, _ in (acct.folders or [])}     # includes the GCs folder, which is a group in the menu
        order = dict(acct.folder_order or {})
        order[group] = [n for n in names if isinstance(n, str) and n in known][:500]
        acct.folder_order = order
    return JSONResponse({"ok": True})


@app.post("/mail/folders")
async def mail_folders(request: Request, user: CurrentUser = Depends(current_user)):
    from starlette.concurrency import run_in_threadpool
    from .. import mailbox
    form = await request.form()
    action, name, new = form.get("action", ""), (form.get("name") or "").strip(), (form.get("new") or "").strip()
    try:
        if action == "create":
            full = await run_in_threadpool(mailbox.create_folder, user.id, name, form.get("parent", ""))
            msg, back = f"Folder “{full}” created.", f"/mail?folder={quote(full)}"
        elif action == "rename":
            full = await run_in_threadpool(mailbox.rename_folder, user.id, name, new)
            msg, back = f"Renamed to “{full}”.", f"/mail?folder={quote(full)}"
        elif action == "delete":
            await run_in_threadpool(mailbox.delete_folder, user.id, name)
            msg, back = f"Folder “{name}” deleted.", "/mail"
        else:
            raise HTTPException(400)
    except (ValueError, RuntimeError) as e:
        msg, back = str(e), f"/mail?folder={quote(name)}" if name else "/mail"
    return RedirectResponse(back + ("&" if "?" in back else "?") + "msg=" + quote(msg), status_code=303)


@app.get("/settings/my-email", response_class=HTMLResponse)
def my_email(request: Request, msg: str = "", user: CurrentUser = Depends(current_user)):
    from .. import mailbox
    with session_scope() as db:
        acct = _my_account(db, user)
        s = get_settings()
        a = {c.key: getattr(acct, c.key) for c in acct.__table__.columns} if acct else {
            "imap_host": s.mail_server, "imap_port": s.mail_imap_port, "smtp_host": s.mail_server,
            "smtp_port": s.mail_smtp_port, "smtp_security": s.mail_smtp_security}
        has_pw = bool(acct and mailbox.get_password(user.id))
    return render(request, "mail_settings.html", {"a": a, "has_pw": has_pw, "msg": msg,
                                                  "secure": auth.is_local_request(request) or auth.is_https(request)})


@app.post("/settings/my-email")
async def my_email_save(request: Request, user: CurrentUser = Depends(current_user)):
    from .. import mailbox
    from ..models import MailAccount
    form = await request.form()
    if form.get("password") and not (auth.is_local_request(request) or auth.is_https(request)):
        raise HTTPException(403, "For safety, a mail password can only be entered over a secure connection or on the board's PC.")
    def num(k, d):
        v = str(form.get(k, "") or "").strip()
        return int(v) if v.isdigit() else d
    with session_scope() as db:
        acct = _my_account(db, user)
        if acct is None:
            acct = MailAccount(user_id=user.id)
            db.add(acct)
        acct.email = (form.get("email") or "").strip().lower()
        acct.display_name = (form.get("display_name") or user.name).strip()
        acct.username = (form.get("username") or acct.email).strip()
        s = get_settings()
        acct.imap_host = (form.get("imap_host") or s.mail_server).strip()
        acct.imap_port = num("imap_port", s.mail_imap_port)
        acct.smtp_host = (form.get("smtp_host") or acct.imap_host).strip()
        acct.smtp_port = num("smtp_port", s.mail_smtp_port)
        sec = form.get("smtp_security") or s.mail_smtp_security
        acct.smtp_security = "starttls" if sec == "starttls" else "ssl"
        acct.save_sent = form.get("save_sent") == "1"
        acct.signature = (form.get("signature") or "").strip()
        acct.signature_logo = form.get("signature_logo") == "1"
        acct.gc_folders = form.get("gc_folders") == "1"
        acct.lookback_days = min(max(num("lookback_days", 60), 1), 365)
        acct.enabled = form.get("enabled") == "1"
    if form.get("password"):
        mailbox.set_password(user.id, form.get("password"))
    action = form.get("action", "save")
    msg = "Saved."
    if action == "test":
        with session_scope() as db:
            acct = _my_account(db, user)
            snap = {c.key: getattr(acct, c.key) for c in acct.__table__.columns}
        from starlette.concurrency import run_in_threadpool
        msg = await run_in_threadpool(mailbox.test_account, MailAccount(**snap))
    elif action == "sync":
        mailbox.sync_in_background(user.id)
        msg = "Saved. Reading your mailbox now; the first read can take a few minutes."
    return RedirectResponse("/settings/my-email?msg=" + quote(msg), status_code=303)


# ---------- email (invites and GC correspondence) ----------

def mailbox_ready(acct) -> bool:
    from .. import mailbox
    return mailbox.ready(acct)


@app.get("/email", response_class=HTMLResponse)
def email_page(request: Request, user: CurrentUser = Depends(lead_user), msg: str = ""):
    with session_scope() as db:
        review = db.scalars(select(EmailMessage).where(EmailMessage.kind == "review", EmailMessage.dismissed.is_(False))
                            .order_by(EmailMessage.received_at.desc()).limit(100)).all()
        added = db.scalars(select(EmailMessage).where(EmailMessage.kind == "invite")
                           .order_by(EmailMessage.received_at.desc()).limit(30)).all()
        recent = db.scalars(select(EmailMessage).where(EmailMessage.kind == "correspondence")
                            .order_by(EmailMessage.received_at.desc()).limit(50)).all()
        def row(e):
            return {"id": e.id, "at": e.received_at, "from": e.from_name or e.from_email, "addr": e.from_email,
                    "subject": e.subject, "snippet": e.snippet, "links": e.links or [],
                    "parsed": (e.parsed or {}) | ({"due": datetime.fromisoformat(e.parsed["due"])} if (e.parsed or {}).get("due") else {}),
                    "files": [a[1] for a in (e.attachments or [])], "gc": e.company.name if e.company else "",
                    "project": {"id": e.project.id, "name": e.project.name} if e.project else None}
        ctx = {"review": [row(e) for e in review], "added": [row(e) for e in added], "recent": [row(e) for e in recent]}
    a = mail.load_account()
    from ..models import MailAccount
    with session_scope() as db:      # team members' own mailboxes feed the intake too
        personal = [x.email for x in db.scalars(select(MailAccount).where(MailAccount.enabled.is_(True))).all()
                    if mailbox_ready(x)]
    return render(request, "email.html", ctx | {"ready": a.ready, "personal": personal, "mail_status": mail.status,
                                                "msg": msg})


@app.post("/email/{eid}/dismiss")
def email_dismiss(eid: int, user: CurrentUser = Depends(lead_user)):
    with session_scope() as db:
        row = db.get(EmailMessage, eid)
        if row is not None:
            row.dismissed = True
    return RedirectResponse("/email?msg=" + quote("Set aside. It won't show again."), status_code=303)


@app.get("/settings/email", response_class=HTMLResponse)
def email_settings(request: Request, user: CurrentUser = Depends(owner_user), msg: str = ""):
    a = mail.load_account()
    return render(request, "email_settings.html", {"a": a, "msg": msg, "on_pc": auth.is_local_request(request),
                                                   "mail_status": mail.status})


@app.post("/settings/email")
async def email_settings_save(request: Request, user: CurrentUser = Depends(owner_user)):
    if not auth.is_local_request(request):
        raise HTTPException(403, "For safety, the mailbox can only be set up from a browser on the board's PC.")
    form = await request.form()
    a = mail.load_account()
    a.host = (form.get("host") or "").strip()
    a.port = int(form.get("port") or 993) if str(form.get("port") or "993").isdigit() else 993
    a.username = (form.get("username") or "").strip()
    if form.get("password"):
        a.password = form.get("password")
    a.folders = (form.get("folders") or "INBOX").strip()
    a.lookback_days = int(form.get("lookback_days") or 30) if str(form.get("lookback_days") or "30").isdigit() else 30
    a.enabled = form.get("enabled") == "1"
    mail.save_account(a)
    action = form.get("action", "save")
    msg = "Saved."
    if action == "test":
        msg = mail.test_connection(a)
    elif action == "read":
        r = mail.sync(user.name, a)
        msg = r.message()
    return RedirectResponse("/settings/email?msg=" + quote(msg), status_code=303)


# ---------- refresh (mail) ----------

def _refresh_view() -> dict:
    s = refresh.status
    return {"state": s["state"], "message": s["message"], "needs_sign_in": s["needs_sign_in"],
            "finished": local(s["finished"]) if s["finished"] else None, "new": s["new"],
            "updated": s["updated"], "wait": refresh.seconds_until_allowed(), "sign_in": s["sign_in"]}


@app.post("/refresh")
def refresh_now(user: CurrentUser = Depends(current_user)):
    """Anyone signed in can ask for a fresh pull; one at a time, at most every 5 minutes."""
    if not refresh.enabled():
        raise HTTPException(400, "Set up a mailbox in Settings > Email first.")
    started = refresh.start(user.name)
    view = _refresh_view()
    if not started and view["state"] != "running":
        mins = max(1, round(view["wait"] / 60))
        view["message"] = f"The bids were just refreshed. You can refresh again in {mins} minute{'s' if mins != 1 else ''}."
    return {"started": started, **view}


@app.get("/refresh/status")
def refresh_status(user: CurrentUser = Depends(current_user)):
    return _refresh_view()


# ---------- storage: delete old plans ----------

def _disk():
    import shutil
    root = folders.root()
    root.mkdir(parents=True, exist_ok=True)
    return shutil.disk_usage(root)


@app.get("/storage", response_class=HTMLResponse)
def storage_page(request: Request, user: CurrentUser = Depends(admin_user), ok: str = ""):
    with session_scope() as db:
        rows = cleanup.overview(db)
        for r in rows:
            r["assignee"] = r["p"].assignee.name if r["p"].assignee else None
        groups = cleanup.by_month(rows)
    disk = _disk()
    return render(request, "storage.html", {"groups": groups, "total": sum(r["bytes"] for r in rows),
                                            "old_bytes": sum(r["bytes"] for r in rows if r["old"]),
                                            "free": disk.free, "disk_size": disk.total, "ok": ok,
                                            "old_days": cleanup.OLD_AFTER_DAYS, "root": str(folders.root())})


def _ids(form_ids: list[str]) -> list[int]:
    return sorted({int(x) for x in form_ids if str(x).isdigit()})


@app.post("/storage/review", response_class=HTMLResponse)
async def storage_review(request: Request, user: CurrentUser = Depends(admin_user)):
    ids = _ids((await request.form()).getlist("project"))
    if not ids:
        return RedirectResponse(f"/storage?ok={quote('Tick at least one project first.')}", status_code=303)
    with session_scope() as db:
        summary = cleanup.plan(db, ids)
        names = [p.name for p in db.scalars(select(Project).where(Project.id.in_(ids))).all()]
    return render(request, "storage_confirm.html", {"ids": ids, "names": sorted(names), "summary": summary})


@app.post("/storage/delete")
async def storage_delete(request: Request, user: CurrentUser = Depends(admin_user)):
    form = await request.form()
    ids = _ids(form.getlist("project"))
    if form.get("confirm") != "delete" or not ids:
        return RedirectResponse("/storage", status_code=303)
    with session_scope() as db:
        r = cleanup.purge(db, ids, user.id)
    log_.warning("%s deleted plans for %s projects (%s files, %.0f MB)", user.username, r["projects"], r["files"],
                 r["bytes"] / 1e6)
    msg = f"Deleted {r['files']} plan files from {r['projects']} project{'s' if r['projects'] != 1 else ''} and freed {size(r['bytes'])}."
    return RedirectResponse(f"/storage?ok={quote(msg)}", status_code=303)


# ---------- settings ----------

def clock(hhmm: str) -> str:
    """"06:30" -> "6:30 AM"."""
    h, m = (int(x) for x in hhmm.split(":"))
    return f"{h % 12 or 12}:{m:02d} {'AM' if h < 12 else 'PM'}"


RESTART_CODE = 3   # start.bat / start.sh run the board again when it exits with this code


def supervised() -> bool:
    """True when start.bat (or start.sh) is running the board and will restart it."""
    return os.environ.get("BIDPLATFORM_SUPERVISED") == "1"


# ---------- proposals ----------

def _num(v) -> float | None:
    v = str(v or "").replace("$", "").replace(",", "").strip()
    if not v:
        return None
    try:
        return float(v)
    except ValueError:
        raise HTTPException(400, f"\u201c{v}\u201d isn't a number")


def _proposal_page(request, user, pid, msg=""):
    from ..models import PriceItem
    with session_scope() as db:
        project = project_for(db, pid, user)
        prop = proposals.for_project(db, project)
        est = proposals.estimate(prop) if prop else None
        takeoff = proposals.takeoff_file(project)
        packet = proposals.latest_check_packet(project)
        d = proposals.defaults(db)
        items = [{"name": i.name, "section": i.section, "unit": i.unit, "material": i.material, "labor": i.labor}
                 for i in db.scalars(select(PriceItem).where(PriceItem.active.is_(True)).order_by(PriceItem.name)).all()]
        ctx = {"project": project, "prop": prop, "est": est, "msg": msg,
               "project_gcs": [(c.id, c.name) for c in gcs.gcs_of(project)], "units": proposals.UNITS,
               "extra_units": proposals.EXTRA_UNITS, "price_items": items,
               "takeoff": takeoff.name if takeoff else None, "packet": packet.name if packet else None,
               "valid_default": d.valid_days, "waste_default": d.waste_pct,
               "starter_exclusions": proposals.lines_of(d.starter_exclusions),
               "starter_clarifications": proposals.lines_of(d.starter_clarifications),
               "changed": bool(prop and prop.printed_edits != prop.edits), "can_price_list": user.sees_all}
        return render(request, "proposal.html", ctx)


@app.get("/projects/{pid}/proposal", response_class=HTMLResponse)
def proposal_page(request: Request, pid: int, msg: str = "", user: CurrentUser = Depends(current_user)):
    _ensure_proposal(pid, user)            # no start page: opening it starts it
    return _proposal_page(request, user, pid, msg)


def _ensure_proposal(pid: int, user: CurrentUser):
    with session_scope() as db:
        project = project_for(db, pid, user)
        if proposals.for_project(db, project) is None:
            prop = proposals.for_project(db, project, create=True)
            log(db, pid, user, f"started proposal {prop.number}")
            takeoff = proposals.takeoff_file(project)
            if takeoff is not None:
                try:
                    proposals.fill_from_takeoff(db, prop, proposals.read_takeoff(takeoff))
                except Exception:
                    log_.exception("Couldn't read %s", takeoff.name)


@app.post("/projects/{pid}/proposal/start")
def proposal_start(pid: int, user: CurrentUser = Depends(current_user)):
    _ensure_proposal(pid, user)
    return RedirectResponse(f"/projects/{pid}/proposal", status_code=303)


def _printed_state(prop) -> tuple:
    """Everything on the proposal that reaches the PDF or the price, to tell a real edit from a notes-only save."""
    cols = ("gc_id", "plans_date", "addenda", "intro", "inclusions", "exclusions", "clarifications", "alternates",
            "show_quantities", "show_unit_prices", "show_acceptance", "valid_days", "tax_pct", "markup_pct",
            "labor_markup_pct", "material_markup_pct", "contingency_pct", "insurance_pct", "bond_pct", "round_to",
            "spread_extras")
    return (tuple(getattr(prop, c) for c in cols),
            tuple((l.section, l.description, l.quantity, l.unit, l.waste_pct, l.material, l.labor, l.lump_sum) for l in prop.lines),
            tuple((x.kind, x.description, x.quantity, x.unit, x.rate) for x in prop.extras))


@app.post("/projects/{pid}/proposal")
async def proposal_save(request: Request, pid: int, user: CurrentUser = Depends(current_user)):
    form = await request.form()
    with session_scope() as db:
        project = project_for(db, pid, user)
        prop = proposals.for_project(db, project)
        if prop is None:
            raise HTTPException(404)
        before = _printed_state(prop)
        notes_before = (prop.followup_notes or "", prop.review_notes or "")
        for field in ("followup_notes", "review_notes"):
            if field in form:
                setattr(prop, field, str(form.get(field, "")).strip())
        gc = str(form.get("gc_id", ""))
        allowed = {c.id for c in gcs.gcs_of(project)}
        prop.gc_id = int(gc) if gc.isdigit() and int(gc) in allowed else None
        for field, n in (("plans_date", 120), ("addenda", 300)):
            setattr(prop, field, str(form.get(field, "")).strip()[:n])
        for field in ("intro", "inclusions", "exclusions", "clarifications", "alternates"):
            setattr(prop, field, str(form.get(field, "")).strip())
        prop.show_quantities = form.get("show_quantities") == "1"
        prop.show_unit_prices = form.get("show_unit_prices") == "1"
        prop.show_acceptance = form.get("show_acceptance") == "1"
        vd = str(form.get("valid_days", "")).strip()
        prop.valid_days = int(vd) if vd.isdigit() and 0 < int(vd) < 366 else None
        for f in ("tax_pct", "markup_pct", "contingency_pct", "insurance_pct", "bond_pct"):
            v = _num(form.get(f))
            setattr(prop, f, max(0.0, v) if v is not None else 0.0)
        for f in ("labor_markup_pct", "material_markup_pct"):
            v = _num(form.get(f))
            setattr(prop, f, v)                                    # blank = use the markup above
        rt = str(form.get("round_to", "0"))
        prop.round_to = int(rt) if rt.isdigit() else 0
        prop.spread_extras = form.get("spread_extras") == "1"
        cols = {k: form.getlist(k) for k in ("section", "description", "quantity", "unit", "waste_pct", "material",
                                             "labor", "lump_sum")}
        rows = []
        for i in range(len(cols["description"])):
            get = lambda k: cols[k][i] if i < len(cols[k]) else ""
            if not any(str(get(k)).strip() for k in cols if k not in ("unit", "waste_pct")):
                continue                                   # an empty row
            unit = str(get("unit")).upper()
            w = _num(get("waste_pct"))
            rows.append(ProposalLine(position=len(rows), section=str(get("section")).strip()[:120],
                                     description=str(get("description")).strip(), quantity=_num(get("quantity")),
                                     unit=unit if unit in proposals.UNITS else "SF", waste_pct=w if w is not None else 0,
                                     material=_num(get("material")), labor=_num(get("labor")),
                                     lump_sum=_num(get("lump_sum"))))
        ex = {k: form.getlist("x_" + k) for k in ("kind", "description", "quantity", "unit", "rate")}
        extras = []
        for i in range(len(ex["description"])):
            get = lambda k: ex[k][i] if i < len(ex[k]) else ""
            if not (str(get("description")).strip() or str(get("rate")).strip()):
                continue
            kind = "job" if get("kind") == "job" else "equipment"
            unit = str(get("unit"))
            extras.append(ProposalExtra(position=len(extras), kind=kind, description=str(get("description")).strip()[:300],
                                        quantity=_num(get("quantity")), unit=unit if unit in proposals.EXTRA_UNITS else "each",
                                        rate=_num(get("rate"))))
        for l in list(prop.lines):
            db.delete(l)
        for x in list(prop.extras):
            db.delete(x)
        db.flush()
        prop.lines = rows
        prop.extras = extras
        db.flush()
        if _printed_state(prop) != before:
            prop.updated_at = utcnow()
            prop.edits = (prop.edits or 0) + 1
            log(db, pid, user, f"edited proposal {prop.number}")
        elif (prop.followup_notes, prop.review_notes) != notes_before:
            log(db, pid, user, f"updated the notes on proposal {prop.number}")
    return RedirectResponse(f"/projects/{pid}/proposal?msg=saved", status_code=303)


@app.post("/projects/{pid}/proposal/takeoff")
def proposal_from_takeoff(pid: int, user: CurrentUser = Depends(current_user)):
    with session_scope() as db:
        project = project_for(db, pid, user)
        prop = proposals.for_project(db, project)
        f = proposals.takeoff_file(project)
        if prop is None or f is None:
            raise HTTPException(404)
        try:
            n = proposals.fill_from_takeoff(db, prop, proposals.read_takeoff(f))
        except (ValueError, OSError, KeyError) as e:
            return RedirectResponse(f"/projects/{pid}/proposal?msg={quote('Couldn' + chr(39) + 't read the takeoff: ' + str(e))}",
                                    status_code=303)
        prop.updated_at = utcnow()
        prop.edits = (prop.edits or 0) + 1
        log(db, pid, user, f"filled proposal {prop.number} from {f.name}")
    return RedirectResponse(f"/projects/{pid}/proposal?msg={quote(f'{n} lines filled from the takeoff.')}",
                            status_code=303)


def _proposal_html(db, prop, gc_id, internal=False) -> str:
    ctx = proposals.context(db, prop, gc_id)
    ctx["internal"] = internal
    return templates.env.get_template("proposal_pdf.html").render(**ctx, **templates.env.globals)


def _render_pdfs(db, project, prop, gc_ids: list, internal: bool) -> list[tuple[str, bytes]]:
    """[(file name, PDF bytes)] for each GC, exactly as printed (A4)."""
    footer = f"{proposals.COMPANY} · Proposal {prop.number}" + (" · INTERNAL" if internal else "")
    packet = proposals.latest_check_packet(project) if internal else None
    packet_path = get_storage().local_path(packet.blob.storage_key) if packet else None
    out = []
    for gc_id in gc_ids or [None]:
        html = _proposal_html(db, prop, gc_id, internal=internal)
        gc_name = db.get(Company, gc_id).name if gc_id else None
        data = proposals.html_to_pdf(html, footer)
        if packet_path:
            data = proposals.append_pdf(data, packet_path)
        out.append((proposals.file_name(prop, gc_name, internal=internal), data))
    return out


@app.get("/projects/{pid}/proposal/preview")
def proposal_preview(pid: int, gc: str = "", html: str = "", user: CurrentUser = Depends(current_user)):
    """The real PDF, shown in the browser (nothing saved, no new revision). ?html=1 gives the page behind it."""
    from fastapi.responses import Response
    with session_scope() as db:
        project = project_for(db, pid, user)
        prop = proposals.for_project(db, project)
        if prop is None:
            raise HTTPException(404)
        gc_id = int(gc) if gc.isdigit() else prop.gc_id
        if html:
            return HTMLResponse(_proposal_html(db, prop, gc_id))
        try:
            name, data = _render_pdfs(db, project, prop, [gc_id] if gc_id else [], False)[0]
        except Exception as e:
            log_.exception("Proposal preview failed")
            return HTMLResponse(_proposal_html(db, prop, gc_id) +
                                f"<!-- PDF preview unavailable: {str(e)[:200]} -->")
    return Response(data, media_type="application/pdf",
                    headers={"Content-Disposition": f"inline; filename*=UTF-8''{quote('Preview - ' + name)}"})


@app.post("/projects/{pid}/proposal/pdf")
async def proposal_pdf(request: Request, pid: int, user: CurrentUser = Depends(current_user)):
    """Print the proposal for one or more GCs, save each in the project's Bid folder and download it
    (several GCs come as one .zip with a PDF per GC)."""
    import io as _io
    import zipfile
    from fastapi.responses import Response
    from starlette.concurrency import run_in_threadpool
    form = await request.form()
    want_internal = form.get("internal") == "1"
    gc_values = list(form.getlist("gc"))
    return await run_in_threadpool(_print_proposal, pid, user, gc_values, want_internal)


def _print_proposal(pid, user, gc_values, want_internal):
    """Runs in a worker thread: printing uses the browser, which can't run on the web server's event loop."""
    import io as _io
    import zipfile
    from fastapi.responses import Response
    with session_scope() as db:
        project = project_for(db, pid, user)
        prop = proposals.for_project(db, project)
        if prop is None:
            raise HTTPException(404)
        allowed = [c.id for c in gcs.gcs_of(project)]
        picked = [int(x) for x in gc_values if str(x).isdigit() and int(x) in allowed]
        if not picked and prop.gc_id:
            picked = [prop.gc_id]
        if prop.printed_edits != prop.edits:
            prop.revision += 1                    # a new revision whenever it changed since the last print
            prop.issued_at = utcnow()
            prop.printed_edits = prop.edits
        db.flush()
        try:
            files = _render_pdfs(db, project, prop, picked, want_internal)
        except Exception as e:
            log_.exception("Proposal PDF failed")
            return RedirectResponse(f"/projects/{pid}/proposal?msg={quote('The PDF could not be made: ' + str(e)[:200])}",
                                    status_code=303)
        number, rev = prop.number, prop.revision
    with session_scope() as db:
        project = project_for(db, pid, user)
        for name, data in files:
            if not any(f.name == name and not f.deleted_at for f in project.files):   # same revision, same GC: keep one
                add_upload(db, project, name, _io.BytesIO(data), "Bid", "application/pdf")
            log(db, pid, user, f"printed {name}")
    if len(files) == 1:
        name, data = files[0]
        return Response(data, media_type="application/pdf",
                        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})
    buf = _io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files:
            z.writestr(name, data)
    zname = f"Proposal {number}{' R' + str(rev) if rev > 1 else ''} - {len(files)} GCs.zip"
    return Response(buf.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(zname)}"})


@app.get("/settings/proposals", response_class=HTMLResponse)
def proposal_settings(request: Request, msg: str = "", user: CurrentUser = Depends(admin_user)):
    with session_scope() as db:
        return render(request, "proposal_settings.html", {"d": proposals.defaults(db), "msg": msg})


@app.post("/settings/proposals")
async def proposal_settings_save(request: Request, user: CurrentUser = Depends(admin_user)):
    form = await request.form()
    with session_scope() as db:
        d = proposals.defaults(db)
        for field, n in (("address", 300), ("phone", 60), ("email", 200), ("website", 200),
                         ("license_no", 100), ("signer_name", 120), ("signer_title", 120)):
            setattr(d, field, str(form.get(field, "")).strip()[:n])
        for f in ("waste_pct", "tax_pct", "markup_pct", "contingency_pct", "insurance_pct", "bond_pct"):
            v = _num(form.get(f))
            setattr(d, f, max(0.0, v) if v is not None else 0.0)
        for f in ("labor_markup_pct", "material_markup_pct"):
            setattr(d, f, _num(form.get(f)))
        rt = str(form.get("round_to", "0"))
        d.round_to = int(rt) if rt.isdigit() else 0
        d.terms = str(form.get("terms", "")).strip()
        d.acceptance = str(form.get("acceptance", "")).strip()
        for f in ("starter_exclusions", "starter_clarifications"):
            if f in form:
                setattr(d, f, "\n".join(proposals.lines_of(str(form.get(f, "")))))
        vd = str(form.get("valid_days", "60")).strip()
        d.valid_days = int(vd) if vd.isdigit() and 0 < int(vd) < 366 else 60
    return RedirectResponse("/settings/proposals?msg=saved", status_code=303)


@app.get("/price-list", response_class=HTMLResponse)
def price_list(request: Request, msg: str = "", user: CurrentUser = Depends(lead_user)):
    with session_scope() as db:
        items = db.scalars(select(PriceItem).order_by(PriceItem.section, PriceItem.name)).all()
        return render(request, "price_list.html", {"items": items, "units": proposals.UNITS, "msg": msg})


@app.post("/price-list/item")
def price_list_add(name: str = Form(...), section: str = Form(""), unit: str = Form("SF"), material: str = Form(""),
                   labor: str = Form(""), user: CurrentUser = Depends(lead_user)):
    """Save one custom proposal line to the price list (from the proposal page)."""
    name = " ".join(name.split())[:200]
    if not name:
        raise HTTPException(400, "Give the line a description first")
    with session_scope() as db:
        if db.scalar(select(PriceItem).where(func.lower(PriceItem.name) == name.lower())):
            raise HTTPException(409, "Already in the price list")
        unit = unit.upper() if unit.upper() in proposals.UNITS else "SF"
        item = PriceItem(name=name, section=section.strip()[:120], unit=unit, material=_num(material), labor=_num(labor))
        db.add(item)
        db.flush()
        out = {"name": item.name, "section": item.section, "unit": item.unit, "material": item.material,
               "labor": item.labor}
    return JSONResponse(out)


@app.post("/price-list")
async def price_list_save(request: Request, user: CurrentUser = Depends(lead_user)):
    """Save the whole price list. Proposals keep the prices they copied; only new picks use the new prices."""
    form = await request.form()
    cols = {k: form.getlist(k) for k in ("id", "name", "section", "unit", "material", "labor", "notes", "active")}
    with session_scope() as db:
        existing = {i.id: i for i in db.scalars(select(PriceItem)).all()}
        seen, names = set(), set()
        for i in range(len(cols["name"])):
            get = lambda k: cols[k][i] if i < len(cols[k]) else ""
            name = " ".join(str(get("name")).split())[:200]
            if not name:
                continue
            if name.lower() in names:
                return RedirectResponse(f"/price-list?msg={quote('Two items are both named ' + name + '; give each a different name.')}",
                                        status_code=303)
            names.add(name.lower())
            iid = int(get("id")) if str(get("id")).isdigit() else None
            item = existing.get(iid) if iid else None
            if item is None:
                item = PriceItem(name=name)
                db.add(item)
            unit = str(get("unit")).upper()
            item.name, item.section = name, str(get("section")).strip()[:120]
            item.unit = unit if unit in proposals.UNITS else "SF"
            item.material, item.labor = _num(get("material")), _num(get("labor"))
            item.notes = str(get("notes")).strip()
            item.active = str(get("active")) != "0"
            if iid:
                seen.add(iid)
        for iid, item in existing.items():
            if iid not in seen:
                db.delete(item)
    return RedirectResponse("/price-list?msg=saved", status_code=303)


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, msg: str = "", user: CurrentUser = Depends(current_user)):
    return render(request, "settings.html", {"can_restart": supervised(), "msg": msg})


@app.post("/settings/restart", response_class=HTMLResponse)
def restart(request: Request, user: CurrentUser = Depends(owner_user)):
    """Stop the board so start.bat starts it again: new code, packages and a fresh backup."""
    import threading
    if not supervised():
        raise HTTPException(400, "The board wasn't started with start.bat, so it can't restart itself.")
    log_.warning("Restart requested by %s", user.username)

    def stop():
        import time
        time.sleep(1.5)          # let this page reach the browser first
        os._exit(RESTART_CODE)   # all saves are already committed; nothing is lost
    threading.Thread(target=stop, daemon=True).start()
    return render(request, "restarting.html", {})


@app.get("/backups", response_class=HTMLResponse)
def backups_page(request: Request, user: CurrentUser = Depends(owner_user), msg: str = "", ok: str = ""):
    off = backup.offsite_dir()
    return render(request, "backups.html", {
        "available": backup.db_path() is not None, "local_dir": str(backup.local_dir()), "offsite": str(off) if off else "",
        "local_files": backup.listing(backup.local_dir())[:14], "offsite_files": backup.listing(off)[:30] if off else [],
        "offsite_ok": bool(off and off.is_dir()), "status": backup.status, "msg": msg, "ok": ok,
        "on_pc": auth.is_local_request(request)})


@app.post("/backups/now")
def backups_now(user: CurrentUser = Depends(owner_user)):
    r = backup.backup_now()
    if not r["ok"]:
        return RedirectResponse(f"/backups?msg={quote(r['error'])}", status_code=303)
    if r.get("offsite_error"):
        return RedirectResponse(f"/backups?msg={quote('Saved here, but not off-site: ' + r['offsite_error'])}",
                                status_code=303)
    return RedirectResponse(f"/backups?ok={quote('Backed up' + (' here and off-site.' if r['offsite'] else '.'))}",
                            status_code=303)


@app.post("/backups/offsite")
def backups_offsite(request: Request, folder: str = Form(""), clear: str = Form(""),
                    user: CurrentUser = Depends(owner_user)):
    """Choose where off-site copies go. Only from the PC itself: it decides where files are written."""
    if not auth.is_local_request(request):
        raise HTTPException(403, "Set the off-site folder on the PC that runs the board.")
    if clear:
        backup.set_offsite_dir(None)
        return RedirectResponse(f"/backups?ok={quote('Off-site copies turned off.')}", status_code=303)
    folder = folder.strip().strip('"')
    err = backup.check_folder(folder)
    if err:
        return RedirectResponse(f"/backups?msg={quote(err)}", status_code=303)
    backup.set_offsite_dir(folder)
    r = backup.backup_now()
    note = "Off-site folder saved and a first copy made." if r.get("ok") and not r.get("offsite_error") \
        else "Folder saved, but the first copy failed: " + (r.get("offsite_error") or r.get("error") or "")
    return RedirectResponse(f"/backups?{'ok' if 'failed' not in note else 'msg'}={quote(note)}", status_code=303)


# ---------- team (admins) ----------

@app.get("/team", response_class=HTMLResponse)
def team_page(request: Request, user: CurrentUser = Depends(admin_user), msg: str = ""):
    with session_scope() as db:
        users = db.scalars(select(User).order_by(User.active.desc(), User.name)).all()
        load = {u.id: 0 for u in users}
        for p in db.scalars(select(Project).where(Project.assignee_id.is_not(None))).all():
            if p.decision not in CLOSED_STAGES:
                load[p.assignee_id] = load.get(p.assignee_id, 0) + 1
        people = [{"u": u, "open": load.get(u.id, 0)} for u in users]
    return render(request, "team.html", {"people": people, "msg": msg, "error": None, "form": {},
                                         "roles": assignable_roles(user)})


def _team_error(request, err, form):
    with session_scope() as db:
        users = db.scalars(select(User).order_by(User.active.desc(), User.name)).all()
        people = [{"u": u, "open": 0} for u in users]
    return render(request, "team.html", {"people": people, "msg": "", "error": err, "form": form,
                                         "roles": assignable_roles(request.state.user)}, 400)


def assignable_roles(user: CurrentUser) -> list[tuple[str, str]]:
    """Roles this person may give: only owners can make (or change) owners."""
    return [(k, v) for k, v in ROLES if user.is_owner or k != "owner"]


@app.post("/team/add", response_class=HTMLResponse)
def add_member(request: Request, name: str = Form(...), username: str = Form(...), role: str = Form("estimator"),
               password: str = Form(...), user: CurrentUser = Depends(admin_user)):
    uname = auth.normalize_username(username)
    form = {"name": name, "username": username, "role": role}
    if role not in dict(assignable_roles(user)):
        return _team_error(request, "Pick a role." if role not in dict(ROLES) else "Only a technical owner can add a technical owner.",
                           form)
    if not uname or not name.strip():
        return _team_error(request, "Enter a name and a username.", form)
    err = auth.password_problem(password, uname)
    if err:
        return _team_error(request, f"Temporary password: {err}", form)
    with session_scope() as db:
        if db.scalar(select(User).where(User.username == uname)):
            return _team_error(request, f"The username {uname} is taken.", form)
        db.add(User(username=uname, name=name.strip(), role=role, password_hash=auth.hash_password(password)))
    return RedirectResponse(f"/team?msg={quote(f'Added {name.strip()}. Give them their username and temporary password.')}",
                            status_code=303)


@app.post("/team/{uid}/update")
def update_member(uid: int, role: str = Form(...), active: str = Form("on"),
                  user: CurrentUser = Depends(admin_user)):
    if role not in dict(ROLES):
        raise HTTPException(400, "Unknown role")
    is_active = active == "on"
    with session_scope() as db:
        u = db.get(User, uid)
        if u is None:
            raise HTTPException(404)
        if not user.is_owner and (u.role == "owner" or role == "owner"):
            raise HTTPException(403, "Only a technical owner can change a technical owner's account or make someone a technical owner.")
        was_owner = u.role == "owner" and u.active
        u.role, u.active = role, is_active
        db.flush()
        if was_owner and auth.active_owner_count(db) == 0:
            db.rollback()
            return RedirectResponse(f"/team?msg={quote('Keep at least one active technical owner.')}", status_code=303)
        name = u.name
    if not is_active:
        auth.end_all_sessions(uid)
    return RedirectResponse(f"/team?msg={quote(f'Updated {name}.')}", status_code=303)


@app.post("/team/{uid}/reset", response_class=HTMLResponse)
def reset_member(request: Request, uid: int, password: str = Form(...), user: CurrentUser = Depends(admin_user)):
    with session_scope() as db:
        u = db.get(User, uid)
        if u is None:
            raise HTTPException(404)
        if u.role == "owner" and not user.is_owner:
            raise HTTPException(403, "Only a technical owner can reset a technical owner's password.")
        err = auth.password_problem(password, u.username)
        if err:
            return _team_error(request, f"New password for {u.name}: {err}", {})
        u.password_hash = auth.hash_password(password)
        name, uname = u.name, u.username
    auth.end_all_sessions(uid)
    auth.clear_failures(uname)
    return RedirectResponse(f"/team?msg={quote(f'Reset the password for {name}. They are signed out everywhere.')}",
                            status_code=303)


# ---------- sync ----------

@app.get("/sync", response_class=HTMLResponse)
def sync_page(request: Request, user: CurrentUser = Depends(lead_user)):
    with session_scope() as db:
        runs = db.scalars(select(SyncRun).order_by(SyncRun.started_at.desc()).limit(30)).all()
        connected = db.get(OAuthToken, "autodesk") is not None
    s = get_settings()
    return render(request, "sync.html", {"runs": runs, "connected": connected, "configured": bool(s.aps_client_id),
                                         "folder": folders.last_scan if folders.enabled() else None,
                                         "folder_root": str(folders.root()), "scan_every": s.folder_scan_seconds,
                                         "scanned": request.query_params.get("scanned"),
                                         "on_pc": auth.is_local_request(request), "refresh_time": clock(s.refresh_time),
                                         })


@app.post("/sync/scan-folders")
def scan_folders(user: CurrentUser = Depends(lead_user)):
    """Check the Projects folder now instead of waiting for the next automatic scan."""
    r = folders.scan()
    return RedirectResponse(f"/sync?scanned={r['added']}-{r['updated']}-{r['removed']}", status_code=303)


@app.post("/sync/import-snapshot")
def import_snapshot(user: CurrentUser = Depends(lead_user)):
    """Load data/raw_invites.psv (a fresh Bid Board pull) without using the command line."""
    from ..ingest import run_sync
    from ..sources.snapshot import SnapshotSource
    if not SNAPSHOT.exists():
        raise HTTPException(404, "No snapshot file in the data folder")
    run_sync(SnapshotSource(str(SNAPSHOT)))
    return RedirectResponse("/sync", status_code=303)


# ---------- Autodesk sign-in for the BuildingConnected API ----------

@app.get("/auth/autodesk/login")
def autodesk_login(request: Request, user: CurrentUser = Depends(owner_user)):
    from ..sources.buildingconnected import authorize_url
    if not get_settings().aps_client_id:
        raise HTTPException(400, "Set APS_CLIENT_ID and APS_CLIENT_SECRET first.")
    state = secrets.token_urlsafe(16)
    resp = RedirectResponse(authorize_url(state))
    resp.set_cookie("aps_state", state, httponly=True, max_age=600, samesite="lax", secure=auth.is_https(request))
    return resp


@app.get("/auth/autodesk/callback")
def autodesk_callback(request: Request, code: str = "", state: str = "", user: CurrentUser = Depends(owner_user)):
    from ..sources.buildingconnected import exchange_code
    if not code or not state or not secrets.compare_digest(state, request.cookies.get("aps_state", "")):
        raise HTTPException(400, "Sign-in could not be verified; try again.")
    exchange_code(code)
    return RedirectResponse("/sync", status_code=303)


# ---------- suppliers ----------

def _supplier_or_404(db, sid: int):
    from ..models import Supplier
    x = db.get(Supplier, sid)
    if x is None:
        raise HTTPException(404)
    return x


def _clean(form, key: str, n: int) -> str:
    return " ".join(str(form.get(key, "") or "").split())[:n]


def _supplier_note(db, sid: int, text: str, user: CurrentUser | None):
    from ..models import SupplierNote
    db.add(SupplierNote(supplier_id=sid, user_id=user.id if user else None, text=text.strip()[:5000]))


@app.get("/suppliers", response_class=HTMLResponse)
def suppliers_page(request: Request, q: str = "", removed: int = 0, msg: str = "", user: CurrentUser = Depends(current_user)):
    from ..models import Supplier
    with session_scope() as db:
        rows = db.scalars(select(Supplier).where(Supplier.active.is_(not removed)).order_by(Supplier.name)).all()
        total = len(rows)
        needle = q.strip().lower()
        if needle:
            rows = [x for x in rows if needle in x.name.lower() or needle in (x.sells or "").lower() or needle in (x.branch or "").lower()
                    or any(needle in c.name.lower() for c in x.contacts if c.active)]
        materials = sorted({m for x in db.scalars(select(Supplier).where(Supplier.active.is_(True))).all() for m in x.materials},
                           key=str.lower)
        n_removed = db.scalar(select(func.count()).select_from(Supplier).where(Supplier.active.is_(False)))
        return render(request, "suppliers.html", {"rows": rows, "q": q, "total": total, "materials": materials, "msg": msg,
                                                   "removed": bool(removed), "n_removed": n_removed})


@app.post("/suppliers")
async def supplier_add(request: Request, user: CurrentUser = Depends(current_user)):
    from ..models import Supplier
    form = await request.form()
    name = _clean(form, "name", 200)
    if not name:
        return RedirectResponse(f"/suppliers?msg={quote('Enter the supplier’s name.')}", status_code=303)
    with session_scope() as db:
        old = db.scalar(select(Supplier).where(func.lower(Supplier.name) == name.lower()))
        if old is not None:
            if not old.active:
                old.active = True
                _supplier_note(db, old.id, "Added back to the supplier list.", user)
            return RedirectResponse(f"/suppliers/{old.id}?msg={quote(old.name + ' is already on the list.')}", status_code=303)
        x = Supplier(name=name, sells=_clean(form, "sells", 2000), branch=_clean(form, "branch", 300), phone=_clean(form, "phone", 60))
        db.add(x); db.flush()
        _supplier_note(db, x.id, "Added the supplier.", user)
        sid = x.id
    return RedirectResponse(f"/suppliers/{sid}", status_code=303)


@app.get("/suppliers/{sid}", response_class=HTMLResponse)
def supplier_page(request: Request, sid: int, msg: str = "", user: CurrentUser = Depends(current_user)):
    from ..models import SupplierNote
    with session_scope() as db:
        x = _supplier_or_404(db, sid)
        contacts = [c for c in x.contacts if c.active]
        removed_contacts = [c for c in x.contacts if not c.active]
        notes = db.scalars(select(SupplierNote).where(SupplierNote.supplier_id == sid).order_by(SupplierNote.at.desc())).all()
        notes = [{"at": n.at, "who": n.user.name if n.user else "System", "text": n.text} for n in notes]
        return render(request, "supplier.html", {"x": x, "contacts": contacts, "removed_contacts": removed_contacts, "notes": notes,
                                                  "msg": msg})


@app.post("/suppliers/{sid}")
async def supplier_update(request: Request, sid: int, user: CurrentUser = Depends(current_user)):
    from ..models import Supplier
    form = await request.form()
    fields = (("name", 200), ("sells", 2000), ("branch", 300), ("phone", 60), ("email", 200), ("website", 300),
              ("account_no", 100), ("terms", 200))
    labels = {"name": "name", "sells": "what they sell", "branch": "branch", "phone": "phone", "email": "email",
              "website": "website", "account_no": "account number", "terms": "terms"}
    with session_scope() as db:
        x = _supplier_or_404(db, sid)
        changed = []
        for f, n in fields:
            if f not in form:
                continue
            v = _clean(form, f, n)
            if f == "name":
                if not v or v == x.name:
                    continue
                if db.scalar(select(Supplier).where(func.lower(Supplier.name) == v.lower(), Supplier.id != sid)):
                    return RedirectResponse(f"/suppliers/{sid}?msg={quote('Another supplier already has that name.')}", status_code=303)
            if v != (getattr(x, f) or ""):
                setattr(x, f, v); changed.append(labels[f])
        if changed:
            _supplier_note(db, sid, f"Updated {', '.join(changed)}.", user)
    return RedirectResponse(f"/suppliers/{sid}?msg=Saved.", status_code=303)


@app.post("/suppliers/{sid}/remove")
def supplier_remove(sid: int, user: CurrentUser = Depends(current_user)):
    """Hide a supplier Forte no longer buys from. Its contacts and notes are kept."""
    with session_scope() as db:
        x = _supplier_or_404(db, sid)
        x.active = not x.active
        _supplier_note(db, sid, "Removed from the supplier list." if not x.active else "Added back to the supplier list.", user)
        name, active = x.name, x.active
    if active:
        return RedirectResponse(f"/suppliers/{sid}?msg=Back+on+the+list.", status_code=303)
    return RedirectResponse(f"/suppliers?msg={quote(name + ' removed. It stays under Removed suppliers.')}", status_code=303)


@app.post("/suppliers/{sid}/contacts")
async def supplier_contact_add(request: Request, sid: int, user: CurrentUser = Depends(current_user)):
    from ..models import SupplierContact
    form = await request.form()
    name = _clean(form, "name", 200)
    if not name:
        return RedirectResponse(f"/suppliers/{sid}?msg={quote('Enter the contact’s name.')}#contacts", status_code=303)
    with session_scope() as db:
        _supplier_or_404(db, sid)
        c = SupplierContact(supplier_id=sid, name=name, role=_clean(form, "role", 120), branch=_clean(form, "branch", 200),
                            email=_clean(form, "email", 200), phone=_clean(form, "phone", 60))
        db.add(c)
        _supplier_note(db, sid, f"Added contact {name}" + (f" ({c.role})" if c.role else "") + ".", user)
    return RedirectResponse(f"/suppliers/{sid}#contacts", status_code=303)


@app.post("/suppliers/contacts/{cid}")
async def supplier_contact_update(request: Request, cid: int, user: CurrentUser = Depends(current_user)):
    from ..models import SupplierContact
    form = await request.form()
    with session_scope() as db:
        c = db.get(SupplierContact, cid)
        if c is None:
            raise HTTPException(404)
        sid = c.supplier_id
        if form.get("action") == "remove":
            c.active = False
            _supplier_note(db, sid, f"Removed contact {c.name}.", user)
        elif form.get("action") == "restore":
            c.active = True
            _supplier_note(db, sid, f"Added back contact {c.name}.", user)
        else:
            new = {f: _clean(form, f, n) for f, n in (("name", 200), ("role", 120), ("branch", 200), ("email", 200), ("phone", 60))}
            new["name"] = new["name"] or c.name
            changed = [f for f, v in new.items() if v != (getattr(c, f) or "")]
            for f in changed:
                setattr(c, f, new[f])
            if changed:
                _supplier_note(db, sid, f"Updated {c.name}: {', '.join(changed)}.", user)
    return RedirectResponse(f"/suppliers/{sid}#contacts", status_code=303)


@app.post("/suppliers/{sid}/notes")
def supplier_add_note(sid: int, text: str = Form(...), user: CurrentUser = Depends(current_user)):
    with session_scope() as db:
        _supplier_or_404(db, sid)
        if text.strip():
            _supplier_note(db, sid, text, user)
    return RedirectResponse(f"/suppliers/{sid}#notes", status_code=303)
