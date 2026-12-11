# Copyright (c) 2026 Alex Melo. Licensed only for Forte Builders LLC's internal use; see LICENSE.
"""Sign-in for the team: hashed passwords, server-side sessions, lockout and request checks.

Built to be safe on the open internet (behind Cloudflare Tunnel):
- Passwords are hashed with scrypt and a per-user salt; only the hash is stored.
- A session is a random token in an HttpOnly, SameSite=Lax cookie (Secure over HTTPS); the database
  keeps only its SHA-256, so a copied database can't be used to sign in.
- 5 failed sign-ins in 15 minutes locks that username and that address for 15 minutes.
- Form posts from another website are refused (Origin/Referer must match this site).
- Creating the first admin is allowed only from the PC itself, never through the tunnel.
"""
import hashlib
import hmac
import secrets
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import urlsplit

from fastapi import Request
from sqlalchemy import func, select

from .db import session_scope
from .models import User, UserSession, aware, utcnow

COOKIE = "fb_session"
SESSION_DAYS = 14
MIN_PASSWORD = 10
LOCK_AFTER, LOCK_WINDOW = 5, 15 * 60
_LOOPBACK = {"127.0.0.1", "::1", "localhost"}
_PROXY_HEADERS = ("x-forwarded-for", "cf-connecting-ip", "forwarded", "x-real-ip", "cf-ray")


# ---------- passwords ----------

def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    n, r, p = 2 ** 14, 8, 1
    digest = hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, dklen=32)
    return f"scrypt${n}${r}${p}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, digest = stored.split("$")
        if algo != "scrypt":
            return False
        test = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r),
                              p=int(p), dklen=len(digest) // 2)
        return hmac.compare_digest(test.hex(), digest)
    except (ValueError, TypeError):
        return False


def password_problem(password: str, username: str = "") -> str | None:
    if len(password) < MIN_PASSWORD:
        return f"Use at least {MIN_PASSWORD} characters."
    if username and username.lower() in password.lower():
        return "The password can't contain the username."
    if password.lower() in {"password123", "forte12345", "construction", "1234567890"}:
        return "That password is too common."
    return None


def normalize_username(u: str) -> str:
    return "".join(ch for ch in u.strip().lower() if ch.isalnum() or ch in "._-")[:60]


# ---------- who is asking ----------

@dataclass(frozen=True)
class CurrentUser:
    id: int
    username: str
    name: str
    role: str

    @property
    def is_owner(self) -> bool:
        """System tasks: restart the board, backups, the BuildingConnected API connection."""
        return self.role == "owner"

    @property
    def is_admin(self) -> bool:
        """Team management and imports (owners and admins)."""
        return self.role in ("owner", "admin")

    @property
    def sees_all(self) -> bool:
        """Every project, unclaimed bids and all GCs; can assign projects (owner, admin, lead)."""
        return self.role in ("owner", "admin", "lead")

    @property
    def can_assign(self) -> bool:
        return self.sees_all


def is_local_request(request: Request) -> bool:
    """True only for a browser on this PC: loopback address and no proxy/tunnel headers."""
    host = request.client.host if request.client else ""
    return host in _LOOPBACK and not any(h in request.headers for h in _PROXY_HEADERS)


def client_ip(request: Request) -> str:
    host = request.client.host if request.client else "unknown"
    if host in _LOOPBACK:  # behind the tunnel every request comes from loopback
        return request.headers.get("cf-connecting-ip") or request.headers.get("x-forwarded-for", host).split(",")[0].strip()
    return host


def is_https(request: Request) -> bool:
    return (request.url.scheme == "https"
            or request.headers.get("x-forwarded-proto", "") == "https"
            or '"https"' in request.headers.get("cf-visitor", ""))


def same_origin(request: Request) -> bool:
    """Refuse form posts that come from another website."""
    src = request.headers.get("origin") or request.headers.get("referer")
    if not src or src == "null":
        return src is None  # no header (some clients) is allowed; an opaque "null" origin is not
    host = request.headers.get("x-forwarded-host") or request.headers.get("host", "")
    return urlsplit(src).netloc.lower() == host.lower()


# ---------- lockout ----------

_failures: dict[str, deque] = defaultdict(deque)


def _recent(key: str) -> deque:
    q, now = _failures[key], time.monotonic()
    while q and now - q[0] > LOCK_WINDOW:
        q.popleft()
    return q


def locked(username: str, ip: str) -> bool:
    return len(_recent("u:" + username)) >= LOCK_AFTER or len(_recent("ip:" + ip)) >= LOCK_AFTER * 3


def record_failure(username: str, ip: str):
    _recent("u:" + username).append(time.monotonic())
    _recent("ip:" + ip).append(time.monotonic())


def clear_failures(username: str):
    _failures.pop("u:" + username, None)


# ---------- sessions ----------

def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def authenticate(username: str, password: str) -> User | None:
    with session_scope() as db:
        u = db.scalar(select(User).where(User.username == normalize_username(username)))
        if u is None:
            verify_password(password, hash_password("timing-equalizer"))  # same work either way
            return None
        if not u.active or not verify_password(password, u.password_hash):
            return None
        u.last_login = utcnow()
        return u


def start_session(user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    with session_scope() as db:
        db.add(UserSession(token_hash=_hash_token(token), user_id=user_id,
                           expires_at=utcnow() + timedelta(days=SESSION_DAYS)))
    return token


def end_session(token: str | None):
    if token:
        with session_scope() as db:
            s = db.get(UserSession, _hash_token(token))
            if s:
                db.delete(s)


def end_all_sessions(user_id: int):
    with session_scope() as db:
        for s in db.scalars(select(UserSession).where(UserSession.user_id == user_id)).all():
            db.delete(s)


def user_from_request(request: Request) -> CurrentUser | None:
    token = request.cookies.get(COOKIE)
    if not token:
        return None
    with session_scope() as db:
        s = db.get(UserSession, _hash_token(token))
        if s is None or aware(s.expires_at) < utcnow() or not s.user.active:
            if s is not None:
                db.delete(s)
            return None
        u = s.user
        return CurrentUser(u.id, u.username, u.name, u.role)


def set_session_cookie(response, request: Request, token: str):
    response.set_cookie(COOKIE, token, max_age=SESSION_DAYS * 86400, httponly=True,
                        samesite="lax", secure=is_https(request), path="/")


def user_count() -> int:
    with session_scope() as db:
        return db.scalar(select(func.count()).select_from(User)) or 0


def active_owner_count(db) -> int:
    return db.scalar(select(func.count()).select_from(User)
                     .where(User.role == "owner", User.active.is_(True))) or 0
