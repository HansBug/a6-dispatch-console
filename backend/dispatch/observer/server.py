"""Loopback-only read API for model routing, market observations and settled usage."""

import argparse
import hmac
import json
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import JSONResponse, Response

from app.observer import observer_authorization
from dispatch.dispatch_config import is_public_model_id
from .common import BROKER_ORIGIN, DATA_ERRORS, PILOT, UTC, NativePool, document, instant, require
from .native import Broker
from .overview import Overview
from .portfolio import MAX_MODELS, UnknownModel, color_selections, model_key

HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; base-uri 'none'",
}


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


class ReadCache:
    """Coalesce expensive reads within a verified native policy or health window."""

    def __init__(self, observation):
        self.observation = observation
        self.lock = threading.Lock()
        self.cache = {}
        self.insights_lock = threading.Lock()
        self.insights_cache = {}

    def overview(self, hours):
        with self.lock:
            bound, entry = self.observation.primary_pool()
            binding = (bound.pool, bound.ledger_state, entry["model_revision"])
            previous, until, cached = self.cache.get(hours, (None, 0, None))
            if binding == previous and time.monotonic() < until:
                return cached
            result = bound.overview(hours, interval=entry["interval_seconds"])
            route = result["routing"]
            ttl = 2.0
            if route["native_verified_at"]:
                continuous = route.get("continuity_first") is True
                deadline = route.get("target_valid_until") or route.get("expires_at")
                now = datetime.now(UTC)
                if deadline:
                    ttl = min(ttl, (instant(deadline) - now).total_seconds())
                if ttl <= 0:
                    route.update(state="unavailable" if continuous else "expired", serving=False,
                                 effective_weights=None, target_basis=None, native_verified_at=None)
                    for merchant in result["merchants"]:
                        merchant["effective_share"] = None
                if route.get("next_health_change_at"):
                    ttl = min(ttl, (instant(route["next_health_change_at"]) - now).total_seconds())
            data = json_bytes(result)
            self.cache[hours] = binding, time.monotonic() + max(0, ttl), data
            return data

    def insights(self, hours):
        with self.insights_lock:
            overview = json.loads(self.overview(hours))
            when = overview["generated_at"]
            previous, data = self.insights_cache.get(hours, (None, None))
            if previous != when:
                data = json_bytes(self.observation.primary_insights(hours, overview))
                self.insights_cache[hours] = when, data
            return data


def query(request, *, model=False, hours=True):
    params = request.query_params
    allowed = {"hours"} if hours else set()
    if model:
        allowed.add("model")
    if set(params) - allowed or len(params.multi_items()) != len(params):
        raise HTTPException(400)
    window = params.get("hours", "24")
    if window not in ("1", "6", "24") or model and not is_public_model_id(params.get("model")):
        raise HTTPException(400)
    return int(window)


def create_app(observation):
    authorization = observer_authorization().encode("ascii")
    cache = ReadCache(observation)
    api = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)

    @api.middleware("http")
    async def guard(request: Request, call_next):
        hosts = request.headers.getlist("host")
        raw = request.scope["raw_path"]
        suffix = request.scope["query_string"]
        target = raw + (b"?" + suffix if suffix else b"")
        if request.method != "GET":
            response = Response(status_code=405)
        elif len(hosts) != 1 or not re.fullmatch(r"(?:127\.0\.0\.1|localhost)(?::[0-9]{1,5})?", hosts[0], re.I):
            response = Response(status_code=403)
        elif (len(target) > 128 or not raw.startswith(b"/") or raw.startswith(b"//") or b"%" in target
              or b"#" in target or request.headers.getlist("content-length") not in ([], ["0"])
              or "transfer-encoding" in request.headers):
            response = Response(status_code=400)
        else:
            credentials = [v for k, v in request.scope["headers"] if k == b"authorization"]
            if target != b"/healthz" and (len(credentials) != 1 or not hmac.compare_digest(credentials[0], authorization)):
                response = Response(status_code=401)
            else:
                response = await call_next(request)
        response.headers.update(HEADERS)
        return response

    @api.exception_handler(StarletteHTTPException)
    async def http_error(request, exc):
        return Response(status_code=exc.status_code)

    @api.exception_handler(UnknownModel)
    async def unknown_model(request, exc):
        return JSONResponse({"error": "unknown_model"}, status_code=404)

    async def unavailable(request, exc):
        return JSONResponse({"error": "observation_unavailable"}, status_code=503)

    for cls in (ImportError, *DATA_ERRORS):
        api.add_exception_handler(cls, unavailable)

    @api.get("/healthz")
    def health(request: Request):
        query(request, hours=False)
        return {"status": "ok"}

    @api.get("/api/overview")
    def overview(request: Request):
        return Response(cache.overview(query(request)), media_type="application/json")

    @api.get("/api/insights")
    def insights(request: Request):
        return Response(cache.insights(query(request)), media_type="application/json")

    @api.get("/api/models")
    def models(request: Request):
        return JSONResponse(observation.models(query(request)))

    @api.get("/api/model")
    def model(request: Request):
        hours = query(request, model=True)
        return JSONResponse(observation.model(request.query_params["model"], hours))

    @api.get("/api/colors")
    def colors(request: Request):
        query(request, hours=False)
        return JSONResponse(observation.catalog.colors())

    @api.get("/api/color-selections")
    def selections(request: Request):
        query(request, hours=False)
        return JSONResponse(color_selections(observation))

    return api


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--admin-url", default=BROKER_ORIGIN)
    parser.add_argument("--broker-key-file", type=Path, help="operator-owned file with a read-only SUB2API_ADMIN_KEY")
    parser.add_argument("--native-pools", type=Path, help="deployment-owned registry of additional native pools")
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument("--workspace-config", type=Path,
                        default=os.getenv("WORKSPACE_CONFIG_PATH", "/run/a6-workspace/models.json"))
    args = parser.parse_args()
    state = args.state.resolve()
    require(args.workspace_config.is_absolute() and args.workspace_config.name == "models.json")

    def broker_for(pool):
        if args.broker_key_file:
            return Broker(args.admin_url, args.broker_key_file, pool)
        return None

    pools = []
    if args.native_pools:
        spec = document(args.native_pools.resolve())
        rows = spec.get("pools")
        require(spec.get("version") == 1 and isinstance(rows, list) and len(rows) <= MAX_MODELS)
        for row in rows:
            pool = NativePool(row["model"], row["protocol"], row["group_id"], row["channel_id"])
            directory = state / "native-pools" / model_key(pool.model)
            require(directory.resolve() == directory and directory.is_dir())
            pools.append(Overview(directory, broker_for(pool), pool))
    observation = Overview(state, broker_for(PILOT), additional_pools=pools,
                           workspace=args.workspace_config.parent, read_factory=broker_for)
    uvicorn.run(create_app(observation), host="127.0.0.1", port=args.port, access_log=False,
                proxy_headers=False, server_header=False, timeout_keep_alive=5, limit_concurrency=24)


if __name__ == "__main__":
    main()
