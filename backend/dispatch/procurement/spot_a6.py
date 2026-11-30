"""Spot-priced, model-only A6 buyer keys. Writes always address a single owned binding."""

import concurrent.futures
import time
from datetime import datetime, timezone

from dispatch import a6_bind as bind
from dispatch import a6_provision as provision

NOTICES = "/api/marketplace/price-notices"
BUYER_BADGES = {"none": 0, "certified": 1, "bronze": 2, "silver": 3, "gold": 4}
TOKEN_FIELDS = (
    "id",
    "name",
    "expired_time",
    "unlimited_quota",
    "model_limits_enabled",
    "model_limits",
    "allow_ips",
    "group",
    "cross_group_retry",
    "routing_enabled",
    "routing_preference",
    "routing_allow_fallback",
    "pricing_strategy",
    "pricing_custom_pct",
)
REMOTE_FAILURE = (bind.APIError, OSError, TimeoutError)


class Condition(bind.Blocked):
    """An observed, non-secret reason this particular route cannot serve."""


def require(value, reason):
    if not value:
        raise Condition(reason)


def now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def wallet(api, owner):
    out = {"wallet_units": None, "wallet_enabled": None, "quota_per_usd": None}
    try:
        account = api.call("GET", "/api/user/self")
        if (
            isinstance(account, dict)
            and str(account.get("id")) == str(owner)
            and type(account.get("quota")) is int
        ):
            out["wallet_units"] = account["quota"]
            status = account.get("status")
            if type(status) is int and status in (1, 2):
                out["wallet_enabled"] = status == 1
    except (bind.Blocked, OSError):
        pass
    try:
        status = api.call("GET", "/api/status")
        if isinstance(status, dict) and bind.positive_id(status.get("quota_per_unit")):
            out["quota_per_usd"] = status["quota_per_unit"]
    except (bind.Blocked, OSError):
        pass
    return out


def owned(docs, owner):
    plan, ids, ledger = docs["plan"], docs["tokens"], docs["ledger"]
    records = ledger["accounts"]
    targets = bind.load_targets(plan, ids)
    require(
        str(owner) == str(ledger["owner"])
        and set(ids) == set(records) == {str(t["supplier_id"]) for t in targets},
        "key_profile_mismatch",
    )
    for t in targets:
        record = records[str(t["supplier_id"])]
        require(
            record["token_id"] == t["token_id"] and isinstance(record.get("name"), str) and record["name"],
            "key_profile_mismatch",
        )
        t["name"] = record["name"]
    return targets


def token_row(api, owner, target):
    tid = target["token_id"]
    require(bind.positive_id(tid), "key_profile_mismatch")
    try:
        row = api.call("GET", f"/api/token/{tid}")
    except bind.APIError as exc:
        if exc.http_status == 404:
            raise Condition("token_disabled") from None
        raise
    require(
        isinstance(row, dict)
        and type(row.get("id")) is int
        and row["id"] == tid
        and (owner is None or str(row.get("user_id")) == str(owner))
        and ("name" not in target or row.get("name") == target["name"])
        and row.get("model_limits_enabled") is True
        and row.get("model_limits") == target["model_name"]
        and row.get("cross_group_retry") is False
        and row.get("expired_time") == -1
        and type(row.get("status")) is int
        and row["status"] in (1, 2, 3, 4)
        and type(row.get("used_quota")) is int
        and row["used_quota"] >= 0
        and type(row.get("remain_quota")) is int
        and type(row.get("unlimited_quota")) is bool
        and type(row.get("routing_allow_fallback")) is bool,
        "key_profile_mismatch",
    )
    return row


def exact_pin(api, target):
    # Query every model on this token. An accidentally duplicated model binding invalidates the key.
    pins = api.call("GET", bind.PINS, {"token_id": target["token_id"]})
    require(isinstance(pins, list) and all(isinstance(p, dict) for p in pins), "read_unavailable")
    same = [p for p in pins if p.get("token_id") == target["token_id"]]
    if not same:
        return None
    require(
        len(same) == 1
        and all(same[0].get(k) == target[k] for k in ("token_id", "model_name", "channel_id", "supplier_id")),
        "pin_identity_conflict",
    )
    pin = same[0]
    require(
        pin.get("fallback_to_smart_routing") is False and pin.get("fallback_effective") is False,
        "pin_fallback",
    )
    return pin


def resolved_route(api, target):
    """A6's token Routes view must actually resolve the model to this single channel and supplier."""
    routes = api.call("GET", f"/api/token/{target['token_id']}/routes", {"model": target["model_name"]})
    require(isinstance(routes, list) and all(isinstance(r, dict) for r in routes), "read_unavailable")
    same = [r for r in routes if r.get("model_name") == target["model_name"]]
    require(len(same) == 1, "pin_identity_conflict")
    r = same[0]
    require(
        r.get("route_type") == "pin"
        and r.get("route_status") in ("pin_here", "pin_elsewhere")
        and r.get("channel_id") == target["channel_id"]
        and r.get("channel_ids") == [target["channel_id"]]
        and r.get("supplier_ids") == [target["supplier_id"]],
        "pin_identity_conflict",
    )
    require(r.get("pin_lifecycle_status") == "active", "pin_ineffective")
    return r["route_status"]


def listing_quote(api, target):
    """The independently readable buyer quote; the payable dimensions must match the existing contract."""
    try:
        row = bind.read_market(api, target)
    except bind.APIError:
        raise
    except bind.Blocked as exc:
        if str(exc) in (
            "exact available supplier/channel/listing/model tuple missing or ambiguous",
            "selected channel is disabled",
        ):
            raise Condition("listing_unavailable") from None
        raise Condition("read_unavailable") from None
    required_badge = target.get("minimum_badge", "bronze")
    rank = (BUYER_BADGES.get(row.get("authenticity_guarantee_badge_key"), 1)
            if row.get("authenticity_guaranteed") is True else 0)
    def state(field):
        value = row.get(field)
        return value.get("state") if isinstance(value, dict) else value

    require(
        row.get("listing_availability") == 1
        and row.get("test_endpoint") == target.get("protocol", "responses")
        and not row.get("is_seed")
        and state("circuit_status") not in ("open", "cooling", "blocked", "half_open")
        and state("cooldown_status") not in ("cooling", "open", "disabled")
        and required_badge in BUYER_BADGES
        and rank >= BUYER_BADGES[required_badge],
        "listing_unavailable",
    )
    require({k for k in row if k.endswith("price_micros")} == set(bind.PRICE_FIELDS), "price_terms_changed")
    try:
        quote = bind.price(row)
    except bind.Blocked:
        raise Condition("price_terms_changed") from None
    expected = target.get("approved_quote", target)
    require(all(quote[k] == expected.get(k) for k in bind.TERMS), "price_terms_changed")
    if target.get("exact_price"):
        require(quote == expected, "price_terms_changed")
    return quote


def band(pin):
    return (
        pin.get("auto_accept_enabled") is True
        and pin.get("auto_accept_unit") == "percentage_bps"
        and type(pin.get("auto_accept_limit")) is int
        and pin["auto_accept_limit"] == bind.SPOT_BAND_BPS
    )


def check_prices(pin, quote):
    require(
        pin.get("confirmed_charge_type") == pin.get("current_charge_type") == quote["charge_type"],
        "price_terms_changed",
    )
    for key, actual in quote["price_micros"].items():
        base, current = pin.get("confirmed_" + key), pin.get("current_" + key)
        require(
            type(base) is int and base >= 0 and type(current) is int and current >= 0, "pin_quote_mismatch"
        )
        # The A6 pins view aliases its inactive per-request field to the output price for per-token contracts.
        if (
            key == "per_request_price_micros"
            and actual == base == 0
            and quote["charge_type"] == "per_token"
            and quote["pricing_unit"] == "per_1m_tokens"
            and current == quote["price_micros"]["output_price_micros"]
        ):
            continue
        require(actual == current, "pin_quote_mismatch")


def notice_price(details, quote):
    if not isinstance(details, dict) or details.get("charge_type") != quote["charge_type"]:
        return None
    if any(k in details and details[k] != quote[k] for k in ("pricing_currency", "pricing_unit")):
        return None
    if {k for k in details if k.endswith("price_micros")} != set(bind.PRICE_FIELDS):
        return None
    rates = {k: details.get(k) for k in bind.PRICE_FIELDS}
    return rates if all(type(n) is int and n >= 0 for n in rates.values()) else None


def notice_relation(notices, target, quote):
    require(isinstance(notices, list) and all(isinstance(n, dict) for n in notices), "read_unavailable")
    matches = []
    ids = [n.get("notice_id") for n in notices]
    for n in notices:
        if (
            n.get("status") != "effective"
            or not bind.positive_id(n.get("notice_id"))
            or ids.count(n["notice_id"]) != 1
            or not bind.positive_id(n.get("max_event_id"))
            or any(k in n and n[k] != quote[k] for k in bind.TERMS)
            or any(n.get(k) != target[k] for k in ("supplier_id", "channel_id", "model_name", "listing_id"))
        ):
            continue
        before = notice_price(n.get("old_price"), quote)
        after = notice_price(n.get("new_price"), quote)
        if before is None or after != quote["price_micros"] or not any(after[k] > before[k] for k in after):
            continue
        relations = n.get("relations")
        if not isinstance(relations, list) or not all(isinstance(r, dict) for r in relations):
            continue
        pairs = [(r.get("relation_type"), r.get("relation_id")) for r in relations]
        for r in relations:
            rid = r.get("relation_id")
            if (
                r.get("state") == "open"
                and r.get("relation_type") == "pin"
                and r.get("token_id") == target["token_id"]
                and bind.positive_id(rid)
                and pairs.count(("pin", rid)) == 1
            ):
                matches.append((n["notice_id"], n["max_event_id"], rid))
    return matches[0] if len(matches) == 1 else None


def confirm_price(api, owner, target, pin, quote):
    """Only A6's single_relation accept operation can be sent for an exact, open owned pin."""
    require(pin.get("status") == "paused_price_changed" and band(pin), "paused_price_changed")
    match = notice_relation(api.call("GET", NOTICES), target, quote)
    if match is None:
        return
    # Repeat the price, relation, and pin lookup at the write boundary. A6 returns 409 on stale notices.
    token = token_row(api, owner, target)
    require(
        token["status"] == 1 and token["unlimited_quota"] is True,
        "key_profile_mismatch",
    )
    bind.no_pool(api, target)
    fresh = exact_pin(api, target)
    require(fresh is not None and fresh.get("created_at") == pin.get("created_at"), "pin_identity_conflict")
    if fresh.get("status") == "active":
        return
    require(fresh.get("status") == "paused_price_changed" and band(fresh), "paused_price_changed")
    current = listing_quote(api, target)
    check_prices(fresh, current)
    if current != quote or notice_relation(api.call("GET", NOTICES), target, current) != match:
        return
    notice, _, relation = match
    try:
        api.call(
            "POST",
            f"{NOTICES}/{notice}/accept",
            body={"scope": "single_relation", "relation_type": "pin", "relation_id": relation},
        )
    except REMOTE_FAILURE:
        # The caller checks the paid route immediately, including a write committed before a lost response.
        pass


def new_status(target):
    return {
        **bind.identity(target),
        "enabled": False,
        "token_status": None,
        "unlimited_quota": None,
        "used_units": None,
        "remaining_units": None,
        "pinned": False,
        "route_effective": False,
        "auto_accept": False,
        "auto_accept_bps": None,
        "token_default_fallback": None,
        "pin_fallback": None,
        "pin_fallback_effective": None,
        "resolved_route_status": None,
        "read_unavailable": False,
        "price": None,
        "reason": "read_unavailable",
    }


def binding(api, owner, target, status, *, confirm=False):
    token = token_row(api, owner, target)
    status.update(
        token_status=token["status"],
        unlimited_quota=token["unlimited_quota"],
        used_units=token["used_quota"],
        remaining_units=token["remain_quota"],
        token_default_fallback=token["routing_allow_fallback"],
    )
    require(token["status"] == 1, "token_exhausted" if token["status"] == 4 else "token_disabled")
    # The console derives actual fallback from the model-specific pin and route pool.
    require(token["unlimited_quota"] is True, "key_profile_mismatch")
    try:
        bind.no_pool(api, target)
    except bind.APIError:
        raise
    except bind.Blocked:
        raise Condition("pin_identity_conflict") from None
    pin = exact_pin(api, target)
    require(pin is not None, "pin_missing")
    status.update(
        pinned=True,
        route_effective=pin.get("route_effective") is True,
        auto_accept=band(pin),
        auto_accept_bps=pin.get("auto_accept_limit"),
        pin_fallback=pin["fallback_to_smart_routing"],
        pin_fallback_effective=pin["fallback_effective"],
    )
    require(band(pin), "price_policy_pending")
    if pin.get("status") not in ("active", "paused_price_changed"):
        raise Condition("pin_ineffective")
    quote = listing_quote(api, target)
    check_prices(pin, quote)
    status["price"] = quote
    if pin.get("status") == "paused_price_changed" and confirm:
        confirm_price(api, owner, target, pin, quote)
        # Confirmations and transport errors both require a complete fresh ownership/route/price read.
        return binding(api, owner, target, status, confirm=False)
    require(pin.get("status") != "paused_price_changed", "paused_price_changed")
    require(pin["status"] == "active" and status["route_effective"], "pin_ineffective")
    status["resolved_route_status"] = resolved_route(api, target)
    status.update(enabled=True, reason="ready", verified_at=now())
    return pin


def observe(api, docs, owner, *, confirm_notices=False):
    targets = owned(docs, owner)

    def inspect(target):
        status = new_status(target)
        try:
            binding(api, owner, target, status, confirm=confirm_notices)
        except Condition as exc:
            status.update(reason=str(exc), read_unavailable=str(exc) == "read_unavailable")
        except (bind.Blocked, OSError, ValueError, KeyError, TypeError):
            status.update(reason="read_unavailable", read_unavailable=True)
        return str(target["supplier_id"]), status

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as readers:
        accounts = dict(readers.map(inspect, targets))
    return {**wallet(api, owner), "observed_at": now(), "accounts": accounts}


def binding_proof(api, target):
    """Compatible with a6_bind.attest(): it additionally compares the current inference key to the native key."""
    status = new_status(target)
    owner = getattr(api, "headers", {}).get("New-Api-User")
    pin = binding(api, owner, target, status)
    public_pin = {k: pin[k] for k in bind.PIN_FIELDS if k in pin}
    return {
        **bind.identity(target),
        **status["price"],
        "pin": public_pin,
        "state": "ready",
        "verified_at": status["verified_at"],
    }


def set_band(api, target):
    pin = exact_pin(api, target)
    require(pin is not None, "pin_missing")
    if band(pin):
        return
    revision = pin.get("auto_accept_revision")
    require(type(revision) is int and revision >= 0, "price_policy_pending")
    path = f"{bind.PINS}/{target['token_id']}/auto-accept"
    try:
        api.call(
            "PUT",
            path,
            {"model": target["model_name"]},
            body={
                "enabled": True,
                "unit": "percentage_bps",
                "limit": bind.SPOT_BAND_BPS,
                "revision": revision,
            },
        )
    except REMOTE_FAILURE:
        pass
    observed = exact_pin(api, target)
    require(
        observed and observed.get("created_at") == pin.get("created_at") and band(observed),
        "price_policy_pending",
    )


def set_unlimited(api, owner, target):
    row = token_row(api, owner, target)
    require(row["status"] in (1, 4), "token_disabled")
    if row["unlimited_quota"] is False:
        require(all(k in row for k in TOKEN_FIELDS), "key_profile_mismatch")
        body = {k: row[k] for k in TOKEN_FIELDS}
        body.update(unlimited_quota=True, remain_quota=0)
        try:
            api.call("PUT", "/api/token/", body=body)
        except REMOTE_FAILURE:
            pass
        after = token_row(api, owner, target)
        require(
            all(after[k] == body[k] for k in TOKEN_FIELDS)
            and all(after.get(k) == row.get(k) for k in ("platform_manage", "created_time")),
            "key_profile_mismatch",
        )
        row = after
    if row["status"] == 4:
        # The provider's status-only operation leaves all balance and profile fields alone.
        try:
            api.call(
                "PUT", "/api/token/", {"status_only": "true"}, body={"id": target["token_id"], "status": 1}
            )
        except REMOTE_FAILURE:
            pass
        row = token_row(api, owner, target)
    require(
        row["status"] == 1 and row["unlimited_quota"] is True,
        "key_profile_mismatch",
    )


def new_item(model, candidate, namespace="sub2"):
    return provision.items_for(
        {"model": model, "accounts": [candidate]}, namespace, None, -1, pay_as_used=True
    )[0]


def issue_token(api, owner, tx, save):
    item = tx["item"]
    sid = item["supplier_id"]
    require(
        sid == tx["candidate"]["supplier_id"]
        and item["model_limits"] == tx["model"]
        and item["unlimited_quota"] is True
        and item["remain_quota"] == 0
        and item["model_limits_enabled"] is True
        and item["expired_time"] == -1
        and item["cross_group_retry"] is False
        and item["routing_allow_fallback"] is False,
        "key_profile_mismatch",
    )
    tid = tx.get("token_id")
    if tid is None:
        found = provision.search_names(api, [item])
        if found:
            require(tx.get("attempted_at") is not None, "dedicated token name already exists")
            tid = found[str(sid)]
        else:
            if tx.get("attempted_at") is None:
                tx["attempted_at"] = int(time.time())
                save()
            require(
                0 <= time.time() - tx["attempted_at"] < provision.RECEIPT_WINDOW,
                "A6 issuance receipt expired; reconcile the exact token name",
            )
            payload = {k: v for k, v in item.items() if k != "supplier_id"}
            receipt = api.call(
                "POST",
                provision.BATCH,
                body={"tokens": [payload]},
                extra_headers={"Idempotency-Key": tx["id"]},
            )
            require(
                isinstance(receipt, list)
                and len(receipt) == 1
                and isinstance(receipt[0], dict)
                and bind.positive_id(receipt[0].get("id")),
                "invalid A6 issuance receipt",
            )
            tid = receipt[0]["id"]
    target = {"token_id": tid, "model_name": tx["model"], "name": item["name"]}
    token = token_row(api, owner, target)
    require(
        token["status"] == 1
        and token["unlimited_quota"] is True
        and type(tx.get("attempted_at")) is int
        and tx["attempted_at"] - 3 <= token.get("created_time", 0) <= time.time() + 3,
        "key_profile_mismatch",
    )
    if tx.get("token_id") is None:
        require(token["used_quota"] == 0, "key_profile_mismatch")
        tx["token_id"] = tid
        save()
    set_unlimited(api, owner, target)
    keys = api.call("POST", provision.REVEAL, body={"ids": [tid]})
    require(
        isinstance(keys, dict) and isinstance(keys.get("keys"), dict) and set(keys["keys"]) == {str(tid)},
        "key_profile_mismatch",
    )
    return provision.full_key(keys["keys"][str(tid)])


def ensure_new_pin(api, owner, target, item):
    require(
        item["supplier_id"] == target["supplier_id"] and item["model_limits"] == target["model_name"],
        "key_profile_mismatch",
    )
    target = {**target, "name": item["name"]}
    row = token_row(api, owner, target)
    require(
        row["status"] == 1 and row["unlimited_quota"] is True,
        "key_profile_mismatch",
    )
    bind.no_pool(api, target)
    listing_quote(api, target)
    if exact_pin(api, target) is None:
        try:
            api.call("POST", bind.PIN, body=bind.pin_body(target, pay_as_used=True))
        except REMOTE_FAILURE:
            pass
    set_band(api, target)
    status = new_status(target)
    binding(api, owner, target, status, confirm=True)
    return status
