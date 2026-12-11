# Copyright (c) 2026 Alex Melo. Licensed only for Forte Builders LLC's internal use; see LICENSE.
from contextlib import contextmanager

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import get_settings


class Base(DeclarativeBase):
    pass


_engine = None
_Session = None


def engine():
    global _engine, _Session
    if _engine is None:
        url = get_settings().database_url
        args = {"check_same_thread": False} if url.startswith("sqlite") else {}
        _engine = create_engine(url, connect_args=args, pool_pre_ping=True)
        _Session = sessionmaker(bind=_engine, expire_on_commit=False)
    return _engine


def reset_engine():
    """Forget the cached engine (used by tests that switch databases)."""
    global _engine, _Session
    _engine = _Session = None


def init_db():
    from . import models  # noqa: F401  (registers tables)
    Base.metadata.create_all(engine())   # creates missing tables; never alters existing ones
    upgrade(engine())


def upgrade(eng):
    """Bring an older database up to date in place. Safe to run on every start."""
    from sqlalchemy import inspect, text
    insp = inspect(eng)
    cols = {t: {c["name"] for c in insp.get_columns(t)} for t in ("projects", "companies", "invites", "files", "blobs", "proposals",
                                                                      "proposal_defaults", "users", "mail_accounts")}
    added = [  # (table, column, definition) added after the first release
        ("projects", "assignee_id", "INTEGER REFERENCES users(id)"),
        ("projects", "stage_changed_at", "DATETIME"),
        ("projects", "awarded_gc_id", "INTEGER REFERENCES companies(id)"),
        ("companies", "past_bids", "INTEGER NOT NULL DEFAULT 0"),
        ("companies", "past_wins", "INTEGER NOT NULL DEFAULT 0"),
        ("companies", "past_note", "TEXT NOT NULL DEFAULT ''"),
        ("invites", "contact_id", "INTEGER REFERENCES contacts(id)"),
        ("files", "deleted_at", "DATETIME"),
        ("files", "relevance", "VARCHAR(10)"),
        ("blobs", "read_state", "VARCHAR(20)"),
        ("blobs", "page_index", "JSON"),
        ("users", "title", "VARCHAR(120) NOT NULL DEFAULT ''"),
        ("users", "phone", "VARCHAR(60) NOT NULL DEFAULT ''"),
        ("users", "email", "VARCHAR(200) NOT NULL DEFAULT ''"),
        ("proposals", "edits", "INTEGER NOT NULL DEFAULT 0"),
        ("proposals", "printed_edits", "INTEGER NOT NULL DEFAULT -1"),
        ("proposals", "tax_pct", "FLOAT NOT NULL DEFAULT 0"),
        ("proposals", "show_acceptance", "BOOLEAN NOT NULL DEFAULT 0"),
        ("proposals", "markup_pct", "FLOAT NOT NULL DEFAULT 30"),
        ("proposals", "labor_markup_pct", "FLOAT"),
        ("proposals", "material_markup_pct", "FLOAT"),
        ("proposals", "contingency_pct", "FLOAT NOT NULL DEFAULT 0"),
        ("proposals", "insurance_pct", "FLOAT NOT NULL DEFAULT 0"),
        ("proposals", "bond_pct", "FLOAT NOT NULL DEFAULT 0"),
        ("proposals", "round_to", "INTEGER NOT NULL DEFAULT 0"),
        ("proposals", "spread_extras", "BOOLEAN NOT NULL DEFAULT 1"),
        ("proposals", "followup_notes", "TEXT NOT NULL DEFAULT ''"),
        ("proposals", "review_notes", "TEXT NOT NULL DEFAULT ''"),
        ("proposal_defaults", "waste_pct", "FLOAT NOT NULL DEFAULT 10"),
        ("proposal_defaults", "tax_pct", "FLOAT NOT NULL DEFAULT 0"),
        ("proposal_defaults", "markup_pct", "FLOAT NOT NULL DEFAULT 30"),
        ("proposal_defaults", "labor_markup_pct", "FLOAT"),
        ("proposal_defaults", "material_markup_pct", "FLOAT"),
        ("proposal_defaults", "contingency_pct", "FLOAT NOT NULL DEFAULT 0"),
        ("proposal_defaults", "insurance_pct", "FLOAT NOT NULL DEFAULT 0"),
        ("proposal_defaults", "bond_pct", "FLOAT NOT NULL DEFAULT 0"),
        ("proposal_defaults", "round_to", "INTEGER NOT NULL DEFAULT 0"),
        ("proposal_defaults", "starter_exclusions", "TEXT"),
        ("proposal_defaults", "starter_clarifications", "TEXT"),
        ("mail_accounts", "signature_logo", "BOOLEAN NOT NULL DEFAULT 1"),
        ("mail_accounts", "gc_folders", "BOOLEAN NOT NULL DEFAULT 1"),
        ("mail_accounts", "folder_order", "JSON"),
    ]
    with eng.begin() as conn:
        for table, col, ddl in added:
            if col not in cols[table]:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}"))
        # Old statuses -> stages (2026-10-19)
        for old, new in (("undecided", "new"), ("bidding", "takeoff"), ("skipped", "no_bid")):
            conn.execute(text("UPDATE projects SET decision = :n WHERE decision = :o"), {"n": new, "o": old})
        # One-time changes, each recorded in app_meta so it never runs twice.
        conn.execute(text("CREATE TABLE IF NOT EXISTS app_meta (key VARCHAR(64) PRIMARY KEY, value VARCHAR(200))"))
        done = {r[0] for r in conn.execute(text("SELECT key FROM app_meta"))}
        if "user_contact_v1" not in done:  # the proposal signer's account gets the details proposals used to print
            conn.execute(text("UPDATE users SET title = (SELECT signer_title FROM proposal_defaults LIMIT 1), "
                              "phone = (SELECT phone FROM proposal_defaults LIMIT 1), "
                              "email = (SELECT email FROM proposal_defaults LIMIT 1) "
                              "WHERE name = (SELECT signer_name FROM proposal_defaults LIMIT 1) AND title = '' "
                              "AND phone = '' AND email = ''"))
            conn.execute(text("INSERT INTO app_meta (key, value) VALUES ('user_contact_v1', '2026-10-23')"))
        # (company_email_v1 and signer_lin_v1 were one-time fixes to Forte's own data: company details and the
        # signer are set in Settings > Proposals.)
        if "utah_tax_v1" not in done:      # default sales tax on material: Utah (American Fork) rate, 2026
            conn.execute(text("UPDATE proposal_defaults SET tax_pct = 7.45 WHERE tax_pct = 0"))
            conn.execute(text("INSERT INTO app_meta (key, value) VALUES ('utah_tax_v1', '2026-10-23')"))
        if "stages_v2" not in done:
            # 2026-10-20: "Reviewing" moved from 2nd place (go/no-go) to the final check before Submitted.
            # Projects that were in the old Reviewing had been picked up to bid, so they continue at Takeoff.
            conn.execute(text("UPDATE projects SET decision = 'takeoff' WHERE decision = 'reviewing'"))
            conn.execute(text("INSERT INTO app_meta (key, value) VALUES ('stages_v2', '2026-10-20')"))
        if "valid_60_v1" not in done:      # proposals are valid 60 days by default (was 30)
            conn.execute(text("UPDATE proposal_defaults SET valid_days = 60 WHERE valid_days = 30"))
            conn.execute(text("INSERT INTO app_meta (key, value) VALUES ('valid_60_v1', '2026-11-03')"))
        if "roles_v2" not in done:
            # 2026-10-21: four roles. Admins become owners and estimators lead estimators, so nobody
            # loses access they had; restrict people afterwards on the Team page.
            conn.execute(text("UPDATE users SET role = 'owner' WHERE role = 'admin'"))
            conn.execute(text("UPDATE users SET role = 'lead' WHERE role = 'estimator'"))
            conn.execute(text("INSERT INTO app_meta (key, value) VALUES ('roles_v2', '2026-10-21')"))


@contextmanager
def session_scope():
    engine()
    s = _Session()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()
