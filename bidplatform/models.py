# Copyright (c) 2026 Alex Melo. Licensed only for Forte Builders LLC's internal use; see LICENSE.
"""Database tables.

Project  - one building / job (several GCs and trade packages roll up into it)
Company  - a general contractor sending invites
Invite   - one GC's invitation for one trade package on a project
File     - a document attached to an invite (plan set, specs, addendum) or uploaded by Forte
Blob     - stored file content, keyed by SHA-256 so identical sets from several GCs are kept once
SyncRun  - log of each ingestion run
OAuthToken - Autodesk refresh token for the BuildingConnected API
Contact  - a person at a GC (estimator, PM...); filled from invites or added by hand
Note     - one dated entry in a GC's or a contact's notes log (append-only history)
"""
from datetime import datetime, timezone

from sqlalchemy import (JSON, BigInteger, Boolean, DateTime, ForeignKey, Integer, String, Text,
                        UniqueConstraint)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


# Project stages, in workflow order: (key, label)
# "reviewing" is the final check of numbers and scope before the bid goes out.
STAGES = [("new", "New"), ("takeoff", "Takeoff"), ("pricing", "Pricing"), ("reviewing", "Reviewing"),
          ("submitted", "Submitted"), ("won", "Won"), ("lost", "Lost"), ("no_bid", "No bid")]
STAGE_LABELS = dict(STAGES)
CLOSED_STAGES = {"won", "lost", "no_bid"}
# Roles, most access first (see auth.CurrentUser for what each can do):
# owner     - everything, including system tasks: restart, backups, API connection
# admin     - everything except system tasks; can't change owner accounts or make owners
# lead      - lead estimator: all projects, unclaimed bids and GCs; assigns projects
# estimator - only the projects assigned to them, and the GCs on those projects
ROLES = [("owner", "Technical owner"), ("admin", "Admin"), ("lead", "Lead estimator"),
         ("estimator", "Estimator")]
ROLE_LABELS = dict(ROLES)


def utcnow():
    return datetime.now(timezone.utc)


def aware(dt: datetime | None) -> datetime | None:
    """SQLite returns naive datetimes; everything is stored in UTC, so tag it."""
    if dt is None or dt.tzinfo:
        return dt
    return dt.replace(tzinfo=timezone.utc)


class Company(Base):
    __tablename__ = "companies"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), unique=True)
    # Track record from before the board existed, added to what the board counts itself.
    past_bids: Mapped[int] = mapped_column(Integer, default=0)   # bids decided (won or lost)
    past_wins: Mapped[int] = mapped_column(Integer, default=0)
    past_note: Mapped[str] = mapped_column(Text, default="")     # e.g. "2019-2025, from the old spreadsheet"
    invites: Mapped[list["Invite"]] = relationship(back_populates="gc")
    contacts: Mapped[list["Contact"]] = relationship(back_populates="company", order_by="Contact.name")


class Contact(Base):
    __tablename__ = "contacts"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    name: Mapped[str] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(120), default="")      # Estimator, Project manager...
    email: Mapped[str] = mapped_column(String(200), default="")
    phone: Mapped[str] = mapped_column(String(60), default="")
    source: Mapped[str] = mapped_column(String(20), default="manual")  # manual | invite
    active: Mapped[bool] = mapped_column(Boolean, default=True)       # removed contacts are hidden, not deleted
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    company: Mapped[Company] = relationship(back_populates="contacts")
    invites: Mapped[list["Invite"]] = relationship(back_populates="contact")


class Note(Base):
    """One entry in a notes log. Never edited: a correction is a new entry, so the history stays."""
    __tablename__ = "notes"
    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    contact_id: Mapped[int | None] = mapped_column(ForeignKey("contacts.id"), nullable=True)  # None = company note
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    text: Mapped[str] = mapped_column(Text)
    user: Mapped["User | None"] = relationship()


class Project(Base):
    __tablename__ = "projects"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(300), unique=True)
    city: Mapped[str | None] = mapped_column(String(120))
    state: Mapped[str | None] = mapped_column(String(10))
    size_sf: Mapped[int | None] = mapped_column(Integer)
    # Forte's stage for the project (see STAGES). Column keeps its original name "decision".
    decision: Mapped[str] = mapped_column(String(20), default="new")
    assignee_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    stage_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    awarded_gc_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id"), nullable=True)  # GC Forte won it through
    notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    invites: Mapped[list["Invite"]] = relationship(back_populates="project", cascade="all, delete-orphan")
    files: Mapped[list["File"]] = relationship(back_populates="project", cascade="all, delete-orphan")
    assignee: Mapped["User | None"] = relationship(foreign_keys=[assignee_id])
    awarded_gc: Mapped["Company | None"] = relationship(foreign_keys=[awarded_gc_id])
    activity: Mapped[list["Activity"]] = relationship(back_populates="project", cascade="all, delete-orphan",
                                                      order_by="Activity.at.desc()")

    @property
    def stage(self) -> str:
        return self.decision


class Invite(Base):
    __tablename__ = "invites"
    __table_args__ = (UniqueConstraint("source", "source_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(40))          # buildingconnected, snapshot, email, manual
    source_id: Mapped[str] = mapped_column(String(100))      # e.g. BuildingConnected opportunity id
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"))
    gc_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id"))
    contact_id: Mapped[int | None] = mapped_column(ForeignKey("contacts.id"), nullable=True)  # who sent it
    invite_name: Mapped[str] = mapped_column(String(300))   # project name as the GC wrote it
    trade: Mapped[str] = mapped_column(String(200))
    trade_group: Mapped[str] = mapped_column(String(30))     # Envelope, Interior, Site, Not our trade, Awarded (GC)
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    request_type: Mapped[str] = mapped_column(String(30), default="PROPOSAL")
    nda_required: Mapped[bool] = mapped_column(Boolean, default=False)
    closed_by_gc: Mapped[bool] = mapped_column(Boolean, default=False)
    url: Mapped[str | None] = mapped_column(String(500))
    raw: Mapped[dict | None] = mapped_column(JSON)
    first_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    project: Mapped[Project] = relationship(back_populates="invites")
    gc: Mapped[Company | None] = relationship(back_populates="invites")
    contact: Mapped["Contact | None"] = relationship(back_populates="invites")
    files: Mapped[list["File"]] = relationship(back_populates="invite")

    @property
    def qualifies(self) -> bool:
        """An invite in a trade group Forte is bidding right now (BID_GROUPS)."""
        from .config import get_settings
        return self.trade_group in {g.strip() for g in get_settings().bid_groups.split(",") if g.strip()}

    def status(self, now: datetime) -> str:
        if self.project and self.project.decision == "no_bid":
            return "No bid"
        if self.closed_by_gc:
            return "Closed by GC"
        if self.due_at is None:
            return "No bid date"
        return "Past due" if aware(self.due_at) < now else "Open"


class Blob(Base):
    __tablename__ = "blobs"
    sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    size: Mapped[int] = mapped_column(BigInteger)
    storage_key: Mapped[str] = mapped_column(String(300))
    content_type: Mapped[str] = mapped_column(String(100), default="application/pdf")
    stored_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # What's inside a PDF, read once per stored file (sheets.py): ok, no_text (scanned), not_pdf, error
    read_state: Mapped[str | None] = mapped_column(String(20), nullable=True)
    page_index: Mapped[list | None] = mapped_column(JSON, nullable=True)   # [[page, sheet, title, kind], ...]


class File(Base):
    __tablename__ = "files"
    __table_args__ = (UniqueConstraint("source", "source_file_id", "invite_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"))
    invite_id: Mapped[int | None] = mapped_column(ForeignKey("invites.id"))
    source: Mapped[str] = mapped_column(String(40))          # buildingconnected, upload
    source_file_id: Mapped[str | None] = mapped_column(String(100))
    name: Mapped[str] = mapped_column(String(400))
    folder: Mapped[str] = mapped_column(String(400), default="")
    size: Mapped[int | None] = mapped_column(BigInteger)
    modified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    category: Mapped[str] = mapped_column(String(30), default="Drawings")  # Drawings, Specs, Addenda, Bid, Other
    download_ref: Mapped[str | None] = mapped_column(String(600))  # how the source fetches it
    blob_sha256: Mapped[str | None] = mapped_column(ForeignKey("blobs.sha256"))
    # Set when the plan file was deleted to free space; the record stays (and can be downloaded again).
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    relevance: Mapped[str | None] = mapped_column(String(10), nullable=True)   # set by hand: key / not
    first_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    project: Mapped[Project] = relationship(back_populates="files")
    invite: Mapped[Invite | None] = relationship(back_populates="files")
    blob: Mapped[Blob | None] = relationship()

    @property
    def fingerprint(self) -> str:
        """Cheap identity before download: the same set posted by several GCs has the same name and size."""
        return f"{self.name.strip().lower()}|{self.size}"


class SyncRun(Base):
    __tablename__ = "sync_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(40))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    invites_new: Mapped[int] = mapped_column(Integer, default=0)
    invites_updated: Mapped[int] = mapped_column(Integer, default=0)
    files_new: Mapped[int] = mapped_column(Integer, default=0)
    files_stored: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text)


class OAuthToken(Base):
    __tablename__ = "oauth_tokens"
    provider: Mapped[str] = mapped_column(String(40), primary_key=True)
    access_token: Mapped[str] = mapped_column(Text)
    refresh_token: Mapped[str] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(60), unique=True)      # stored lowercase
    name: Mapped[str] = mapped_column(String(120))
    role: Mapped[str] = mapped_column(String(20), default="estimator")  # see ROLES
    password_hash: Mapped[str] = mapped_column(String(300))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_login: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Printed on the proposals of projects assigned to this person (blank = the company's details)
    title: Mapped[str] = mapped_column(String(120), default="", server_default="")
    phone: Mapped[str] = mapped_column(String(60), default="", server_default="")
    email: Mapped[str] = mapped_column(String(200), default="", server_default="")

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


class UserSession(Base):
    """A signed-in browser. Only a hash of the cookie token is stored."""
    __tablename__ = "user_sessions"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    user: Mapped[User] = relationship()


class Activity(Base):
    """What happened on a project and who did it."""
    __tablename__ = "activity"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"))
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    text: Mapped[str] = mapped_column(Text)
    project: Mapped[Project] = relationship(back_populates="activity")
    user: Mapped[User | None] = relationship()


class EmailMessage(Base):
    """One email the board has read from the mailbox (Settings → Email). Every message gets a row so it's read
    once; details are kept only for mail from a GC or about a project, and for possible invites to review."""
    __tablename__ = "email_messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    message_id: Mapped[str] = mapped_column(String(400), unique=True)   # the email's Message-ID header
    folder: Mapped[str] = mapped_column(String(200), default="INBOX")
    uid: Mapped[str] = mapped_column(String(40), default="")
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    kind: Mapped[str] = mapped_column(String(20), default="other")   # invite | review | correspondence | platform | other
    from_name: Mapped[str] = mapped_column(String(200), default="")
    from_email: Mapped[str] = mapped_column(String(200), default="")
    subject: Mapped[str] = mapped_column(String(500), default="")
    snippet: Mapped[str] = mapped_column(Text, default="")              # first lines, for mail the board keeps
    links: Mapped[list | None] = mapped_column(JSON, nullable=True)     # plan links found in the message
    attachments: Mapped[list | None] = mapped_column(JSON, nullable=True)  # [[part, filename, size], ...]
    parsed: Mapped[dict | None] = mapped_column(JSON, nullable=True)    # what was read from an invite
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id"), nullable=True)
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id"), nullable=True)
    contact_id: Mapped[int | None] = mapped_column(ForeignKey("contacts.id"), nullable=True)
    invite_id: Mapped[int | None] = mapped_column(ForeignKey("invites.id"), nullable=True)
    dismissed: Mapped[bool] = mapped_column(Boolean, default=False)    # "Needs review" item set aside
    read_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    project: Mapped["Project | None"] = relationship()
    company: Mapped["Company | None"] = relationship()
    contact: Mapped["Contact | None"] = relationship()


class MailAccount(Base):
    """A team member's own mailbox, read and sent from the Email section. The password is not stored here: it's
    in data/mail_accounts/<user id>.json on the PC, so it never goes into database backups."""
    __tablename__ = "mail_accounts"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), unique=True)
    email: Mapped[str] = mapped_column(String(200), default="")
    display_name: Mapped[str] = mapped_column(String(200), default="")
    username: Mapped[str] = mapped_column(String(200), default="")        # sign-in name, usually the email
    imap_host: Mapped[str] = mapped_column(String(200), default="")
    imap_port: Mapped[int] = mapped_column(Integer, default=993)
    smtp_host: Mapped[str] = mapped_column(String(200), default="")
    smtp_port: Mapped[int] = mapped_column(Integer, default=587)
    smtp_security: Mapped[str] = mapped_column(String(10), default="starttls")   # ssl (465) | starttls (587)
    save_sent: Mapped[bool] = mapped_column(Boolean, default=True)          # put a copy of sent mail in Sent
    signature: Mapped[str] = mapped_column(Text, default="")
    signature_logo: Mapped[bool] = mapped_column(Boolean, default=True)    # the Forte logo under the signature
    gc_folders: Mapped[bool] = mapped_column(Boolean, default=True)        # file each GC's email into GCs/<name>
    folder_order: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # {"main": [names], "gc": [names]}: menu order
    lookback_days: Mapped[int] = mapped_column(Integer, default=60)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    folders: Mapped[list | None] = mapped_column(JSON, nullable=True)      # [[name, role], ...] role: inbox/sent/trash/archive/drafts/junk/""
    sync_state: Mapped[dict | None] = mapped_column(JSON, nullable=True)   # {folder: {"validity": n, "last_uid": n}}
    last_sync: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    user: Mapped["User"] = relationship()


class MailMessage(Base):
    """One message in a team member's mailbox (any folder). Private to its owner; messages linked to a project
    also show on that project for the people who can see it."""
    __tablename__ = "mail_messages"
    __table_args__ = (UniqueConstraint("user_id", "folder", "uid"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    folder: Mapped[str] = mapped_column(String(200))
    uid: Mapped[int] = mapped_column(BigInteger)                # IMAP UID; negative = sent here, not synced back yet
    message_id: Mapped[str] = mapped_column(String(400), default="", index=True)
    thread_key: Mapped[str] = mapped_column(String(400), default="", index=True)
    in_reply_to: Mapped[str] = mapped_column(String(400), default="")
    references: Mapped[str] = mapped_column(Text, default="")
    subject: Mapped[str] = mapped_column(String(500), default="")
    from_name: Mapped[str] = mapped_column(String(200), default="")
    from_email: Mapped[str] = mapped_column(String(200), default="")
    to: Mapped[list | None] = mapped_column(JSON, nullable=True)       # [[name, email], ...]
    cc: Mapped[list | None] = mapped_column(JSON, nullable=True)
    date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    snippet: Mapped[str] = mapped_column(String(300), default="")
    body_text: Mapped[str] = mapped_column(Text, default="")
    body_html: Mapped[str] = mapped_column(Text, default="")
    seen: Mapped[bool] = mapped_column(Boolean, default=False)
    flagged: Mapped[bool] = mapped_column(Boolean, default=False)
    answered: Mapped[bool] = mapped_column(Boolean, default=False)
    attachments: Mapped[list | None] = mapped_column(JSON, nullable=True)   # [[part, name, size, type, content-id], ...]
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id"), nullable=True, index=True)
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id"), nullable=True)
    outgoing: Mapped[bool] = mapped_column(Boolean, default=False)
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    project: Mapped["Project | None"] = relationship()
    company: Mapped["Company | None"] = relationship()


class MailThreadLink(Base):
    """A project link someone set by hand on a mail thread (or "not part of a project"). Automatic linking never
    overrides it, including for later replies in the same thread."""
    __tablename__ = "mail_thread_links"
    __table_args__ = (UniqueConstraint("user_id", "thread_key"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)      # whose mailbox
    thread_key: Mapped[str] = mapped_column(String(400))
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id"), nullable=True)   # None = not part of a project
    set_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    set_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class MailDraft(Base):
    """An unsent email being written in the board. A copy goes to the mailbox's Drafts folder when saved."""
    __tablename__ = "mail_drafts"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    to: Mapped[str] = mapped_column(Text, default="")
    cc: Mapped[str] = mapped_column(Text, default="")
    bcc: Mapped[str] = mapped_column(Text, default="")
    subject: Mapped[str] = mapped_column(String(500), default="")
    body_html: Mapped[str] = mapped_column(Text, default="")
    reply_to: Mapped[int | None] = mapped_column(Integer, nullable=True)
    forward_of: Mapped[int | None] = mapped_column(Integer, nullable=True)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id"), nullable=True)
    company_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    proposal_gc: Mapped[int | None] = mapped_column(Integer, nullable=True)
    attach_proposal: Mapped[bool] = mapped_column(Boolean, default=False)
    project_files: Mapped[list | None] = mapped_column(JSON, nullable=True)     # file ids
    fwd_atts: Mapped[list | None] = mapped_column(JSON, nullable=True)          # parts of the forwarded message, kept
    uploads: Mapped[list | None] = mapped_column(JSON, nullable=True)           # [[name, type, size, stored name], ...]
    server_mid: Mapped[str] = mapped_column(String(400), default="")            # Message-ID of the copy in Drafts
    replaces_mid: Mapped[str] = mapped_column(String(400), default="")          # a draft started in another mail app
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ProposalDefaults(Base):
    """Forte's company details and standard terms printed on every proposal (one row; Settings > Proposals)."""
    __tablename__ = "proposal_defaults"
    id: Mapped[int] = mapped_column(primary_key=True)
    company: Mapped[str] = mapped_column(String(200), default="Forte Builders LLC")
    address: Mapped[str] = mapped_column(String(300), default="")
    phone: Mapped[str] = mapped_column(String(60), default="")
    email: Mapped[str] = mapped_column(String(200), default="")
    website: Mapped[str] = mapped_column(String(200), default="")
    license_no: Mapped[str] = mapped_column(String(100), default="")
    valid_days: Mapped[int] = mapped_column(Integer, default=60)
    terms: Mapped[str] = mapped_column(Text, default="")          # one term per line
    acceptance: Mapped[str] = mapped_column(Text, default="")
    starter_exclusions: Mapped[str | None] = mapped_column(Text, nullable=True)      # one per line; None = built-in list
    starter_clarifications: Mapped[str | None] = mapped_column(Text, nullable=True)
    signer_name: Mapped[str] = mapped_column(String(120), default="")
    signer_title: Mapped[str] = mapped_column(String(120), default="")
    # Estimate defaults copied into each new proposal (the proposal can change them)
    waste_pct: Mapped[float] = mapped_column(default=10)
    tax_pct: Mapped[float] = mapped_column(default=7.45)          # sales tax on material (American Fork, UT, 2026)
    markup_pct: Mapped[float] = mapped_column(default=30)         # overhead & profit on everything
    labor_markup_pct: Mapped[float | None] = mapped_column(nullable=True)      # blank = markup_pct
    material_markup_pct: Mapped[float | None] = mapped_column(nullable=True)   # blank = markup_pct
    contingency_pct: Mapped[float] = mapped_column(default=0)
    insurance_pct: Mapped[float] = mapped_column(default=0)
    bond_pct: Mapped[float] = mapped_column(default=0)
    round_to: Mapped[int] = mapped_column(Integer, default=0)


class Proposal(Base):
    """The bid Forte sends for a project. One per project; printed per GC ("prepared for")."""
    __tablename__ = "proposals"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), unique=True)
    number: Mapped[str] = mapped_column(String(30), unique=True)          # FB-2026-0007
    revision: Mapped[int] = mapped_column(Integer, default=0)
    gc_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id"), nullable=True)
    plans_date: Mapped[str] = mapped_column(String(120), default="")
    addenda: Mapped[str] = mapped_column(String(300), default="")
    show_quantities: Mapped[bool] = mapped_column(Boolean, default=True)
    show_unit_prices: Mapped[bool] = mapped_column(Boolean, default=False)
    show_acceptance: Mapped[bool] = mapped_column(Boolean, default=False)   # signature block: off, a proposal isn't the contract
    intro: Mapped[str] = mapped_column(Text, default="")
    inclusions: Mapped[str] = mapped_column(Text, default="")        # one item per line
    exclusions: Mapped[str] = mapped_column(Text, default="")
    clarifications: Mapped[str] = mapped_column(Text, default="")
    alternates: Mapped[str] = mapped_column(Text, default="")
    valid_days: Mapped[int | None] = mapped_column(Integer, nullable=True)   # blank = the default
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    issued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    tax_pct: Mapped[float] = mapped_column(default=0)
    markup_pct: Mapped[float] = mapped_column(default=30)
    labor_markup_pct: Mapped[float | None] = mapped_column(nullable=True)
    material_markup_pct: Mapped[float | None] = mapped_column(nullable=True)
    contingency_pct: Mapped[float] = mapped_column(default=0)
    insurance_pct: Mapped[float] = mapped_column(default=0)
    bond_pct: Mapped[float] = mapped_column(default=0)
    round_to: Mapped[int] = mapped_column(Integer, default=0)           # round the total up to $10 / $100 ...
    spread_extras: Mapped[bool] = mapped_column(Boolean, default=True)  # fold job costs & add-ons into line prices
    edits: Mapped[int] = mapped_column(Integer, default=0)            # bumped on every save
    printed_edits: Mapped[int] = mapped_column(Integer, default=-1)   # edits at the last print
    # Internal notes on the proposal page; never printed
    followup_notes: Mapped[str] = mapped_column(Text, default="")     # what to follow up with the GCs
    review_notes: Mapped[str] = mapped_column(Text, default="")       # what to bring up in the review
    project: Mapped[Project] = relationship()
    gc: Mapped["Company | None"] = relationship()
    lines: Mapped[list["ProposalLine"]] = relationship(back_populates="proposal", cascade="all, delete-orphan",
                                                       order_by="ProposalLine.position")
    extras: Mapped[list["ProposalExtra"]] = relationship(back_populates="proposal", cascade="all, delete-orphan",
                                                         order_by="ProposalExtra.position")


class ProposalLine(Base):
    """One priced item. Internal numbers (labor, material, cost, margin) never print on the GC's copy."""
    __tablename__ = "proposal_lines"
    id: Mapped[int] = mapped_column(primary_key=True)
    proposal_id: Mapped[int] = mapped_column(ForeignKey("proposals.id"))
    position: Mapped[int] = mapped_column(Integer, default=0)
    section: Mapped[str] = mapped_column(String(120), default="")      # trade heading, e.g. EIFS
    description: Mapped[str] = mapped_column(Text, default="")
    quantity: Mapped[float | None] = mapped_column(nullable=True)      # net, as measured
    unit: Mapped[str] = mapped_column(String(10), default="SF")
    waste_pct: Mapped[float] = mapped_column(default=10)               # charged to the GC (Forte practice)
    labor: Mapped[float | None] = mapped_column(nullable=True)         # $ per unit, before burden
    material: Mapped[float | None] = mapped_column(nullable=True)      # $ per unit, with tax, before markup
    rate: Mapped[float | None] = mapped_column(nullable=True)          # $ per unit charged
    lump_sum: Mapped[float | None] = mapped_column(nullable=True)      # instead of quantity x rate
    proposal: Mapped[Proposal] = relationship(back_populates="lines")


class ProposalExtra(Base):
    """Equipment and job costs (scaffold, lifts, mobilization, supervision, per diem, dumpster, permits)."""
    __tablename__ = "proposal_extras"
    id: Mapped[int] = mapped_column(primary_key=True)
    proposal_id: Mapped[int] = mapped_column(ForeignKey("proposals.id"))
    position: Mapped[int] = mapped_column(Integer, default=0)
    kind: Mapped[str] = mapped_column(String(20), default="equipment")     # equipment / job
    description: Mapped[str] = mapped_column(String(300), default="")
    quantity: Mapped[float | None] = mapped_column(nullable=True)         # weeks, days, trips, each
    unit: Mapped[str] = mapped_column(String(20), default="week")
    rate: Mapped[float | None] = mapped_column(nullable=True)             # $ per unit (cost)
    proposal: Mapped[Proposal] = relationship(back_populates="extras")


class PriceItem(Base):
    """Forte's price list: material and labor per unit, picked on any proposal line (values are copied)."""
    __tablename__ = "price_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), unique=True)
    section: Mapped[str] = mapped_column(String(120), default="")
    unit: Mapped[str] = mapped_column(String(10), default="SF")
    material: Mapped[float | None] = mapped_column(nullable=True)          # $ per unit, before tax
    labor: Mapped[float | None] = mapped_column(nullable=True)             # $ per unit
    notes: Mapped[str] = mapped_column(Text, default="")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


# ---------- suppliers: the stores and reps Forte buys material from ----------

class Supplier(Base):
    __tablename__ = "suppliers"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), unique=True)
    sells: Mapped[str] = mapped_column(Text, default="")            # comma-separated: "Stucco, EIFS, Stone veneer"
    branch: Mapped[str] = mapped_column(String(300), default="")    # store / branch address
    phone: Mapped[str] = mapped_column(String(60), default="")
    email: Mapped[str] = mapped_column(String(200), default="")     # orders / quotes inbox
    website: Mapped[str] = mapped_column(String(300), default="")
    account_no: Mapped[str] = mapped_column(String(100), default="")  # Forte's account number with them
    terms: Mapped[str] = mapped_column(String(200), default="")      # payment terms, e.g. Net 30
    active: Mapped[bool] = mapped_column(Boolean, default=True)      # removed suppliers are hidden, not deleted
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    contacts: Mapped[list["SupplierContact"]] = relationship(back_populates="supplier", order_by="SupplierContact.name")

    @property
    def materials(self) -> list[str]:
        return [x.strip() for x in (self.sells or "").replace(";", ",").split(",") if x.strip()]


class SupplierContact(Base):
    """A rep or person at a supplier: outside sales, inside sales, branch manager, credit..."""
    __tablename__ = "supplier_contacts"
    id: Mapped[int] = mapped_column(primary_key=True)
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(120), default="")
    branch: Mapped[str] = mapped_column(String(200), default="")
    email: Mapped[str] = mapped_column(String(200), default="")
    phone: Mapped[str] = mapped_column(String(60), default="")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    supplier: Mapped[Supplier] = relationship(back_populates="contacts")


class SupplierNote(Base):
    """One entry in a supplier's notes log (pricing, lead times, who to call). Never edited."""
    __tablename__ = "supplier_notes"
    id: Mapped[int] = mapped_column(primary_key=True)
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"), index=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    text: Mapped[str] = mapped_column(Text)
    user: Mapped["User | None"] = relationship()
