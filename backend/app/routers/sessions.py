from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import delete, func, select

from ..dependencies import DB, account_writer
from ..display_config import display_config
from ..models import BrowserSession, LoginLimit, NativeBinding, User
from ..schemas import Login, Password
from ..security import (
    APIError,
    COOKIE,
    SESSION_RE,
    SESSION_SECONDS,
    audit,
    check_login,
    create_session,
    csrf,
    encode_password,
    matches_password,
    pack_token,
    public_user,
    session,
    throttle,
)

router = APIRouter(prefix="/api/session")


def set_cookie(request, response, value):
    response.set_cookie(
        COOKIE,
        value,
        max_age=SESSION_SECONDS,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="strict",
        path="/",
    )


def session_result(db, user, token):
    if user is None:
        return {"user": None, "csrf_token": None, "workspace": None}
    binding = db.get(NativeBinding, True)
    config = display_config(binding.model, binding.group_id) if binding else display_config()
    return {"user": public_user(user), "csrf_token": csrf(token), "workspace": config}


@router.get("")
def current_session(request: Request, db: DB):
    return session_result(db, *request.state.identity)


@router.post("/login")
def login(data: Login, request: Request, response: Response, db: DB):
    peer = request.client.host if request.client else "local"
    allowed, name_bucket = throttle(db, peer, data.username)
    if not allowed:
        db.commit()
        raise APIError(429, "login_throttled", "Too many sign-in attempts. Try again in a few minutes.")
    user = db.scalar(select(User).where(User.username == data.username).with_for_update(read=True))
    if not check_login(user, data.password.get_secret_value()):
        audit(db, None, "session.login_failed")
        db.commit()  # Rejected sign-ins still consume their rate limit and create an audit record.
        raise APIError(401, "invalid_credentials", "The username or password is incorrect.")
    old = request.cookies.get(COOKIE, "")
    if SESSION_RE.fullmatch(old):
        db.execute(delete(BrowserSession).where(BrowserSession.token_hash == pack_token(old)))
    token = create_session(db, user.id)
    db.execute(delete(LoginLimit).where(LoginLimit.bucket == name_bucket))
    audit(db, user.id, "session.login", user.id)
    set_cookie(request, response, token)
    return session_result(db, user, token)


@router.post("/logout")
def logout(request: Request, response: Response, db: DB):
    user, token = session(db, request, "viewer", write=True)
    db.execute(delete(BrowserSession).where(BrowserSession.token_hash == pack_token(token)))
    audit(db, user.id, "session.logout")
    response.delete_cookie(
        COOKIE, path="/", httponly=True, secure=request.url.scheme == "https", samesite="strict"
    )
    return session_result(db, None, "")


@router.post("/password", dependencies=[Depends(account_writer)])
def change_password(data: Password, request: Request, response: Response, db: DB):
    user, _ = session(db, request, "viewer", write=True)
    if not matches_password(data.current_password.get_secret_value(), user.password_hash):
        raise APIError(403, "incorrect_password", "The current password is incorrect.")
    user.password_hash = encode_password(data.new_password.get_secret_value())
    user.updated_at = func.now()
    db.execute(delete(BrowserSession).where(BrowserSession.user_id == user.id))
    token = create_session(db, user.id)
    audit(db, user.id, "user.change_password", user.id)
    set_cookie(request, response, token)
    return session_result(db, user, token)
