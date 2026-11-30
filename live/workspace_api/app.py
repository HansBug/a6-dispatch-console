"""Private control-plane HTTP entry point for the A6 model workspace."""

import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qsl

from fastapi import Body, Depends, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from psycopg import errors
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from . import domain
from .display_config import display_config
from .runtime import Runtime
from .security import (APIError, COOKIE, SESSION_RE, SESSION_SECONDS, audit, check_login, create_session, csrf,
                       encode_password, matches_password, pack_token, public_user, session, throttle,
                       validate_username)

Role = Literal["viewer", "operator", "admin"]
LOGIN_DIR = Path(__file__).parent / "login"
LOGIN_FILES = {"/login": ("login.html", "text/html"), "/login.css": ("login.css", "text/css"),
               "/login.js": ("login.js", "text/javascript")}
PUBLIC_READS = {"/healthz", "/readyz", "/favicon.ico", *LOGIN_FILES}


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Login(Input):
    username: str = Field(min_length=1, max_length=48)
    password: SecretStr


class Password(Input):
    current_password: SecretStr
    new_password: SecretStr


class NewUser(Login):
    role: Role


class EditUser(Input):
    role: Role | None = None
    active: bool | None = None
    password: SecretStr | None = None


class ValidateModel(Input):
    model: str = Field(min_length=1, max_length=80)
    protocol: str = Field(min_length=1, max_length=32)


def failure(status, code, message):
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)


class HTTPBoundary:
    """Validate the actual browser authority and cap request bodies before JSON decoding."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {}
        for key, value in scope["headers"]:
            headers.setdefault(key, []).append(value.decode("latin1"))
        async def secured(event):
            if event["type"] == "http.response.start":
                event.setdefault("headers", []).extend([
                    (b"cache-control", b"no-store"), (b"x-content-type-options", b"nosniff"),
                    (b"referrer-policy", b"no-referrer"), (b"x-frame-options", b"DENY"),
                    (b"content-security-policy", b"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")])
            await send(event)
        async def reject(status, code, message):
            await failure(status, code, message)(scope, receive, secured)
        hosts = headers.get(b"host", [])
        own = scope["scheme"] + "://" + hosts[0].lower() if len(hosts) == 1 else ""
        if own not in scope["app"].state.runtime.origins:
            return await reject(403, "untrusted_host", "This workspace origin is not configured.")
        mutation = scope["method"] in {"POST", "PUT", "PATCH", "DELETE"}
        if mutation:
            if headers.get(b"origin") != [own] or headers.get(b"sec-fetch-site", ["same-origin"])[0] not in ("same-origin", "none"):
                return await reject(403, "origin_failed", "Use the workspace's own browser origin.")
            size = headers.get(b"content-length", [])
            if size and (len(size) != 1 or not size[0].isdigit() or len(size[0]) > 6 or int(size[0]) > 16384):
                return await reject(413, "body_too_large", "The request exceeds its size limit.")
            data = bytearray()
            while True:
                event = await receive()
                if event["type"] == "http.disconnect":
                    return
                data.extend(event.get("body", b""))
                if len(data) > 16384:
                    return await reject(413, "body_too_large", "The request exceeds its size limit.")
                if not event.get("more_body"):
                    break
            types = headers.get(b"content-type", [])
            if data and (len(types) != 1 or types[0].partition(";")[0].strip().lower() != "application/json"):
                return await reject(415, "content_type", "Send a JSON request body.")
            sent = False
            original_receive = receive
            async def replay():
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": bytes(data), "more_body": False}
                return await original_receive()
            receive = replay
        return await self.app(scope, receive, secured)


@asynccontextmanager
async def lifespan(app):
    runtime = Runtime()
    app.state.runtime = runtime
    try:
        runtime.start()
        yield
    finally:
        runtime.stop()


def require_workspace_session(request: Request):
    path = request.url.path
    if (request.method in {"GET", "HEAD"} and path in PUBLIC_READS
            or request.method == "POST" and path == "/api/session/login"):
        return
    if not SESSION_RE.fullmatch(request.cookies.get(COOKIE, "")):
        raise APIError(401, "authentication_required", "Sign in to continue.")
    with request.app.state.runtime.db() as conn:
        request.state.identity = session(conn, request, "viewer")


app = FastAPI(title="A6 Workspace", lifespan=lifespan, docs_url=None, redoc_url=None,
              openapi_url=None, redirect_slashes=False, dependencies=[Depends(require_workspace_session)])
app.add_middleware(HTTPBoundary)


@app.exception_handler(APIError)
async def api_error(request, exc):
    if exc.code == "authentication_required" and request.method in {"GET", "HEAD"} and request.url.path in {"/", "/index.html"}:
        return RedirectResponse("/login", status_code=303)
    return failure(exc.status, exc.code, exc.message)


@app.exception_handler(domain.DomainError)
async def domain_error(_, exc):
    return failure(exc.status_code, exc.code, exc.message)


@app.exception_handler(RequestValidationError)
async def invalid_input(_, exc):
    return failure(422, "invalid_request", "Check the submitted fields and values.")


def runtime(request):
    return request.app.state.runtime


@app.api_route("/login", methods=["GET", "HEAD"])
@app.api_route("/login.js", methods=["GET", "HEAD"])
@app.api_route("/login.css", methods=["GET", "HEAD"])
def login_files(request: Request):
    name, media = LOGIN_FILES[request.url.path]
    return FileResponse(LOGIN_DIR / name, media_type=media)


@app.api_route("/favicon.ico", methods=["GET", "HEAD"], status_code=204)
def favicon():
    return Response(status_code=204)


@app.get("/healthz")
def health():
    return {"status": "ok"}


@app.get("/readyz")
def ready(request: Request):
    with runtime(request).db() as conn:
        conn.execute("SELECT 1 FROM ws_users LIMIT 1").fetchone()
    return {"status": "ready"}


def set_cookie(request, response, value):
    response.set_cookie(COOKIE, value, max_age=SESSION_SECONDS, httponly=True, secure=request.url.scheme == "https",
                        samesite="strict", path="/")


def session_result(user, token):
    return {"user": public_user(user) if user else None, "csrf_token": csrf(token) if user else None,
            "workspace": display_config() if user else None}


@app.get("/api/session")
def current_session(request: Request):
    return session_result(*request.state.identity)


@app.post("/api/session/login")
def login(data: Login, request: Request, response: Response):
    name = data.username
    peer = request.client.host if request.client else "local"
    with runtime(request).db() as conn:
        allowed, name_bucket = throttle(conn, peer, name)
        if allowed:
            user = conn.execute("SELECT * FROM ws_users WHERE username=%s FOR SHARE", (name,)).fetchone()
            if check_login(user, data.password.get_secret_value()):
                old = request.cookies.get(COOKIE, "")
                if len(old) == 43 and old.isascii():
                    conn.execute("DELETE FROM ws_sessions WHERE token_hash=%s", (pack_token(old),))
                token = create_session(conn, user["id"])
                conn.execute("DELETE FROM ws_login_limits WHERE bucket=%s", (name_bucket,))
                audit(conn, user["id"], "session.login", user["id"])
                set_cookie(request, response, token)
                return session_result(user, token)
            audit(conn, None, "session.login_failed")
    if not allowed:
        raise APIError(429, "login_throttled", "Too many sign-in attempts. Try again in a few minutes.")
    raise APIError(401, "invalid_credentials", "The username or password is incorrect.")


@app.post("/api/session/logout")
def logout(request: Request, response: Response):
    with runtime(request).db() as conn:
        user, token = session(conn, request, "viewer", write=True)
        conn.execute("DELETE FROM ws_sessions WHERE token_hash=%s", (pack_token(token),))
        audit(conn, user["id"], "session.logout")
    response.delete_cookie(COOKIE, path="/", httponly=True, secure=request.url.scheme == "https", samesite="strict")
    return session_result(None, "")


@app.post("/api/session/password")
def change_password(data: Password, request: Request, response: Response):
    with runtime(request).db() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(610369002)")
        user, _ = session(conn, request, "viewer", write=True)
        if not matches_password(data.current_password.get_secret_value(), user["password_hash"]):
            raise APIError(403, "incorrect_password", "The current password is incorrect.")
        encoded = encode_password(data.new_password.get_secret_value())
        user = conn.execute("UPDATE ws_users SET password_hash=%s,updated_at=now() WHERE id=%s RETURNING *",
                            (encoded, user["id"])).fetchone()
        conn.execute("DELETE FROM ws_sessions WHERE user_id=%s", (user["id"],))
        token = create_session(conn, user["id"])
        audit(conn, user["id"], "user.change_password", user["id"])
    set_cookie(request, response, token)
    return session_result(user, token)


@app.get("/api/admin/users")
def users(request: Request):
    with runtime(request).db() as conn:
        session(conn, request, "admin")
        return {"users": [public_user(row) for row in conn.execute("SELECT id,username,role,active,created_at,updated_at FROM ws_users ORDER BY id")]}


@app.post("/api/admin/users", status_code=201)
def create_user(data: NewUser, request: Request):
    with runtime(request).db() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(610369002)")
        actor, _ = session(conn, request, "admin", write=True)
        username = validate_username(data.username)
        try:
            user = conn.execute("INSERT INTO ws_users(username,password_hash,role) VALUES(%s,%s,%s) RETURNING *",
                                (username, encode_password(data.password.get_secret_value()), data.role)).fetchone()
        except errors.UniqueViolation as exc:
            raise APIError(409, "username_in_use", "This username is already in use.") from exc
        audit(conn, actor["id"], "user.create", user["id"])
        return {"user": public_user(user)}


@app.patch("/api/admin/users/{user_id}")
def edit_user(user_id: int, data: EditUser, request: Request):
    with runtime(request).db() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(610369002)")
        actor, _ = session(conn, request, "admin", write=True)
        if not data.model_fields_set or any(getattr(data, key) is None for key in data.model_fields_set):
            raise APIError(422, "empty_change", "Choose at least one account setting.")
        user = conn.execute("SELECT * FROM ws_users WHERE id=%s FOR UPDATE", (user_id,)).fetchone()
        if not user:
            raise APIError(404, "user_unknown", "User not found.")
        role = data.role if data.role is not None else user["role"]
        active = data.active if data.active is not None else user["active"]
        if user["active"] and user["role"] == "admin" and (not active or role != "admin"):
            if not conn.execute("SELECT 1 FROM ws_users WHERE active AND role='admin' AND id<>%s LIMIT 1", (user_id,)).fetchone():
                raise APIError(409, "last_admin", "Keep at least one active administrator.")
        encoded = encode_password(data.password.get_secret_value()) if data.password is not None else user["password_hash"]
        user = conn.execute("UPDATE ws_users SET role=%s,active=%s,password_hash=%s,updated_at=now() WHERE id=%s RETURNING *",
                            (role, active, encoded, user_id)).fetchone()
        conn.execute("DELETE FROM ws_sessions WHERE user_id=%s", (user_id,))
        audit(conn, actor["id"], "user.update", user_id)
        return {"user": public_user(user)}


@app.get("/api/admin/audit")
def recent_audit(request: Request):
    with runtime(request).db() as conn:
        session(conn, request, "admin")
        return {"events": conn.execute("SELECT id,at,actor_id,action,subject FROM ws_audit ORDER BY id DESC LIMIT 100").fetchall()}


@app.get("/api/workspace/models")
def models(request: Request):
    with runtime(request).db() as conn:
        session(conn, request, "viewer")
        return domain.list_models(conn)


@app.post("/api/workspace/models/validate")
def validate_model(data: ValidateModel, request: Request):
    with runtime(request).db() as conn:
        session(conn, request, "operator", write=True)
    return domain.validate_model(data.model, data.protocol)


@app.get("/api/workspace/models/{model_id}")
def model(model_id: str, request: Request):
    with runtime(request).db() as conn:
        session(conn, request, "viewer")
        return {"model": domain.get_model(conn, model_id)}


def catalog_write(request, operation, subject, function, *args):
    worker = runtime(request)
    with worker.db() as conn:
        actor, _ = session(conn, request, "admin" if operation == "colors.update" else "operator", write=True)
        result = function(conn, *args)
        audit(conn, actor["id"], operation, subject)
    worker.request_publish()
    return result


@app.post("/api/workspace/models", status_code=201)
def create_model(request: Request, data: dict = Body(...)):
    name = data.get("model")
    return catalog_write(request, "model.create", name, domain.create_model, data)


@app.patch("/api/workspace/models/{model_id}")
def update_model(model_id: str, request: Request, data: dict = Body(...)):
    return catalog_write(request, "model.update", model_id, domain.update_model, model_id, data)


@app.delete("/api/workspace/models/{model_id}")
def delete_model(model_id: str, request: Request, data: dict = Body(...)):
    return catalog_write(request, "model.remove", model_id, domain.delete_model, model_id, data)


@app.get("/api/workspace/merchant-colors")
def colors(request: Request):
    with runtime(request).db() as conn:
        session(conn, request, "viewer")
        return domain.get_colors(conn)


@app.put("/api/workspace/merchant-colors")
def set_colors(request: Request, data: dict = Body(...)):
    return catalog_write(request, "colors.update", None, domain.set_colors, data)


_VIEW_PATHS = {"/api/models", "/api/model", "/api/overview", "/api/insights", "/api/colors"}
_STATIC = re.compile(r"^/assets/[A-Za-z0-9_-]{1,96}\.(?:js|css|svg|png|ico|ttf|woff2?)$")


@app.api_route("/{path:path}", methods=["GET", "HEAD"])
def read_dashboard(path: str, request: Request):
    path = "/" + path
    public_asset = path in {"/", "/index.html", "/favicon.ico"} or bool(_STATIC.fullmatch(path))
    if not public_asset and path not in _VIEW_PATHS:
        raise APIError(404, "not_found", "Route not found.")
    query = request.scope.get("query_string", b"")
    if len(query) > 180 or public_asset and query or b"%" in request.scope["raw_path"]:
        raise APIError(400, "invalid_query", "Invalid dashboard path or query.")
    if not public_asset:
        try:
            pairs = parse_qsl(query.decode("ascii"), keep_blank_values=True, strict_parsing=True, max_num_fields=2)
        except (UnicodeDecodeError, ValueError):
            raise APIError(400, "invalid_query", "Invalid dashboard query.") from None
        params = dict(pairs)
        keys = {"hours", "model"} if path == "/api/model" else {"hours"} if path != "/api/colors" else set()
        if len(pairs) != len(params) or params.keys() - keys or params.get("hours", "24") not in {"1","6","24"}:
            raise APIError(400, "invalid_query", "Invalid dashboard query.")
        if path == "/api/model" and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,78}", params.get("model","")):
            raise APIError(400, "invalid_query", "Invalid model ID.")
    status, media, payload = runtime(request).read(path, query, (2 if public_asset else 8) << 20)
    return Response(content=payload if request.method == "GET" else b"", status_code=status,
                    headers={"content-type": media, "content-length": str(len(payload))})
