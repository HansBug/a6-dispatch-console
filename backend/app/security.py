"""Opaque browser sessions and fixed-cost password hashing."""

import base64
import hashlib
import hmac
import re
import secrets
import threading
from datetime import timedelta

from sqlalchemy import case, func, select
from sqlalchemy.dialects.postgresql import insert

from .models import Audit, BrowserSession, LoginLimit, User

USERNAME = re.compile(r"^[a-z][a-z0-9_.-]{2,47}$", re.ASCII)
COOKIE = "a6_workspace_session"
SESSION_RE = re.compile(r"^[a-zA-Z0-9_-]{43}$", re.ASCII)
ROLES = {"viewer": 0, "operator": 1, "admin": 2}
SESSION_SECONDS = 12 * 3600
_HASH_CAPACITY = threading.BoundedSemaphore(2)
_USER_FIELDS = ("id", "username", "role", "active", "created_at", "updated_at")


class APIError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def validate_username(value):
    if not isinstance(value, str) or not USERNAME.fullmatch(value):
        raise APIError(
            422,
            "invalid_username",
            "Username must use 3–48 lowercase letters, digits, dots, hyphens or underscores, starting with a letter.",
        )
    return value


def validate_password(value):
    if not isinstance(value, str) or not 12 <= len(value) <= 128 or "\0" in value:
        raise APIError(422, "invalid_password", "Use a password of 12–128 characters.")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise APIError(422, "invalid_password", "Use valid Unicode characters.") from None
    return value


def _derive(password, salt):
    if not _HASH_CAPACITY.acquire(timeout=1):
        raise APIError(429, "login_busy", "Please try again shortly.")
    try:
        return hashlib.scrypt(
            password.encode(), salt=salt, n=2**17, r=8, p=1, maxmem=192 * 1024 * 1024, dklen=32
        )
    finally:
        _HASH_CAPACITY.release()


def encode_password(value):
    salt = secrets.token_bytes(16)
    return "scrypt17$" + base64.b64encode(salt + _derive(validate_password(value), salt)).decode("ascii")


_DUMMY_HASH = "scrypt17$" + base64.b64encode(bytes(48)).decode("ascii")


def matches_password(value, encoded):
    if not isinstance(value, str) or len(value) > 128 or "\0" in value:
        return False
    try:
        value.encode("utf-8")
        label, raw = encoded.split("$", 1)
        blob = base64.b64decode(raw, validate=True)
    except (AttributeError, TypeError, ValueError):
        return False
    return (
        label == "scrypt17" and len(blob) == 48 and hmac.compare_digest(_derive(value, blob[:16]), blob[16:])
    )


def audit(db, actor, action, subject=None):
    db.add(Audit(actor_id=actor, action=action, subject=str(subject) if subject is not None else None))


def public_user(user):
    return {key: getattr(user, key) for key in _USER_FIELDS}


def pack_token(value):
    return hashlib.sha256(value.encode("ascii")).digest()


def csrf(value):
    return hmac.new(value.encode("ascii"), b"a6-workspace/csrf/v1", hashlib.sha256).hexdigest()


def session(conn, request, role=None, write=False):
    token = request.cookies.get(COOKIE, "")
    found = None
    if SESSION_RE.fullmatch(token):
        query = (
            select(User)
            .join(BrowserSession, BrowserSession.user_id == User.id)
            .where(
                BrowserSession.token_hash == pack_token(token),
                BrowserSession.expires_at > func.now(),
                User.active,
            )
        )
        if write:
            query = query.with_for_update(read=True, of=User).execution_options(populate_existing=True)
        found = conn.scalar(query)
    if role is None:
        return found, token if found else ""
    if found is None:
        raise APIError(401, "authentication_required", "Sign in to continue.")
    if ROLES[found.role] < ROLES[role]:
        raise APIError(403, "permission_denied", "Your role does not have this permission.")
    if write:
        submitted = request.headers.getlist("x-csrf-token")
        if (
            len(submitted) != 1
            or not submitted[0].isascii()
            or not hmac.compare_digest(csrf(token), submitted[0])
        ):
            raise APIError(403, "csrf_failed", "Refresh your session and retry.")
    return found, token


def create_session(conn, user_id):
    token = secrets.token_urlsafe(32)
    conn.add(
        BrowserSession(
            token_hash=pack_token(token),
            user_id=user_id,
            expires_at=func.now() + timedelta(seconds=SESSION_SECONDS),
        )
    )
    return token


def throttle(conn, peer, username):
    # Finite bucket space prevents untrusted usernames and addresses increasing table size.
    def bucket(label, value, n):
        return f"{label}{int.from_bytes(hashlib.sha256(value.encode()).digest()[:4], 'big') % n}"

    keys = [(bucket("ip", peer, 4096), 90), (bucket("usr", username, 1024), 8)]
    allowed = True
    for key, maximum in keys:
        statement = insert(LoginLimit).values(
            bucket=key, attempts=1, expires_at=func.now() + timedelta(minutes=10)
        )
        expired = LoginLimit.expires_at <= func.now()
        attempts = conn.scalar(
            statement.on_conflict_do_update(
                index_elements=[LoginLimit.bucket],
                set_={
                    "attempts": case((expired, 1), else_=func.least(LoginLimit.attempts + 1, 10000)),
                    "expires_at": case((expired, statement.excluded.expires_at), else_=LoginLimit.expires_at),
                },
            ).returning(LoginLimit.attempts)
        )
        allowed = allowed and attempts <= maximum
    return allowed, keys[1][0]


def check_login(user, password):
    matched = matches_password(password, user.password_hash if user else _DUMMY_HASH)
    return bool(user and user.active and matched)
