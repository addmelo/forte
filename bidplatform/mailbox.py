# Copyright (c) 2026 Alex Melo. Licensed only for Forte Builders LLC's internal use; see LICENSE.
"""Each team member's own mailbox: sync (IMAP), send (SMTP), threads, flags and project links.

Every person connects their own email on Settings → My email. The board then:
- syncs every folder for the last `lookback_days` (then only new mail), keeping bodies and attachment lists, so the
  Email section works like a mail app (read, reply, reply all, forward, star, mark unread, move to Trash/Archive);
- groups messages into threads (Message-ID / In-Reply-To / References);
- links threads to projects, automatically when the subject names a project on the board or the sender is a GC
  contact on it, or by hand; linked threads show on the project page for everyone who can see the project;
- feeds new Inbox mail to the invite reader (mail.handle), so invites by email still land on the board;
- sends mail through the person's own SMTP server and saves a copy in their Sent folder.

A person's mailbox is private: only they see it in the Email section. Nothing is ever permanently deleted:
"Delete" moves a message to Trash on the server.

Passwords are typed by their owner and kept in data/mail_accounts/<user id>.json on the PC, never in the database.
"""
from __future__ import annotations

import email
import email.policy
import email.utils
import hashlib
import html as html_lib
import imaplib
import json
import logging
import re
import smtplib
import ssl
import threading
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage as Mime
from pathlib import Path

from sqlalchemy import func, or_, select

from .config import get_settings
from .db import session_scope
from .models import Company, Contact, Invite, MailAccount, MailDraft, MailMessage, MailThreadLink, Project, User, aware, utcnow

log = logging.getLogger("bidplatform.mailbox")
SYNC_SECONDS = 300
MAX_HTML = 400_000
MAX_TEXT = 200_000
_locks: dict[int, threading.Lock] = {}
status: dict[int, dict] = {}          # user id -> {"state", "message", "finished"}


# ---------- passwords (outside the database) ----------

def _secret_path(user_id: int) -> Path:
    return Path(get_settings().snapshot_path).resolve().parent / "mail_accounts" / f"{user_id}.json"


def get_password(user_id: int) -> str:
    try:
        return json.loads(_secret_path(user_id).read_text(encoding="utf-8")).get("password", "")
    except (OSError, ValueError):
        return ""


def set_password(user_id: int, password: str):
    p = _secret_path(user_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"password": password}), encoding="utf-8")


def ready(acct: MailAccount | None) -> bool:
    return bool(acct and acct.enabled and acct.imap_host and acct.username and get_password(acct.user_id))


# ---------- the IMAP connection ----------

ROLE_FLAGS = {"\\sent": "sent", "\\trash": "trash", "\\archive": "archive", "\\drafts": "drafts", "\\junk": "junk", "\\all": "all"}
ROLE_NAMES = {"sent": ("sent", "sent items", "sent mail", "inbox.sent"), "trash": ("trash", "deleted items", "inbox.trash", "deleted"),
              "archive": ("archive", "inbox.archive", "archives"), "drafts": ("drafts", "inbox.drafts"),
              "junk": ("junk", "spam", "inbox.junk", "inbox.spam", "junk e-mail")}


def _q(folder: str) -> str:
    return '"' + folder.replace("\\", "\\\\").replace('"', '\\"') + '"'


class Imap:
    """Thin wrapper over imaplib with the calls the board uses. Tests swap in a fake with the same methods."""

    def __init__(self, host: str, port: int, username: str, password: str):
        self.c = imaplib.IMAP4_SSL(host, int(port or 993), timeout=60, ssl_context=ssl.create_default_context())
        self.c.login(username, password)
        self.caps = {c.decode() if isinstance(c, bytes) else c for c in (self.c.capabilities or ())}

    def folders(self) -> list[tuple[str, str]]:
        typ, data = self.c.list()
        out = []
        for raw in data or []:
            if not raw:
                continue
            line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
            m = re.match(r'\((?P<flags>[^)]*)\)\s+(?:"(?P<d>[^"]*)"|NIL)\s+(?P<name>.+)$', line)
            if not m:
                continue
            name = m.group("name").strip()
            if name.startswith('"') and name.endswith('"'):
                name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
            flags = m.group("flags").lower()
            if "\\noselect" in flags:
                continue
            role = next((r for f, r in ROLE_FLAGS.items() if f in flags), "")
            out.append((name, role))
        return out

    def select(self, folder: str, readonly: bool = True) -> int:
        typ, _ = self.c.select(_q(folder), readonly=readonly)
        if typ != "OK":
            raise RuntimeError(f"The folder “{folder}” couldn't be opened.")
        typ, data = self.c.response("UIDVALIDITY")
        try:
            return int(data[0])
        except (TypeError, ValueError, IndexError):
            typ, data = self.c.status(_q(folder), "(UIDVALIDITY)")
            m = re.search(rb"UIDVALIDITY (\d+)", data[0] if data else b"")
            return int(m.group(1)) if m else 0

    def search(self, criteria: str) -> list[int]:
        typ, data = self.c.uid("search", None, criteria)
        return [int(x) for x in data[0].split()] if typ == "OK" and data and data[0] else []

    def fetch(self, uids: list[int]) -> list[tuple[int, set[str], bytes]]:
        out = []
        for chunk in (uids[i:i + 25] for i in range(0, len(uids), 25)):
            typ, data = self.c.uid("fetch", ",".join(map(str, chunk)), "(UID FLAGS BODY.PEEK[])")
            for item in data or []:
                if isinstance(item, tuple):
                    head = item[0].decode("utf-8", "replace")
                    m = re.search(r"UID (\d+)", head)
                    flags = set(re.search(r"FLAGS \(([^)]*)\)", head).group(1).split()) if "FLAGS (" in head else set()
                    if m:
                        out.append((int(m.group(1)), flags, item[1]))
        return out

    def flags(self, uids: list[int]) -> dict[int, set[str]]:
        out = {}
        for chunk in (uids[i:i + 500] for i in range(0, len(uids), 500)):
            typ, data = self.c.uid("fetch", ",".join(map(str, chunk)), "(UID FLAGS)")
            for item in data or []:
                line = item.decode("utf-8", "replace") if isinstance(item, bytes) else (item[0].decode() if isinstance(item, tuple) else "")
                m = re.search(r"UID (\d+)", line); f = re.search(r"FLAGS \(([^)]*)\)", line)
                if m:
                    out[int(m.group(1))] = set(f.group(1).split()) if f else set()
        return out

    def store(self, uid: int, add: bool, flag: str):
        self.c.uid("store", str(uid), "+FLAGS" if add else "-FLAGS", f"({flag})")

    def store_many(self, uids: list[int], add: bool, flag: str):
        for i in range(0, len(uids), 200):          # one command per 200 messages
            self.c.uid("store", ",".join(map(str, uids[i:i + 200])), "+FLAGS" if add else "-FLAGS", f"({flag})")

    def mark_all_seen(self):
        """Every message in the selected folder, including mail older than the board keeps."""
        self.c.uid("store", "1:*", "+FLAGS", "(\\Seen)")

    def move(self, uid: int, dest: str):
        if "MOVE" in self.caps:
            typ, _ = self.c.uid("move", str(uid), _q(dest))
            if typ == "OK":
                return
        typ, _ = self.c.uid("copy", str(uid), _q(dest))
        if typ != "OK":
            raise RuntimeError(f"Couldn't move the message to {dest}.")
        self.c.uid("store", str(uid), "+FLAGS", "(\\Deleted)")
        if "UIDPLUS" in self.caps:                 # expunge only this message, never others marked deleted
            self.c.uid("expunge", str(uid))

    def append(self, folder: str, raw: bytes, flags: str = "(\\Seen)"):
        self.c.append(_q(folder), flags, imaplib.Time2Internaldate(time.time()), raw)

    def find_by_message_id(self, folder: str, message_id: str) -> list[int]:
        self.select(folder, readonly=True)
        typ, data = self.c.uid("search", None, "HEADER", "Message-ID", f'"{message_id}"')
        return [int(x) for x in data[0].split()] if typ == "OK" and data and data[0] else []

    def remove(self, folder: str, uid: int):
        """Remove one message for good (used only for superseded drafts)."""
        self.select(folder, readonly=False)
        self.c.uid("store", str(uid), "+FLAGS", "(\\Deleted)")
        if "UIDPLUS" in self.caps:
            self.c.uid("expunge", str(uid))

    def count(self, folder: str) -> int:
        typ, data = self.c.status(_q(folder), "(MESSAGES)")
        m = re.search(rb"MESSAGES (\d+)", data[0] if data else b"")
        return int(m.group(1)) if m else 0

    def create(self, name: str):
        typ, data = self.c.create(_q(name))
        if typ != "OK":
            raise RuntimeError(f"The server didn't create the folder: {data[0].decode('utf-8', 'replace') if data else typ}")
        self.c.subscribe(_q(name))

    def rename(self, old: str, new: str):
        typ, data = self.c.rename(_q(old), _q(new))
        if typ != "OK":
            raise RuntimeError(f"The server didn't rename the folder: {data[0].decode('utf-8', 'replace') if data else typ}")
        try:
            self.c.unsubscribe(_q(old)); self.c.subscribe(_q(new))
        except Exception:
            pass

    def delete_folder(self, name: str):
        typ, data = self.c.delete(_q(name))
        if typ != "OK":
            raise RuntimeError(f"The server didn't delete the folder: {data[0].decode('utf-8', 'replace') if data else typ}")

    def separator(self) -> str:
        typ, data = self.c.list('""', '""')
        m = re.search(rb'\([^)]*\)\s+"(.)"', data[0] if data and data[0] else b"")
        return m.group(1).decode() if m else "/"

    def close(self):
        try:
            self.c.logout()
        except Exception:
            pass


def open_imap(acct: MailAccount) -> Imap:
    return Imap(acct.imap_host, acct.imap_port, acct.username, get_password(acct.user_id))


def send_smtp(acct: MailAccount, msg: Mime, recipients: list[str]):
    pw = get_password(acct.user_id)
    host, port = acct.smtp_host or acct.imap_host, int(acct.smtp_port or 465)
    ctx = ssl.create_default_context()
    if acct.smtp_security == "starttls":
        with smtplib.SMTP(host, port, timeout=60) as s:
            s.starttls(context=ctx); s.login(acct.username, pw); s.send_message(msg, to_addrs=recipients)
    else:
        with smtplib.SMTP_SSL(host, port, timeout=60, context=ctx) as s:
            s.login(acct.username, pw); s.send_message(msg, to_addrs=recipients)


def test_account(acct: MailAccount) -> str:
    out = []
    try:
        box = open_imap(acct)
        try:
            fl = box.folders()
            out.append(f"Reading works: {len(fl)} folders ({', '.join(n for n, _ in fl[:6])}{'…' if len(fl) > 6 else ''}).")
        finally:
            box.close()
    except Exception as e:
        out.append(f"Reading failed: couldn't sign in to {acct.imap_host}: {e}")
    try:
        host, port = acct.smtp_host or acct.imap_host, int(acct.smtp_port or 465)
        ctx = ssl.create_default_context()
        if acct.smtp_security == "starttls":
            with smtplib.SMTP(host, port, timeout=30) as s:
                s.starttls(context=ctx); s.login(acct.username, get_password(acct.user_id))
        else:
            with smtplib.SMTP_SSL(host, port, timeout=30, context=ctx) as s:
                s.login(acct.username, get_password(acct.user_id))
        out.append("Sending works.")
    except Exception as e:
        out.append(f"Sending failed: couldn't sign in to {acct.smtp_host or acct.imap_host}:{acct.smtp_port}: {e}")
    return " ".join(out)


# ---------- reading one message ----------

def _addr_list(*values) -> list[list[str]]:
    return [[n.strip().strip('"'), a.lower()] for n, a in email.utils.getaddresses([str(v) for v in values if v]) if a]


def _ids(v: str) -> list[str]:
    return re.findall(r"<[^<>\s]+>", v or "")


def parse(raw: bytes) -> dict:
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    mid = (msg.get("Message-ID") or "").strip() or "<" + hashlib.sha1(raw).hexdigest() + "@board.local>"
    try:
        when = email.utils.parsedate_to_datetime(msg.get("Date")) if msg.get("Date") else None
        if when is not None and when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        when = None
    fname, faddr = email.utils.parseaddr(str(msg.get("From", "")))
    text, html, atts = "", "", []
    for i, part in enumerate(msg.walk()):
        if part.is_multipart():
            continue
        disp = part.get_content_disposition()
        name = part.get_filename()
        ctype = part.get_content_type()
        cid = (part.get("Content-ID") or "").strip("<> ")
        if name or disp == "attachment" or (cid and not ctype.startswith("text/")):
            payload = part.get_payload(decode=True) or b""
            atts.append([i, name or (f"image-{i}" if ctype.startswith("image/") else f"attachment-{i}"), len(payload), ctype, cid])
            continue
        try:
            body = part.get_content()
        except Exception:
            body = (part.get_payload(decode=True) or b"").decode("utf-8", "replace")
        if ctype == "text/plain" and not text:
            text = body
        elif ctype == "text/html" and not html:
            html = body
    if not text and html:
        from .mail import html_to_text
        text = html_to_text(html)
    refs = _ids(str(msg.get("References", "")))
    irt = (_ids(str(msg.get("In-Reply-To", ""))) or [""])[0]
    snippet = " ".join(re.sub(r"(?m)^>.*$", "", text).split())[:280]
    return dict(message_id=mid[:400], date=when, from_name=fname.strip().strip('"')[:200], from_email=faddr.lower()[:200],
                to=_addr_list(msg.get("To")), cc=_addr_list(msg.get("Cc")), subject=" ".join(str(msg.get("Subject", "")).split())[:500],
                in_reply_to=irt[:400], references=" ".join(refs)[:4000], body_text=text[:MAX_TEXT], body_html=html[:MAX_HTML],
                snippet=snippet, attachments=atts)


def thread_key(db, user_id: int, p: dict) -> str:
    """The thread a message belongs to: the first message of the chain (References), else the message it
    answers (and that message's thread), else itself."""
    refs = p["references"].split()
    for mid in ([refs[0]] if refs else []) + ([p["in_reply_to"]] if p["in_reply_to"] else []):
        row = db.scalar(select(MailMessage.thread_key).where(MailMessage.user_id == user_id, MailMessage.message_id == mid).limit(1))
        if row:
            return row
    if refs:
        return refs[0]
    return p["in_reply_to"] or p["message_id"]


# ---------- linking to the board ----------

def _project_index(db):
    from .mail import _tokens  # noqa: F401
    return [(pr.id, [pr.name] + list({i.invite_name for i in pr.invites})) for pr in db.scalars(select(Project)).all()]


def auto_link(db, user_id: int, row: MailMessage, projects=None):
    """Project and GC for a message: its thread's project if it has one, else a project named in the subject,
    and the GC from the other person's address."""
    from .mail import PLATFORM_DOMAINS, about_project, company_for, domain, gc_from_sender, match_project
    other = (row.to[0][1] if row.outgoing and row.to else row.from_email)
    platform = not row.outgoing and domain(row.from_email or "") in PLATFORM_DOMAINS
    c = company_for(db, other, {})
    if c is None and platform:                 # Procore: "Jane Doe (ACME BUILDERS)"
        gc = gc_from_sender(row.from_name or "", row.from_email or "")
        c = db.scalar(select(Company).where(func.lower(Company.name) == gc.lower())) if gc else None
    if c is not None:
        row.company_id = c.id
    pref = db.scalar(select(MailThreadLink).where(MailThreadLink.user_id == user_id, MailThreadLink.thread_key == row.thread_key)) if row.thread_key else None
    if pref is not None:                       # set by hand: never second-guessed
        row.project_id = pref.project_id
        return
    if row.project_id is None and row.thread_key:
        linked = db.scalar(select(MailMessage.project_id).where(MailMessage.user_id == user_id, MailMessage.thread_key == row.thread_key,
                                                                MailMessage.project_id.is_not(None)).limit(1))
        if linked:
            row.project_id = linked
    if row.project_id is None:
        # only a project named in full in the subject links a thread automatically (not words found in the body)
        index = projects if projects is not None else _project_index(db)
        row.project_id = match_project(index, row.subject, "")
        if row.project_id is None and platform:      # "...has a message regarding the project X"
            about = about_project(row.subject or "", row.body_text or "")
            row.project_id = match_project(index, about, "") if about else None


def link_thread(db, user_id: int, key: str, project_id: int | None, set_by: int | None = None, manual: bool = True):
    """Link (or unlink, project_id None) every message of a thread. manual=True remembers the choice so automatic
    linking never changes it again."""
    for m in db.scalars(select(MailMessage).where(MailMessage.user_id == user_id, MailMessage.thread_key == key)).all():
        m.project_id = project_id
    if manual and project_id is None:
        _clear_intake_links(db, user_id, key)
    if manual:
        pref = db.scalar(select(MailThreadLink).where(MailThreadLink.user_id == user_id, MailThreadLink.thread_key == key))
        if pref is None:
            pref = MailThreadLink(user_id=user_id, thread_key=key)
            db.add(pref)
        pref.project_id, pref.set_by, pref.set_at = project_id, set_by or user_id, utcnow()


def _clear_intake_links(db, user_id: int, key: str):
    """When a thread is taken off a project, the invite reader's log of the same emails comes off too, with the
    automatic "Email from …" lines it added to the project's history."""
    from .models import Activity, EmailMessage
    msgs = db.scalars(select(MailMessage).where(MailMessage.user_id == user_id, MailMessage.thread_key == key)).all()
    mids = [m.message_id for m in msgs if m.message_id]
    subjects = {m.subject[:160] for m in msgs if m.subject}
    for e in db.scalars(select(EmailMessage).where(EmailMessage.message_id.in_(mids or [""]), EmailMessage.kind == "correspondence")).all():
        pid = e.project_id
        e.project_id = None
        if pid:
            for a in db.scalars(select(Activity).where(Activity.project_id == pid, Activity.user_id.is_(None))).all():
                if (a.text.startswith("Email from ") or a.text.startswith("Email to ")) and any(a.text.endswith(": " + sj) for sj in subjects):
                    db.delete(a)


def unlinked_by_hand(db, user_id: int, key: str) -> bool:
    return db.scalar(select(MailThreadLink.id).where(MailThreadLink.user_id == user_id, MailThreadLink.thread_key == key,
                                                     MailThreadLink.project_id.is_(None))) is not None


def is_manual(db, user_id: int, key: str) -> bool:
    return db.scalar(select(MailThreadLink.id).where(MailThreadLink.user_id == user_id, MailThreadLink.thread_key == key)) is not None


# ---------- sync ----------

def discover_folders(box) -> list[list[str]]:
    found = box.folders()
    out = []
    for name, role in found:
        low = name.lower()
        if not role:
            if low == "inbox":
                role = "inbox"
            else:
                role = next((r for r, names in ROLE_NAMES.items() if low in names or low.endswith("." + names[0]) or low.endswith("/" + names[0])), "")
        out.append([name, role or ("inbox" if low == "inbox" else "")])
    order = {"inbox": 0, "drafts": 1, "sent": 2, "archive": 3, "junk": 8, "trash": 9}
    out.sort(key=lambda f: (order.get(f[1], 5), f[0].lower()))
    return out


def folder_for(acct: MailAccount, role: str) -> str | None:
    return next((n for n, r in (acct.folders or []) if r == role), None)


def sync_user(user_id: int, now: datetime | None = None) -> str:
    """Bring one person's mailbox up to date. Never raises; returns a short result."""
    lock = _locks.setdefault(user_id, threading.Lock())
    if not lock.acquire(blocking=False):
        return "Already checking for mail."
    now = now or utcnow()
    status[user_id] = {"state": "running", "message": "Checking for new mail…", "finished": None}
    new = 0
    try:
        with session_scope() as db:
            acct = db.scalar(select(MailAccount).where(MailAccount.user_id == user_id))
            if not ready(acct):
                return "Email isn't set up."
            snapshot = {c.key: getattr(acct, c.key) for c in MailAccount.__table__.columns}
        acct_obj = MailAccount(**snapshot)
        box = open_imap(acct_obj)
        try:
            folders = discover_folders(box)
            state = dict(snapshot.get("sync_state") or {})
            for name, role in folders:
                try:
                    new += _sync_folder(box, acct_obj, name, role, state, now)
                except Exception as e:
                    log.warning("Syncing %s for user %s failed: %s", name, user_id, e)
            try:
                filed = file_gc_mail(box, user_id)       # GC email out of the Inbox into GCs/<GC name>
            except Exception as e:
                filed = {}
                log.warning("Filing GC email for user %s failed: %s", user_id, e)
            if filed:
                folders = discover_folders(box)
                for name, role in folders:
                    if name in filed:
                        try:
                            _sync_folder(box, acct_obj, name, role, state, now)   # already counted as new in the Inbox
                        except Exception as e:
                            log.warning("Syncing %s for user %s failed: %s", name, user_id, e)
            with session_scope() as db:
                acct = db.scalar(select(MailAccount).where(MailAccount.user_id == user_id))
                acct.folders, acct.sync_state, acct.last_sync, acct.last_error = folders, state, utcnow(), ""
        finally:
            box.close()
        msg = f"{new} new message{'s' if new != 1 else ''}." if new else "No new mail."
        try:
            from . import mail
            mail.download_pending_for_user(user_id)
        except Exception:
            log.exception("Saving plan attachments failed")
        status[user_id] = {"state": "ok", "message": msg, "finished": utcnow(), "new": new}
        return msg
    except Exception as e:
        log.warning("Mail sync for user %s failed: %s", user_id, e)
        with session_scope() as db:
            acct = db.scalar(select(MailAccount).where(MailAccount.user_id == user_id))
            if acct is not None:
                acct.last_error = str(e)[:500]
        status[user_id] = {"state": "error", "message": f"Couldn't check mail: {e}", "finished": utcnow()}
        return status[user_id]["message"]
    finally:
        lock.release()


GC_PARENT = "GCs"


def clean_folder_name(name: str) -> str:
    """A GC's name as a mail folder: no characters servers use to nest folders ("Inc." -> "Inc")."""
    return re.sub(r"\s+", " ", re.sub(r'[./\\"%*]', "", name or "")).strip()[:60]


def gc_parent(folders, sep: str) -> str:
    """Where the GC folders go: beside the person's own folders (under INBOX on servers that keep them there)."""
    under_inbox = any(n.upper().startswith("INBOX" + sep) for n, _ in (folders or []))
    return ("INBOX" + sep if under_inbox else "") + GC_PARENT


def company_of(db, row: MailMessage):
    """The GC that sent a message: a known contact or company address, or the GC Procore names in the sender."""
    from .mail import PLATFORM_DOMAINS, company_for, domain, gc_from_sender
    if row.company_id:
        return db.get(Company, row.company_id)
    c = company_for(db, row.from_email or "", {})
    if c is None and domain(row.from_email or "") in PLATFORM_DOMAINS:
        gc = gc_from_sender(row.from_name or "", row.from_email or "")
        c = db.scalar(select(Company).where(func.lower(Company.name) == gc.lower())) if gc else None
    return c


def file_gc_mail(box, user_id: int) -> dict[str, int]:
    """Move Inbox email from each GC into its own folder (GCs/<GC name>), making the folders as needed. Email from
    anyone who isn't a GC on the board stays in the Inbox. Returns {folder: messages moved}."""
    with session_scope() as db:
        acct = db.scalar(select(MailAccount).where(MailAccount.user_id == user_id))
        if acct is None or not acct.gc_folders:
            return {}
        inbox = folder_for(acct, "inbox") or "INBOX"
        own = (acct.email or "").rsplit("@", 1)[-1].lower()
        plan: dict[str, list] = {}
        for r in db.scalars(select(MailMessage).where(MailMessage.user_id == user_id, MailMessage.folder == inbox,
                                                      MailMessage.outgoing.is_(False), MailMessage.uid > 0)).all():
            if own and (r.from_email or "").lower().endswith("@" + own):
                continue                                   # a teammate, not a GC
            c = company_of(db, r)
            if c is not None and clean_folder_name(c.name):
                plan.setdefault(clean_folder_name(c.name), []).append((r.id, r.uid))
        folders = list(acct.folders or [])
    if not plan:
        return {}
    sep = box.separator()
    parent = gc_parent(folders, sep)
    existing = {n.lower() for n, _ in box.folders()}
    if parent.lower() not in existing:
        box.create(parent)
        existing.add(parent.lower())
    moved: dict[str, int] = {}
    for name, items in sorted(plan.items()):
        dest = parent + sep + name
        if dest.lower() not in existing:
            box.create(dest)
            existing.add(dest.lower())
        box.select(inbox, readonly=False)
        done = []
        for _id, uid in items:
            try:
                box.move(uid, dest)
                done.append(_id)
            except Exception as e:
                log.warning("Couldn't file message %s into %s: %s", uid, dest, e)
        with session_scope() as db:
            for _id in done:
                r = db.get(MailMessage, _id)
                if r is not None:
                    db.delete(r)                           # the copy in the GC folder comes in with the folder's sync
        if done:
            moved[dest] = len(done)
    if moved:
        log.info("Filed GC email: %s", moved)
    return moved


def _sync_folder(box, acct: MailAccount, folder: str, role: str, state: dict, now: datetime) -> int:
    validity = box.select(folder)
    st = state.get(folder) or {}
    since = now - timedelta(days=int(acct.lookback_days or 60))
    with session_scope() as db:
        if st.get("validity") and st["validity"] != validity:      # the server renumbered the folder: start over
            for m in db.scalars(select(MailMessage).where(MailMessage.user_id == acct.user_id, MailMessage.folder == folder,
                                                          MailMessage.uid > 0)).all():
                db.delete(m)
            st = {}
    window = box.search(f"SINCE {since.strftime('%d-%b-%Y')}")
    last = int(st.get("last_uid") or 0)
    todo = [u for u in window if u > last] if last else window
    added = 0
    projects = None
    for uid, flags, raw in box.fetch(todo) if todo else []:
        try:
            p = parse(raw)
        except Exception as e:
            log.warning("Couldn't read message %s in %s: %s", uid, folder, e)
            continue
        with session_scope() as db:
            if db.scalar(select(MailMessage.id).where(MailMessage.user_id == acct.user_id, MailMessage.folder == folder, MailMessage.uid == uid)):
                continue
            # a message sent from the board shows right away with a temporary uid; the server copy replaces it
            for local in db.scalars(select(MailMessage).where(MailMessage.user_id == acct.user_id, MailMessage.uid < 0,
                                                              MailMessage.message_id == p["message_id"])).all():
                p_project = local.project_id
                db.delete(local); db.flush()
                p["_project"] = p_project
            outgoing = role == "sent" or p["from_email"] == (acct.email or acct.username).lower()
            row = MailMessage(user_id=acct.user_id, folder=folder, uid=uid, message_id=p["message_id"], in_reply_to=p["in_reply_to"],
                              references=p["references"], subject=p["subject"], from_name=p["from_name"], from_email=p["from_email"],
                              to=p["to"], cc=p["cc"], date=p["date"] or now, snippet=p["snippet"], body_text=p["body_text"],
                              body_html=p["body_html"], attachments=p["attachments"] or None, seen="\\Seen" in flags,
                              flagged="\\Flagged" in flags, answered="\\Answered" in flags, outgoing=outgoing,
                              project_id=p.get("_project"))
            row.thread_key = thread_key(db, acct.user_id, p)
            if projects is None:
                projects = _project_index(db)
            auto_link(db, acct.user_id, row, projects)
            db.add(row)
        added += 1
        if role == "inbox":
            with session_scope() as db:
                row = db.scalar(select(MailMessage).where(MailMessage.user_id == acct.user_id, MailMessage.folder == folder, MailMessage.uid == uid))
                no_project = bool(row and unlinked_by_hand(db, acct.user_id, row.thread_key or row.message_id))
            pid = _intake(acct, folder, uid, raw, now, allow_project=not no_project)
            if pid:
                with session_scope() as db:
                    row = db.scalar(select(MailMessage).where(MailMessage.user_id == acct.user_id, MailMessage.folder == folder,
                                                              MailMessage.uid == uid))
                    if row is not None and row.project_id is None and not is_manual(db, acct.user_id, row.thread_key or row.message_id):
                        link_thread(db, acct.user_id, row.thread_key or row.message_id, pid, manual=False)
        last = max(last, uid)
    # flags and removals for what we already have in this window
    with session_scope() as db:
        rows = db.scalars(select(MailMessage).where(MailMessage.user_id == acct.user_id, MailMessage.folder == folder,
                                                    MailMessage.uid > 0)).all()
        on_server = set(window)
        known = [r for r in rows if r.date is None or aware(r.date) >= since - timedelta(days=1)]
        fl = box.flags([r.uid for r in known if r.uid in on_server]) if known else {}
        for r in known:
            if r.uid not in on_server:
                db.delete(r)                       # moved or deleted in another mail app
            elif r.uid in fl:
                f = fl[r.uid]
                r.seen, r.flagged, r.answered = "\\Seen" in f, "\\Flagged" in f, "\\Answered" in f
    state[folder] = {"validity": validity, "last_uid": max([last] + window[-1:]) if window else last}
    return added


def _intake(acct: MailAccount, folder: str, uid: int, raw: bytes, now: datetime, allow_project: bool = True):
    """New Inbox mail also goes through the invite reader (invites, review list, GC correspondence log)."""
    from . import mail
    from .models import EmailMessage
    try:
        p = mail.parse(raw)
        with session_scope() as db:
            if db.scalar(select(EmailMessage.id).where(EmailMessage.message_id == p.message_id)):
                return None
        a = mail.Account(host=acct.imap_host, username=(acct.email or acct.username))
        mail.handle(p, f"u{acct.user_id}/{folder}", str(uid), a, mail.Result(), now, allow_project=allow_project)
        with session_scope() as db:
            return db.scalar(select(EmailMessage.project_id).where(EmailMessage.message_id == p.message_id))
    except Exception:
        log.exception("Invite reader failed on a message")
    return None


# ---------- background ----------

_bg: threading.Thread | None = None


def start_background():
    global _bg
    if _bg is not None or get_settings().mail_sync_seconds <= 0:
        return

    def loop():
        while True:
            try:
                for uid in account_user_ids():
                    sync_user(uid)
            except Exception:
                log.exception("Background mail sync failed")
            time.sleep(get_settings().mail_sync_seconds)
    _bg = threading.Thread(target=loop, name="mail-sync", daemon=True)
    _bg.start()


def account_user_ids() -> list[int]:
    with session_scope() as db:
        accts = db.scalars(select(MailAccount).where(MailAccount.enabled.is_(True))).all()
        return [a.user_id for a in accts if ready(a)]


def sync_in_background(user_id: int):
    lock = _locks.setdefault(user_id, threading.Lock())
    if not lock.locked():       # show "checking" right away, before the thread gets going
        status[user_id] = {"state": "running", "message": "Checking for new mail…", "finished": None}
    threading.Thread(target=sync_user, args=(user_id,), name=f"mail-sync-{user_id}", daemon=True).start()


# ---------- actions on the server ----------

def _with_box(user_id: int, fn):
    with session_scope() as db:
        acct = db.scalar(select(MailAccount).where(MailAccount.user_id == user_id))
        snapshot = {c.key: getattr(acct, c.key) for c in MailAccount.__table__.columns}
    a = MailAccount(**snapshot)
    box = open_imap(a)
    try:
        return fn(box, a)
    finally:
        box.close()


def set_flag(user_id: int, msg_id: int, flag: str, on: bool):
    """flag: seen | flagged. Updates the server and the board."""
    imap_flag = {"seen": "\\Seen", "flagged": "\\Flagged"}[flag]
    with session_scope() as db:
        m = db.get(MailMessage, msg_id)
        if m is None or m.user_id != user_id:
            raise PermissionError
        folder, uid = m.folder, m.uid
        setattr(m, flag, on)
    if uid > 0:
        try:
            _with_box(user_id, lambda box, a: (box.select(folder, readonly=False), box.store(uid, on, imap_flag)))
        except Exception as e:
            log.warning("Couldn't update the flag on the server: %s", e)


def thread_message_ids(db, user_id: int, ids: list[int]) -> list[int]:
    """Every message in the threads these messages belong to (the list shows one row per thread)."""
    rows = db.scalars(select(MailMessage).where(MailMessage.user_id == user_id, MailMessage.id.in_(ids or [0]))).all()
    keys = {r.thread_key for r in rows if r.thread_key}
    out = {r.id for r in rows}
    if keys:
        out |= set(db.scalars(select(MailMessage.id).where(MailMessage.user_id == user_id, MailMessage.thread_key.in_(keys))).all())
    return sorted(out)


def set_flag_many(user_id: int, msg_ids: list[int], flag: str, on: bool) -> int:
    """Read/unread or star/unstar several messages at once: the board right away, the server in one sign-in."""
    imap_flag = {"seen": "\\Seen", "flagged": "\\Flagged"}[flag]
    by_folder: dict[str, list[int]] = {}
    with session_scope() as db:
        rows = db.scalars(select(MailMessage).where(MailMessage.user_id == user_id, MailMessage.id.in_(msg_ids or [0]))).all()
        for m in rows:
            if getattr(m, flag) != on:
                setattr(m, flag, on)
                if m.uid > 0:
                    by_folder.setdefault(m.folder, []).append(m.uid)
        changed = len(rows)
    if by_folder:
        def work(box, a):
            for folder, uids in by_folder.items():
                box.select(folder, readonly=False)
                box.store_many(uids, on, imap_flag)
        try:
            _with_box(user_id, work)
        except Exception as e:
            log.warning("Couldn't update flags on the server: %s", e)
    return changed


def mark_folder_read(user_id: int, folder: str) -> int:
    """Mark everything in a folder read, on the board and on the server (older mail too)."""
    with session_scope() as db:
        acct = db.scalar(select(MailAccount).where(MailAccount.user_id == user_id))
        if folder not in [n for n, _ in (acct.folders or [])]:
            raise ValueError("That folder isn't in your mailbox.")
        rows = db.scalars(select(MailMessage).where(MailMessage.user_id == user_id, MailMessage.folder == folder,
                                                    MailMessage.seen.is_(False))).all()
        for m in rows:
            m.seen = True
        n = len(rows)
    try:
        _with_box(user_id, lambda box, a: (box.select(folder, readonly=False), box.mark_all_seen()))
    except Exception as e:
        log.warning("Couldn't mark %s read on the server: %s", folder, e)
    return n


def move(user_id: int, msg_id: int, role: str) -> str:
    """Move a message to Trash or Archive (role). Returns the folder name."""
    with session_scope() as db:
        m = db.get(MailMessage, msg_id)
        if m is None or m.user_id != user_id:
            raise PermissionError
        acct = db.scalar(select(MailAccount).where(MailAccount.user_id == user_id))
        dest = folder_for(acct, role)
        folder, uid = m.folder, m.uid
        if not dest:
            raise RuntimeError(f"No {role} folder was found in this mailbox.")
        if folder == dest:
            return dest
    if uid > 0:
        _with_box(user_id, lambda box, a: (box.select(folder, readonly=False), box.move(uid, dest)))
    with session_scope() as db:
        m = db.get(MailMessage, msg_id)
        if m is not None:
            db.delete(m)                         # the copy in the destination arrives with the next sync
    return dest


def fetch_raw(user_id: int, msg_id: int) -> bytes:
    with session_scope() as db:
        m = db.get(MailMessage, msg_id)
        if m is None or m.user_id != user_id:
            raise PermissionError
        folder, uid = m.folder, m.uid
    if uid <= 0:
        raise RuntimeError("This message hasn't reached the server yet.")
    def get(box, a):
        box.select(folder)
        got = box.fetch([uid])
        if not got:
            raise RuntimeError("The message is no longer on the server.")
        return got[0][2]
    return _with_box(user_id, get)


def attachment(user_id: int, msg_id: int, part: int) -> tuple[str, str, bytes]:
    raw = fetch_raw(user_id, msg_id)
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    for i, p in enumerate(msg.walk()):
        if i == part:
            return p.get_filename() or f"attachment-{i}", p.get_content_type(), p.get_payload(decode=True) or b""
    raise RuntimeError("That attachment isn't in the message.")


def attachment_by_cid(user_id: int, msg_id: int, cid: str) -> tuple[str, bytes]:
    raw = fetch_raw(user_id, msg_id)
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    for p in msg.walk():
        if (p.get("Content-ID") or "").strip("<> ") == cid:
            return p.get_content_type(), p.get_payload(decode=True) or b""
    raise RuntimeError("Image not found.")


# ---------- composing and sending ----------

def text_to_html(text: str) -> str:
    esc = html_lib.escape(text)
    esc = re.sub(r"(https?://[^\s<]+)", r'<a href="\1">\1</a>', esc)
    return ("<div style=\"font-family:Arial,Helvetica,sans-serif;font-size:14px;line-height:1.45\">"
            + esc.replace("\n", "<br>\n") + "</div>")


def quote_text(m: MailMessage) -> str:
    when = ""
    if m.date:
        from zoneinfo import ZoneInfo
        t = aware(m.date).astimezone(ZoneInfo(get_settings().timezone))   # built by hand: Windows lacks %-d / %-I
        when = f"{t:%a, %b} {t.day}, {t.year} at {t.hour % 12 or 12}:{t:%M} {'AM' if t.hour < 12 else 'PM'}"
    who = f"{m.from_name} <{m.from_email}>" if m.from_name else m.from_email
    body = (m.body_text or "").strip()
    return f"\n\nOn {when}, {who} wrote:\n" + "\n".join("> " + l for l in body.splitlines())


def build(acct: MailAccount, to: list[str], cc: list[str], subject: str, body: str, attachments: list[tuple[str, str, bytes]],
          reply_to: MailMessage | None = None, is_html: bool = False) -> Mime:
    m = Mime()
    m["From"] = email.utils.formataddr((acct.display_name or "", acct.email or acct.username))
    if to:
        m["To"] = ", ".join(to)
    if cc:
        m["Cc"] = ", ".join(cc)
    m["Subject"] = subject
    m["Date"] = email.utils.format_datetime(datetime.now(timezone.utc))
    domain = (acct.email or acct.username).split("@")[-1] or "board.local"
    m["Message-ID"] = email.utils.make_msgid(domain=domain)
    if reply_to is not None and reply_to.message_id:
        m["In-Reply-To"] = reply_to.message_id
        refs = (reply_to.references.split() if reply_to.references else []) + [reply_to.message_id]
        m["References"] = " ".join(refs[-20:])
    if is_html:
        clean = sanitize(to_cid(body))
        m.set_content(html_text(clean))
        m.add_alternative(WRAP.format(clean), subtype="html")
        if f"cid:{LOGO_CID}" in clean:            # embed the logo so it shows without "load pictures"
            html_part = m.get_payload()[1]
            html_part.add_related(logo_bytes(), maintype="image", subtype="png", cid=f"<{LOGO_CID}>",
                                  filename="forte-logo.png", disposition="inline")
    else:
        m.set_content(body)
        m.add_alternative(text_to_html(body), subtype="html")
    for name, ctype, data in attachments:
        main, _, sub = (ctype or "application/octet-stream").partition("/")
        m.add_attachment(data, maintype=main, subtype=sub or "octet-stream", filename=name)
    return m


def split_addresses(value: str) -> list[str]:
    return [a for _, a in email.utils.getaddresses([value or ""]) if a and "@" in a]


def send(user_id: int, to: str, cc: str, bcc: str, subject: str, body: str, attachments: list[tuple[str, str, bytes]],
         reply_to_id: int | None = None, project_id: int | None = None, company_id: int | None = None, is_html: bool = False) -> int:
    """Send from the person's own mailbox; returns the board's id for the sent message."""
    to_l, cc_l, bcc_l = split_addresses(to), split_addresses(cc), split_addresses(bcc)
    if not (to_l or cc_l or bcc_l):
        raise ValueError("Add at least one recipient.")
    with session_scope() as db:
        acct = db.scalar(select(MailAccount).where(MailAccount.user_id == user_id))
        if not ready(acct):
            raise RuntimeError("Set up your email on Settings → My email first.")
        snapshot = {c.key: getattr(acct, c.key) for c in MailAccount.__table__.columns}
        orig = db.get(MailMessage, reply_to_id) if reply_to_id else None
        if orig is not None and orig.user_id != user_id:
            raise PermissionError
        orig_snapshot = None
        if orig is not None:
            orig_snapshot = MailMessage(message_id=orig.message_id, references=orig.references)
            orig_folder, orig_uid, orig_key, orig_project = orig.folder, orig.uid, orig.thread_key, orig.project_id
    a = MailAccount(**snapshot)
    msg = build(a, to_l, cc_l, subject, body, attachments, orig_snapshot, is_html=is_html)
    send_smtp(a, msg, to_l + cc_l + bcc_l)
    raw = msg.as_bytes()
    sent_folder = folder_for(a, "sent") or "Sent"
    if a.save_sent:
        try:
            _with_box(user_id, lambda box, acc: box.append(sent_folder, raw))
        except Exception as e:
            log.warning("Couldn't save a copy in %s: %s", sent_folder, e)
    if orig is not None and orig_uid > 0:
        try:
            _with_box(user_id, lambda box, acc: (box.select(orig_folder, readonly=False), box.store(orig_uid, True, "\\Answered")))
        except Exception:
            pass
    p = parse(raw)
    with session_scope() as db:
        row = MailMessage(user_id=user_id, folder=sent_folder, uid=-int(time.time() * 1000), message_id=p["message_id"],
                          in_reply_to=p["in_reply_to"], references=p["references"], subject=p["subject"], from_name=p["from_name"],
                          from_email=p["from_email"], to=p["to"], cc=p["cc"], date=utcnow(), snippet=p["snippet"],
                          body_text=p["body_text"], body_html=p["body_html"], attachments=p["attachments"] or None, seen=True, outgoing=True,
                          project_id=project_id if project_id else (orig_project if orig is not None else None), company_id=company_id)
        row.thread_key = orig_key if orig is not None else thread_key(db, user_id, p)
        if row.project_id is None or row.company_id is None:
            auto_link(db, user_id, row)
            if project_id:
                row.project_id = project_id
        db.add(row)
        if orig is not None:
            o = db.get(MailMessage, reply_to_id)
            if o is not None:
                o.answered = True
        db.flush()
        return row.id


# ---------- showing a message ----------

def safe_html(m: MailMessage, show_images: bool) -> str:
    """The message's HTML for a sandboxed iframe (no scripts can run there). Remote images are blocked unless
    the reader asks for them; inline images come from the board."""
    h = m.body_html or ""
    h = re.sub(r"(?is)<script.*?</script>", "", h)
    h = re.sub(r"(?i)\son\w+\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+)", "", h)
    h = from_cid(h)                                # our own logo shows from the board, even before the server copy arrives
    h = re.sub(r'(?i)src\s*=\s*(["\'])cid:([^"\']+)\1', lambda mm: f'src="/mail/m/{m.id}/cid/{html_lib.escape(mm.group(2))}"', h)
    img = "img-src 'self' data:" + (" https: http:" if show_images else "")
    csp = f"default-src 'none'; {img}; style-src 'unsafe-inline'; font-src data:"
    head = (f'<meta http-equiv="Content-Security-Policy" content="{csp}"><base target="_blank">'
            '<style>body{font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#1d1d1d;margin:8px;word-wrap:break-word}'
            'img{max-width:100%;height:auto}</style>')
    return f"<!doctype html><html><head><meta charset='utf-8'>{head}</head><body>{h}</body></html>"


def has_remote_images(m: MailMessage) -> bool:
    return bool(re.search(r'(?i)<img[^>]+src\s*=\s*["\']https?:', m.body_html or ""))


# ---------- rich text ----------

from html.parser import HTMLParser

ALLOWED = {"p", "br", "div", "span", "b", "strong", "i", "em", "u", "s", "ul", "ol", "li", "a", "blockquote", "h1", "h2", "h3",
           "h4", "pre", "code", "hr", "table", "thead", "tbody", "tr", "td", "th", "img", "font", "small", "sub", "sup"}
VOID = {"br", "hr", "img"}
DROP_WITH_CONTENT = {"script", "style", "head", "title", "iframe", "object", "embed", "noscript", "template", "svg", "math", "form"}
SAFE_STYLE = re.compile(r"^\s*(color|background-color|font-weight|font-style|text-decoration|text-align|margin(-\w+)?|padding(-\w+)?|"
                        r"border(-\w+)?|font-size|font-family|line-height|width|height)\s*:\s*[#\w\s.,%()'\"-]+$", re.I)


class _Clean(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in DROP_WITH_CONTENT:
            self.skip += 1
            return
        if self.skip or tag not in ALLOWED:
            return
        keep = []
        for k, v in attrs:
            v = v or ""
            if k == "href" and tag == "a" and re.match(r"(?i)^(https?:|mailto:|tel:)", v.strip()):
                keep.append((k, v))
            elif k == "src" and tag == "img" and re.match(r"(?i)^(https?:|cid:|data:image/(png|jpe?g|gif);)", v.strip()):
                keep.append((k, v))
            elif k in ("alt", "title", "colspan", "rowspan", "width", "height", "align", "color", "size"):
                keep.append((k, v))
            elif k == "style":
                safe = ";".join(d for d in v.split(";") if d.strip() and SAFE_STYLE.match(d) and "url(" not in d.lower() and "expression" not in d.lower())
                if safe:
                    keep.append((k, safe))
        if tag == "a":
            keep += [("target", "_blank"), ("rel", "noopener noreferrer")]
        attr = "".join(f' {k}="{html_lib.escape(v, quote=True)}"' for k, v in keep)
        self.out.append(f"<{tag}{attr}>")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag in DROP_WITH_CONTENT:
            self.skip = max(0, self.skip - 1)
            return
        if not self.skip and tag in ALLOWED and tag not in VOID:
            self.out.append(f"</{tag}>")

    def handle_data(self, data):
        if not self.skip:
            self.out.append(html_lib.escape(data, quote=False))


def sanitize(h: str) -> str:
    """Keep formatting (bold, lists, links, tables, quotes); drop scripts, event handlers, forms and anything risky."""
    c = _Clean()
    c.feed(h or "")
    c.close()
    return "".join(c.out)


def html_text(h: str) -> str:
    from .mail import html_to_text
    h = re.sub(r"(?i)</?(b|i|u|s|strong|em|span|a|font|small|sub|sup|code)(\s[^>]*)?>", "", h or "")   # inline tags: no extra spaces
    t = html_to_text(re.sub(r"(?i)<li[^>]*>", "\n• ", re.sub(r"(?i)</?blockquote[^>]*>", "\n", h)))
    return re.sub(r"\n{3,}", "\n\n", t).strip() + "\n"


WRAP = '<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;line-height:1.45">{}</div>'


def quote_html(m: MailMessage) -> str:
    when = quote_text(m).split("\n")[2] if m.date else ""
    original = sanitize(m.body_html) if m.body_html else text_to_html(m.body_text or "")
    return (f'<br><div>{html_lib.escape(when)}</div><blockquote style="margin:0 0 0 .8ex;border-left:2px solid #ccc;padding-left:1ex">'
            f"{original}</blockquote>")


def forward_html(m: MailMessage) -> str:
    original = sanitize(m.body_html) if m.body_html else text_to_html(m.body_text or "")
    head = (f"---------- Forwarded message ----------<br>From: {html_lib.escape(m.from_name or '')} &lt;{html_lib.escape(m.from_email)}&gt;<br>"
            f"Subject: {html_lib.escape(m.subject or '')}<br>To: {html_lib.escape(', '.join(a for _, a in (m.to or [])))}<br><br>")
    return f"<br><br><div>{head}{original}</div>"


LOGO_SRC = "/static/brand/logo-email.png"
LOGO_CID = "company-logo@board.local"
LOGO_TAG = f'<img src="{LOGO_SRC}" alt="Forte Builders" width="180" height="89">'


def logo_bytes() -> bytes:
    return (Path(__file__).parent / "web" / "static" / "brand" / "logo-email.png").read_bytes()


def to_cid(h: str) -> str:
    """In the editor the logo shows from the board; in the saved and sent email it's embedded (cid:)."""
    return re.sub(r'src=(["\'])(?:https?://[^"\']*)?' + re.escape(LOGO_SRC) + r'\1', f'src="cid:{LOGO_CID}"', h or "")


def from_cid(h: str) -> str:
    return (h or "").replace(f"cid:{LOGO_CID}", LOGO_SRC)


def signature_html(acct: MailAccount | None) -> str:
    if acct is None:
        return ""
    text = text_to_html(acct.signature).replace(WRAP.split("{")[0], "<div>") if acct.signature else ""
    logo = f"<div>{LOGO_TAG}</div>" if getattr(acct, "signature_logo", True) else ""
    return ("<br><br>" + text + logo) if (text or logo) else ""


# ---------- drafts ----------

def _drafts_dir(user_id: int) -> Path:
    return Path(get_settings().snapshot_path).resolve().parent / "mail_drafts" / str(user_id)


def store_upload(user_id: int, name: str, data: bytes) -> str:
    d = _drafts_dir(user_id); d.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(data).hexdigest()[:24] + "_" + re.sub(r"[^\w.\- ]", "_", name)[-80:]
    (d / key).write_bytes(data)
    return key


def read_upload(user_id: int, key: str) -> bytes:
    p = (_drafts_dir(user_id) / key).resolve()
    if _drafts_dir(user_id).resolve() not in p.parents:
        raise PermissionError
    return p.read_bytes()


def drafts_folder(acct: MailAccount) -> str:
    return folder_for(acct, "drafts") or "Drafts"


def save_draft_to_server(user_id: int, draft_id: int, attachments: list[tuple[str, str, bytes]]):
    """Put the draft in the mailbox's Drafts folder (so it shows on a phone too), replacing the previous copy."""
    with session_scope() as db:
        d = db.get(MailDraft, draft_id)
        acct = db.scalar(select(MailAccount).where(MailAccount.user_id == user_id))
        snap = {c.key: getattr(acct, c.key) for c in MailAccount.__table__.columns}
        old = [d.server_mid, d.replaces_mid]
        to, cc, subject, body = d.to, d.cc, d.subject, d.body_html
    a = MailAccount(**snap)
    m = build(a, split_addresses(to), split_addresses(cc), subject, body, attachments, None, is_html=True)
    raw = m.as_bytes()
    folder = drafts_folder(a)

    def work(box, acc):
        for mid in [x for x in old if x]:
            for uid in box.find_by_message_id(folder, mid):
                box.remove(folder, uid)
        box.append(folder, raw, "(\\Draft \\Seen)")
    _with_box(user_id, work)
    with session_scope() as db:
        d = db.get(MailDraft, draft_id)
        d.server_mid, d.replaces_mid = m["Message-ID"], ""
        for mm in db.scalars(select(MailMessage).where(MailMessage.user_id == user_id, MailMessage.message_id.in_([x for x in old if x]))).all():
            db.delete(mm)


def discard_server_draft(user_id: int, mids: list[str]):
    mids = [x for x in mids if x]
    if not mids:
        return
    with session_scope() as db:
        acct = db.scalar(select(MailAccount).where(MailAccount.user_id == user_id))
        folder = drafts_folder(acct)
        for mm in db.scalars(select(MailMessage).where(MailMessage.user_id == user_id, MailMessage.message_id.in_(mids))).all():
            db.delete(mm)

    def work(box, acc):
        for mid in mids:
            for uid in box.find_by_message_id(folder, mid):
                box.remove(folder, uid)
    try:
        _with_box(user_id, work)
    except Exception as e:
        log.warning("Couldn't remove the draft copy from %s: %s", folder, e)


# ---------- folders ----------

SPECIAL = ("inbox", "sent", "trash", "drafts", "junk", "archive")


def _refresh_folders(user_id: int, box):
    folders = discover_folders(box)
    with session_scope() as db:
        acct = db.scalar(select(MailAccount).where(MailAccount.user_id == user_id))
        acct.folders = folders
    return folders


def create_folder(user_id: int, name: str, parent: str = "") -> str:
    name = name.strip().replace("/", "-").replace(".", "-")
    if not name:
        raise ValueError("Give the folder a name.")

    def work(box, acc):
        full = f"{parent}{box.separator()}{name}" if parent else name
        if any(n.lower() == full.lower() for n, _ in (acc.folders or [])):
            raise ValueError(f"There's already a folder called {full}.")
        box.create(full)
        _refresh_folders(user_id, box)
        return full
    return _with_box(user_id, work)


def rename_folder(user_id: int, old: str, new: str) -> str:
    new = new.strip().replace("/", "-").replace(".", "-")
    if not new:
        raise ValueError("Give the folder a name.")

    def work(box, acc):
        role = next((r for n, r in (acc.folders or []) if n == old), None)
        if role is None:
            raise ValueError("That folder isn't in your mailbox.")
        if role in SPECIAL or old.upper() == "INBOX":
            raise ValueError("Inbox, Sent, Drafts, Trash, Junk and Archive can't be renamed here.")
        sep = box.separator()
        full = (old.rsplit(sep, 1)[0] + sep + new) if sep in old else new
        box.rename(old, full)
        _refresh_folders(user_id, box)
        with session_scope() as db:
            for m in db.scalars(select(MailMessage).where(MailMessage.user_id == user_id, MailMessage.folder == old)).all():
                m.folder = full
            acct = db.scalar(select(MailAccount).where(MailAccount.user_id == user_id))
            st = dict(acct.sync_state or {})
            if old in st:
                st[full] = st.pop(old)
            acct.sync_state = st
            order = {k: [full if n == old else n for n in v] for k, v in (acct.folder_order or {}).items()}
            acct.folder_order = order or None             # keep its place in the menu
        return full
    return _with_box(user_id, work)


def delete_folder(user_id: int, name: str):
    """Only empty folders, and never the special ones: no mail is ever deleted this way."""
    def work(box, acc):
        role = next((r for n, r in (acc.folders or []) if n == name), None)
        if role is None:
            raise ValueError("That folder isn't in your mailbox.")
        if role in SPECIAL or name.upper() == "INBOX":
            raise ValueError("Inbox, Sent, Drafts, Trash, Junk and Archive can't be deleted.")
        if box.count(name) > 0:
            raise ValueError("The folder isn't empty. Move its mail somewhere else first.")
        box.delete_folder(name)
        _refresh_folders(user_id, box)
        with session_scope() as db:
            acct = db.scalar(select(MailAccount).where(MailAccount.user_id == user_id))
            st = dict(acct.sync_state or {}); st.pop(name, None); acct.sync_state = st
    _with_box(user_id, work)


def move_thread(user_id: int, msg_id: int, dest_folder: str) -> str:
    """Move every message of a thread (except copies in Sent and Drafts) to a folder."""
    with session_scope() as db:
        m = db.get(MailMessage, msg_id)
        if m is None or m.user_id != user_id:
            raise PermissionError
        acct = db.scalar(select(MailAccount).where(MailAccount.user_id == user_id))
        if dest_folder not in [n for n, _ in (acct.folders or [])]:
            raise ValueError("That folder isn't in your mailbox.")
        keep = {n for n, r in (acct.folders or []) if r in ("sent", "drafts")}
        rows = db.scalars(select(MailMessage).where(MailMessage.user_id == user_id, MailMessage.thread_key == m.thread_key)).all() \
            if m.thread_key else [m]
        todo = [(r.id, r.folder, r.uid) for r in rows if r.folder not in keep and r.folder != dest_folder and r.uid > 0]
    if not todo:
        return dest_folder

    def work(box, acc):
        for _id, folder, uid in sorted(todo, key=lambda t: t[1]):
            box.select(folder, readonly=False)
            box.move(uid, dest_folder)
    _with_box(user_id, work)
    with session_scope() as db:
        for _id, _f, _u in todo:
            r = db.get(MailMessage, _id)
            if r is not None:
                db.delete(r)                       # the moved copies arrive with the next check
    return dest_folder
