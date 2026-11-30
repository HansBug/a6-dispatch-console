"""Authenticated loopback read projections for native pools registered by procurement."""

import argparse
import hmac
import os
import re
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from dispatch import reconcile as rc
from dispatch.broker.scope import (
    IDENTITY,
    PROTOCOLS,
    Pool,
    private_bytes,
    read_pool,
    read_scopes,
    usage_in_pool,
)
from dispatch.dispatch_config import (
    ACTIVE_MODEL as MODEL,
    CHANNEL_ID as CHANNEL,
    GROUP_ID as GROUP,
    native_origin,
)
from dispatch.native_pool import MANAGED_GROUP, protocol_profile

APP_ROOT = Path(os.environ.get("A6_APP_ROOT", ".")).resolve()
LISTEN_PORT = int(os.environ.get("A6_READ_BROKER_PORT", "8002"))
PREFIX = "/api/v1/admin/"
REGISTRY = APP_ROOT / "state/procurement-scope/owned.json"
NATIVE_ENV = APP_ROOT / "private/sub2.env"
SELECTOR_ENV = APP_ROOT / "private/sub2-read.env"
MAX_RESPONSE = 4 << 20
DATA_ERRORS = (OSError, ValueError, TypeError, KeyError, AttributeError)


def owned_accounts(path=REGISTRY):
    pool = read_pool(Path(path), legacy=True)
    return {aid: fields(row, IDENTITY[1:]) for aid, row in pool.accounts.items()}


def legacy_pool(accounts):
    return Pool(MODEL, "responses", GROUP, CHANNEL, accounts, None, None)


def secret(path):
    lines = private_bytes(path, 8192).decode("ascii").splitlines()
    values = [line.partition("=")[2] for line in lines if line.startswith("SUB2API_ADMIN_KEY=")]
    rc.need(
        len(values) == 1 and values[0] and all(c.isprintable() and not c.isspace() for c in values[0]),
        "expected one reader credential",
    )
    return values[0]


def fields(source, names):
    return {k: source[k] for k in names if k in source}


def account_view(account, pool):
    if isinstance(pool, dict):
        pool = legacy_pool(pool)
    aid = rc.positive_id(account.get("id"), "native account")
    bound = pool.accounts.get(aid)
    extra = account.get("extra") or {}
    marker = extra.get("a6_pool") or {}
    credentials = account.get("credentials") or {}
    platform, base_url, profile = protocol_profile(pool.protocol)
    rc.need(
        bound
        and account.get("group_ids") == [pool.group_id]
        and account.get("platform") == platform
        and account.get("type") == "apikey"
        and marker.get("version") == 1
        and marker.get("model") == pool.model
        and all(type(marker.get(k)) is int and marker[k] == bound[k] for k in IDENTITY[1:])
        and marker.get("protocol", "responses") == PROTOCOLS[pool.protocol]
        and credentials.get("model_mapping") == {pool.model: pool.model},
        "foreign native binding",
    )
    result = fields(
        account,
        (
            "id",
            "name",
            "platform",
            "type",
            "status",
            "schedulable",
            "group_ids",
            "created_at",
            "updated_at",
            "priority",
            "concurrency",
            "current_concurrency",
            "rate_multiplier",
            "auto_pause_on_expired",
            "expires_at",
            "rate_limit_reset_at",
            "overload_until",
            "temp_unschedulable_until",
            "quota_limit",
            "quota_used",
            "quota_daily_limit",
            "quota_daily_used",
            "quota_weekly_limit",
            "quota_weekly_used",
        ),
    )
    visible = fields(credentials, ("model_mapping",))
    if type(credentials.get("pool_mode")) is bool:
        visible["pool_mode"] = credentials["pool_mode"]
    if credentials.get("base_url") == base_url:
        visible["base_url"] = base_url
    if credentials.get("header_overrides"):
        visible["header_overrides"] = {"configured": True}
    result["credentials"] = visible
    result["credentials_status"] = {
        "has_api_key": (account.get("credentials_status") or {}).get("has_api_key") is True
    }
    projected = fields(
        extra,
        (
            *profile,
            "a6_dispatch_pending",
            "quota_limit",
            "quota_used",
            "quota_daily_limit",
            "quota_daily_used",
            "quota_weekly_limit",
            "quota_weekly_used",
            "openai_long_context_billing_enabled",
            "upstream_request_id_header",
        ),
    )
    projected["a6_pool"] = fields(marker, ("version", "model", "protocol", *IDENTITY[1:]))
    for k in ("a6_dispatch", "a6_dispatch_previous", "a6_dispatch_health"):
        if isinstance(extra.get(k), dict) and extra[k].get("model") == pool.model:
            projected[k] = fields(
                extra[k],
                (
                    "version",
                    "model",
                    "protocol",
                    "revision",
                    "share",
                    "role",
                    "state",
                    "domain",
                    "capacity_per_hour",
                    "until",
                    *IDENTITY[1:],
                ),
            )
    rates = (extra.get("model_rate_limits") or {}).get(pool.model)
    if isinstance(rates, dict):
        projected["model_rate_limits"] = {pool.model: fields(rates, ("rate_limit_reset_at",))}
    result["extra"] = projected
    return result


def resolve(target, pools):
    if isinstance(pools, dict) and pools and all(type(k) is int for k in pools):
        pools = legacy_pool(pools)
    if isinstance(pools, Pool):
        pools = {pools.model: pools}
    rc.need(
        len(target) <= 512 and target.startswith(PREFIX) and "%" not in target and "#" not in target,
        "unsupported observation",
    )
    parts = urlsplit(target)
    resource = parts.path.removeprefix(PREFIX)
    if "?" not in target:
        for pool in pools.values():
            if resource in (f"groups/{pool.group_id}", f"channels/{pool.channel_id}"):
                return pool, resource, "", None
            if any(resource == f"accounts/{aid}" for aid in pool.accounts):
                return pool, resource, "", None
        raise ValueError("unregistered native resource")
    pairs = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True, max_num_fields=8)
    params = dict(pairs)
    rc.need(len(params) == len(pairs) and resource in ("accounts", "usage"), "unsupported query")
    expected = (
        {"group", "page", "page_size"}
        if resource == "accounts"
        else {"group_id", "account_id", "page", "page_size"}
    )
    optional = {"start_date", "end_date"} if resource == "usage" else set()
    rc.need(expected <= params.keys() <= expected | optional, "unsupported pagination")
    for key in expected:
        rc.need(re.fullmatch(r"[1-9][0-9]{0,17}", params[key]), "invalid numeric query")
    page, size = int(params["page"]), int(params["page_size"])
    rc.need(page <= 999 and size <= 100, "unsupported page")
    gid = int(params.get("group", params.get("group_id")))
    pool = next((p for p in pools.values() if p.group_id == gid), None)
    rc.need(pool is not None, "unregistered group")
    if resource == "usage":
        rc.need(int(params["account_id"]) in pool.accounts, "account outside group")
        if optional & params.keys():
            rc.need(optional <= params.keys(), "incomplete usage window")
            days = (date.fromisoformat(params["end_date"]) - date.fromisoformat(params["start_date"])).days
            rc.need(0 <= days <= 31, "invalid usage window")
        params.update(timezone="UTC", exact_total="true")
    return pool, resource, "?" + urlencode(params), (page, size)


def route(target, owned):
    return resolve(target, owned)[1:]


def channel_head(head, pool):
    rc.need(
        head.get("group_id") == pool.group_id
        and head.get("protocol", "responses") == PROTOCOLS[pool.protocol],
        "channel head differs from pool",
    )
    aids = head.get("account_ids") or []
    rc.need(
        isinstance(aids, list) and all(type(aid) is int and aid in pool.accounts for aid in aids),
        "channel head contains foreign accounts",
    )
    projected = fields(
        head,
        (
            "group_id",
            "protocol",
            "enabled",
            "plan_id",
            "revision",
            "observed_at",
            "expires_at",
            "feasible",
            "account_ids",
            "merchant_cap",
            "continuity_first",
            "continuity_mode",
            "continuity_state",
            "normal_merchant_cap",
            "requested_forecast_per_hour",
            "usable_forecast_per_hour",
            "publication_basis",
        ),
    )
    sellers = {str(pool.accounts[aid]["supplier_id"]) for aid in aids}
    if "down" in head:
        projected["down"] = [sid for sid in head["down"] if str(sid) in sellers]
    if "members" in head:
        projected["members"] = {
            str(aid): fields(
                head["members"][str(aid)],
                (*IDENTITY[1:], "state", "share", "role", "domain", "capacity_per_hour"),
            )
            for aid in aids
        }
    if "failovers" in head:
        projected["failovers"] = {}
        for sid, case in (head["failovers"] or {}).items():
            if sid in sellers:
                projected["failovers"][sid] = {
                    **fields(case, ("domain", "merchant_cap", "usable_forecast_per_hour")),
                    "weights": {s: w for s, w in case["weights"].items() if s in sellers},
                }
    return projected


def projection(resource, data, pool, page, query):
    if resource.startswith("channels/"):
        rc.need(
            data.get("id") == pool.channel_id and data.get("group_ids") == [pool.group_id], "foreign channel"
        )
        result = fields(
            data,
            (
                "id",
                "name",
                "status",
                "group_ids",
                "billing_model_source",
                "restrict_models",
                "created_at",
                "updated_at",
            ),
        )
        # Expose only this channel's dispatch head, which is also read back by the procurement worker.
        dispatch = (data.get("features_config") or {}).get("a6_dispatch") or {}
        head = (dispatch.get("models") or {}).get(pool.model)
        rc.need(
            not dispatch
            or (
                dispatch.get("protocol", "responses") == PROTOCOLS[pool.protocol]
                and set(dispatch.get("models") or {}) <= {pool.model}
            ),
            "unexpected native dispatch head",
        )
        result["features_config"] = {
            "a6_dispatch": {
                **fields(dispatch, ("version", "protocol")),
                "models": {pool.model: channel_head(head, pool)} if isinstance(head, dict) else {},
            }
        }
        mapping = (data.get("model_mapping") or {}).get(pool.platform)
        if mapping:
            result["model_mapping"] = {pool.platform: {"configured": True}}
        return result
    if resource.startswith("groups/"):
        rc.need(data.get("id") == pool.group_id and data.get("platform") == pool.platform, "foreign group")
        allow = data.get("model_allowlist") or {}
        rc.need(allow.get("enabled") is True and allow.get("models") == [pool.model], "foreign group model")
        result = fields(
            data,
            (
                "id",
                "name",
                "platform",
                "status",
                "rate_multiplier",
                "is_exclusive",
                "subscription_type",
                "require_oauth_only",
                "allow_messages_dispatch",
                "fallback_group_id",
                "fallback_group_id_on_invalid_request",
                "default_mapped_model",
                "model_routing_enabled",
                "model_allowlist",
                "created_at",
                "updated_at",
            ),
        )
        if data.get("description") == MANAGED_GROUP:
            result["description"] = MANAGED_GROUP
        return result
    if resource.startswith("accounts/"):
        rc.need(data.get("id") == int(resource.partition("/")[2]), "foreign account")
        return account_view(data, pool)
    total, items = data.get("total"), data.get("items")
    number, size = page
    rc.need(
        type(total) is int
        and total >= 0
        and (resource == "usage" or total <= len(pool.accounts))
        and isinstance(items, list)
        and (data.get("page"), data.get("page_size")) == page
        and len(items) == min(size, max(0, total - (number - 1) * size)),
        "invalid native page",
    )
    result = fields(data, ("total", "page", "page_size", "pages"))
    if resource == "accounts":
        projected = [account_view(item, pool) for item in items]
    else:
        aid = int(dict(parse_qsl(query[1:]))["account_id"])
        projected = []
        for item in items:
            rc.need(
                item.get("account_id") == aid
                and usage_in_pool(item, pool, legacy_alias=pool.verified_at is None),
                "usage outside registered model or account",
            )
            projected.append(
                fields(
                    item,
                    (
                        "id",
                        "group_id",
                        "channel_id",
                        "account_id",
                        "model",
                        "inbound_endpoint",
                        "upstream_endpoint",
                        "created_at",
                        "stream",
                        "input_tokens",
                        "output_tokens",
                        "cache_read_tokens",
                        "cache_creation_tokens",
                        "first_token_ms",
                        "duration_ms",
                        "actual_cost",
                        "total_cost",
                    ),
                )
            )
    rc.need(
        len({rc.positive_id(row.get("id"), "record") for row in projected}) == len(items),
        "duplicate native record",
    )
    result["items"] = projected
    return result


def create_app(state, native_key, reader_key, *, client=None):
    rc.need(
        native_key and reader_key and not hmac.compare_digest(native_key, reader_key),
        "distinct credentials required",
    )

    @asynccontextmanager
    async def lifespan(app):
        with httpx.Client(
            trust_env=False, follow_redirects=False, timeout=8, limits=httpx.Limits(max_connections=32)
        ) as owned:
            app.state.native = client or owned
            yield

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    def reply(status, message, data=None):
        return JSONResponse(
            {"code": 0 if status == 200 else status, "message": message, "data": data},
            status_code=status,
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/{path:path}")
    def get(request: Request, path: str):
        tokens = request.headers.getlist("x-api-key")
        if len(tokens) != 1 or not hmac.compare_digest(tokens[0].encode(), reader_key.encode()):
            return reply(401, "Reader authentication required")
        if request.headers.getlist("transfer-encoding") or request.headers.getlist("content-length") not in (
            [],
            ["0"],
        ):
            return reply(400, "GET must have an empty body")
        try:
            pools = read_scopes(state)
            if not pools:
                return reply(503, "Ownership registry unavailable")
            target = request.scope["raw_path"].decode("ascii")
            if request.scope["query_string"]:
                target += "?" + request.scope["query_string"].decode("ascii")
            pool, resource, query, page = resolve(target, pools)
        except DATA_ERRORS:
            return reply(403, "Observation outside reader scope")
        try:
            with request.app.state.native.stream(
                "GET",
                native_origin() + PREFIX + resource + query,
                headers={"x-api-key": native_key, "Accept-Encoding": "identity"},
            ) as response:
                response.raise_for_status()
                blob = bytearray()
                for chunk in response.iter_bytes(64 << 10):
                    rc.need(len(blob) + len(chunk) <= MAX_RESPONSE, "native observation too large")
                    blob.extend(chunk)
            envelope = rc.decode_json(blob)
            rc.need(type(envelope.get("code")) is int and envelope["code"] == 0, "invalid native envelope")
            data = projection(resource, envelope["data"], pool, page, query)
            rc.need(read_scopes(state).get(pool.model) == pool, "ownership changed")
        except (*DATA_ERRORS, httpx.HTTPError):
            return reply(503, "Native observation unavailable")
        return reply(200, "success", data)

    return app


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--probe", action="store_true")
    args = parser.parse_args()
    reader = secret(SELECTOR_ENV)
    state = APP_ROOT / "state"
    if args.probe:
        pools = read_scopes(state)
        if not pools:
            raise SystemExit(1)
        pool = next(iter(pools.values()))
        with httpx.Client(trust_env=False, timeout=6) as client:
            response = client.get(
                f"http://127.0.0.1:{LISTEN_PORT}{PREFIX}groups/{pool.group_id}", headers={"x-api-key": reader}
            )
            raise SystemExit(0 if response.status_code == 200 else 1)
    uvicorn.run(
        create_app(state, secret(NATIVE_ENV), reader),
        host="127.0.0.1",
        port=LISTEN_PORT,
        access_log=False,
        limit_concurrency=48,
        timeout_keep_alive=5,
    )


if __name__ == "__main__":
    main()
