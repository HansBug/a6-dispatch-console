from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import security
from .models import User


def get_db(request: Request):
    runtime = request.app.state.runtime
    with runtime.db() as db:
        yield db
        publish = db.info.get("publish_catalog", False)
    # A committed registration must be visible to the observer before the browser
    # follows its creation response to /api/model. BackgroundTasks run after send.
    if publish:
        runtime.request_publish()


DB = Annotated[Session, Depends(get_db, scope="function")]


def require_workspace_session(request: Request, db: DB):
    public_read = request.method in {"GET", "HEAD"} and request.url.path in {
        "/healthz",
        "/readyz",
        "/favicon.ico",
        "/login",
        "/login.css",
        "/login.js",
    }
    if public_read or (request.method == "POST" and request.url.path == "/api/session/login"):
        return
    request.state.identity = security.session(db, request, "viewer")


def require_viewer(request: Request, db: DB) -> User:
    return request.state.identity[0]


def require_admin(request: Request, db: DB) -> User:
    return security.session(db, request, "admin")[0]


def require_operator_write(request: Request, db: DB) -> User:
    return security.session(db, request, "operator", write=True)[0]


def require_admin_write(request: Request, db: DB) -> User:
    return security.session(db, request, "admin", write=True)[0]


def account_writer(db: DB):
    # All admin/account mutations take this lock before locking the actor or target.
    # Concurrent demotions therefore see the committed count of active administrators.
    db.execute(select(func.pg_advisory_xact_lock(610369002)))
