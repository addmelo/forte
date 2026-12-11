# Copyright (c) 2026 Alex Melo. Licensed only for Forte Builders LLC's internal use; see LICENSE.
"""Project priority score: urgency, size, scope fit and GC coverage.

Scheme v2 (2026-10-21), changed from the original bid_priorities.xlsx scheme:
- Fit counts envelope packages fully and site packages at half. Only trade groups in BID_GROUPS count:
  since 2026-10-22 that's Envelope and Site (interior work is off while Forte focuses on exterior).
- A blank building size scores as neutral (2), not as a tiny building (1).
- Bids due within RUSH_DAYS are flagged Rush; the top urgency score goes to 3-7 days out,
  when there is still time to do a real takeoff.
"""
from dataclasses import dataclass, field
from datetime import datetime

from .config import get_settings
from .models import Project, aware


@dataclass
class ProjectScore:
    project: Project
    first_due: datetime | None
    days_left: float | None
    envelope: list[str] = field(default_factory=list)
    other: list[str] = field(default_factory=list)
    gcs: list[str] = field(default_factory=list)
    packages: int = 0
    urgency_pts: int = 1
    size_pts: int = 1
    fit_pts: float = 0
    gc_pts: int = 0
    score: float = 0.0
    tier: str = "C"
    biddable: bool = False   # has at least one open invite (any trade: the estimator decides what to bid)
    in_trades: bool = False  # at least one of those is in Forte's trades (BID_GROUPS)
    outside: list[str] = field(default_factory=list)   # open packages outside Forte's trades (roofing, interior...)
    rush: bool = False       # due so soon there may not be time for a full takeoff
    size_known: bool = False


def urgency_points(days: float | None, rush_days: float = 2) -> int:
    if days is None:
        return 1
    if days <= rush_days:
        return 3          # rush: flagged instead of ranked highest
    return 4 if days <= 7 else 3 if days <= 14 else 2 if days <= 30 else 1


def size_points(sf: int | None, unknown: int = 2) -> int:
    if not sf:
        return unknown
    return 4 if sf >= 60000 else 3 if sf >= 20000 else 2 if sf >= 5000 else 1


def score_project(p: Project, now: datetime) -> ProjectScore:
    s = get_settings()
    open_all = [i for i in p.invites if i.status(now) in ("Open", "No bid date")]   # no date yet: still a live invite
    open_q = [i for i in open_all if i.qualifies]
    ps = ProjectScore(project=p, first_due=None, days_left=None)
    if not open_all:
        return ps
    ps.biddable = True
    ps.in_trades = bool(open_q)
    ps.outside = sorted({i.trade for i in open_all if not i.qualifies})
    dated = [aware(i.due_at) for i in (open_q or open_all) if i.due_at] or [aware(i.due_at) for i in open_all if i.due_at]
    ps.first_due = min(dated) if dated else None
    ps.days_left = (ps.first_due - now).total_seconds() / 86400 if ps.first_due else None
    ps.envelope = sorted({i.trade for i in open_q if i.trade_group == "Envelope"})
    ps.other = sorted({i.trade for i in open_q if i.trade_group != "Envelope"})
    ps.gcs = sorted({i.gc.name for i in (open_q or open_all) if i.gc})
    ps.packages = len({i.trade.lower() for i in open_q})
    ps.rush = ps.days_left is not None and ps.days_left <= s.rush_days
    ps.size_known = bool(p.size_sf)
    ps.urgency_pts = urgency_points(ps.days_left, s.rush_days)
    ps.size_pts = size_points(p.size_sf, s.unknown_size_points)
    env = len({t.lower() for t in ps.envelope})
    other = len({t.lower() for t in ps.other})
    ps.fit_pts = min(env * s.fit_envelope + other * s.fit_other, 4)
    ps.gc_pts = min(len(ps.gcs), 4)
    ps.score = (ps.urgency_pts * s.weight_urgency + ps.size_pts * s.weight_size
                + ps.fit_pts * s.weight_fit + ps.gc_pts * s.weight_gc)
    ps.tier = "A" if ps.score >= s.tier_a_cutoff else "B" if ps.score >= s.tier_b_cutoff else "C"
    return ps


def _n(v: float) -> str:
    return f"{v:g}" if float(v).is_integer() else f"{v:.1f}"


def explain(ps: ProjectScore) -> dict:
    """Plain-language breakdown of a project's score, one row per sub-score, for the project page."""
    s = get_settings()
    if not ps.biddable:
        return {"summary": "No open invites (every bid date has passed or the GC closed them), so it isn't scored.",
                "rows": []}
    out = (f" Packages outside Forte's trades ({', '.join(ps.outside)}) are listed but add no scope-fit points;"
           " mark the project No bid if you won't bid them." if ps.outside else "")
    d = ps.days_left
    if d is None:
        why_u = "No bid date from the GC yet, scored as the lowest urgency"
    elif d <= s.rush_days:
        why_u = f"Due in {d:.1f} days: rush (≤{_n(s.rush_days)} days) gets 3, not the top 4, since there may not be time for a full takeoff"
    else:
        band = "3–7 days out (best window for a real takeoff)" if d <= 7 else "8–14 days out" if d <= 14 else "15–30 days out" if d <= 30 else "more than 30 days out"
        why_u = f"First bid due in {d:.1f} days, {band}"
    if ps.size_known:
        sf = ps.project.size_sf
        band = "60,000 SF or more" if sf >= 60000 else "20,000–59,999 SF" if sf >= 20000 else "5,000–19,999 SF" if sf >= 5000 else "under 5,000 SF"
        why_s = f"{sf:,} SF building, in the {band} band (bands: 60k+ = 4, 20k+ = 3, 5k+ = 2, smaller = 1)"
    else:
        why_s = "Size left blank by the GC, scored as neutral"
    env, oth = len({t.lower() for t in ps.envelope}), len({t.lower() for t in ps.other})
    parts = []
    if env: parts.append(f"{env} envelope package{'s' if env != 1 else ''} × {_n(s.fit_envelope)} ({', '.join(ps.envelope)})")
    if not env and not oth: parts.append("no packages in Forte's trades (" + s.bid_groups.replace(",", ", ") + ") = 0")
    if oth: parts.append(f"{oth} site{'' if 'Interior' not in s.bid_groups else '/interior'} package{'s' if oth != 1 else ''} × {_n(s.fit_other)} ({', '.join(ps.other)})")
    raw = env * s.fit_envelope + oth * s.fit_other
    why_f = " + ".join(parts) + (f" = {_n(raw)}, capped at 4" if raw > 4 else "")
    why_g = f"{len(ps.gcs)} GC{'s' if len(ps.gcs) != 1 else ''} inviting ({', '.join(ps.gcs) or 'none named'}), more GCs = better odds" + (", capped at 4" if len(ps.gcs) > 4 else "")
    rows = [("Urgency", ps.urgency_pts, s.weight_urgency, why_u), ("Size", ps.size_pts, s.weight_size, why_s),
            ("Scope fit", ps.fit_pts, s.weight_fit, why_f), ("GC coverage", ps.gc_pts, s.weight_gc, why_g)]
    rows = [{"name": n, "pts": _n(p), "weight": _n(w), "total": _n(p * w), "why": why} for n, p, w, why in rows]
    nxt = ("" if ps.tier == "A" else f" {_n(s.tier_a_cutoff - ps.score)} more points would make it A."
           if ps.tier == "B" else f" {_n(s.tier_b_cutoff - ps.score)} more points would make it B.")
    summary = (f"Score {ps.score:.1f} = sum of points × weight below. Tier A at {_n(s.tier_a_cutoff)}+, "
               f"B at {_n(s.tier_b_cutoff)}+, otherwise C.{nxt}" + (" Flagged Rush." if ps.rush else "") + out)
    return {"summary": summary, "rows": rows}
