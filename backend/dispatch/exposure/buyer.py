"""Prove one approved buyer listing, dedicated token, pin, and billable route."""

import secrets

from dispatch import a6_bind as bind
from dispatch import a6_provision as provision
from dispatch import native_pool as np
from dispatch.procurement import spot_a6
from .native import Pending, require


def identity(row):
    return ":".join(str(row[k]) for k in np.IDENTITY)


def new_record(model, target):
    txid = secrets.token_hex(24)
    candidate = {k: target[k] for k in np.IDENTITY}
    item = spot_a6.new_item(model, candidate, "p" + txid[:10])
    return {"id": txid, "candidate": candidate, "model": model, "item": item}


def approved(api, target):
    try:
        live = spot_a6.listing_quote(api, target)
    except spot_a6.Condition as exc:
        raise Pending(
            "price_changed" if str(exc) == "price_terms_changed" else "binding_unverified"
        ) from None
    require(live == target["approved_quote"], "price_changed")


def reveal(api, tid):
    result = api.call("POST", provision.REVEAL, body={"ids": [tid]})
    keys = result.get("keys")
    require(isinstance(keys, dict) and set(keys) == {str(tid)}, "binding_unverified")
    return provision.full_key(keys[str(tid)])


def proof(api, owner, model, protocol, row, record, save, *, confirm=True):
    requirements = row.get("buyer_requirements") or {}
    badge = requirements.get("minimum_badge", row.get("minimum_badge", row.get("badge") or "bronze"))
    require(
        badge in spot_a6.BUYER_BADGES
        and requirements.get("authenticity_guaranteed", badge != "none") is (badge != "none"),
        "plan_unavailable",
    )
    target = {
        **record["candidate"],
        "model_name": model,
        "protocol": protocol,
        "name": record["item"]["name"],
        "token_id": record.get("token_id"),
        "minimum_badge": badge,
        "approved_quote": bind.price(row, nested=True),
        "exact_price": True,
    }
    if record.get("bound"):
        key = reveal(api, record["token_id"])
    else:
        approved(api, target)
        key = spot_a6.issue_token(api, owner, record, save)
        target["token_id"] = record["token_id"]
    try:
        if record.get("bound"):
            status = spot_a6.new_status(target)
            spot_a6.binding(api, owner, target, status, confirm=confirm)
        else:
            status = spot_a6.ensure_new_pin(api, owner, target, record["item"])
    except spot_a6.Condition as exc:
        price_reasons = {
            "pin_quote_mismatch",
            "price_terms_changed",
            "paused_price_changed",
            "price_policy_pending",
        }
        raise Pending("price_changed" if str(exc) in price_reasons else "binding_unverified") from None
    require(
        status["enabled"]
        and status["pinned"]
        and status["route_effective"]
        and status["price"] == target["approved_quote"],
        "price_changed",
    )
    return key, {"pin_verified_at": status["verified_at"], "minimum_badge": badge, **status["price"]}
