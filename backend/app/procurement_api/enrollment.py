"""Public projections for market targets and verified per-listing preparation receipts."""
from datetime import datetime, timedelta

_ID = ("supplier_id", "channel_id", "listing_id")
_REASONS = frozenset({
    "enrollment_pending", "issuance_unconfirmed", "preparation_timeout", "incumbent_binding",
    "provider_unavailable", "binding_unverified", "price_changed", "native_member_unavailable",
    "native_unavailable", "superseded", "stale_plan", "plan_unavailable", "incompatible_gateway",
    "ownership_conflict",
})
_PRIVATE = frozenset({
    "account_id", "token_id", "token", "access_token", "refresh_token", "api_key", "key", "secret",
    "password", "authorization", "headers", "cookie", "credentials", "request_id", "upstream_request_id",
    "receipt_id", "raw", "request_body", "response_body", "provider_body",
})
_SECTIONS = ("market_target", "executable", "enrollment_targets", "binding_rechecks", "recovery")


def _public(value):
    if isinstance(value, dict):
        return {k: _public(v) for k, v in value.items() if isinstance(k, str) and k.lower() not in _PRIVATE}
    if isinstance(value, list):
        return [_public(v) for v in value]
    return value


def public_sections(document):
    if not isinstance(document, dict):
        return document
    return {**document, **{key: _public(document[key]) for key in _SECTIONS if key in document}}


def identities(document):
    result = set()
    for key in ("enrollment_targets", "binding_rechecks"):
        rows = document.get(key, [])
        if isinstance(rows, list):
            result.update(identity(row) for row in rows if identity(row) is not None)
    return result


def identity(row):
    if not isinstance(row, dict):
        return None
    ids = tuple(row.get(k) for k in _ID)
    return ids if all(type(i) is int and 0 < i <= 9_007_199_254_740_991 for i in ids) else None


def receipts(document, reported, now):
    targets = identities(document)
    result, seen = {}, set()
    for row in reported if isinstance(reported, list) else ():
        key = identity(row)
        if key is None or key not in targets:
            continue
        if key in seen:
            result.pop(key, None)
            continue
        seen.add(key)
        checked, state = row.get("checked_at"), row.get("state")
        if state not in ("pending", "ready") or not isinstance(checked, str) or len(checked) > 45:
            continue
        try:
            observed = datetime.fromisoformat(checked.replace("Z", "+00:00"))
            if observed.tzinfo is None or observed > now + timedelta(seconds=5):
                continue
        except (TypeError, ValueError, OverflowError):
            continue
        reason = row.get("reason")
        result[key] = {**dict(zip(_ID, key)), "state": state, "checked_at": checked,
                       "reason": reason if state == "pending" and isinstance(reason, str) and reason in _REASONS else None}
    return list(result.values()), any(key not in result or result[key]["state"] != "ready" for key in targets)
