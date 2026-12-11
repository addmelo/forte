# Copyright (c) 2026 Alex Melo. Licensed only for Forte Builders LLC's internal use; see LICENSE.
"""Import a Bid Board export: the pipe-separated snapshot pulled on 2026-10-14 (data/raw_invites.psv).

Columns: id|name|trade|due_utc|city|state|sf|gc|closed|nda|req
Optional columns (newer pulls): contact|email|phone|title - who at the GC sent the invite.
"""
import csv
from datetime import datetime, timezone

from .base import FileRecord, InviteRecord

BC_URL = "https://app.buildingconnected.com/opportunities/{}/info"


class SnapshotSource:
    name = "buildingconnected"   # same ids as the live source, so a later API sync updates these rows

    def __init__(self, path: str):
        self.path = path

    def fetch_invites(self):
        with open(self.path, encoding="utf-8") as f:
            for r in csv.DictReader(f, delimiter="|"):
                due = (datetime.fromisoformat(r["due_utc"]).replace(tzinfo=timezone.utc)
                       if r["due_utc"] else None)
                yield InviteRecord(
                    source_id=r["id"], invite_name=r["name"], trade=r["trade"],
                    gc_name=(r["gc"] or "").strip() or None, due_at=due,
                    city=r["city"] or None, state=r["state"] or None,
                    size_sf=int(r["sf"]) if r["sf"] else None,
                    request_type=r["req"] or "PROPOSAL", nda_required=r["nda"] == "1",
                    closed_by_gc=r["closed"] == "1", url=BC_URL.format(r["id"]), raw=None, files=None,
                    contact_name=(r.get("contact") or "").strip() or None,
                    contact_email=(r.get("email") or "").strip().lower() or None,
                    contact_phone=(r.get("phone") or "").strip() or None,
                    contact_title=(r.get("title") or "").strip() or None)

    def download(self, file: FileRecord):
        raise NotImplementedError("A snapshot has no file content; use the live source or upload files.")
