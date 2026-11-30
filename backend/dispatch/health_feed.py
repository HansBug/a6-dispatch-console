"""Derive short-lived incident observations without sending probes or replaying user requests."""

from collections import deque
from datetime import timedelta
import json
import math

from dispatch.reconcile import LIMIT, as_object, ids, instant, need, stamp


def recent_attempts(cfg, since):
    """Read a fixed tail ending at the initial EOF. Logging order is completion order."""
    if not cfg.telemetry:
        return [], {"records": 0, "truncated": False}
    limit = cfg.seconds("health_log_max_bytes", 64 * 1024 * 1024)
    with cfg.telemetry.open("rb") as log:
        size = log.seek(0, 2)
        start = max(0, size - limit)
        if start:
            log.seek(start - 1)
            if log.read(1) != b"\n":
                log.readline(min(LIMIT, size - start))
        else:
            log.seek(0)
        content = log.read(max(0, size - log.tell()))
    # A writer may still be finishing the last line. The next poll will see it.
    lines = content.split(b"\n")[:-1]
    rows = []
    earliest = None
    for line in lines:
        if not line.strip():
            continue
        event = as_object(json.loads(line), "edge attempt")
        duration = event.get("duration_ms")
        need(
            type(duration) in (int, float)
            and math.isfinite(duration)
            and duration >= 0,
            "missing or invalid edge duration",
        )
        finished = instant(event.get("ts")) + timedelta(milliseconds=duration)
        earliest = finished if earliest is None else min(earliest, finished)
        if finished >= since:
            rows.append((finished, event))
    need(
        not start or (earliest is not None and earliest <= since),
        "edge tail does not cover health window: raise health_log_max_bytes or reduce window",
    )
    return rows, {"records": len(rows), "truncated": bool(start)}


def signal(event):
    outcome = event.get("outcome")
    code = event.get("http_status")
    if outcome == "success":
        return "ok"
    if outcome in ("transport_error", "upstream_abort", "response_failed"):
        return "fail"
    if outcome == "upstream_error" and (
        code in (408, 429) or type(code) is int and 500 <= code <= 599
    ):
        return "fail"
    return None


def hold_until(observations, horizon, threshold, hold, recover):
    burst = deque()
    until = None
    successes = 0
    for finished, value in sorted(observations):
        if until and finished >= until:
            until = None
            successes = 0
            burst.clear()
        if value == "ok":
            burst.clear()
            successes += 1
            if successes >= recover:
                until = None
            continue
        successes = 0
        burst.append(finished)
        while burst and burst[0] < finished - horizon:
            burst.popleft()
        if until or len(burst) >= threshold:
            until = finished + hold
    return until


def make_health(cfg, policy, raw_inventories, eligible, now):
    native_until = timedelta(seconds=cfg.seconds("health_ttl_seconds", 60))
    horizon = timedelta(seconds=cfg.seconds("health_failure_window_seconds", 120))
    hold = timedelta(seconds=cfg.seconds("health_hold_seconds", 120))
    threshold = cfg.seconds("health_failure_count", 3)
    recover = cfg.seconds("health_recovery_successes", 2)
    # A periodic reader of a cached inventory cannot give it a new lease on each tick.
    oldest = min(instant(doc["verified_at"]) for doc in raw_inventories.values())
    expires = min(min(now, oldest) + native_until, instant(policy["expires_at"]))
    need(expires > now, "health requires fresh native audit and unexpired policy")
    events, coverage = recent_attempts(cfg, now - horizon - hold)
    outcomes = {}
    duplicates = 0
    active_rows = {
        (model, row["supplier_id"]): row
        for model, plan in policy["models"].items()
        for row in plan["accounts"]
    }
    for finished, event in events:
        key = (event.get("model"), event.get("supplier_id"))
        row = active_rows.get(key)
        if not row or ids(row) != (
            event.get("supplier_id"),
            event.get("channel_id"),
            event.get("listing_id"),
        ):
            continue
        if (
            row["account_id"] != event.get("account_id")
            or row.get("token_id") != event.get("token_id")
            or finished > now + timedelta(seconds=5)
        ):
            continue
        result = signal(event)
        if not result:
            continue
        rid = event.get("request_id")
        need(isinstance(rid, str) and rid, "identified edge attempt lacks request_id")
        identified = outcomes.setdefault(key, {})
        if rid in identified:
            need(
                identified[rid] == (finished, result),
                "conflicting duplicate edge attempt",
            )
            duplicates += 1
        identified[rid] = (finished, result)
    models = {}
    for model, plan in policy["models"].items():
        down, reasons = [], {}
        for row in plan["accounts"]:
            sid = row["supplier_id"]
            native = eligible.get((model, sid))
            why = []
            if (
                native is None
                or ids(native) != ids(row)
                or native["account_id"] != row["account_id"]
                or native.get("token_id") != row.get("token_id")
            ):
                why.append("native_or_pin_unavailable")
            until = hold_until(
                outcomes.get((model, sid), {}).values(),
                horizon,
                threshold,
                hold,
                recover,
            )
            if until is not None and until > now:
                why.append("edge_hold_until " + stamp(until))
            if why:
                down.append(sid)
                reasons[str(sid)] = why
        models[model] = {"down": sorted(down), "reasons": reasons}
    return {
        "version": 1,
        "policy_revision": policy["revision"],
        "observed_at": stamp(min(now, oldest)),
        "expires_at": stamp(expires),
        "models": models,
        "edge_coverage": dict(
            coverage, duplicates=duplicates, attributed=sum(map(len, outcomes.values()))
        ),
    }
