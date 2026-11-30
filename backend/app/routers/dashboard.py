from pathlib import Path
import re
from urllib.parse import parse_qsl

from fastapi import APIRouter, Request, Response
from fastapi.responses import FileResponse
from sqlalchemy import select

from dispatch.dispatch_config import is_public_model_id

from ..dependencies import DB
from ..models import User
from ..security import APIError

router = APIRouter()
LOGIN_DIR = Path(__file__).resolve().parents[1] / "login"
LOGIN_FILES = {
    "/login": ("login.html", "text/html"),
    "/login.css": ("login.css", "text/css"),
    "/login.js": ("login.js", "text/javascript"),
}


@router.api_route("/login", methods=["GET", "HEAD"])
@router.api_route("/login.js", methods=["GET", "HEAD"])
@router.api_route("/login.css", methods=["GET", "HEAD"])
def login_files(request: Request):
    name, media = LOGIN_FILES[request.url.path]
    return FileResponse(LOGIN_DIR / name, media_type=media)


@router.api_route("/favicon.ico", methods=["GET", "HEAD"], status_code=204)
def favicon():
    return Response(status_code=204)


@router.get("/healthz")
def health():
    return {"status": "ok"}


@router.get("/readyz")
def ready(db: DB):
    db.scalar(select(User.id).limit(1))
    return {"status": "ready"}


_VIEW_PATHS = {"/api/models", "/api/model", "/api/overview", "/api/insights", "/api/colors"}
_STATIC = re.compile(r"^/assets/[A-Za-z0-9_-]{1,96}\.(?:js|css|svg|png|ico|ttf|woff2?)$")


@router.api_route("/{path:path}", methods=["GET", "HEAD"])
def read_dashboard(path: str, request: Request):
    path = "/" + path
    static_asset = path in {"/", "/index.html", "/favicon.ico"} or bool(_STATIC.fullmatch(path))
    if not static_asset and path not in _VIEW_PATHS:
        raise APIError(404, "not_found", "Route not found.")
    query = request.scope.get("query_string", b"")
    if len(query) > 180 or static_asset and query or b"%" in request.scope["raw_path"]:
        raise APIError(400, "invalid_query", "Invalid dashboard path or query.")
    if not static_asset:
        try:
            pairs = parse_qsl(
                query.decode("ascii"), keep_blank_values=True, strict_parsing=True, max_num_fields=2
            )
        except (UnicodeDecodeError, ValueError):
            raise APIError(400, "invalid_query", "Invalid dashboard query.") from None
        params = dict(pairs)
        keys = {"hours", "model"} if path == "/api/model" else {"hours"} if path != "/api/colors" else set()
        if (
            len(pairs) != len(params)
            or params.keys() - keys
            or params.get("hours", "24") not in {"1", "6", "24"}
        ):
            raise APIError(400, "invalid_query", "Invalid dashboard query.")
        if path == "/api/model" and not is_public_model_id(params.get("model")):
            raise APIError(400, "invalid_query", "Invalid model ID.")
    if static_asset:
        relative = "index.html" if path in {"/", "/index.html"} else path.removeprefix("/")
        file = request.app.state.runtime.static / relative
        if not file.is_file():
            raise APIError(404, "not_found", "Workspace asset not found.")
        return FileResponse(file)
    status, media, payload = request.app.state.runtime.read(path, query, 8 << 20)
    return Response(
        content=payload if request.method == "GET" else b"",
        status_code=status,
        headers={"content-type": media, "content-length": str(len(payload))},
    )
