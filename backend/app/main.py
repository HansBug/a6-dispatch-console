"""Authenticated workspace API, read-only observation views, and private frontend."""

from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import RedirectResponse

from .catalog_market import DomainError
from .dependencies import require_workspace_session
from .http_boundary import HTTPBoundary, failure
from .procurement_api.routes import router as procurement_router
from .routers import catalog, dashboard, sessions, users
from .runtime import Runtime
from .security import APIError


@asynccontextmanager
async def lifespan(app):
    runtime = Runtime()
    app.state.runtime = runtime
    try:
        runtime.start()
        yield
    finally:
        runtime.stop()


app = FastAPI(
    title="A6 Workspace",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    redirect_slashes=False,
    dependencies=[Depends(require_workspace_session)],
)
app.add_middleware(HTTPBoundary)
app.include_router(sessions.router)
app.include_router(users.router)
app.include_router(catalog.router)
app.include_router(procurement_router)
app.include_router(dashboard.router)  # Private observation/asset allowlist includes a final GET catch-all.


@app.exception_handler(APIError)
async def api_error(request: Request, exc: APIError):
    if (
        exc.code == "authentication_required"
        and request.method in {"GET", "HEAD"}
        and request.url.path in {"/", "/index.html"}
    ):
        return RedirectResponse("/login", status_code=303)
    return failure(exc.status, exc.code, exc.message)


@app.exception_handler(DomainError)
async def domain_error(_, exc):
    return failure(exc.status_code, exc.code, exc.message)


@app.exception_handler(RequestValidationError)
async def invalid_input(_, exc):
    return failure(422, "invalid_request", "Check the submitted fields and values.")
