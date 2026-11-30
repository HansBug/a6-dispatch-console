"""Validate a proposed canonical model against anonymous A6 public marketplace observations."""

import json
import time
from datetime import datetime, timezone
from urllib import error, parse, request

from dispatch.dispatch_config import MARKET_ORIGIN, is_public_model_id
from .display_config import configured_origin

SEARCH = MARKET_ORIGIN + "/api/marketplace/public/channels/search"
PROTOCOLS = ("responses", "chat", "messages")
SIZE, MAX_ROWS = 100, 1500


class DomainError(ValueError):
    def __init__(self, status_code, code, message):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def stamp(value):
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def positive(value):
    return type(value) is int and 0 < value <= 9_007_199_254_740_991


def model_id(value):
    if not is_public_model_id(value):
        raise DomainError(422, "invalid_model", "模型 ID 只能包含 ASCII 字母、数字、点、连字符和下划线")
    return value


def market_page(model, page, size, *, supplier=None, channel=None):
    if configured_origin(MARKET_ORIGIN) is None:
        raise DomainError(503, "market_unavailable", "尚未配置 A6 公开市场来源")
    params = {
        "model": model,
        "page": page,
        "page_size": size,
        "sort": "default",
        "route_status": "all",
        "exclude_unavailable": "false",
        "include_seed": "true",
    }
    if supplier is not None:
        params.update(supplier_id=supplier, channel_id=channel)
    url = SEARCH + "?" + parse.urlencode(params)
    req = request.Request(url, headers={"Accept": "application/json", "Cache-Control": "no-cache"})
    opener = request.build_opener(request.ProxyHandler({}), NoRedirect())
    with opener.open(req, timeout=5) as response:
        data = response.read((16 << 20) + 1)
    if len(data) > 16 << 20:
        raise ValueError("oversized page")
    envelope = json.loads(data)
    if envelope.get("success") is not True or not isinstance(envelope.get("data"), dict):
        raise ValueError("unexpected public response")
    return envelope["data"]


def unavailable():
    return DomainError(503, "market_unavailable", "A6 暂时无法提供可核验的新鲜市场快照")


def checked_page(data, model, page, supplier=0, channel=0):
    count, asof, rows, query = (data.get(k) for k in ("total", "snapshot_generated_at", "items", "query"))
    expected = {
        "model": model,
        "page": page,
        "page_size": SIZE,
        "route_status": "all",
        "exclude_unavailable": False,
        "include_seed": True,
        "supplier_id": supplier,
        "channel_id": channel,
    }
    if (
        not isinstance(query, dict)
        or any(type(query.get(k)) is not type(v) or query[k] != v for k, v in expected.items())
        or type(count) is not int
        or not 0 <= count <= MAX_ROWS
        or not isinstance(rows, list)
        or len(rows) != min(SIZE, max(0, count - (page - 1) * SIZE))
    ):
        raise unavailable()
    if any(
        not isinstance(r, dict)
        or not all(positive(r.get(k)) for k in ("supplier_id", "channel_id", "listing_id"))
        for r in rows
    ) or len({r["listing_id"] for r in rows}) != len(rows):
        raise unavailable()
    fresh = data.get("stale", False) is False and type(asof) is int and -5 <= time.time() - asof <= 600
    return count, asof, rows, fresh


def evidence(model, protocol, matches, asof, basis):
    row = matches[0]
    witness = {k: row[k] for k in ("supplier_id", "channel_id", "listing_id")}
    params = {"model": model}
    if basis == "exact_listing":
        params.update(supplier_id=witness["supplier_id"], channel_id=witness["channel_id"])
    proof = {
        "verified": True,
        "model": model,
        "protocol": protocol,
        "basis": basis,
        "observed_at": stamp(datetime.fromtimestamp(asof, timezone.utc)),
        "checked_at": stamp(datetime.now(timezone.utc)),
        "source_url": SEARCH + "?" + parse.urlencode(params),
        "verified_listings": len(matches),
        "witness": witness,
    }
    brands = {
        r["brand"].strip()
        for r in matches
        if isinstance(r.get("brand"), str)
        and 0 < len(r["brand"].strip()) <= 80
        and r["brand"].strip().isprintable()
    }
    if len(brands) == 1:
        proof["market_brand"] = brands.pop()
        proof["vendor"] = {"openai": "openai", "anthropic": "anthropic"}.get(
            proof["market_brand"].casefold(), "other"
        )
    return proof


def targeted_witness(model, protocol, candidates, read, deadline):
    # Stale full-market rows provide lookup IDs only. Every field in the proof
    # is taken from a separate, current, supplier-and-channel-scoped A6 query.
    for row in candidates[:2]:
        if time.monotonic() > deadline:
            break
        sid, cid, lid = (row[k] for k in ("supplier_id", "channel_id", "listing_id"))
        scoped = read(model, 1, SIZE, supplier=sid, channel=cid)
        _, asof, items, fresh = checked_page(scoped, model, 1, sid, cid)
        hits = [
            r
            for r in items
            if (r["supplier_id"], r["channel_id"], r["listing_id"]) == (sid, cid, lid)
            and r.get("model_name") == model
            and r.get("test_endpoint") == protocol
        ]
        if fresh and len(hits) == 1:
            return evidence(model, protocol, hits, asof, "exact_listing")
    raise unavailable()


def verify(model, protocol, read):
    model_id(model)
    if protocol is not None and protocol not in PROTOCOLS:
        raise DomainError(422, "invalid_protocol", "协议须为 responses、chat 或 messages")
    page, total, exact = 1, None, 0
    seen = set()
    deadline = time.monotonic() + 16
    first_stamp = None
    while page == 1 or (page - 1) * SIZE < total:
        if time.monotonic() > deadline:
            raise unavailable()
        try:
            count, asof, rows, fresh = checked_page(read(model, page, SIZE), model, page)
            if total not in (None, count) or seen.intersection(r["listing_id"] for r in rows):
                raise unavailable()
            seen.update(r["listing_id"] for r in rows)
            exact_rows = [r for r in rows if r.get("model_name") == model]
            exact += len(exact_rows)
            observed = {r.get('test_endpoint') for r in exact_rows if isinstance(r.get('test_endpoint'), str)}
            selected = protocol or next((p for p in PROTOCOLS if p in observed), None)
            matches = [r for r in exact_rows if selected and r.get('test_endpoint') == selected]
            if not fresh:
                return targeted_witness(model, selected, matches, read, deadline)
            if first_stamp is not None and abs(asof - first_stamp) > 120:
                raise unavailable()
            if matches:
                return evidence(model, selected, matches, asof, "public_search")
            first_stamp = asof if first_stamp is None else first_stamp
            total = count
            page += 1
        except DomainError:
            raise
        except (OSError, ValueError, KeyError, TypeError, AttributeError, error.URLError):
            raise unavailable() from None
    if exact:
        message = ('A6 精确型号挂牌没有可核验的 Responses、Chat 或 Messages 协议' if protocol is None
                   else 'A6 新鲜精确型号挂牌中没有该实测协议')
        raise DomainError(422, 'protocol_not_listed', message)
    raise DomainError(422, "model_not_listed", "A6 新鲜挂牌中没有该精确模型 ID")
