# Copyright (c) 2026 Alex Melo. Licensed only for Forte Builders LLC's internal use; see LICENSE.
"""Read Forte's mailbox (IMAP) for bid invites and GC correspondence.

Runs with every "Refresh bids" and the morning refresh, after BuildingConnected. Read only: messages are
opened with BODY.PEEK, so nothing is marked read, moved or deleted, and the board never sends mail.

Every message is read once and gets a row in email_messages (by Message-ID), but details are kept only for:
- invites: an invitation to bid with a project name and a due date becomes an invite (source "email") on
  the board, with its attached plans saved to the project's Drawings folder and plan links listed;
- review: something that looks like an invite but is missing the name or due date, listed on the
  Email page to add by hand or dismiss;
- correspondence: mail from a GC the board knows, or about a project on the board. The sender is added to
  the GC's contacts and the email is logged on the project and the GC.
Other mail (newsletters, personal mail) keeps only its Message-ID, so it isn't read twice.

The mailbox password is typed by the owner on Settings → Email, on the PC, and kept in data/mail_account.json
next to the database (not in the database, so it never goes into backups).
"""
from __future__ import annotations

import email
import email.policy
import email.utils
import hashlib
import html as html_lib
import imaplib
import io
import json
import logging
import re
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select

from .config import get_settings, keywords
from .db import session_scope
from .models import Activity, Company, Contact, EmailMessage, File, Invite, Project, SyncRun, utcnow
from .normalize import file_category, project_name
from .sources.base import FileRecord, InviteRecord

log = logging.getLogger("bidplatform.mail")
SOURCE = "email"
_lock = threading.Lock()
status: dict = {"state": "idle", "message": "", "finished": None, "read": 0, "invites": 0, "review": 0,
                "correspondence": 0, "files": 0}

# ---------- the account ----------

ACCOUNT_FIELDS = ("host", "port", "username", "password", "folders", "lookback_days", "enabled")


@dataclass
class Account:
    host: str = ""
    port: int = 993
    username: str = ""
    password: str = ""
    folders: str = "INBOX"          # comma separated; add "Sent" to log mail Forte sends to GCs
    lookback_days: int = 30         # how far back the first read goes
    enabled: bool = True

    @property
    def ready(self) -> bool:
        return bool(self.enabled and self.host and self.username and self.password)

    def folder_list(self) -> list[str]:
        return [f.strip() for f in self.folders.split(",") if f.strip()] or ["INBOX"]


def account_path() -> Path:
    return Path(get_settings().snapshot_path).resolve().parent / "mail_account.json"


def load_account() -> Account:
    try:
        data = json.loads(account_path().read_text(encoding="utf-8"))
        return Account(**{k: v for k, v in data.items() if k in ACCOUNT_FIELDS})
    except (OSError, ValueError, TypeError):
        return Account()


def save_account(a: Account):
    p = account_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(asdict(a), indent=1), encoding="utf-8")


# ---------- the mailbox (read only) ----------

class Mailbox:
    """A read-only IMAP connection. Tests replace open_mailbox() with a fake that has the same methods."""

    def __init__(self, a: Account):
        self.imap = imaplib.IMAP4_SSL(a.host, int(a.port or 993), timeout=60)
        self.imap.login(a.username, a.password)

    def uids_since(self, folder: str, since: datetime) -> list[str]:
        typ, _ = self.imap.select(_quote(folder), readonly=True)
        if typ != "OK":
            raise RuntimeError(f"The mail folder “{folder}” wasn't found.")
        typ, data = self.imap.uid("search", None, "SINCE", since.strftime("%d-%b-%Y"))
        return data[0].decode().split() if typ == "OK" and data and data[0] else []

    def message_ids(self, folder: str, uids: list[str]) -> dict[str, str]:
        out = {}
        for chunk in (uids[i:i + 200] for i in range(0, len(uids), 200)):
            typ, data = self.imap.uid("fetch", ",".join(chunk), "(UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
            for item in data or []:
                if isinstance(item, tuple):
                    m = re.search(rb"UID (\d+)", item[0])
                    mid = email.message_from_bytes(item[1]).get("Message-ID", "") or ""
                    if m:
                        out[m.group(1).decode()] = mid.strip()
        return out

    def fetch(self, folder: str, uid: str) -> bytes:
        self.imap.select(_quote(folder), readonly=True)
        typ, data = self.imap.uid("fetch", uid, "(BODY.PEEK[])")
        for item in data or []:
            if isinstance(item, tuple):
                return item[1]
        raise RuntimeError(f"Message {uid} is no longer in {folder}.")

    def close(self):
        try:
            self.imap.logout()
        except Exception:
            pass


def _quote(folder: str) -> str:
    return f'"{folder}"' if " " in folder and not folder.startswith('"') else folder


def open_mailbox(a: Account) -> Mailbox:
    return Mailbox(a)


def test_connection(a: Account) -> str:
    """A friendly result for the Settings page."""
    try:
        box = open_mailbox(a)
    except Exception as e:
        return f"Couldn't sign in to {a.host}: {e}"
    try:
        counts = []
        since = datetime.now(timezone.utc) - timedelta(days=int(a.lookback_days or 30))
        for f in a.folder_list():
            counts.append(f"{f}: {len(box.uids_since(f, since))} messages in the last {a.lookback_days} days")
        return "Connected. " + "; ".join(counts) + "."
    except Exception as e:
        return f"Signed in, but couldn't read the folders: {e}"
    finally:
        box.close()


# ---------- reading one message ----------

PLATFORM_DOMAINS = {
    "buildingconnected.com": "BuildingConnected", "autodesk.com": "BuildingConnected", "planhub.com": "PlanHub",
    "constructconnect.com": "ConstructConnect", "isqft.com": "ConstructConnect", "procore.com": "Procore",
    "smartbidnet.com": "SmartBid", "pipelinesuite.com": "Pipeline Suite", "bidmail.com": "BidMail",
    "plangrid.com": "PlanGrid", "e-builder.net": "e-Builder", "bidnetdirect.com": "BidNet",
    "constructionbidsource.com": "Construction BidSource", "bxwa.com": "Builders Exchange",
    "procoretech.com": "Procore",
}
FREE_MAIL = {"gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "live.com", "aol.com", "icloud.com", "msn.com",
             "comcast.net", "me.com", "protonmail.com"}
PLAN_HOSTS = ("dropbox.com", "box.com", "sharepoint.com", "onedrive.live.com", "1drv.ms", "drive.google.com",
              "docs.google.com", "wetransfer.com", "we.tl", "egnyte.com", "buildingconnected.com", "planhub.com",
              "procore.com", "smartbidnet.com", "pipelinesuite.com", "isqft.com", "constructconnect.com",
              "plangrid.com", "smartsheet.com", "sync.com", "hightail.com", "files.", "ftp.", "bluebeam.com",
              "sendspace.com", "dl.", "amazonaws.com")
KEEP_EXT = (".pdf", ".zip", ".dwg", ".dxf", ".tif", ".tiff", ".xlsx", ".xls", ".docx", ".doc", ".rar", ".7z")
INVITE_RE = re.compile(r"invitation to bid|invite to bid|invited to bid|bid invitation|\bitb\b|request for (?:proposals?|bids?|quotes?|pricing)"
                       r"|\brf[pq]\b|bid request|now bidding|bidding (?:now|opportunity)|bid opportunity|project (?:is )?out to bid"
                       r"|pre-?bid|\bbid (?:date|due|deadline)\b|bids? (?:are )?due|proposals? (?:are )?due", re.I)
DUE_RE = re.compile(r"(?:bid date|bids? (?:are |is )?due|due date|bid due date|due on|due by|proposals? (?:are |is )?due|bid deadline"
                    r"|closing date|bid opening|submit(?:tal)? (?:by|deadline)|deadline)\W{0,6}(.{0,120})", re.I | re.S)
MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
TZ_ABBR = {"est": "America/New_York", "edt": "America/New_York", "et": "America/New_York", "cst": "America/Chicago",
           "cdt": "America/Chicago", "ct": "America/Chicago", "mst": "America/Denver", "mdt": "America/Denver",
           "mt": "America/Denver", "pst": "America/Los_Angeles", "pdt": "America/Los_Angeles", "pt": "America/Los_Angeles",
           "az": "America/Phoenix"}
PHONE_RE = re.compile(r"(?:\+?1[\s.-]?)?\(?\b(\d{3})\)?[\s.-]?(\d{3})[\s.-]?(\d{4})\b")
TITLE_WORDS = re.compile(r"estimat|project manager|pre-?con|superintendent|president|\bvp\b|director|coordinator|manager"
                         r"|principal|owner|partner|engineer|executive", re.I)


@dataclass
class Parsed:
    message_id: str
    received_at: datetime | None
    from_name: str
    from_email: str
    to: list[tuple[str, str]]
    subject: str
    text: str
    links: list[str] = field(default_factory=list)
    attachments: list[tuple[int, str, int]] = field(default_factory=list)   # (part index, filename, size)
    phone: str = ""
    title: str = ""


def html_to_text(h: str) -> str:
    h = re.sub(r"(?is)<(script|style).*?</\1>", " ", h)
    h = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>|</h\d>", "\n", h)
    h = re.sub(r"(?i)</td>", "  ", h)
    h = re.sub(r"(?s)<[^>]+>", " ", h)
    h = html_lib.unescape(h)
    return "\n".join(" ".join(line.split()) for line in h.splitlines())


def _hrefs(h: str) -> list[str]:
    return [html_lib.unescape(u) for u in re.findall(r'(?i)href=["\'](https?://[^"\']+)', h)]


def parse(raw: bytes) -> Parsed:
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    mid = (msg.get("Message-ID") or "").strip() or "sha1:" + hashlib.sha1(raw).hexdigest()
    try:
        when = email.utils.parsedate_to_datetime(msg.get("Date")) if msg.get("Date") else None
        if when and when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        when = None
    fname, faddr = email.utils.parseaddr(str(msg.get("From", "")))
    to = [(n, a.lower()) for n, a in email.utils.getaddresses([str(msg.get("To", "")), str(msg.get("Cc", ""))]) if a]
    plain, html, atts = "", "", []
    for i, part in enumerate(msg.walk()):
        if part.is_multipart():
            continue
        name = part.get_filename()
        ctype = part.get_content_type()
        if name or part.get_content_disposition() == "attachment":
            payload = part.get_payload(decode=True) or b""
            atts.append((i, name or f"attachment-{i}", len(payload)))
            continue
        try:
            body = part.get_content()
        except Exception:
            body = (part.get_payload(decode=True) or b"").decode("utf-8", "replace")
        if ctype == "text/plain" and not plain:
            plain = body
        elif ctype == "text/html" and not html:
            html = body
    text = plain if plain.strip() else html_to_text(html)
    urls = re.findall(r"https?://[^\s<>\"')\]]+", text) + _hrefs(html)
    links = []
    for u in urls:
        u = u.rstrip(".,;")
        host = re.sub(r"^https?://", "", u).split("/")[0].lower()
        if any(h in host for h in PLAN_HOSTS) and u not in links and not re.search(r"unsubscribe|preferences|privacy|logo", u, re.I):
            links.append(u)
    p = Parsed(message_id=mid[:400], received_at=when, from_name=fname.strip().strip('"'), from_email=faddr.lower(), to=to,
               subject=" ".join(str(msg.get("Subject", "")).split()), text=text, links=links[:20],
               attachments=[a for a in atts if a[1].lower().endswith(KEEP_EXT)])
    p.phone, p.title = signature(text, p.from_name)
    return p


def signature(text: str, name: str) -> tuple[str, str]:
    """Phone and job title from the sender's signature (the first lines after their name near the end)."""
    lines = [l.strip() for l in _own_text(text).splitlines() if l.strip()]
    tail = lines[-15:]
    start = 0
    first = (name.split() or [""])[0].lower()
    for i, l in enumerate(tail):
        if first and l.lower().startswith(first):
            start = i
    phone = title = ""
    for l in tail[start:start + 8]:
        if not title and TITLE_WORDS.search(l) and len(l) < 60 and "@" not in l:
            title = l
        if not phone and (m := PHONE_RE.search(l)) and not re.search(r"fax|\bf[:.]", l, re.I):
            phone = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return phone, title


def _own_text(text: str) -> str:
    """The sender's own words: stop at the quoted earlier message."""
    out = []
    for l in text.splitlines():
        if l.startswith(">") or re.match(r"(?i)^\s*(on .+wrote:|-+ ?original message|from: .+)$", l):
            break
        out.append(l)
    return "\n".join(out)


# ---------- reading an invite ----------

def parse_due(text: str, tz_name: str) -> datetime | None:
    for m in DUE_RE.finditer(text):
        d = parse_date(m.group(1), tz_name)
        if d:
            return d
    return None


def parse_date(s: str, tz_name: str) -> datetime | None:
    s = s.replace("\n", " ")
    y = mo = d = None
    m = re.search(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})", s, re.I)
    if m:
        mo, d, y = MONTHS[m.group(1).lower()[:3]], int(m.group(2)), int(m.group(3))
    else:
        m = re.search(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})\b", s)
        if m:
            mo, d, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
            y += 2000 if y < 100 else 0
    if not m:
        return None
    rest = s[m.end():m.end() + 40]
    hh, mm = 17, 0                                   # no time given: end of the day
    t = re.search(r"(\d{1,2})(?::(\d{2}))?\s*([ap])\.?\s?m\b", rest, re.I) or re.search(r"(\d{1,2})(?::(\d{2}))?\s*([ap])\.?\s?m\b", s[:m.start()][-25:], re.I)
    if t:
        hh, mm = int(t.group(1)) % 12 + (12 if t.group(3).lower() == "p" else 0), int(t.group(2) or 0)
    elif re.search(r"\bnoon\b", rest, re.I):
        hh = 12
    zone = tz_name
    z = re.search(r"\b(e[sd]?t|c[sd]?t|m[sd]?t|p[sd]?t|az)\b", rest, re.I)
    if z:
        zone = TZ_ABBR.get(z.group(1).lower(), tz_name)
    try:
        return datetime(y, mo, d, hh, mm, tzinfo=ZoneInfo(zone)).astimezone(timezone.utc)
    except ValueError:
        return None


def _field(text: str, *labels: str) -> str:
    for lab in labels:
        m = re.search(rf"(?im)^\s*{lab}\s*[:\-–]\s*(.+)$", text)
        if m and m.group(1).strip():
            return " ".join(m.group(1).split())[:200]
    return ""


SUBJECT_NOISE = re.compile(r"(?i)^\s*((re|fw|fwd|reminder|updated?|new|urgent)\s*:\s*)+|invitation to bid|invite to bid|you(?:'re| are| have been) invited to bid( on)?"
                           r"|bid invitation|request for (?:proposals?|bids?|quotes?|pricing)|\bitb\b|\brf[pq]\b|bid request|now bidding|bid opportunity"
                           r"|\bfor\b\s*$|^\s*(?:on|for)\s+")


# Procore bid-management emails, sent by GCs from <gc_name>@procoretech.com
REMINDER_RE = re.compile(r"(?i)^\s*(?:(?:re|fw|fwd)\s*:\s*)*reminder:?\s*(?:to )?submit your bid (?:for|on)\s+")
ITB_ON_RE = re.compile(r"(?i)^\s*(?:(?:re|fw|fwd)\s*:\s*)*[^:]{1,120}:\s*invitation to bid on\s+")
CSI_TAIL = re.compile(r"\s*\(\s*\d{2}\s?\d{2}\s?\d{2}(?:\.\d+)?\s*-[^()]*\)?\s*$")
PROCORE_MSG = re.compile(r"(?i)has a message regarding the project\s+([^\n=]+)")
# emails about a bid that is already out: never a new invite, whatever the body says about bid dates
NOT_INVITE_RE = re.compile(r"(?i)^\s*(?:(?:re|fw|fwd)\s*:\s*)*(?:addend(?:um|a)\b|rfi\b|rfi'?s\b|bid date\b|bid due date\b"
                           r"|updated?\b|bidding update|change in bid|bid (?:time|date) (?:change|extended|moved)"
                           r"|question|clarification|pre-?bid (?:meeting )?(?:minutes|notes|sign)|bid results|award|not awarded"
                           r"|thank you|revised\b|reissued?\b|bulletin\b|plan revisions?)")
# names that are never a project, even if one was made from them in the past
GENERIC_NAME = re.compile(r"(?i)^\s*(?:addend(?:um|a)|rfi'?s?|updated?|bidding update|bid date|bid due date|reminder|question"
                          r"|clarification|revised|bulletin|re|fw|fwd)\b")


def generic(name: str) -> bool:
    """A name like "Addendum 1" or "RFI's" that is never a project."""
    return bool(GENERIC_NAME.match(clean_name(name)))


def clean_name(s: str) -> str:
    """A project name without Procore's "Reminder to submit your Bid for" / "X: Invitation to bid on" and the
    "(07 24 19 - EIFS)" bid-package tail, so every package of one job lands on one project."""
    s = REMINDER_RE.sub("", s or "")
    s = ITB_ON_RE.sub("", s)
    for _ in range(2):
        s = CSI_TAIL.sub("", s)
    return " ".join(s.strip(" -:|–").split())[:150]


CSI_NAME = re.compile(r"\(\s*\d{2}\s?\d{2}\s?\d{2}(?:\.\d+)?\s*-\s*([^()]+?)\s*\)?\s*$")


def package_from(subject: str) -> str:
    """Procore's bid package, e.g. "Cement Plastering" from "... (09 24 00 - Cement Plastering)"."""
    m = CSI_NAME.search(subject or "")
    return " ".join(m.group(1).split())[:120] if m else ""


def about_project(subject: str, text: str) -> str:
    """The project a platform email is about, from its subject or Procore's "message regarding the project" line."""
    if REMINDER_RE.search(subject or "") or ITB_ON_RE.search(subject or ""):
        return clean_name(subject)
    m = PROCORE_MSG.search((text or "")[:4000])
    return clean_name(m.group(1).strip()) if m else ""


def is_update(subject: str, text: str) -> bool:
    """An addendum, RFI, date change or message about a bid that's already out (not an invitation)."""
    return bool(NOT_INVITE_RE.search(subject or "") or PROCORE_MSG.search((text or "")[:4000]))


def gc_from_sender(from_name: str, from_email: str) -> str:
    """Procore sends as "Jane Doe (ACME BUILDERS)" <acme_builders@procoretech.com>."""
    m = re.search(r"\(([^()]{3,120})\)\s*$", from_name or "")
    if m:
        name = m.group(1).strip()
    else:
        local = (from_email or "").split("@")[0]
        if "_" not in local and "." not in local:
            return ""
        name = re.sub(r"[_.]+", " ", local)
    return name.title() if name.isupper() or name.islower() else name


def project_from(p: Parsed) -> str:
    if REMINDER_RE.search(p.subject) or ITB_ON_RE.search(p.subject):
        return clean_name(p.subject)
    named = _field(p.text, "project name", "project", "job name", "job")
    if named and len(named) > 3 and not re.search(r"(?i)^(manager|number|#|location|address|description)", named):
        return named.split("  ")[0][:150]
    s = p.subject
    for _ in range(3):
        s = SUBJECT_NOISE.sub(" ", s)
    s = re.split(r"\s+[|]\s+|\s+-\s+(?=bids? due|due)", s)[0]
    s = re.sub(r"(?i)\b(bids? )?due\b.*$", "", s)
    return clean_name(s)


def trades_in(text: str) -> list[str]:
    s = get_settings()
    t = text.lower()
    names = {"eifs": "EIFS", "stucco": "Stucco", "masonry": "Masonry", "siding": "Siding", "stone": "Stone Veneer",
             "metal panel": "Metal Panels", "wall panel": "Wall Panels", "waterproofing": "Waterproofing",
             "air barrier": "Air Barrier", "sheet metal": "Sheet Metal", "acm": "ACM Panels", "plaster": "Plaster",
             "cast stone": "Cast Stone", "fiber cement": "Siding", "brick": "Masonry", "cmu": "Masonry"}
    found = []
    for kw in list(names) + keywords(s.envelope_trades):
        if re.search(rf"\b{re.escape(kw)}\b", t):
            label = names.get(kw, kw.title())
            if label not in found and kw not in ("exterior", "composite", "divisions 03, 04", "thermal and moisture"):
                found.append(label)
    return found


def place_from(text: str) -> tuple[str | None, str | None]:
    loc = _field(text, "project location", "location", "project address", "address", "job site", "site address", "city")
    m = re.search(r"([A-Za-z][A-Za-z .'-]{1,40}),\s*([A-Z]{2})\b", loc or "")
    if m:
        return m.group(1).strip().split("  ")[-1].strip(), m.group(2)
    return None, None


# ---------- matching to the board ----------

STOP = {"the", "and", "of", "at", "for", "a", "an", "project", "building", "bldg", "phase", "new", "re", "bid", "inc",
        "llc", "to", "in", "on", "by", "addition", "remodel", "tenant", "improvement", "ti", "center"}


def _tokens(s: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9]+", s.lower()) if t not in STOP and len(t) > 1]


def match_project(projects: list[tuple[int, list[str]]], subject: str, text: str) -> int | None:
    """The project whose name appears in the subject (or the start of the email): every significant word of
    the name, at least two words (or one long word). The longest matching name wins."""
    hay_s = set(_tokens(subject))
    hay_t = set(_tokens(_own_text(text)[:3000]))
    best, best_len = None, 0
    for pid, names in projects:
        for name in names:
            toks = _tokens(name)
            if not toks or (len(toks) == 1 and len(toks[0]) < 6) or generic(name or ""):
                continue
            if all(t in hay_s for t in toks) or (len(toks) >= 3 and all(t in hay_t for t in toks)):
                if len(toks) > best_len:
                    best, best_len = pid, len(toks)
    return best


def domain(addr: str) -> str:
    return addr.rsplit("@", 1)[-1].lower() if "@" in addr else ""


def company_for(db, addr: str, cache: dict) -> Company | None:
    """The GC an address belongs to: a contact with that email, else another contact at the same company domain."""
    if not addr:
        return None
    c = db.scalar(select(Contact).where(func.lower(Contact.email) == addr.lower()))
    if c:
        return c.company
    dom = domain(addr)
    if not dom or dom in FREE_MAIL or dom in PLATFORM_DOMAINS:
        return None
    if "domains" not in cache:
        cache["domains"] = {}
        for ct in db.scalars(select(Contact).where(Contact.email != "")).all():
            d = domain(ct.email)
            if d and d not in FREE_MAIL and d not in PLATFORM_DOMAINS:
                cache["domains"].setdefault(d, ct.company_id)
    cid = cache["domains"].get(dom)
    return db.get(Company, cid) if cid else None


def upsert_contact(db, company: Company, name: str, addr: str, phone: str, title: str) -> Contact:
    c = db.scalar(select(Contact).where(Contact.company_id == company.id, func.lower(Contact.email) == addr.lower()))
    if c is None and name:
        c = db.scalar(select(Contact).where(Contact.company_id == company.id, func.lower(Contact.name) == name.lower()))
    if c is None:
        c = Contact(company=company, name=name or addr, email=addr, phone=phone, role=title, source="email")
        db.add(c)
    else:                         # only fill blanks; never overwrite what someone typed
        c.email = c.email or addr
        c.phone = c.phone or phone
        c.role = c.role or title
    db.flush()
    return c


def guess_gc(p: Parsed, platform: str | None) -> str:
    named = _field(p.text, "general contractor", "gc", "company", "bidding company", "invited by", "contractor", "from company")
    if named:
        return re.split(r"\s{2,}|\s[|]\s", named)[0][:120]
    if platform:
        return gc_from_sender(p.from_name, p.from_email) if platform == "Procore" else ""
    dom = domain(p.from_email)
    if dom and dom not in FREE_MAIL:
        root = dom.split(".")[-2] if dom.count(".") >= 1 else dom
        return root.replace("-", " ").title()
    return ""


# ---------- the run ----------

@dataclass
class Result:
    read: int = 0
    invites: int = 0
    review: int = 0
    correspondence: int = 0
    files: int = 0
    errors: list[str] = field(default_factory=list)

    def message(self) -> str:
        if self.read == 0 and not self.errors:
            return "Email: no new messages."
        bits = [f"{self.read} new email{'s' if self.read != 1 else ''} read"]
        if self.invites:
            bits.append(f"{self.invites} invite{'s' if self.invites != 1 else ''} added")
        if self.review:
            bits.append(f"{self.review} to review")
        if self.correspondence:
            bits.append(f"{self.correspondence} GC email{'s' if self.correspondence != 1 else ''} logged")
        if self.files:
            bits.append(f"{self.files} plan file{'s' if self.files != 1 else ''} saved")
        return "Email: " + ", ".join(bits) + "." + (" " + " ".join(self.errors) if self.errors else "")


def sync(by: str = "schedule", account: Account | None = None, now: datetime | None = None) -> Result:
    """Read new mail and bring it onto the board. Never raises; problems go into the result."""
    a = account or load_account()
    res = Result()
    if not a.ready:
        return res
    if not _lock.acquire(blocking=False):
        res.errors.append("Email is already being read.")
        return res
    now = now or utcnow()
    status.update(state="running", message="Reading email…")
    try:
        box = open_mailbox(a)
    except Exception as e:
        _lock.release()
        res.errors.append(f"Couldn't sign in to the mailbox: {e}")
        status.update(state="error", message=res.errors[-1], finished=now)
        return res
    try:
        for folder in a.folder_list():
            try:
                _sync_folder(box, a, folder, res, now)
            except Exception as e:
                log.exception("Reading %s failed", folder)
                res.errors.append(f"Couldn't read {folder}: {e}")
        try:
            res.files += download_pending(box)
        except Exception as e:
            log.exception("Saving email plans failed")
            res.errors.append(f"Couldn't save some plan files: {e}")
    finally:
        box.close()
        status.update(state="error" if res.errors else "ok", message=res.message(), finished=utcnow(),
                      read=res.read, invites=res.invites, review=res.review, correspondence=res.correspondence,
                      files=res.files)
        _lock.release()
    log.info("%s (%s)", res.message(), by)
    return res


def _since(a: Account, folder: str, now: datetime) -> datetime:
    with session_scope() as db:
        last = db.scalar(select(func.max(EmailMessage.received_at)).where(EmailMessage.folder == folder))
    if last is None:
        return now - timedelta(days=int(a.lookback_days or 30))
    last = last if last.tzinfo else last.replace(tzinfo=timezone.utc)
    return last - timedelta(days=2)             # IMAP SINCE is by day; overlap a little, Message-ID dedupes


def _sync_folder(box, a: Account, folder: str, res: Result, now: datetime):
    uids = box.uids_since(folder, _since(a, folder, now))
    if not uids:
        return
    ids = box.message_ids(folder, uids)
    with session_scope() as db:
        known = set(db.scalars(select(EmailMessage.message_id).where(EmailMessage.message_id.in_(
            [m for m in ids.values() if m] or [""]))).all())
    for uid in uids:
        mid = ids.get(uid, "")
        if mid and mid in known:
            continue
        try:
            raw = box.fetch(folder, uid)
            p = parse(raw)
        except Exception as e:
            log.warning("Couldn't read message %s in %s: %s", uid, folder, e)
            continue
        if p.message_id in known:
            continue
        known.add(p.message_id)
        res.read += 1
        handle(p, folder, uid, a, res, now)


def handle(p: Parsed, folder: str, uid: str, a: Account, res: Result, now: datetime, allow_project: bool = True):
    """Decide what one message is and record it."""
    s = get_settings()
    own = a.username.lower()
    sent_by_us = p.from_email == own or (own and domain(p.from_email) == domain(own) and folder.lower().startswith("sent"))
    other_name, other_addr = (p.to[0] if (sent_by_us and p.to) else (p.from_name, p.from_email))
    platform = PLATFORM_DOMAINS.get(domain(p.from_email)) or next(
        (v for k, v in PLATFORM_DOMAINS.items() if domain(p.from_email).endswith("." + k)), None)
    with session_scope() as db:
        projects = [(pr.id, [pr.name] + list({i.invite_name for i in pr.invites}))
                    for pr in db.scalars(select(Project)).all()]
        row = EmailMessage(message_id=p.message_id, folder=folder, uid=str(uid), received_at=p.received_at, kind="other",
                           read_at=now)
        db.add(row)
        cache: dict = {}
        company = None if sent_by_us and not p.to else company_for(db, other_addr, cache)
        pid = match_project(projects, p.subject, "")      # subject only: words in the body link too many unrelated emails
        about = about_project(p.subject, p.text) if platform else ""
        if pid is None and about:                         # Procore: "...has a message regarding the project X"
            pid = match_project(projects, about, "")
        if not allow_project:                             # someone took this thread off any project by hand
            pid = None
        update = is_update(p.subject, p.text) and not (
            re.search(r"(?i)invitation to bid|invited to bid", p.subject) and not PROCORE_MSG.search(p.text[:4000]))
        invite_like = not sent_by_us and not update and bool(
            INVITE_RE.search(p.subject) or REMINDER_RE.search(p.subject) or ITB_ON_RE.search(p.subject) or (
            INVITE_RE.search(p.text[:2000]) and (p.attachments or p.links) and not pid))
        bc = platform == "BuildingConnected"     # BuildingConnected invites come through the Bid Board pull

        def keep(kind: str):
            row.kind = kind
            row.from_name, row.from_email = p.from_name[:200], p.from_email[:200]
            row.subject = p.subject[:500]
            row.snippet = _own_text(p.text).strip()[:600]
            row.links = p.links or None
            row.attachments = [list(x) for x in p.attachments] or None

        if invite_like and not bc and pid is None:
            name = project_from(p)
            due = parse_due(p.text, s.timezone) or parse_due(p.subject, s.timezone)
            trades = ([package_from(p.subject)] if package_from(p.subject) else trades_in(p.subject + "\n" + p.text))
            city, state = place_from(p.text)
            gc = (company.name if company else "") or guess_gc(p, platform)
            parsed = {"project": name, "due": due.isoformat() if due else "", "trades": trades, "gc": gc,
                      "city": city or "", "state": state or "", "platform": platform or ""}
            missing = [w for w, ok in (("project name", name), ("bid due date", due), ("trade", trades)) if not ok]
            keep("review" if missing else "invite")
            row.parsed = parsed | {"missing": missing}
            if missing:
                res.review += 1
                return
            row.project_id, row.invite_id = _add_invite(db, row, p, parsed, due, trades, gc, city, state, now)
            res.invites += 1
            return
        if invite_like and not bc and pid is not None:
            # another GC inviting Forte to a project already on the board: add it to that project
            due = parse_due(p.text, s.timezone) or parse_due(p.subject, s.timezone)
            trades = ([package_from(p.subject)] if package_from(p.subject) else trades_in(p.subject + "\n" + p.text))
            gc = (company.name if company else "") or guess_gc(p, platform)
            have = {(i.gc.name.lower(), (i.trade or "").lower()) for i in db.get(Project, pid).invites if i.gc}
            trades = [t for t in trades if (gc.lower(), t.lower()) not in have]   # a new GC, or another package
            if gc and due and trades:
                keep("invite")
                parsed = {"project": db.get(Project, pid).name, "due": due.isoformat(), "trades": trades, "gc": gc,
                          "city": "", "state": "", "platform": platform or ""}
                row.parsed = parsed | {"missing": []}
                row.project_id, row.invite_id = _add_invite(db, row, p, parsed, due, trades, gc, None, None, now)
                res.invites += 1
                return
        if platform and not company:
            if pid:
                keep("platform")
                row.project_id = pid
            return
        if company is None and pid is None:
            return                               # not about Forte's bids: keep nothing but the Message-ID
        keep("correspondence")
        row.project_id = pid
        if company is not None:
            row.company_id = company.id
            if not sent_by_us:
                row.contact_id = upsert_contact(db, company, other_name, other_addr, p.phone, p.title).id
            else:
                ct = db.scalar(select(Contact).where(func.lower(Contact.email) == other_addr.lower()))
                row.contact_id = ct.id if ct else None
        if pid is not None:
            who = f"{other_name or other_addr}" + (f" ({company.name})" if company else "")
            verb = "Email to" if sent_by_us else "Email from"
            db.add(Activity(project_id=pid, at=p.received_at or now, text=f"{verb} {who}: {p.subject[:160]}"))
        res.correspondence += 1


def _add_invite(db, row: EmailMessage, p: Parsed, parsed: dict, due, trades, gc, city, state, now) -> tuple[int, int | None]:
    from .ingest import _upsert_one
    run = SyncRun(source=SOURCE, started_at=now, invites_new=0, invites_updated=0, files_new=0)   # counters only
    files = [FileRecord(source_file_id=f"att-{idx}", name=fname, size=size,
                        download_ref=f"imap|{row.folder}|{row.uid}|{idx}") for idx, fname, size in p.attachments]
    for n, link in enumerate(direct_links(p.links)):
        files.append(FileRecord(source_file_id=f"link-{n}", name=link[1], download_ref=f"url|{link[0]}"))
    gcs, projects = {}, {}
    base = hashlib.sha1(p.message_id.encode()).hexdigest()[:14]
    first_inv = None
    pid = None
    if gc:     # the GC already on the board, whatever the email's capitals
        gc = db.scalar(select(Company.name).where(func.lower(Company.name) == gc.lower())) or gc
    sender = re.sub(r"\s*\([^()]*\)\s*$", "", p.from_name or "").strip() or None
    for k, trade in enumerate(trades):
        rec = InviteRecord(source_id=f"email-{base}-{k}", invite_name=parsed["project"], trade=trade, gc_name=gc or None,
                           due_at=due, city=city, state=state, url=(p.links[0] if p.links else None),
                           raw={"email": p.subject[:300], "from": p.from_email, "plan_links": p.links},
                           files=files if k == 0 else None,
                           contact_name=sender, contact_email=p.from_email or None,
                           contact_phone=p.phone or None, contact_title=p.title or None)
        with db.no_autoflush:
            _upsert_one(db, SOURCE, rec, run, now, gcs, projects)
        inv = db.scalar(select(Invite).where(Invite.source == SOURCE, Invite.source_id == rec.source_id))
        first_inv = first_inv or inv
        pid = inv.project_id
    if first_inv is not None:
        row.company_id = first_inv.gc_id
        row.contact_id = first_inv.contact_id
        db.add(Activity(project_id=pid, at=p.received_at or now,
                        text=f"Invite by email from {p.from_name or p.from_email}" + (f" ({gc})" if gc else "")
                        + f": {', '.join(trades)}" + (f"; {len(files)} plan file{'s' if len(files) != 1 else ''} to save" if files else "")
                        + (f"; plan link{'s' if len(p.links) != 1 else ''} on the project page" if p.links else "")))
    return pid, first_inv.id if first_inv else None


def direct_links(links: list[str]) -> list[tuple[str, str]]:
    """Plan links that can be downloaded without signing in: (download URL, file name)."""
    out = []
    for u in links:
        if "dropbox.com" in u and ("/s/" in u or "/scl/" in u):
            dl = re.sub(r"([?&])dl=0", r"\1dl=1", u)
            dl = dl if "dl=1" in dl else dl + ("&" if "?" in dl else "?") + "dl=1"
            name = u.split("?")[0].rstrip("/").split("/")[-1] or "Dropbox plans"
            out.append((dl, name if "." in name else name + ".zip"))
        elif "drive.google.com" in u and (m := re.search(r"/file/d/([\w-]+)|[?&]id=([\w-]+)", u)):
            fid = m.group(1) or m.group(2)
            out.append((f"https://drive.google.com/uc?export=download&id={fid}", f"Google Drive file {fid[:8]}.pdf"))
    return out


# ---------- saving plan files ----------

def _open_download(box, ref: str) -> tuple[bytes, str | None]:
    kind, _, rest = ref.partition("|")
    if kind == "imap":
        folder, uid, idx = rest.rsplit("|", 2)
        msg = email.message_from_bytes(box.fetch(folder, uid), policy=email.policy.default)
        for i, part in enumerate(msg.walk()):
            if i == int(idx):
                return part.get_payload(decode=True) or b"", part.get_filename()
        raise RuntimeError("The attachment is no longer in the email.")
    if kind == "url":
        import httpx
        with httpx.Client(follow_redirects=True, timeout=120) as c:
            r = c.get(rest)
            r.raise_for_status()
            ctype = r.headers.get("content-type", "")
            if "text/html" in ctype:
                raise RuntimeError("The link needs a sign-in or a click; it's listed on the project page instead.")
            name = None
            cd = r.headers.get("content-disposition", "")
            m = re.search(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)", cd)
            if m:
                from urllib.parse import unquote
                name = unquote(m.group(1))
            return r.content, name
    raise RuntimeError(f"Unknown download reference {ref!r}")


def download_pending(box, prefix: str | None = None) -> int:
    """Save email attachments and direct plan links that aren't stored yet. One file at a time; a file that
    can't be saved is skipped (and tried again next time) without stopping the rest. With prefix, only files
    whose reference starts with it (one person's mailbox); without, everything but other people's mailboxes."""
    from .ingest import readable_key, store_blob
    with session_scope() as db:
        q = select(File).where(File.source == SOURCE, File.blob_sha256.is_(None), File.deleted_at.is_(None))
        todo = [f.id for f in db.scalars(q).all()
                if (f.download_ref or "").startswith("url|") or (prefix is not None and (f.download_ref or "").startswith(prefix))
                or (prefix is None and not re.match(r"^imap\|u\d+/", f.download_ref or ""))]
    saved = 0
    for fid in todo:
        with session_scope() as db:
            f = db.get(File, fid)
            try:
                data, name = _open_download(box, f.download_ref or "")
            except Exception as e:
                log.info("Skipped %s: %s", f.name, e)
                continue
            if name and name != f.name:
                f.name = name
                f.category = file_category(name, f.folder)
            f.size = len(data)
            ctype = "application/zip" if f.name.lower().endswith(".zip") else "application/pdf"
            f.blob = store_blob(db, io.BytesIO(data), ctype, readable_key(f.project, f.category, f.name))
            f.modified_at = utcnow()
            saved += 1
    return saved


def add_from_review(db, email_row: EmailMessage, project: Project) -> int:
    """After someone adds a reviewed email to the board by hand: queue its attachments and direct links as
    files of the project. Returns how many files were queued (saved on the next email read)."""
    row = email_row
    invite = db.scalar(select(Invite).where(Invite.project_id == project.id).order_by(Invite.id.desc()))
    n = 0
    for idx, fname, size in row.attachments or []:
        db.add(File(project=project, invite=invite, source=SOURCE, source_file_id=f"att-{row.id}-{idx}", name=fname, size=size,
                    category=file_category(fname), download_ref=f"imap|{row.folder}|{row.uid}|{idx}"))
        n += 1
    for k, (url, fname) in enumerate(direct_links(row.links or [])):
        db.add(File(project=project, invite=invite, source=SOURCE, source_file_id=f"link-{row.id}-{k}", name=fname,
                    category=file_category(fname), download_ref=f"url|{url}"))
        n += 1
    if invite is not None and row.links:
        invite.raw = dict(invite.raw or {}) | {"plan_links": row.links, "email": row.subject}
    row.kind, row.project_id, row.dismissed = "invite", project.id, True
    return n


def save_now_in_background():
    """Save queued files right away (after "Add to board" from the review list)."""
    a = load_account()
    if not a.ready:
        return

    def run():
        if not _lock.acquire(blocking=False):
            return
        try:
            box = open_mailbox(a)
            try:
                download_pending(box)
            finally:
                box.close()
        except Exception:
            log.exception("Saving email plans failed")
        finally:
            _lock.release()
    threading.Thread(target=run, name="email-plans", daemon=True).start()


NOT_PLANS = re.compile(r"(?i)^(?:support|help|network|community|status|learn|info|privacy|legal|go|click|email|links?|t|trk|mailchi)\.|"
                       r"unsubscribe|/settings|notification|preferences|privacy|terms|/help|mailto:")


def short_subject(subject: str, project_name: str) -> str:
    """A subject without what the project page already says: Procore's "Reminder to submit your Bid for <project>
    (07 46 00 - Siding)" becomes "Bid reminder · 07 46 00 Siding"."""
    s = " ".join((subject or "").split())
    m = CSI_NAME.search(s)
    code = re.search(r"\(\s*(\d{2}\s?\d{2}\s?\d{2})", s)
    pkg = (f"{code.group(1)} " if code else "") + (m.group(1).strip() if m else "")
    if REMINDER_RE.search(s):
        return "Bid reminder" + (f" · {pkg}" if pkg else "")
    if ITB_ON_RE.search(s):
        return "Invitation to bid" + (f" · {pkg}" if pkg else "")
    return s or "(no subject)"


def tidy_text(t: str) -> str:
    """Email text for reading on the board: no invisible spacer characters, no runs of blank lines."""
    t = re.sub(r"[\u200b-\u200f\u2060\ufeff\u00ad\u034f]", "", t or "")
    t = re.sub(r"[ \t\u00a0]+\n", "\n", t)
    t = re.sub(r"(?m)^[ \t\u00a0]+$", "", t)
    return re.sub(r"\n{3,}", "\n\n", t).strip()


def split_sender(name: str, addr: str) -> tuple[str, str]:
    """("Jane Doe", "Acme Builders") from "Jane Doe (ACME BUILDERS)"."""
    m = re.match(r"^\s*(.*?)\s*\(([^()]+)\)\s*$", name or "")
    who, org = (m.group(1), m.group(2)) if m else ((name or "").strip(), "")
    fix = lambda t: t.title() if t.isupper() else t
    who, org = fix(who) or addr, fix(org)
    return who, org


def plan_link_groups(project: Project) -> list[dict]:
    """Plan links for the project page, grouped by GC and site, without help/unsubscribe/profile links."""
    groups: dict = {}
    for l in plan_links(project):
        if NOT_PLANS.search(l["host"]) or NOT_PLANS.search(l["url"].split("?")[0]):
            continue
        site = next((v for k, v in PLATFORM_DOMAINS.items() if l["host"].endswith(k)), None) or \
            next((n for h, n in (("dropbox.com", "Dropbox"), ("sharepoint.com", "SharePoint"), ("box.com", "Box"),
                                 ("drive.google.com", "Google Drive"), ("onedrive", "OneDrive"), ("egnyte.com", "Egnyte"),
                                 ("wetransfer", "WeTransfer")) if h in l["host"]), l["host"])
        g = groups.setdefault((l["gc"], site), {"gc": l["gc"], "site": site, "urls": []})
        g["urls"].append(l["url"])
    return list(groups.values())


def plan_links(project: Project) -> list[dict]:
    """Plan links from emails about this project, for the project page (newest first, no repeats)."""
    seen, out = set(), []
    for inv in sorted(project.invites, key=lambda i: i.last_seen or utcnow(), reverse=True):
        for u in (inv.raw or {}).get("plan_links", []) or []:
            if u not in seen:
                seen.add(u)
                host = re.sub(r"^https?://(www\.)?", "", u).split("/")[0]
                out.append({"url": u, "host": host, "gc": inv.gc.name if inv.gc else ""})
    return out


class _UserBox:
    """Adapter so download_pending can fetch from a team member's own mailbox (refs "imap|u<id>/<folder>|uid|part")."""

    def __init__(self, imap):
        self.imap = imap

    def fetch(self, folder: str, uid: str) -> bytes:
        folder = folder.split("/", 1)[1] if re.match(r"^u\d+/", folder) else folder
        self.imap.select(folder)
        got = self.imap.fetch([int(uid)])
        if not got:
            raise RuntimeError(f"Message {uid} is no longer in {folder}.")
        return got[0][2]


def download_pending_for_user(user_id: int) -> int:
    """Save plan attachments from invites read in this person's mailbox."""
    from . import mailbox
    from .models import MailAccount
    with session_scope() as db:
        pending = db.scalar(select(func.count(File.id)).where(File.source == SOURCE, File.blob_sha256.is_(None),
                                                               File.deleted_at.is_(None), or_(File.download_ref.like(f"imap|u{user_id}/%"), File.download_ref.like("url|%"))))
        if not pending:
            return 0
        acct = db.scalar(select(MailAccount).where(MailAccount.user_id == user_id))
        snap = {c.key: getattr(acct, c.key) for c in MailAccount.__table__.columns}
    imap = mailbox.open_imap(MailAccount(**snap))
    try:
        return download_pending(_UserBox(imap), prefix=f"imap|u{user_id}/")
    finally:
        imap.close()


# ---------- one-time clean-up of what older rules made ----------

def repair_email_projects() -> list[str]:
    """Fix projects the invite reader made before it knew Procore's emails (Oct 2026): a project per bid package
    ("Reminder to submit your Bid for X (07 24 19 - EIFS)"), projects named after addenda and RFIs
    ("Addendum 1", "RFI's", "Updated"), and the GC filed as "Procoretech". Only projects that came from email
    alone and nobody has worked on (still New, no files, no proposal) are touched. Safe to run every start."""
    from .models import MailMessage, MailThreadLink, MailDraft, Note, Proposal
    done: list[str] = []
    with session_scope() as db:
        # 1. GCs named after a bid platform: give their invites, contacts and emails to the real GC
        fake = {k.split(".")[-2].lower() for k in PLATFORM_DOMAINS}
        for co in db.scalars(select(Company)).all():
            if co.name.lower().replace(" ", "") not in fake:
                continue
            def real(name: str, addr: str):
                n = gc_from_sender(name, addr)
                if not n or n.lower().replace(" ", "") in fake:
                    return None
                c = db.scalar(select(Company).where(func.lower(Company.name) == n.lower()))
                if c is None:
                    c = Company(name=n)
                    db.add(c)
                    db.flush()
                return c
            for inv in db.scalars(select(Invite).where(Invite.gc_id == co.id)).all():
                em = db.scalar(select(EmailMessage).where(EmailMessage.invite_id == inv.id))
                ct = db.get(Contact, inv.contact_id) if inv.contact_id else None
                tgt = real(em.from_name if em else "", (em.from_email if em else "") or (ct.email if ct else ""))
                if tgt:
                    inv.gc_id = tgt.id
            for ct in db.scalars(select(Contact).where(Contact.company_id == co.id)).all():
                tgt = real("", ct.email)
                if tgt:
                    ct.company_id = tgt.id
            for em in db.scalars(select(EmailMessage).where(EmailMessage.company_id == co.id)).all():
                tgt = real(em.from_name, em.from_email)
                if tgt:
                    em.company_id = tgt.id
            for mm in db.scalars(select(MailMessage).where(MailMessage.company_id == co.id)).all():
                tgt = real(mm.from_name or "", mm.from_email or "")
                if tgt:
                    mm.company_id = tgt.id
            db.flush()
            used = any(db.scalar(select(func.count()).select_from(t).where(col == co.id)) for t, col in (
                (Invite, Invite.gc_id), (Contact, Contact.company_id), (EmailMessage, EmailMessage.company_id),
                (MailMessage, MailMessage.company_id), (Proposal, Proposal.gc_id), (Project, Project.awarded_gc_id),
                (Note, Note.company_id)))
            if not used:
                done.append(f'Merged the GC "{co.name}" into the real GCs')
                db.delete(co)
        db.flush()

        for a in db.scalars(select(Activity).where(Activity.text.like("% (Procoretech)%"))).all():
            a.text = a.text.replace(" (Procoretech)", "")
        # 2. projects made from addenda / reminders
        def untouched(pr: Project) -> bool:
            return (pr.decision == "new" and pr.invites and all(i.source == SOURCE for i in pr.invites)
                    and not pr.files and not (pr.notes or "").strip()
                    and db.scalar(select(func.count()).select_from(Proposal).where(Proposal.project_id == pr.id)) == 0
                    and db.scalar(select(func.count()).select_from(MailDraft).where(MailDraft.project_id == pr.id)) == 0)

        def move_mail(src: int, dst: int | None):
            for em in db.scalars(select(EmailMessage).where(EmailMessage.project_id == src)).all():
                em.project_id = dst
            for mm in db.scalars(select(MailMessage).where(MailMessage.project_id == src)).all():
                mm.project_id = dst
            for ln in db.scalars(select(MailThreadLink).where(MailThreadLink.project_id == src)).all():
                ln.project_id = dst

        projects = db.scalars(select(Project)).all()
        renamed = [p for p in projects if not generic(p.name) and clean_name(p.name) != p.name and untouched(p)]
        for pr in renamed:
            new = clean_name(pr.name)
            tgt = db.scalar(select(Project).where(Project.name == new, Project.id != pr.id))
            if tgt is None:
                done.append(f'Renamed "{pr.name}" to "{new}"')
                pr.name = new
                for inv in pr.invites:
                    inv.invite_name = new
                db.flush()
                continue
            have = {(i.gc_id, (i.trade or "").lower()) for i in tgt.invites}
            for inv in list(pr.invites):
                if (inv.gc_id, (inv.trade or "").lower()) in have:
                    for em in db.scalars(select(EmailMessage).where(EmailMessage.invite_id == inv.id)).all():
                        em.invite_id = None
                    db.delete(inv)
                else:
                    inv.project_id, inv.invite_name = tgt.id, tgt.name
                    have.add((inv.gc_id, (inv.trade or "").lower()))
            for a in list(pr.activity):
                a.project_id = tgt.id
            move_mail(pr.id, tgt.id)
            db.flush()
            db.expire(pr)
            done.append(f'Merged "{pr.name}" into "{tgt.name}"')
            db.delete(pr)
            db.flush()

        good = [(p.id, [p.name] + list({i.invite_name for i in p.invites}))
                for p in db.scalars(select(Project)).all() if not generic(p.name)]
        for pr in [p for p in db.scalars(select(Project)).all() if generic(p.name) and untouched(p)]:
            targets = set()
            for em in db.scalars(select(EmailMessage).where(EmailMessage.project_id == pr.id)).all():
                about = about_project(em.subject or "", em.snippet or "")
                tid = match_project(good, about, "") if about else None
                tid = tid or match_project(good, em.subject or "", "")
                em.project_id, em.invite_id = tid, None
                em.kind = "platform" if domain(em.from_email or "") in PLATFORM_DOMAINS else ("correspondence" if tid or em.company_id else "other")
                if tid:
                    targets.add(tid)
            for mm in db.scalars(select(MailMessage).where(MailMessage.project_id == pr.id)).all():
                em = db.scalar(select(EmailMessage).where(EmailMessage.message_id == mm.message_id)) if mm.message_id else None
                mm.project_id = em.project_id if em is not None else match_project(good, mm.subject or "", "")
            for ln in db.scalars(select(MailThreadLink).where(MailThreadLink.project_id == pr.id)).all():
                db.delete(ln)
            for inv in list(pr.invites):
                db.delete(inv)
            db.flush()
            db.expire(pr)
            names = ", ".join(sorted(db.get(Project, t).name for t in targets)) or "no project"
            done.append(f'Removed the project "{pr.name}" (made from an update email); its emails went to {names}')
            db.delete(pr)
            db.flush()
        # 3. "Needs review" emails the old rules couldn't place: Procore updates go to their project (not review),
        #    Procore reminders become invites with the package named in the subject
        index = [(p.id, [p.name] + list({i.invite_name for i in p.invites}))
                 for p in db.scalars(select(Project)).all() if not generic(p.name)]
        for row in db.scalars(select(EmailMessage).where(EmailMessage.kind == "review", EmailMessage.dismissed.is_(False))).all():
            subj, snip = row.subject or "", row.snippet or ""
            if domain(row.from_email or "") not in PLATFORM_DOMAINS:
                continue
            about = about_project(subj, snip)
            tid = (match_project(index, about, "") if about else None) or match_project(index, subj, "")
            if is_update(subj, snip):
                row.kind, row.project_id = "platform", tid
                done.append(f'"{subj}" is an update, not an invite: moved out of Needs review')
                continue
            pkg, due = package_from(subj), (row.parsed or {}).get("due")
            if not ((REMINDER_RE.search(subj) or ITB_ON_RE.search(subj)) and pkg and due):
                continue
            gc = gc_from_sender(row.from_name or "", row.from_email or "")
            name = db.get(Project, tid).name if tid else clean_name(subj)
            if tid and any(i.gc and i.gc.name.lower() == gc.lower() and (i.trade or "").lower() == pkg.lower()
                           for i in db.get(Project, tid).invites):
                row.kind, row.project_id = "platform", tid          # a reminder for a package already on the board
                done.append(f'"{subj}" is a reminder for a package already on the board')
                continue
            p = Parsed(message_id=row.message_id, received_at=row.received_at, from_name=row.from_name or "",
                       from_email=row.from_email or "", to=[], subject=subj, text=snip, links=list(row.links or []),
                       attachments=[tuple(a) for a in (row.attachments or [])])
            due_dt = datetime.fromisoformat(due)
            parsed = dict(row.parsed or {}) | {"project": name, "trades": [pkg], "gc": gc, "missing": []}
            row.kind, row.parsed = "invite", parsed
            row.project_id, row.invite_id = _add_invite(db, row, p, parsed, due_dt, [pkg], gc, None, None, utcnow())
            db.flush()
            if not tid:
                index.append((row.project_id, [name]))
            done.append(f'Added the {pkg} package to "{name}" from a Procore reminder')
        db.flush()

        # 4. one invite per GC and package (reminders repeat them), then re-link mailbox messages from the platforms
        for pr in db.scalars(select(Project)).all():
            seen = set()
            for inv in sorted(pr.invites, key=lambda i: i.id):
                key = (inv.gc_id, (inv.trade or "").lower())
                if inv.source == SOURCE and key in seen:
                    for em in db.scalars(select(EmailMessage).where(EmailMessage.invite_id == inv.id)).all():
                        em.invite_id = None
                    db.delete(inv)
                seen.add(key)
        db.flush()
        if done:
            from .mailbox import _project_index, auto_link
            index = _project_index(db)
            for mm in db.scalars(select(MailMessage).where(MailMessage.project_id.is_(None))).all():
                if domain(mm.from_email or "") in PLATFORM_DOMAINS:
                    auto_link(db, mm.user_id, mm, index)
    for d in done:
        log.info("Email clean-up: %s", d)
    return done
