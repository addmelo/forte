# Copyright (c) 2026 Alex Melo. Licensed only for Forte Builders LLC's internal use; see LICENSE.
"""Takeoff deliverables in a project's Bid\\Takeoff folder: which version is newest and what the project page shows.

The takeoff writes dated files, "<kind> <YYYY-MM-DD>[ vN].<ext>" (e.g. "Takeoff report 2026-11-03 v2.pdf"),
and never overwrites an earlier run. The project page lists only the newest Takeoff report and Internal
check packet; every other file in that folder (older versions, the proposal hand-off .json, the scope .md,
working files) is kept and listed under "Hidden" so it can still be opened."""
import re

SHOWN_KINDS = ("takeoff report", "internal check packet")
_NAME = re.compile(r"^(?P<kind>.+?)\s+(?P<date>\d{4}-\d{2}-\d{2})(?:\s*v(?P<v>\d+))?\.(?P<ext>[A-Za-z0-9]+)$")


def parse(name: str):
    """(kind, (date, version)) for a dated takeoff file name, else None. A file without "vN" is version 1."""
    m = _NAME.match((name or "").strip())
    if not m:
        return None
    return m.group("kind").strip().lower(), (m.group("date"), int(m.group("v") or 1))


def version_key(name: str):
    """Sort key so "… 2026-11-03 v2.json" comes after "… 2026-11-03.json" (plain name order gets this wrong)."""
    p = parse(name)
    return p[1] if p else ("", 0)


def in_takeoff_folder(f) -> bool:
    folder = (getattr(f, "folder", "") or "").replace("\\", "/").strip("/").lower()
    return folder == "bid/takeoff" or folder.endswith("/bid/takeoff")


def hidden_ids(files) -> set:
    """Ids of the files in Bid\\Takeoff the project page hides: all but the newest report and check packet."""
    tk = [f for f in files if in_takeoff_folder(f)]
    newest = {}
    for f in tk:
        p = parse(f.name)
        if p and p[0] in SHOWN_KINDS and (p[0] not in newest or p[1] > newest[p[0]][0]):
            newest[p[0]] = (p[1], f.id)
    keep = {fid for _, fid in newest.values()}
    return {f.id for f in tk if f.id not in keep}
