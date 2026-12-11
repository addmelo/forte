# Copyright (c) 2026 Alex Melo. Licensed only for Forte Builders LLC's internal use; see LICENSE.
"""BuildingConnected through the official API (Autodesk Platform Services).

Requirements (per Autodesk): a paid BuildingConnected / Bid Board Pro subscription on the office,
an APS app (client id + secret) and 3-legged OAuth, so the API sees what the signed-in user sees.

VERIFY BEFORE FIRST USE: Autodesk's reference pages did not render when this was written, so the
opportunity path, pagination and field names below follow the documented base path
(/construction/buildingconnected/v2) and the shapes seen in the web app. Check them against the
APS reference or Autodesk's BuildingConnected Postman collection and adjust OPPORTUNITIES_PATH and
_to_record(). Project file downloads are not in the API yet (Autodesk lists them as a Data
Management API beta), so files arrive by upload in the web app until that ships.
"""
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import httpx

from ..config import get_settings
from ..db import session_scope
from ..models import OAuthToken, utcnow
from .base import InviteRecord

OPPORTUNITIES_PATH = "/opportunities"
PROVIDER = "autodesk"
BC_URL = "https://app.buildingconnected.com/opportunities/{}/info"


# ---------- OAuth (3-legged) ----------

def authorize_url(state: str) -> str:
    s = get_settings()
    q = {"response_type": "code", "client_id": s.aps_client_id, "scope": s.aps_scopes,
         "redirect_uri": f"{s.public_base_url}/auth/autodesk/callback", "state": state}
    return f"{s.aps_auth_base}/authorize?{urlencode(q)}"


def _token_request(data: dict) -> dict:
    s = get_settings()
    r = httpx.post(f"{s.aps_auth_base}/token", data=data,
                   auth=(s.aps_client_id, s.aps_client_secret), timeout=30)
    r.raise_for_status()
    return r.json()


def _save(tok: dict):
    with session_scope() as db:
        row = db.get(OAuthToken, PROVIDER) or OAuthToken(provider=PROVIDER)
        row.access_token = tok["access_token"]
        row.refresh_token = tok.get("refresh_token", row.refresh_token if row.refresh_token else "")
        row.expires_at = utcnow() + timedelta(seconds=int(tok.get("expires_in", 3600)) - 60)
        db.merge(row)


def exchange_code(code: str):
    s = get_settings()
    _save(_token_request({"grant_type": "authorization_code", "code": code,
                          "redirect_uri": f"{s.public_base_url}/auth/autodesk/callback"}))


def access_token() -> str:
    with session_scope() as db:
        row = db.get(OAuthToken, PROVIDER)
        if row is None:
            raise RuntimeError("Not connected to Autodesk yet: open /auth/autodesk/login in the web app.")
        expires = row.expires_at if row.expires_at.tzinfo else row.expires_at.replace(tzinfo=timezone.utc)
        if expires > utcnow():
            return row.access_token
        refresh = row.refresh_token
    tok = _token_request({"grant_type": "refresh_token", "refresh_token": refresh,
                          "scope": get_settings().aps_scopes})
    _save(tok)
    return tok["access_token"]


# ---------- Source ----------

def _dt(v):
    if not v:
        return None
    return datetime.fromisoformat(str(v).replace("Z", "+00:00")).astimezone(timezone.utc)


def _to_record(o: dict) -> InviteRecord:
    loc = o.get("location") or {}
    client = o.get("client") or {}
    company = client.get("company") or {}
    return InviteRecord(
        source_id=o["id"] if "id" in o else o["_id"],
        invite_name=o.get("name", ""),
        trade=o.get("tradeName") or o.get("trade") or "",
        gc_name=(company.get("name") or "").strip() or None,
        due_at=_dt(o.get("dueAt") or o.get("dateDue")),
        city=loc.get("city"), state=loc.get("state"),
        size_sf=o.get("projectSize"),
        request_type=o.get("requestType") or "PROPOSAL",
        nda_required=bool(o.get("isNdaRequired")),
        closed_by_gc=bool(o.get("isClosed")),
        url=BC_URL.format(o.get("id") or o.get("_id")),
        raw=o, files=None)


class BuildingConnectedSource:
    name = "buildingconnected"

    def __init__(self, client: httpx.Client | None = None):
        self.client = client or httpx.Client(timeout=60)

    def _get(self, url: str, params: dict | None = None) -> dict:
        r = self.client.get(url, params=params, headers={"Authorization": f"Bearer {access_token()}"})
        r.raise_for_status()
        return r.json()

    def fetch_invites(self):
        url = get_settings().bc_api_base + OPPORTUNITIES_PATH
        params = {"limit": 100}
        while url:
            page = self._get(url, params)
            for o in page.get("results", []):
                yield _to_record(o)
            nxt = (page.get("pagination") or {}).get("nextUrl")
            url, params = (nxt, None) if nxt else (None, None)

    def download(self, file):
        raise NotImplementedError("BuildingConnected file downloads are not available in the API yet.")
