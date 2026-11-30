from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

from ..dependencies import DB, account_writer, require_admin, require_admin_write
from ..models import Audit, BrowserSession, User
from ..schemas import EditUser, NewUser
from ..security import APIError, audit, encode_password, public_user, validate_username

router = APIRouter(prefix="/api/admin")
AdminWriter = Annotated[User, Depends(require_admin_write)]


@router.get("/users", dependencies=[Depends(require_admin)])
def users(db: DB):
    return {"users": [public_user(u) for u in db.scalars(select(User).order_by(User.id))]}


@router.post("/users", status_code=201, dependencies=[Depends(account_writer)])
def create_user(data: NewUser, db: DB, actor: AdminWriter):
    user = User(
        username=validate_username(data.username),
        password_hash=encode_password(data.password.get_secret_value()),
        role=data.role,
    )
    db.add(user)
    try:
        db.flush()
    except IntegrityError as exc:
        if getattr(exc.orig, "sqlstate", None) == "23505":
            raise APIError(409, "username_in_use", "This username is already in use.") from exc
        raise
    audit(db, actor.id, "user.create", user.id)
    return {"user": public_user(user)}


@router.patch("/users/{user_id}", dependencies=[Depends(account_writer)])
def edit_user(user_id: int, data: EditUser, db: DB, actor: AdminWriter):
    if not data.model_fields_set or any(getattr(data, key) is None for key in data.model_fields_set):
        raise APIError(422, "empty_change", "Choose at least one account setting.")
    user = db.get(User, user_id, with_for_update=True, populate_existing=True)
    if user is None:
        raise APIError(404, "user_unknown", "User not found.")
    demoting = data.active is False or data.role is not None and data.role != "admin"
    if user.active and user.role == "admin" and demoting:
        other = select(User.id).where(User.active, User.role == "admin", User.id != user_id).limit(1)
        if db.scalar(other) is None:
            raise APIError(409, "last_admin", "Keep at least one active administrator.")
    if data.password is not None:
        user.password_hash = encode_password(data.password.get_secret_value())
    if data.role is not None:
        user.role = data.role
    if data.active is not None:
        user.active = data.active
    user.updated_at = func.now()
    db.execute(delete(BrowserSession).where(BrowserSession.user_id == user_id))
    audit(db, actor.id, "user.update", user_id)
    return {"user": public_user(user)}


@router.get("/audit", dependencies=[Depends(require_admin)])
def recent_audit(db: DB):
    rows = db.execute(
        select(Audit.id, Audit.at, Audit.actor_id, Audit.action, Audit.subject)
        .order_by(Audit.id.desc())
        .limit(100)
    )
    return {"events": [dict(row) for row in rows.mappings()]}
