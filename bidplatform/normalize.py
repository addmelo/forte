# Copyright (c) 2026 Alex Melo. Licensed only for Forte Builders LLC's internal use; see LICENSE.
"""Turn raw invites into Forte's terms: which project they belong to and which trade group."""
import re

from .config import get_settings, keywords

# Same building, different names from different GCs. Extend as new cases show up.
PROJECT_ALIASES: list[tuple[str, str]] = [
    # (r"lowercase regex", "Project name"), e.g. (r"main st medical", "Main St Medical Office")
]


def project_name(invite_name: str) -> str:
    low = invite_name.lower()
    for pattern, canonical in PROJECT_ALIASES:
        if re.search(pattern, low):
            return canonical
    return re.sub(r"\s+", " ", invite_name).strip()


def folder_name(project: str) -> str:
    """Folder name for a project under Projects/ (matches the folders created on 2026-10-14)."""
    name = re.sub(r"\s*-\s*[A-Za-z .]+,\s*UT\s*$", "", project)   # drop trailing " - City, UT"
    name = name.replace("/", "-").replace(":", "-").replace("–", "-")
    return re.sub(r"\s+", " ", name).strip(" .-")


def safe_filename(name: str) -> str:
    name = name.replace("/", "-").replace("\\", "-").replace(":", "-").strip()
    return name.lstrip(".") or "file"


def trade_group(trade: str) -> str:
    s = get_settings()
    t = (trade or "").lower()
    if t.startswith("contracted"):
        return "Awarded (GC)"
    if any(w in t for w in keywords(s.excluded_trades)):
        return "Not our trade"
    if any(w in t for w in keywords(s.site_trades)):
        return "Site"
    # whole words only: "waterproofing" contains "roofing" but isn't roofing
    roofing = [r for r in keywords(s.roofing_trades) if re.search(rf"\b{re.escape(r)}s?\b", t)]
    envelope = [w for w in keywords(s.envelope_trades)]
    # "Metal Panels/Metal Roofing" is envelope work; "Roofing" or "Membrane Roofing" alone is not Forte's trade
    rest = t
    for r in roofing:
        rest = re.sub(rf"\b{re.escape(r)}s?\b", " ", rest)
    if any(w in rest for w in envelope):
        return "Envelope"
    if roofing:
        return "Not our trade"
    if any(w in t for w in keywords(s.interior_trades)):
        return "Interior"
    return "Not our trade"


def file_category(name: str, folder: str = "") -> str:
    n = f"{folder} {name}".lower()
    if any(w in n for w in ("addend", "rfi", "bulletin", "revision", "updated")):
        return "Addenda"
    if any(w in n for w in ("spec", "project manual")):
        return "Specs"
    if any(w in n for w in ("geotech", "soils", "calcs", "comcheck", "report", "survey")):
        return "Reports"
    if n.endswith((".pdf", ".dwg", ".tif", ".tiff")):
        return "Drawings"
    return "Other"
