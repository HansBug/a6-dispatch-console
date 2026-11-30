"""Validate a proposed canonical model against anonymous A6 public marketplace observations."""

import json
import time
from dataclasses import dataclass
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


@dataclass(frozen=True)
class Observation:
    row: dict
    asof: int
    basis: str


def tradeable(row):
    def state(name):
        value = row.get(name)
        return value.get("state") if isinstance(value, dict) else value

    return (
        type(row.get("listing_availability")) is int
        and row["listing_availability"] == 1
        and not row.get("is_seed")
        and not row.get("supplier_channel_disabled")
        and not row.get("user_channel_disabled")
        and state("cooldown_status") not in ("cooling", "open", "disabled")
        and state("circuit_status") not in ("open", "cooling", "blocked", "half_open")
    )


def protocol_rank(row):
    # The documented tie-break applies only within the same availability tier.
    return (not tradeable(row), PROTOCOLS.index(row["test_endpoint"]), row["listing_id"])


def recheck_listings(model, protocol, locators, read, deadline):
    # A stale row identifies a channel to query. Only the scoped, current response
    # can confirm its protocol and whether that listing is actually available.
    by_protocol = {
        p: sorted((r for r in locators if r["test_endpoint"] == p), key=protocol_rank)[:2] for p in PROTOCOLS
    }
    confirmed = []
    for attempt in range(2):
        for group in by_protocol.values():
            if time.monotonic() > deadline:
                return confirmed
            if attempt >= len(group):
                continue
            locator = group[attempt]
            sid, cid, lid = (locator[k] for k in ("supplier_id", "channel_id", "listing_id"))
            scoped = read(model, 1, SIZE, supplier=sid, channel=cid)
            _, asof, items, fresh = checked_page(scoped, model, 1, sid, cid)
            if not fresh:
                continue
            for row in items:
                if (
                    (row["supplier_id"], row["channel_id"], row["listing_id"]) == (sid, cid, lid)
                    and row.get("model_name") == model
                    and row.get("test_endpoint") in PROTOCOLS
                    and (protocol is None or row["test_endpoint"] == protocol)
                ):
                    confirmed.append(Observation(row, asof, "exact_listing"))
                    if protocol is not None:
                        return confirmed
    return confirmed


def verify(model, protocol, read):
    model_id(model)
    if protocol is not None and protocol not in PROTOCOLS:
        raise DomainError(422, "invalid_protocol", "协议须为 responses、chat 或 messages")
    try:
        return verify_market(model, protocol, read)
    except DomainError:
        raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError, error.URLError):
        raise unavailable() from None


def verify_market(model, protocol, read):
    page, total, exact = 1, None, 0
    seen = set()
    first_stamp = None
    saw_stale = False
    locators = []
    observations = []
    deadline = time.monotonic() + 16
    while page == 1 or (page - 1) * SIZE < total:
        if time.monotonic() > deadline:
            raise unavailable()
        count, asof, rows, fresh = checked_page(read(model, page, SIZE), model, page)
        if total not in (None, count) or seen.intersection(r["listing_id"] for r in rows):
            raise unavailable()
        seen.update(r["listing_id"] for r in rows)
        exact_rows = [r for r in rows if r.get("model_name") == model]
        exact += len(exact_rows)
        matches = [
            r
            for r in exact_rows
            if r.get("test_endpoint") in PROTOCOLS and (protocol is None or r["test_endpoint"] == protocol)
        ]
        if fresh:
            if first_stamp is None:
                first_stamp = asof
            elif abs(asof - first_stamp) > 120:
                raise unavailable()
            if protocol and matches:
                return evidence(model, protocol, matches, asof, "public_search")
            observations.extend(Observation(row, asof, "public_search") for row in matches)
        else:
            saw_stale = True
            if protocol is not None and matches:
                confirmed = recheck_listings(model, protocol, matches, read, deadline)
                if confirmed:
                    witness = confirmed[0]
                    return evidence(model, protocol, [witness.row], witness.asof, witness.basis)
            else:
                locators.extend(matches)
        total = count
        page += 1

    # A verified, tradable Responses listing already wins every tie. A lower-priority
    # stale location need not be reachable to confirm this registration.
    best_confirmed = any(
        obs.row["test_endpoint"] == PROTOCOLS[0] and tradeable(obs.row) for obs in observations
    )
    if locators and not best_confirmed:
        observations.extend(recheck_listings(model, protocol, locators, read, deadline))
    if observations:
        winner = min(observations, key=lambda obs: protocol_rank(obs.row))
        selected = winner.row["test_endpoint"]
        if protocol is None and locators and not tradeable(winner.row):
            confirmed = {obs.row["listing_id"] for obs in observations}
            if any(row["listing_id"] not in confirmed for row in locators):
                raise unavailable()
        matches = [winner.row]
        if winner.basis == "public_search":
            matches = sorted(
                (
                    obs.row
                    for obs in observations
                    if obs.basis == "public_search" and obs.row["test_endpoint"] == selected
                ),
                key=protocol_rank,
            )
        return evidence(model, selected, matches, winner.asof, winner.basis)
    if saw_stale:
        raise unavailable()
    if exact:
        message = (
            "A6 精确型号挂牌没有可核验的 Responses、Chat 或 Messages 协议"
            if protocol is None
            else "A6 新鲜精确型号挂牌中没有该实测协议"
        )
        raise DomainError(422, "protocol_not_listed", message)
    raise DomainError(422, "model_not_listed", "A6 新鲜挂牌中没有该精确模型 ID")
