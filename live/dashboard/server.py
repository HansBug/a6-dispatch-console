#!/usr/bin/env python3
"""Loopback-only, read-only operator view for the configured A6 model pool."""

import argparse
import hmac
import http.client
import json
import math
import os
import re
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
import billing_join
import native_pool
import reconcile
from live.workspace_api.observer import observer_authorization

from dispatch_config import ACTIVE_MODEL as MODEL, GROUP_ID as GROUP, CHANNEL_ID as CHANNEL, origin


@dataclass(frozen=True)
class NativePool:
    model: str
    protocol: str
    group_id: int
    channel_id: int

    def __post_init__(self):
        native_pool.model_name(self.model)
        if self.protocol != "responses" or any(type(i) is not int or i <= 0 for i in (self.group_id, self.channel_id)):
            raise ValueError("invalid dedicated native pool")


PILOT = NativePool(MODEL, "responses", GROUP, CHANNEL)
BINDING = ("supplier_id", "channel_id", "listing_id", "account_id")
TERMINALS = ("completed", "failed", "incomplete", "cancelled", "canceled", "error", "response.error",
             "response.completed", "response.done", "response.failed", "response.incomplete", "response.cancelled", "response.canceled")
BROKER_ORIGIN = os.getenv("WORKSPACE_BROKER_URL", "http://127.0.0.1:" + os.getenv("A6_READ_BROKER_PORT", "8002"))
MAX_DOCUMENT = 1 << 20
MAX_LEDGER = 12 << 20
MAX_JOURNAL = 1 << 20
MAX_LINE = 512 << 10
MAX_RECORDS = 100_000
UTC = reconcile.UTC
DATA_ERRORS = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    AttributeError,
    ArithmeticError,
    RecursionError,
    http.client.HTTPException,
)
EXCLUSIONS = frozenset(
    (
        "unavailable_or_identity",
        "protocol_unverified",
        "cooldown_or_open",
        "not_provisioned",
        "badge_below_floor",
        "unsupported_price",
        "market_ttft_missing_or_slow",
        "last_success_stale",
        "thin_or_missing_window",
        "billing_attribution_conflict",
        "a6_funding_depleted",
        "a6_route_unavailable",
        "no_evidenced_capacity",
        "procurement_quiesce",
        "no_local_slo_evidence",
        "local_deadline_or_completion_below_floor",
    )
)
OUTCOMES = frozenset(
    (
        "success",
        "response_failed",
        "incomplete",
        "upstream_abort",
        "upstream_error",
        "transport_error",
        "client_abort",
    )
)
BILLING_STATUS = (
    frozenset(
        (
            "verified",
            "duplicate_edge",
            "edge_id_missing",
            "edge_id_conflict",
            "native_request_reused",
            "native_client_id_missing",
            "native_read_unavailable",
            "native_usage_missing",
            "native_usage_ambiguous",
            "native_account_unknown",
            "a6_request_id_missing",
            "binding_identity_missing",
            "token_binding_invalid",
            "token_binding_missing",
            "token_binding_conflict",
            "a6_read_unavailable",
            "a6_log_missing",
            "a6_token_unmatched",
            "a6_consumption_missing",
            "a6_error_only",
            "a6_ambiguous",
            "a6_settlement_unconfirmed",
            "channel_unknown",
            "fallback_unknown",
            "a6_request_reused",
        )
    )
    | billing_join.KNOWN_MISMATCH
)
SETTLED = ("incremental", "exported_detail")
STAGES = (
    "native_inventory",
    "a6_pins",
    "native_usage",
    "a6_billing",
    "native_ops",
    "telemetry",
    "a6_public_market",
    "buyer_prices",
    "market_bid_journal",
    "native_prepublication_audit",
    "health_inputs",
    "native_health_errors",
    "native_health_publication",
    "native_quota_publication",
    "procurement",
    "publish_policy",
    "native_publication",
)


def require(condition):
    if not condition:
        raise ValueError("invalid observation")


def integer(value, minimum=0):
    return value if type(value) is int and minimum <= value <= 2**53 - 1 else None


def number(value):
    if type(value) not in (int, float) or not 0 <= value <= 1e17 or not math.isfinite(value):
        return None
    return value


def money(value):
    if type(value) not in (int, float, str) or len(str(value)) > 40:
        return None
    try:
        d = Decimal(str(value))
        return d if d.is_finite() and 0 <= d <= 1e14 and d.as_tuple().exponent >= -24 else None
    except (ValueError, InvalidOperation):
        return None


def enum(value, choices, default=None):
    return value if isinstance(value, str) and value in choices else default


def instant(value):
    try:
        if type(value) is int:
            return datetime.fromtimestamp(value, UTC)
        return reconcile.instant(value)
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def stamp(value):
    if not isinstance(value, datetime):
        value = instant(value)
    return reconcile.stamp(value) if value is not None else None


def rev(value):
    return value if isinstance(value, str) and re.fullmatch("[0-9a-f]{16}", value) else None


def availability(status, as_of=None):
    return {"ok": status == "ok", "status": status, "as_of": stamp(as_of)}


def document(path):
    try:
        with path.open("rb") as f:
            raw = f.read(MAX_DOCUMENT + 1)
        require(len(raw) <= MAX_DOCUMENT)
        data = reconcile.decode_json(raw)
        require(isinstance(data, dict))
        return data
    except DATA_ERRORS:
        return {}


def journal(path, limit):
    """Read only a bounded tail of complete JSON lines and report any incompleteness."""
    try:
        with path.open("rb") as f:
            size = f.seek(0, 2)
            offset = max(0, size - limit)
            f.seek(max(0, offset - 1))
            buf = f.read(limit + 1)
        if offset:
            _, _, buf = buf.partition(b"\n")
        lines = buf.split(b"\n")
        fragment = lines.pop()
        partial = bool(offset or fragment)
        if len(lines) > MAX_RECORDS:
            lines, partial = lines[-MAX_RECORDS:], True
        rows = []
        for line in lines:
            if not line:
                continue
            try:
                require(len(line) <= MAX_LINE)
                obj = reconcile.decode_json(line)
                require(isinstance(obj, dict))
                rows.append(obj)
            except DATA_ERRORS:
                partial = True
        return rows, "partial" if partial else "ok"
    except FileNotFoundError:
        return [], "missing"
    except DATA_ERRORS:
        return [], "unavailable"


class Broker:
    """The only outbound host and three fixed read paths are the selector's read broker."""

    def __init__(self, address, key_file, pool=PILOT):
        self.pool = pool
        self.address = urlsplit(origin(address, loopback_only=True))
        require(self.address.scheme == "http")
        self.key_file = key_file
        self.lock = threading.Lock()
        self.cached = None
        self.until = 0

    def get(self, path, key):
        conn = http.client.HTTPConnection(self.address.hostname, self.address.port, timeout=3)
        try:
            conn.request(
                "GET", "/api/v1/admin/" + path, headers={"x-api-key": key, "Accept": "application/json"}
            )
            with conn.getresponse() as res:
                require(res.status == 200)
                raw = res.read(MAX_DOCUMENT + 1)
            require(len(raw) <= MAX_DOCUMENT)
            data = reconcile.decode_json(raw)
            require(type(data.get("code")) is int and data["code"] == 0 and isinstance(data["data"], dict))
            return data["data"]
        finally:
            conn.close()

    def sample(self):
        with self.key_file.open("rb") as f:
            raw = f.read(8193)
        require(len(raw) <= 8192)
        keys = [
            line.partition("=")[2]
            for line in raw.decode().splitlines()
            if line.startswith("SUB2API_ADMIN_KEY=")
        ]
        require(len(keys) == 1 and keys[0] and keys[0].isascii() and not any(c.isspace() for c in keys[0]))
        key = keys[0]
        channel = self.get(f"channels/{self.pool.channel_id}", key)
        group = self.get(f"groups/{self.pool.group_id}", key)
        items, total = [], None
        for page_no in range(1, 1000):
            page = self.get(f"accounts?group={self.pool.group_id}&page={page_no}&page_size=100", key)
            count = integer(page.get("total"), 1)
            require(count is not None and total in (None, count) and page.get("page") == page_no
                    and page.get("page_size") == 100 and isinstance(page.get("items"), list)
                    and len(page["items"]) == min(100, count - len(items)))
            total = count
            items.extend(page["items"])
            if len(items) == total:
                break
        require(len(items) == total)
        require(channel == self.get(f"channels/{self.pool.channel_id}", key))
        return channel, group, items

    def __call__(self):
        with self.lock:
            if time.monotonic() >= self.until:
                try:
                    self.cached = (*self.sample(), datetime.now(UTC))
                except DATA_ERRORS:
                    self.cached = None
                self.until = time.monotonic() + 4
            require(self.cached is not None)
            return self.cached


def inventory_scope(inv, pool=PILOT):
    require(
        inv.get("version") == 1
        and inv.get("model") == pool.model
        and inv.get("protocol") == pool.protocol
        and inv.get("group_id") == pool.group_id
    )
    rows = inv["accounts"]
    require(isinstance(rows, list) and bool(rows))
    scope = {}
    for row in rows:
        require(all(integer(row.get(f), 1) is not None for f in BINDING))
        aid = row["account_id"]
        require(aid not in scope and row.get("model", pool.model) == pool.model)
        scope[aid] = {k: row[k] for k in BINDING}
        scope[aid]["model"] = pool.model
        if "alias" in row:  # A pre-migration inventory can still describe retained receipts.
            scope[aid]["alias"] = row["alias"]
    require(len({r["supplier_id"] for r in scope.values()}) == len(rows))
    return scope


def native_snapshot(read, inventory, now, pool=PILOT):
    try:
        raw = read()
    except DATA_ERRORS:
        return inventory, None, None, availability("unavailable")
    try:
        channel, group, members = raw[:3]
        at = raw[3] if len(raw) == 4 else now
        require(
            channel.get("id") == pool.channel_id
            and channel.get("group_ids") == [pool.group_id]
            and group.get("id") == pool.group_id
            and channel.get("status") == "active"
            and channel.get("billing_model_source") == "upstream"
            and channel.get("restrict_models") is False
        )
        native_pool.check_group(group, [channel], pool.model)
        marker = channel_marker(channel, pool=pool)
        ids = marker["account_ids"]
        require(isinstance(ids, list) and ids and all(integer(a, 1) is not None for a in ids)
                and len(set(ids)) == len(ids))
        committed = set(ids)
        require(isinstance(members, list))
        if marker.get("continuity_first") is True:
            bindings = [dict(marker["members"][str(aid)], account_id=aid) for aid in ids]
            live = inventory_scope(dict(version=1, model=pool.model, protocol=pool.protocol,
                                        group_id=pool.group_id, accounts=bindings), pool)
            counts = {}
            rows = {}
            for row in members:
                aid = integer(row.get("id"), 1)
                if aid not in live:
                    continue
                counts[aid] = counts.get(aid, 0) + 1
                try:
                    require(row.get("group_ids") == [pool.group_id] and integer(row.get("concurrency")) is not None)
                    inspected = native_pool.inspect_account(row, pool.model, now)
                    require(all(inspected[k] == live[aid][k] for k in BINDING))
                    rows[aid] = row
                except DATA_ERRORS:
                    continue
            rows = {aid: row for aid, row in rows.items() if counts[aid] == 1}
            metrics = {aid: native_metrics(rows.get(aid), pool, now) for aid in live}
            return live, (channel, group, list(rows.values())), metrics, availability("ok", at)
        require(all(row.get("group_ids") == [pool.group_id] for row in members))
        # Unlisted canonical accounts may be staged before the single Channel commit.
        all_inspected = [native_pool.inspect_account(r, pool.model, now) for r in members]
        require(len({r["account_id"] for r in all_inspected}) == len(all_inspected))
        for raw in members:
            require(integer(raw.get("concurrency")) is not None)
            if raw["id"] not in committed:
                require(raw["extra"].get("a6_dispatch_pending") is True)
                pending = raw["extra"]["a6_dispatch"]
                share = dispatch_share(pending, pool=pool)
                if pending.get("state") == "managed_pending":
                    require(not pending.get("revision") and share == 0)
                else:
                    require(rev(pending.get("revision")) and (pending.get("state") == "selected"
                            or pending.get("state") in ("draining", "excluded", "halted") and share == 0))
        inspected = [r for r in all_inspected if r["account_id"] in committed]
        members = [r for r in members if r["id"] in committed]
        live = inventory_scope(
            {"version": 1, "model": pool.model, "protocol": pool.protocol, "group_id": pool.group_id, "accounts": inspected}, pool=pool
        )
        require(set(live) == committed)
        require(all(all(live[aid][k] == inventory[aid][k] for k in BINDING) for aid in live.keys() & inventory.keys()))
        rows = {row["id"]: row for row in members}
        metrics = {aid: native_metrics(row, pool, now) for aid, row in rows.items()}
        return live, (channel, group, members), metrics, availability("ok", at)
    except DATA_ERRORS:
        return inventory, None, None, availability("scope_mismatch")


def native_metrics(row, pool, now):
    row = row or {}
    return dict(concurrency=integer(row.get("concurrency")), busy=integer(row.get("current_concurrency")),
                priority=integer(row.get("priority"), -1_000_000), schedulable=native_pool.available_now(row, pool.model, now))


def percent(value):
    require(number(value) is not None and value <= 1)
    return round(float(value) * 100, 10)


def weights(raw, sellers):
    require(isinstance(raw, dict) and set(raw) <= sellers)
    return {s: percent(w) for s, w in raw.items()}


def failovers(raw, sellers, nested):
    require(isinstance(raw, dict) and set(raw) <= sellers)
    return {s: weights(item["weights"] if nested else item, sellers) for s, item in raw.items()}


def channel_marker(channel, pool=PILOT):
    config = channel["features_config"]["a6_dispatch"]
    require(type(config.get("version")) is int and config["version"] == 1 and set(config["models"]) == {pool.model})
    marker = config["models"][pool.model]
    require(integer(marker.get("group_id"), 1) == pool.group_id)
    return marker


def dispatch_share(item, pool=PILOT):
    share = number(item.get("share"))
    require(item.get("model") == pool.model and isinstance(item.get("domain"), str) and item["domain"]
            and share is not None and share <= 1 and item.get("role") == ("primary" if share else "standby"))
    return share


def suppression_deadline(account, bound, now, pool=PILOT):
    extra = account["extra"]
    if extra.get("a6_dispatch_health") is None:
        return None
    marker = extra["a6_dispatch_health"]
    until = instant(marker["until"])
    require(until is not None)
    if until <= now:
        return None
    require(type(marker.get("version")) is int and marker["version"] == 1 and marker.get("model") == pool.model)
    require(all(integer(marker.get(k), 1) == bound[k] for k in BINDING[:3]))
    return until


def matches_commit(account, marker, item, pool):
    extra = account["extra"]
    candidate = extra["a6_dispatch"]
    dispatch_share(candidate, pool=pool)
    if candidate.get("revision") != marker["revision"]:
        candidate = extra["a6_dispatch_previous"]
        dispatch_share(candidate, pool=pool)
    fields = ("share", "role", "state", "domain")
    return candidate.get("revision") == marker["revision"] and all(candidate.get(k) == item[k] for k in fields) and (
        marker.get("continuity_first") is not True or candidate.get("capacity_per_hour", 0) == item.get("capacity_per_hour", 0))


def surviving_target(selected, down, demand):
    """Project the native first-assignment probabilities at its attainable hourly demand."""
    live = {str(r["supplier_id"]): r for r in selected if str(r["supplier_id"]) not in down}
    rate = min(demand, sum(r["capacity_per_hour"] for r in live.values()))
    if not rate:
        return None, "none"
    primary = {s: r["share"] for s, r in live.items() if r["share"] > 0}
    reserve = {s: r["capacity_per_hour"] for s, r in live.items() if r["share"] == 0}
    assigned, remaining = {}, rate
    active = dict(primary)
    while active and remaining > 0:
        total = sum(active.values())
        saturated = [s for s, w in active.items() if remaining * w / total >= live[s]["capacity_per_hour"]]
        if not saturated:
            assigned.update({s: remaining * w / total for s, w in active.items()})
            remaining = 0
            break
        for sid in saturated:
            assigned[sid] = live[sid]["capacity_per_hour"]
            remaining -= assigned[sid]
            del active[sid]
    if remaining > 0 and reserve:
        total = sum(reserve.values())
        assigned.update({s: remaining * cap / total for s, cap in reserve.items()})
    clipped = any(abs(assigned.get(s, 0) / rate - w / sum(primary.values())) > 1e-8 for s, w in primary.items())
    return assigned, "standby_capacity" if not primary else "capacity_redistribution" if clipped else "surviving_primary"


def valid_native_vector(vector, domains, cap, lost=None):
    require(isinstance(vector, dict) and number(cap) is not None and 0 < cap <= 1)
    totals = {}
    for sid, share in vector.items():
        require(sid in domains and number(share) is not None and share <= 1)
        domain = domains[sid]
        require(domain != lost or share == 0)
        totals[domain] = totals.get(domain, 0) + share
    total = sum(totals.values())
    require(abs(total - 1) <= 1e-6 and max(totals.values()) / total <= cap + 1e-8)


def usable_contingencies(plan, domains):
    """The picker discards an unusable case for a failed domain and redistributes locally."""
    require(isinstance(plan["failovers"], dict))
    cases, first, invalid = {}, {}, set()
    for sid, case in plan["failovers"].items():
        if sid not in domains:
            continue
        domain = domains[sid]
        try:
            require(isinstance(case, dict) and case.get("domain") == domain)
            valid_native_vector(case["weights"], domains, case["merchant_cap"], domain)
            vector = {s: w for s, w in case["weights"].items() if w}
            previous = first.setdefault(domain, vector)
            require(previous.keys() == vector.keys() and all(abs(w - previous[s]) <= 1e-8 for s, w in vector.items()))
            cases[sid] = dict(domain=domain, weights=vector, merchant_cap=case["merchant_cap"],
                              usable_forecast_per_hour=number(case.get("usable_forecast_per_hour")))
        except DATA_ERRORS:
            invalid.add(domain)
    return {s: case for s, case in cases.items() if case["domain"] not in invalid}


def committed_allocation(marker, members, scope, now, pool=PILOT):
    assignments = marker["members"]
    require(isinstance(assignments, dict) and set(assignments) == {str(aid) for aid in scope})
    feasible = marker["feasible"]
    selected, drains, domains, down, until = [], [], {}, set(), []
    continuous = marker.get("continuity_first") is True
    actual = {a["id"]: a for a in members}
    for aid, bound in scope.items():
        account = actual.get(aid)
        sid = str(bound["supplier_id"])
        item = assignments[str(aid)]
        require(all(integer(item.get(k), 1) == bound[k] for k in BINDING[:3]))
        require(number(item.get("share")) is not None and item["share"] <= 1
                and isinstance(item.get("domain"), str) and item["domain"]
                and item.get("role") == ("primary" if item["share"] else "standby"))
        if not continuous:
            require(matches_commit(account, marker, item, pool))
        if continuous and item["state"] == "draining":
            require(item["role"] == "standby" and item["share"] == 0 and item.get("capacity_per_hour", 0) == 0)
            drains.append(bound)
            continue
        if item["state"] == ("excluded" if feasible else "halted"):
            require(item["role"] == "standby" and item["share"] == 0)
            require(not continuous or item.get("capacity_per_hour", 0) == 0)
            continue
        require(feasible and item["state"] == "selected")
        selected.append({**bound, **{k: item[k] for k in ("share", "role", "domain")}})
        if continuous:
            capacity = number(item.get("capacity_per_hour"))
            require(capacity)
            selected[-1]["capacity_per_hour"] = capacity
        domains[sid] = item["domain"]
        try:
            if continuous:
                require(account and matches_commit(account, marker, item, pool))
            deadline = suppression_deadline(account, bound, now, pool=pool)
            schedulable = native_pool.available_now(account, pool.model, now)
        except DATA_ERRORS:
            if not continuous:
                raise
            down.add(sid)
            continue
        if deadline:
            until.append(deadline)
        if deadline or not schedulable:
            down.add(sid)
    if not feasible:
        return None, {}, [], None, "none"
    plan = {"model": pool.model, "protocol": pool.protocol, "accounts": selected,
                "merchant_cap": marker["merchant_cap"], "failovers": marker["failovers"]}
    if continuous:
        plan.update(continuity_first=True, continuity_state=enum(marker.get("continuity_state"), ("protected", "degraded")),
                    normal_merchant_cap=number(marker.get("normal_merchant_cap")), draining_accounts=drains,
                    usable_forecast_per_hour=number(marker.get("usable_forecast_per_hour")),
                    requested_forecast_per_hour=number(marker.get("requested_forecast_per_hour")))
        require(plan["continuity_state"] and plan["normal_merchant_cap"] and plan["usable_forecast_per_hour"] and
                plan["normal_merchant_cap"] <= marker["merchant_cap"])
    allowed = {(pool.model, bound["supplier_id"]): bound for bound in scope.values()}
    if continuous:
        valid_native_vector({str(row["supplier_id"]): row["share"] for row in selected}, domains, plan["merchant_cap"])
        checked = {**plan, "failovers": usable_contingencies(plan, domains)}
    else:
        checked = reconcile.validate_plan(plan, allowed, expected_protocol=pool.protocol)
    scenarios = checked["failovers"]
    require(all(case["domain"] == marker["failovers"][sid]["domain"] for sid, case in scenarios.items()))
    marked = marker.get("down") or []
    require(isinstance(marked, list) and all(integer(s, 1) is not None and (continuous or str(s) in domains) for s in marked))
    down.update(str(s) for s in marked if str(s) in domains)
    failed_domains = {domains[sid] for sid in down}
    base = {str(row["supplier_id"]): row["share"] for row in checked["accounts"]}
    by_domain = {}
    for sid, backup in scenarios.items():
        if base[sid]:
            previous = by_domain.setdefault(domains[sid], backup["weights"])
            require(previous == backup["weights"])
    for vector, cap in [(base, checked["merchant_cap"]), *(
            (v["weights"], v.get("merchant_cap", checked["merchant_cap"])) for v in scenarios.values())]:
        totals = {}
        for sid, share in vector.items():
            totals[domains[sid]] = totals.get(domains[sid], 0) + share
        require(max(totals.values())/sum(vector.values()) <= cap + 1e-8)
    deadline = min(until, default=None)
    if continuous:
        if not any(base[s] for s in down):
            return checked, base, sorted(down), deadline, "normal"
        if len(failed_domains) == 1:
            domain = next(iter(failed_domains))
            case = next((case["weights"] for case in scenarios.values() if case["domain"] == domain), None)
            if case and not any(case.get(s, 0) for s in down):
                return checked, case, sorted(down), deadline, "outage_plan"
        effective, basis = surviving_target(selected, down, checked["usable_forecast_per_hour"])
        return checked, effective, sorted(down), deadline, basis
    down = sorted(s for s in domains if domains[s] in failed_domains)
    if len(failed_domains) > 1:
        return checked, None, down, deadline, "none"
    takeover = [scenarios[s]["weights"] for s in down if base[s]]
    effective = takeover[0] if takeover else base
    require(all(vector == effective for vector in takeover))
    return checked, effective, down, deadline, "outage_plan" if takeover else "normal"


def matched_health(doc, revision, sellers, now, pool=PILOT):
    def check(health):
        require(type(health.get("version")) is int and health["version"] == 1)
        require(instant(health["observed_at"]) <= now < instant(health["expires_at"]))

    try:
        check(doc)
        use = doc if doc.get("policy_revision") == revision else doc["previous"]
        check(use)
        require(use.get("policy_revision") == revision)
        down = use["models"][pool.model]["down"]
        require(isinstance(down, list) and all(integer(s, 1) is not None and str(s) in sellers for s in down))
        require(len(set(down)) == len(down))
        return use, set(map(str, down))
    except DATA_ERRORS:
        return None, None


def planning_view(allocation):
    requested = number(allocation.get("requested_forecast_per_hour"))
    usable = number(allocation.get("usable_forecast_per_hour"))
    mode = enum(allocation.get("continuity_mode"), ("full_demand", "reduced_demand", "infeasible"))
    basis = enum(allocation.get("publication_basis"), (
        "requested_demand_all_constraints", "highest_feasible_whole_demand_all_constraints", "no_feasible_whole_demand",
        "protected_at_maximum_service", "degraded_at_maximum_service", "no_tradeable_capacity", "zero_requested_demand"))
    trials = allocation.get("demand_trials")
    if (requested is None or usable is None or not 0 <= usable <= requested or not mode or not basis
            or not isinstance(trials, list) or len(trials) > 100):
        return {}
    if any(not isinstance(t, dict) or number(t.get("demand")) is None or type(t.get("feasible")) is not bool for t in trials):
        return {}
    return {"continuity_mode": mode, "publication_basis": basis, "requested_forecast_per_hour": requested,
            "usable_forecast_per_hour": usable, "demand_trials": [{"demand": t["demand"], "feasible": t["feasible"]} for t in trials]}


def public_plan(plan, sellers, pool=PILOT):
    if plan is None:
        return {"model": pool.model, "protocol": pool.protocol, "feasible": False, "accounts": [], "failovers": {}}
    labels = {}
    for row in sorted(plan["accounts"], key=lambda item: item["supplier_id"]):
        name = row["domain"]
        labels.setdefault(name, name if name in sellers else "group-" + str(row["supplier_id"]))
    return {
        "model": pool.model, "protocol": pool.protocol, "feasible": True, "merchant_cap": plan["merchant_cap"],
        **{k: plan[k] for k in ("continuity_first", "continuity_state", "normal_merchant_cap",
                                  "usable_forecast_per_hour", "requested_forecast_per_hour") if k in plan},
        **({"draining_accounts": [{k: row[k] for k in BINDING} for row in plan["draining_accounts"]]}
           if "draining_accounts" in plan else {}),
        "accounts": [{**{k: row[k] for k in (*BINDING, "share", "role", "capacity_per_hour") if k in row}, "domain": labels[row["domain"]]}
                     for row in plan["accounts"]],
        "failovers": {sid: {"domain": labels[case["domain"]], "weights": case["weights"],
                            **{k: case[k] for k in ("merchant_cap","usable_forecast_per_hour") if k in case}}
                      for sid, case in plan["failovers"].items()},
    }


def routing_view(state, scope, snapshot, native_av, now, sources, pool=PILOT):
    report = document(state / "status.json")
    if (report.get("model"), report.get("group_id")) != (pool.model, pool.group_id):
        report = {}
    config = document(state / "pilot-policy.json")
    cap = number(config.get("merchant_cap")) if config.get("model") == pool.model else None
    sellers = {str(r["supplier_id"]) for r in scope.values()}
    src = report.get("stages") or {}
    stages = {
        k: src[k]["ok"]
        for k in STAGES
        if isinstance(src, dict) and isinstance(src.get(k), dict) and type(src[k].get("ok")) is bool
    }
    rout = {
        "state": "unavailable",
        "serving": None,
        "feasible": None,
        "reason": None,
        "revision": None,
        "observed_at": None,
        "expires_at": None,
        "health_at": None,
        "health_expires_at": None,
        "native_verified_at": None,
        "last_publication_at": None,
        "group_id": pool.group_id,
        "channel_id": pool.channel_id,
        "cap": percent(cap) if cap is not None and 0 < cap <= 1 else None,
        "weights": None,
        "effective_weights": None,
        "failovers": None,
        "down": None,
        "eligible_count": None,
        "interval_seconds": integer(report.get("interval_seconds"), 1),
        "health_interval_seconds": integer(report.get("health_interval_seconds"), 1),
        "forecast_per_hour": number(report.get("forecast_attempts_per_hour")),
        "last_feasible": None,
        "market_scope": None,
        "market_asof": None,
        "continuity_mode": None,
        "publication_basis": None,
        "requested_forecast_per_hour": None,
        "usable_forecast_per_hour": None,
        "demand_trials": None,
        "continuity_first": None,
        "continuity_state": None,
        "normal_cap": None,
        "target_basis": None,
        "target_valid_until": None,
        "control_stale": None,
        "stages": stages,
        "cycle_at": stamp(report.get("finished_at")),
    }
    sources["policy"], sources["health"] = availability("unavailable"), availability("unavailable")
    rout.update(authority="native_channel", next_health_change_at=None, committed_plan=None, selection_states=None)
    role = {}
    if snapshot is None:
        if native_av["status"] == "scope_mismatch":
            rout.update(state="native_mismatch", reason="native_commit_mismatch", serving=False)
        return rout, role
    try:
        channel, _group, members = snapshot
        marker = channel_marker(channel, pool=pool)
        revision = rev(marker.get("revision"))
        feasible = marker["feasible"]
        observed, expires = instant(marker["observed_at"]), instant(marker["expires_at"])
        require(revision and type(feasible) is bool and observed and expires and observed < expires)
        rout.update(revision=revision, feasible=feasible, observed_at=stamp(observed), expires_at=stamp(expires))
        rout["market_asof"] = stamp(observed)
        # Controller observations are shown with their own freshness. Native routing consumes the committed
        # Channel and account records, so an offline controller cannot shorten the lease on a valid commit.
        health_doc, _down = matched_health(document(state / "health.json"), revision, sellers, now, pool=pool)
        if health_doc:
            rout.update(health_at=stamp(health_doc["observed_at"]), health_expires_at=stamp(health_doc["expires_at"]))
            sources["health"] = availability("ok", health_doc["observed_at"])
        applied = document(state / "native-applied.json")
        plan_details = {}
        if (applied.get("channel_id"), applied.get("revision"), applied.get("expires_at")) == (
            pool.channel_id, revision, marker["expires_at"],
        ):
            rout["last_publication_at"] = stamp(applied.get("read_back_at"))
            if applied.get("observed_at") == marker["observed_at"]:
                plan_details = applied
        allocation = report.get("allocation") or {}
        if (stages.get("native_publication") is True and all(
                allocation.get(k) == marker[k] for k in ("revision", "observed_at", "expires_at"))):
            plan_details = allocation
            rout["market_scope"] = enum(report.get("market_scope"), ("full_public_search", "provisioned_only"))
        if not rout["market_scope"]:
            rout["market_scope"] = enum(plan_details.get("market_scope"), ("full_public_search", "provisioned_only"))
        rout.update(planning_view(plan_details))
        continuous = marker.get("continuity_first") is True
        rout.update(continuity_first=continuous, control_stale=now >= expires)
        if observed > now or (now >= expires and not continuous):
            code = "expired" if now >= expires else "unavailable"
            rout.update(state=code, serving=False, reason="policy_expired" if now >= expires else "policy_not_yet_active")
            sources["policy"] = availability(code, observed)
            return rout, role
        plan, effective, down, deadline, basis = committed_allocation(marker, members, scope, now, pool=pool)
        rout.update(native_verified_at=native_av["as_of"], down=sorted(map(int, down)),
                    next_health_change_at=stamp(deadline), committed_plan=public_plan(plan, sellers, pool=pool),
                    target_basis=basis)
        if continuous:
            read_at = instant(native_av["as_of"])
            require(read_at and read_at <= now)
            valid_until = read_at + timedelta(seconds=max(35, 2 * (rout["health_interval_seconds"] or 15)))
            if deadline:
                valid_until = min(valid_until, deadline)
            require(valid_until > now)
            rout["target_valid_until"] = stamp(valid_until)
            if plan:
                rout.update(continuity_state=plan["continuity_state"], normal_cap=percent(plan["normal_merchant_cap"]),
                            usable_forecast_per_hour=plan["usable_forecast_per_hour"],
                            requested_forecast_per_hour=plan["requested_forecast_per_hour"])
        rout['selection_states'] = {str(member['supplier_id']):member['state'] for member in marker['members'].values()}
        sources["policy"] = availability("stale" if rout["control_stale"] else "ok", observed)
        if not feasible:
            rout.update(state="halted", serving=False, reason="no_feasible_allocation", eligible_count=0,
                        weights={s: 0 for s in sellers}, effective_weights={s: 0 for s in sellers}, failovers={})
            return rout, role
        shares = {str(row["supplier_id"]): row["share"] for row in plan["accounts"]}
        role = {str(row["supplier_id"]): row["role"] for row in plan["accounts"]}
        rout.update(weights=weights({s: shares.get(s, 0) for s in sellers}, sellers),
                    failovers=failovers(plan["failovers"], sellers, True),
                    eligible_count=len(plan["accounts"]), cap=percent(plan["merchant_cap"]))
        if effective is None:
            if continuous:
                rout.update(state="halted", reason="no_healthy_selected_supplier", serving=False,
                            effective_weights={s: 0 for s in sellers})
            else:
                rout.update(state="unavailable", reason="multiple_failure_domains", serving=False)
        else:
            total = sum(effective.values())
            degraded = continuous and (rout["continuity_state"] == "degraded" or bool(down))
            state = "degraded" if degraded else "failover" if basis == "outage_plan" else "serving"
            rout.update(state=state, serving=True,
                        effective_weights={s: round(100 * effective.get(s, 0) / total, 10) for s in sellers})
    except DATA_ERRORS:
        rout.update(state="native_mismatch", reason="native_commit_mismatch", serving=False, effective_weights=None)
    return rout, role


def history_view(state, sellers, now, hours, pool=PILOT):
    cutoff = now - timedelta(hours=hours)
    retained, complete, found = [], True, False
    last_feasible = None
    last_signature = None
    for age in range(6, -1, -1):
        folder = state / "logs" / (now.date() - timedelta(days=age)).isoformat()
        rows, status = journal(folder / "history.jsonl", MAX_JOURNAL)
        if status == "missing":
            continue
        found = True
        complete = complete and status == "ok"
        for row in rows:
            try:
                if (row.get("model"), row.get("group_id")) != (pool.model, pool.group_id):
                    continue
                if (row.get("stages", {}).get("native_publication") or {}).get("ok") is not True:
                    continue
                at = instant(row.get("finished_at"))
                alloc = row["allocation"]
                revision, feasible = rev(alloc.get("revision")), alloc["feasible"]
                require(at and at <= now and revision and type(feasible) is bool)
                base = weights(alloc["weights"], sellers)
                backups = failovers(alloc["failovers"], sellers, False)
                if feasible:
                    require(abs(sum(base.values()) - 100) < 0.0001)
                    for sid, case in backups.items():
                        require(abs(sum(case.values()) - 100) < 0.0001 and not case.get(sid))
                else:
                    require(base == {} and backups == {})
                continuity = enum(alloc.get("continuity_state"), ("protected", "degraded")) if alloc.get("continuity_first") is True else None
                item = {
                    "ts": stamp(at),
                    "revision": revision,
                    "feasible": feasible,
                    "state": "degraded" if feasible and continuity == "degraded" else "serving" if feasible else "halted",
                    "continuity_state": continuity,
                    "weights": base,
                    "failovers": backups,
                    **planning_view(alloc),
                }
                if feasible:
                    last_feasible = item
                signature = (feasible, base, backups, continuity, item.get("usable_forecast_per_hour"))
                if signature != last_signature:
                    if at >= cutoff:
                        retained.append(item)
                    last_signature = signature
            except DATA_ERRORS:
                complete = False
    status = ("ok" if complete else "partial") if found else "missing"
    return list(reversed(retained[-36:])), last_feasible, availability(status)


def score_view(state, scope, route, now, pool=PILOT):
    for day in (now.date(), now.date() - timedelta(days=1)):
        rows, _ = journal(state / "logs" / day.isoformat() / "scores.jsonl", MAX_JOURNAL)
        for doc in reversed(rows):
            if (doc.get("model"), doc.get("revision")) != (pool.model, route["revision"]) or route[
                "revision"
            ] is None:
                continue
            if route["market_asof"] and stamp(doc.get("market_asof")) != route["market_asof"]:
                continue
            scores = {}
            if not isinstance(doc.get("scores"), list):
                continue
            bound = {(r["supplier_id"], r["channel_id"], r["listing_id"]): aid for aid, r in scope.items()}
            try:
                for r in doc["scores"]:
                    key = tuple(r.get(k) for k in BINDING[:3])
                    aid = bound.get(key)
                    if aid is None or r.get("model") != pool.model:
                        continue
                    require(aid not in scores)
                    exclusions = r.get("exclusions")
                    if isinstance(exclusions, list):
                        exclusions = sorted({enum(v, EXCLUSIONS, "other") for v in exclusions})
                    else:
                        exclusions = None
                    scores[aid] = {
                        "tier": enum(r.get("badge"), ("gold", "silver", "bronze", "none", "unverified")),
                        "exclusion_reasons": exclusions,
                        "market_p50_ttft_ms": number(r.get("p50_ttft_ms")),
                        "modeled_capacity_per_hour": number(r.get("capacity_per_hour")),
                        "local_qualified": r.get("local_qualified")
                        if type(r.get("local_qualified")) is bool
                        else None,
                    }
                return scores, availability(
                    "ok" if len(scores) == len(scope) else "partial", doc.get("logged_at")
                )
            except DATA_ERRORS:
                return {}, availability("invalid")
    return {}, availability("missing")


def scoped(row, scope):
    aid = integer(row.get("account_id"), 1)
    bound = scope.get(aid)
    return bound is not None and all(type(row.get(k)) is int and row[k] == bound[k] for k in BINDING)


def bill_fields(item, binding, *, edge=False):
    status = enum(item.get("status"), BILLING_STATUS, "unknown")
    if edge and status == "verified" and integer(item.get("native_account_id"), 1) != binding["account_id"]:
        status = "native_account_mismatch"
    settlement = enum(item.get("settlement"), (*SETTLED, "representative_only"))
    channel = integer(item.get("actual_channel_id"), 1)
    fallback = item.get("fallback_used") if type(item.get("fallback_used")) is bool else None
    verified = (
        status == "verified"
        and settlement in SETTLED
        and channel == binding["channel_id"]
        and fallback is False
    )
    if status == "verified" and not verified:
        status = "unknown"
    cost = money(item.get("cost_usd")) if verified else None
    return {
        "billing_status": status,
        "settlement": settlement,
        "quota_units": integer(item.get("quota_units")) if verified else None,
        "cost_usd": float(cost) if cost is not None else None,
        "fallback_used": fallback,
        "actual_channel_id": channel if channel == binding["channel_id"] else None,
        "route_evidence": enum(item.get("route_evidence"), ("pin_no_pool", "explicit_flag")),
    }


def edge_rows(rows, scope, start, end, pool=PILOT):
    projected, seen, valid = [], set(), True
    for row in rows:
        if row.get("model") != pool.model:
            continue
        try:
            require(scoped(row, scope))
            ts, duration = instant(row.get("ts")), number(row.get("duration_ms"))
            require(ts is not None and duration is not None and duration < 31 * 86400000)
            # The monitor retains an edge row by its completion instant, while ts is the admission instant.
            finish = ts + timedelta(milliseconds=duration)
            if not start <= finish <= end:
                continue
            bill = row["billing_join"]
            require(type(bill.get("count_attempt")) is bool)
            if not bill["count_attempt"]:
                continue
            rid = row.get("request_id")
            if billing_join.identifier(rid):
                if rid in seen:
                    continue
                seen.add(rid)
            kind = enum(row.get("route_kind"), ("new", "affinity"), "unknown")
            item = {k: row[k] for k in ("supplier_id", "channel_id", "account_id")}
            item.update(
                ts=stamp(ts),
                completed_at=stamp(finish),
                kind=kind,
                source=enum(row.get("source", "legacy_edge"), ("legacy_edge", "sub2_native"), "unknown"),
                plan_version=rev(row.get("plan_version")),
                upstream_attempted=row.get("upstream_attempted") if type(row.get("upstream_attempted")) is bool else None,
                terminal=enum(row.get("terminal"), TERMINALS),
                stream=row.get("stream") if type(row.get("stream")) is bool else None,
                duration_ms=duration,
                input_tokens=integer(row.get("input_tokens")),
                output_tokens=integer(row.get("output_tokens")),
                cached_input_tokens=integer(row.get("cached_input_tokens")),
                cache_creation_input_tokens=integer(row.get("cache_creation_input_tokens")),
                outcome=enum(row.get("outcome"), OUTCOMES, "unknown"),
                ttft_ms=number(row.get("ttft_ms")) if row.get("stream") is True else None,
                **bill_fields(bill, row, edge=True),
            )
            projected.append(item)
        except DATA_ERRORS:
            valid = False
    return projected, valid


def receipt_rows(rows, scope, start, end, pool=PILOT):
    by_native, by_charge, valid = {}, {}, True
    for row in rows:
        if pool != PILOT and (row.get('model') is None or row.get('group_id') is None):
            valid = False
            continue
        if row.get("model", pool.model) != pool.model or row.get("group_id", pool.group_id) != pool.group_id:
            continue
        try:
            require(scoped(row, scope))
            ts = instant(row.get("created_at"))
            require(ts is not None)
            if not start <= ts < end:
                continue
            nid = integer(row.get("native_id"), 1)
            require(nid is not None)
            item = {
                "account_id": row["account_id"],
                "supplier_id": row["supplier_id"],
                "ts": stamp(ts),
                **bill_fields(row, row),
            }
            charge_ref = row.get("a6_request_sha256")
            if item["billing_status"] == "verified":
                require(billing_join.identifier(charge_ref))
                key = (row["account_id"], charge_ref)
                if key in by_charge and by_charge[key] != nid:
                    valid = False
                    continue
                by_charge[key] = nid
            if nid in by_native and by_native[nid] != item:
                valid = False
                continue
            by_native[nid] = item
        except DATA_ERRORS:
            valid = False
    return list(by_native.values()), valid


def percentile(ordered, fraction):
    return ordered[math.ceil(len(ordered) * fraction) - 1] if ordered else None


def activity(edges, receipts):
    out = dict.fromkeys(
        (
            "attempts",
            "completed",
            "new_attempts",
            "affinity_attempts",
            "native_attempts",
            "native_new_attempts",
            "legacy_attempts",
            "upstream_attempts",
            "upstream_attempt_samples",
            "metered_requests",
            "input_tokens",
            "output_tokens",
            "cached_input_tokens",
            "cache_creation_input_tokens",
            "cache_token_sample_count",
            "cache_read_fraction",
            "generated_tps",
            "tps_samples",
            "verified",
            "p50_ttft_ms",
            "p95_ttft_ms",
            "ttft_samples",
            "receipts",
            "settled_receipts",
            "spend_usd",
            "quota_units",
            "spend_complete",
            "verified_completed_count", "verified_completed_spend_usd", "usd_per_verified_completed_request",
            "verified_completed_metered_count", "verified_completed_input_tokens", "verified_completed_output_tokens",
        )
    )
    if edges is not None:
        completed_paid = [e for e in edges if e["outcome"] == "success" and e["billing_status"] == "verified"
                          and e["settlement"] in SETTLED and e["cost_usd"] is not None]
        settled = sum((Decimal(str(e["cost_usd"])) for e in completed_paid), Decimal(0))
        metered_completed = [e for e in completed_paid if e["input_tokens"] is not None and e["output_tokens"] is not None]
        out.update(verified_completed_count=len(completed_paid), verified_completed_spend_usd=float(settled),
                   usd_per_verified_completed_request=float(settled / len(completed_paid)) if completed_paid else None,
                   verified_completed_metered_count=len(metered_completed),
                   verified_completed_input_tokens=sum(e["input_tokens"] for e in metered_completed) if metered_completed else None,
                   verified_completed_output_tokens=sum(e["output_tokens"] for e in metered_completed) if metered_completed else None)
        times = sorted(e["ttft_ms"] for e in edges if e["ttft_ms"] is not None)
        metered = [e for e in edges if e["input_tokens"] is not None and e["output_tokens"] is not None]
        cache = [e for e in edges if e["input_tokens"] is not None and e["cached_input_tokens"] is not None
                 and e["cached_input_tokens"] <= e["input_tokens"]]
        cache_in = sum(e["input_tokens"] for e in cache)
        writes = [e["cache_creation_input_tokens"] for e in edges if e["input_tokens"] is not None
                  and e["cache_creation_input_tokens"] is not None and e["cache_creation_input_tokens"] <= e["input_tokens"]]
        speed = [e for e in edges if e["outcome"] == "success" and e["stream"] is True and e["output_tokens"] is not None
                 and e["output_tokens"] > 1 and e["ttft_ms"] is not None and e["duration_ms"] > e["ttft_ms"]]
        posts = [e["upstream_attempted"] for e in edges if e["upstream_attempted"] is not None]
        out.update(
            attempts=len(edges),
            completed=sum(e["outcome"] == "success" for e in edges),
            new_attempts=sum(e["kind"] == "new" for e in edges),
            affinity_attempts=sum(e["kind"] == "affinity" for e in edges),
            native_attempts=sum(e["source"] == "sub2_native" for e in edges),
            native_new_attempts=sum(e["source"] == "sub2_native" and e["kind"] == "new" for e in edges),
            legacy_attempts=sum(e["source"] == "legacy_edge" for e in edges),
            upstream_attempts=sum(posts) if posts or not edges else None,
            upstream_attempt_samples=len(posts),
            metered_requests=len(metered),
            input_tokens=sum(e["input_tokens"] for e in metered) if metered else None,
            output_tokens=sum(e["output_tokens"] for e in metered) if metered else None,
            cached_input_tokens=sum(e["cached_input_tokens"] for e in cache) if cache else None,
            cache_creation_input_tokens=sum(writes) if writes else None,
            cache_token_sample_count=len(cache),
            cache_read_fraction=sum(e["cached_input_tokens"] for e in cache)/cache_in if cache_in else None,
            generated_tps=(1000 * sum(e["output_tokens"] - 1 for e in speed) /
                           sum(e["duration_ms"] - e["ttft_ms"] for e in speed)) if speed else None,
            tps_samples=len(speed),
            verified=sum(e["billing_status"] == "verified" for e in edges),
            ttft_samples=len(times),
            p50_ttft_ms=percentile(times, 0.5),
            p95_ttft_ms=percentile(times, 0.95),
        )
    if receipts is not None:
        settled = [r for r in receipts if r["billing_status"] == "verified" and r["settlement"] in SETTLED]
        costs = [Decimal(str(r["cost_usd"])) for r in settled if r["cost_usd"] is not None]
        units = [r["quota_units"] for r in settled if r["quota_units"] is not None]
        out.update(
            receipts=len(receipts),
            settled_receipts=len(settled),
            spend_complete=len(receipts) == len(costs),
            spend_usd=float(sum(costs)) if costs or not receipts else None,
            quota_units=sum(units) if units or not receipts else None,
        )
    return out


def telemetry_view(state, scope, now, hours, sources, pool=PILOT):
    path = state / "telemetry.json"
    tele = document(path)
    identity = (tele.get('model'), tele.get('group_id'))
    historical_pilot = pool == PILOT and identity == (None,None)
    if (not historical_pilot and identity != (pool.model, pool.group_id)) or tele.get('policy_channel_id') not in (None,pool.channel_id):
        tele = {}
    start, end = instant(tele.get("start")), instant(tele.get("end"))
    known = bool(start and end and start < end <= now)
    window_start = max(start, end - timedelta(hours=hours)) if known else None
    sources["telemetry"] = availability("ok" if known else "unavailable", end)
    sources["native_dispatch"] = availability(
        "ok" if known and tele.get("native_dispatch_available") is True else "unavailable", end
    )
    sources["edge"] = sources["receipts"] = availability("unavailable", end)
    edges, bills, preview = None, None, []
    native_amount = None
    if known and scope:
        raw_edge, es = journal(state / "enriched.jsonl", MAX_LEDGER)
        raw_bills, bs = journal(state / "native-receipts.jsonl", MAX_LEDGER)
        preview, evalid = edge_rows(raw_edge, scope, window_start, end, pool=pool)
        projected, bvalid = receipt_rows(raw_bills, scope, window_start, end, pool=pool)
        # The monitor atomically replaces both row files before publishing the matching summary.
        # A broker outage leaves old receipts on disk even as the latest summary reports a failed read.
        summary_same = document(path) == tele
        try:
            info_ns = path.stat().st_mtime_ns
            edge_fresh = (state / "enriched.jsonl").stat().st_mtime_ns <= info_ns
        except OSError:
            edge_fresh = False
        try:
            bills_fresh = (state / "native-receipts.jsonl").stat().st_mtime_ns <= info_ns
        except OSError:
            bills_fresh = False
        edge_count = integer(tele.get("edge_attempts"))
        if es == "ok":
            es = "ok" if evalid and summary_same and edge_fresh and edge_count == len(raw_edge) else "partial"
        receipt_counts = tele.get("native_receipt_status")
        native_ok = integer(tele.get("native_usage_rows")) is not None
        provider_ok = integer(tele.get("provider_consumption_rows")) is not None
        if bs == "ok":
            if not native_ok or not provider_ok:
                bs = "source_unavailable"
            elif (
                not summary_same
                or not bills_fresh
                or not bvalid
                or not isinstance(receipt_counts, dict)
                or any(integer(n) is None for n in receipt_counts.values())
                or sum(receipt_counts.values()) != len(raw_bills)
            ):
                bs = "partial"
        sources["edge"], sources["receipts"] = availability(es, end), availability(bs, end)
        if es == "ok":
            edges = preview
        if bs == "ok":
            bills = projected
        if not summary_same or not edge_fresh:
            preview = []
        if native_ok and summary_same and start == window_start:
            amounts = tele.get("native_customer_actual_cost_by_supplier")
            sellers = {str(r["supplier_id"]) for r in scope.values()}
            if (
                isinstance(amounts, dict)
                and set(amounts) <= sellers
                and (amounts or tele["native_usage_rows"] == 0)
            ):
                costs = list(map(money, amounts.values()))
                if all(v is not None for v in costs):
                    native_amount = float(sum(costs))
    stats = activity(edges, bills)
    watermark = instant(tele.get("a6_data_through"))
    stats.update(
        window_start=stamp(window_start),
        window_end=stamp(end) if known else None,
        window_complete=bool(known and start <= end - timedelta(hours=hours)),
        a6_data_through=stamp(watermark),
        native_customer_amount_usd=native_amount,
        window_fully_settled=(watermark >= end) if known and watermark else None,
        settlement_delay_seconds=integer(tele.get("a6_settlement_delay_seconds")),
        settlement_pending=tele.get("a6_settlement_pending")
        if type(tele.get("a6_settlement_pending")) is bool
        else None,
        ledger_age_seconds=max(0, int((now - end).total_seconds())) if known else None,
    )
    # Orphaned upstream consumption is only reported for the monitor's full accounting window.
    orphaned = integer(tele.get("provider_consumption_without_native"))
    stats["unmatched_provider_receipts_full_window"] = orphaned
    if orphaned or stats["settlement_pending"] is True:
        stats["spend_complete"] = False
    requests = sorted(preview, key=lambda r: instant(r["ts"]), reverse=True)[:64]
    return stats, edges, bills, requests


def trial_metrics(trial, ids, sellers):
    counters = ("requests", "successes", "errors", "elapsed_ms", "peak_inflight", "queued_at_sample",
                "clients", "account_cap", "user_cap", "native_inflight_at_sample", "client_p50_ms", "client_p95_ms",
                "positive_accounts", "fixture_users", "fixture_user_concurrency", "all_trial_requests", "all_trial_successes")
    data = {k: integer(trial.get(k)) for k in counters}
    per = trial.get("peak_per_account") or {}
    data["peak_per_account"] = {str(a): integer(per[str(a)]) for a in sorted(ids) if str(a) in per}
    standby = integer(trial.get("standby_account_id"), 1)
    data["standby_account_id"] = standby if standby in ids else None
    data["status_counts"] = {k: integer(n) for k, n in (trial.get("status_counts") or {}).items()
                             if re.fullmatch(r"[1-5][0-9]{2}", k)}
    data["policy_shares"] = {sid: n for sid, n in (trial.get("policy_shares") or {}).items()
                             if sid in sellers and number(n) is not None and n <= 1}
    return data


def pressure_view(state, scope, pool=PILOT):
    doc = document(state / "capacity-report.json")
    if not doc:
        return None, availability("missing")
    try:
        require(doc.get("group_id") == pool.group_id and doc.get("channel_id") == pool.channel_id)
        cohort = doc["native"]
        ids = {r["account_id"] for r in cohort}
        require(isinstance(cohort, list) and len(ids) == len(cohort) and ids and ids <= scope.keys())
        require(
            all(
                type(r["account_id"]) is int
                and type(r["supplier_id"]) is int
                and scope[r["account_id"]]["supplier_id"] == r["supplier_id"]
                and integer(r.get("concurrency"), 1) is not None
                for r in cohort
            )
        )
        total = sum(r["concurrency"] for r in cohort)
        require(total == integer(doc.get("native_configured_slots")))
        view = {
            "native_configured_slots": total,
            "native_verified_at": stamp(doc.get("native_verified_at")),
            "downstream_user_concurrency": integer(doc.get("downstream_user_concurrency"), 1),
            "kind": None,
            "asof": None,
            "single_user": None,
        }
        trial = doc.get("pressure")
        if trial is None:
            return view, availability("configured", view["native_verified_at"])
        kind = enum(trial.get("kind"), ("isolated_native_synthetic", "isolated_native_direct"))
        require(
            kind
            and integer(trial.get("external_provider_calls")) == 0
        )
        sampled = stamp(trial.get("asof"))
        require(sampled)
        runtime = doc.get("native_runtime") or {}
        def image_ref(value):
            return value if isinstance(value, str) and re.fullmatch(r"[a-z0-9][a-z0-9./:_-]{0,210}:[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}", value) else None
        def image_id(value):
            return value if isinstance(value, str) and re.fullmatch(r"sha256:[a-f0-9]{64}", value) else None
        tested, running = image_ref(trial.get("native_image")), image_ref(runtime.get("image"))
        tested_id, running_id = image_id(trial.get("native_image_id")), image_id(runtime.get("image_id"))
        method = enum(trial.get("routing"), ("signed_native_account_id", "native_weighted_direct"))
        if kind == "isolated_native_synthetic":
            evidence = "archived_v2_signed" if method == "signed_native_account_id" else "archived_synthetic"
        elif method != "native_weighted_direct" or not all((tested, running, tested_id, running_id)):
            evidence = "runtime_unverified"
        elif (tested, tested_id) != (running, running_id):
            evidence = "image_mismatch"
        else:
            evidence = "matched_native_image"
        view.update(kind=kind, routing=method, asof=sampled, external_provider_calls=0,
                    tested_image=tested, tested_image_id=tested_id, runtime_image=running, runtime_image_id=running_id,
                    runtime_verified_at=stamp(doc.get("native_runtime_verified_at") or doc.get("native_verified_at")),
                    archival=evidence != "matched_native_image", evidence_status=evidence, account_ids=sorted(ids),
                    roster_matches_current=ids == scope.keys())
        sellers = {str(scope[a]["supplier_id"]) for a in ids}
        view.update(trial_metrics(trial, ids, sellers))
        require(
            view["requests"] is not None
            and view["successes"] is not None
            and view["successes"] <= view["requests"]
        )
        for name in ("single_user", "single_user_overflow", "standby_workload"):
            single = trial.get(name)
            if isinstance(single, dict):
                view[name] = trial_metrics(single, ids, sellers)
        view["history"] = [
            {"kind": old["kind"], "routing": old["routing"], "archival": True,
             "evidence_status": "archived_v2_signed" if old["routing"] == "signed_native_account_id" else "archived_native_image",
             "asof": stamp(old.get("asof")),
             "tested_image": image_ref(old.get("native_image")), "tested_image_id": image_id(old.get("native_image_id")),
             "requests": integer(old.get("requests")), "peak_inflight": integer(old.get("peak_inflight"))}
            for old in (doc.get("pressure_history") or [])[-8:] if isinstance(old, dict)
            and (old.get("kind"), old.get("routing")) in (("isolated_native_synthetic", "signed_native_account_id"),
                                                          ("isolated_native_direct", "native_weighted_direct"))
            and integer(old.get("external_provider_calls")) == 0
        ]
        return view, availability("ok", sampled)
    except DATA_ERRORS:
        return None, availability("invalid")


def budget_view(state):
    budget = document(state / "experiment-budget.json")
    units, rate = integer(budget.get("total_hard_key_quotas_units")), integer(budget.get("quota_per_usd"), 1)
    if units is None or rate is None:
        return None
    return {
        "quota_per_usd": rate,
        "total_hard_key_quotas_units": units,
        "per_key_units": integer(budget.get("per_key_units")),
        "initial_per_key_units": integer(budget.get("per_key_units")),
        "hard_total_usd": float(Decimal(units) / rate),
        "max_allowed_new_key_quota_usd": number(budget.get("max_allowed_new_key_quota_usd")),
        "automatic_paid_probe": budget.get("automatic_paid_probe")
        if type(budget.get("automatic_paid_probe")) is bool
        else None,
    }


def reading_status(at, interval, now, failed=False):
    observed = at if isinstance(at, datetime) else instant(at)
    if failed or not observed or observed > now or not interval:
        return "unavailable"
    return "stale" if (now - observed).total_seconds() > 2 * interval + 30 else "ok"


PIN_REASONS = (
    "ready", "read_unavailable", "token_disabled", "token_exhausted", "key_profile_mismatch", "pin_missing",
    "pin_identity_conflict", "pin_fallback", "pin_ineffective", "paused_price_changed", "listing_unavailable",
    "price_terms_changed", "pin_quote_mismatch", "price_policy_pending",
)


def continuous_budget(raw, scope, now, interval, failed):
    a6 = raw.get("a6_budget")
    a6 = a6 if isinstance(a6, dict) else {}
    at = stamp(a6.get("observed_at"))
    status = reading_status(at, interval, now, failed)
    wallet_at = stamp(a6.get("wallet_verified_at"))
    wallet_status = reading_status(wallet_at, interval, now, failed or a6.get("wallet_read_unavailable") is True)
    rate = integer(a6.get("quota_per_usd"), 1)
    units = integer(a6.get("wallet_units"), -(2**53 - 1)) if wallet_status == "ok" else None
    value = a6.get("global_balance_usd")
    balance = None
    if units is not None and rate:
        balance = units / rate
        if value is not None and (type(value) not in (float, int) or not math.isclose(value, balance, abs_tol=1e-7)):
            units, balance, wallet_status = None, None, "invalid"
    elif wallet_status == "ok":
        wallet_status = "unavailable"
    observed = a6.get("accounts") or {}
    require(isinstance(observed, dict))
    accounts = {}
    for sid, row in observed.items():
        if not isinstance(row, dict):
            continue
        aid = integer(row.get("account_id"), 1)
        if aid not in scope or sid != str(scope[aid]["supplier_id"]):
            continue
        if any(k in row and integer(row[k], 1) != scope[aid][k] for k in BINDING[:3]):
            continue
        verified_at = stamp(row.get("verified_at"))
        read = reading_status(verified_at, interval, now, failed or row.get("read_unavailable") is True)
        fresh = read == "ok"
        usage_at = stamp(row.get("usage_verified_at", verified_at))
        usage = reading_status(usage_at, interval, now, failed or
                               row.get("usage_read_unavailable", row.get("read_unavailable")) is True)
        key = {k: row[k] if fresh and type(row.get(k)) is bool else None
               for k in ("enabled", "pinned", "route_effective", "auto_accept")}
        key["unlimited_quota"] = row.get("unlimited_quota") if (usage == "ok" or fresh) and type(row.get("unlimited_quota")) is bool else None
        if not fresh and row.get("reason") == "pin_ineffective" and row.get("route_effective") is False and (
                row.get("pinned") is True and reading_status(verified_at, interval, now, failed) == "ok"):
            key.update(enabled=False, pinned=True, route_effective=False)
        key.update(account_id=aid, used_units=integer(row.get("used_units")) if usage == "ok" else None,
                   status=integer(row.get("status")) if usage == "ok" or fresh else None,
                   remaining_units=integer(row.get("remaining_units"), -(2**53 - 1))
                   if key["unlimited_quota"] is False else None,
                   verified_at=verified_at, read_status=read, usage_verified_at=usage_at, usage_read_status=usage,
                   reason=enum(row.get("reason"), PIN_REASONS),
                   auto_accept_bps=integer(row.get("auto_accept_bps")) if fresh else None)
        price = row.get("price")
        if fresh and isinstance(price, dict) and isinstance(price.get("price_micros"), dict):
            prices = {k + "_price_micros": integer(price["price_micros"].get(k + "_price_micros"))
                      for k in ("input", "output", "cache_read", "cache_write", "per_request")}
            kind = enum(price.get("charge_type"), ("per_token", "per_request"))
            unit = enum(price.get("pricing_unit"), ("per_1m_tokens", "per_request"))
            if price.get("pricing_currency") == "USD" and kind and unit and all(v is not None for v in prices.values()):
                key["price"] = dict(charge_type=kind, pricing_currency="USD", pricing_unit=unit, price_micros=prices)
        accounts[sid] = key
    used = [row["used_units"] for row in accounts.values() if row["used_units"] is not None]
    complete = bool(accounts) and len(accounts) == len(observed) == len(used)
    total = integer(a6.get("used_units"))
    if not complete or a6.get("usage_complete") is False or total != sum(used) or status != "ok":
        total = None
    return dict(accounts=accounts, used_units=total, observed_keys=len(used) if at else None,
                reported_keys=len(observed) if at else None,
                quota_per_usd=rate, wallet_units=units, global_balance_usd=balance,
                wallet_enabled=a6.get("wallet_enabled") if wallet_status == "ok" and type(a6.get("wallet_enabled")) is bool else None,
                wallet_verified_at=wallet_at, wallet_status=wallet_status, observed_at=at,
                read_status=("partial" if status == "ok" and (total is None or wallet_status != "ok" or
                             any(row["read_status"] != "ok" for row in accounts.values())) else status))


def procurement_view(state, scope, pool=PILOT, *, now=None, continuous=False, report=None):
    report = document(state / "status.json") if report is None else report
    raw = report.get("procurement")
    if (report.get("model"), report.get("group_id")) != (pool.model, pool.group_id):
        report, raw = {}, None
    continuous = continuous or report.get("procurement_mode") == "continuous" or report.get("profile") == "continuous"
    if not isinstance(raw, dict) or raw.get("model") != pool.model:
        if not continuous:
            return None
        raw = {}
    continuous = continuous or raw.get("profile") == "continuous"
    interval = integer(report.get("interval_seconds"), 1)
    stage = (report.get("stages") or {}).get("procurement") or {}
    now = now or datetime.now(UTC)
    actions = ("awaiting_full_market_and_telemetry", "awaiting_verified_native_channel_commit",
               "selection_already_owned", "below_replan_saving",
               "owned_account_limit", "no_idle_donor_with_feasible_n_minus_one", "waiting_for_verified_donor_exclusion",
               "waiting_for_donor_settlement", "enrolled", "full_market_infeasible", "recovered_committed_inventory",
               "selection_changed_unused_funds_retained", "issued_token_pending_economic_or_quote_revalidation",
               "awaiting_wallet_observation", "awaiting_binding_observation", "global_wallet_depleted", "enrollment_deferred", "new_merchant_selected")
    out = {"as_of": stamp(report.get("finished_at")), "action": enum(raw.get("action"), actions),
           "owned_accounts": integer(raw.get("owned_accounts")), "candidate_supplier_id": integer(raw.get("candidate_supplier_id"), 1),
           "donor_supplier_id": integer(raw.get("donor_supplier_id"), 1)}
    out['depleted_suppliers'] = sorted({sid for sid in raw.get('depleted_suppliers',[])
                                        if integer(sid,1) in {r['supplier_id'] for r in scope.values()}})
    for field, names in (
        ("a6_budget", ("hard_units", "used_units", "remaining_units", "allocated_lifetime_units", "unallocated_units",
                       "pending_token_units", "unconfirmed_issuance_reserved_units", "overdraw_units", "uncovered_overdraw_units",
                       "spendable_remaining_units", "available_to_allocate_units")),
        ("funding", ("free_units", "minimum_new_units", "idle_with_sufficient_unused_quota")),
    ):
        data = raw.get(field)
        if isinstance(data, dict):
            out[field] = {k: integer(data.get(k), -(2**53 - 1) if k == "remaining_units" else 0) for k in names}
    a6 = raw.get("a6_budget")
    if continuous:
        ledger = continuous_budget(raw, scope, now, interval, stage.get("ok") is False)
        out.update(profile="continuous", a6_budget=ledger, poll_interval_seconds=interval,
                   read_status=ledger["read_status"])
        poll = document(state / "price-watch.json")
        if (poll.get("profile"), poll.get("model")) == ("continuous", pool.model):
            ptime = instant(poll.get("observed_at"))
            changed = instant(poll.get("changed_at"))
            period = integer(poll.get("interval_seconds"), 1)
            out["price_watch"] = dict(as_of=stamp(ptime), changed_at=stamp(changed) if ptime and changed and changed <= ptime else None,
                                      interval_seconds=period, observed_pins=integer(poll.get("observed_pins")),
                                      status=reading_status(ptime, period, now))
        out.pop("funding", None)
        out["depleted_suppliers"] = [int(sid) for sid, row in ledger["accounts"].items()
                                     if row["unlimited_quota"] is False and row["remaining_units"] is not None
                                     and row["remaining_units"] <= 0]
    elif isinstance(a6, dict):
        enrolled = {str(row["supplier_id"]) for row in scope.values()}
        out["a6_budget"]["accounts"] = {
            sid: {**{k: integer(row.get(k), -(2**53 - 1) if k == "remaining_units" else 0)
                     for k in ("used_units", "remaining_units", "allocated_lifetime_units")},
                  "phase": enum(row.get("phase"), ("pending",))}
            for sid, row in (a6.get("accounts") or {}).items() if isinstance(row, dict)
            and (sid in enrolled or sid == str(out["candidate_supplier_id"]) and row.get("phase") == "pending")
        }
    native = raw.get("native_quotas")
    if isinstance(native, dict):
        accounts = {}
        for sid, row in (native.get("accounts") or {}).items():
            if not isinstance(row, dict):
                continue
            aid = integer(row.get("account_id"), 1)
            if aid in scope and sid == str(scope[aid]["supplier_id"]):
                limit, used = money(row.get("limit_usd")), money(row.get("used_usd"))
                accounts[sid] = {"account_id": aid, "concurrency": integer(row.get("concurrency")),
                                 "limit_usd": float(limit) if limit is not None else None,
                                 "used_usd": float(used) if used is not None else None}
        envelope = money(native.get("native_account_quota_usd"))
        out["native_quotas"] = {"accounts": accounts, "changes": integer(native.get("changes")),
                                "state": enum(native.get("state"), ("verified", "native_budget_exhausted", "awaiting_verified_native_channel_commit")),
                                "native_account_quota_usd": float(envelope) if envelope is not None else None}
    market = raw.get("market_plan")
    if isinstance(market, dict):
        summary = {k: integer(market.get(k)) for k in ("market_listings", "eligible_suppliers")}
        summary.update(market_asof=stamp(market.get("market_asof")), feasible=(
            market.get("feasible") if type(market.get("feasible")) is bool else None),
            reason=enum(market.get("reason"), (*actions, "new_merchant_selected")))
        summary['comparison_metric'] = enum(market.get('comparison_metric'),('objective_per_expected_delivery','usd_per_expected_delivery'))
        for k in ("owned_usable_forecast_per_hour", "full_usable_forecast_per_hour",
                  "owned_minimum_outage_service_per_hour", "full_minimum_outage_service_per_hour",
                  "owned_primary_usd_per_expected_delivery", "full_primary_usd_per_expected_delivery",
                  "owned_primary_objective_per_expected_delivery", "full_primary_objective_per_expected_delivery",
                  "owned_worst_outage_objective_per_expected_delivery", "full_worst_outage_objective_per_expected_delivery"):
            summary[k] = number(market.get(k))
        for k in ("owned_continuity_state", "full_continuity_state"):
            summary[k] = enum(market.get(k), ("protected", "degraded"))
        for k in ("primary_saving_fraction", "worst_outage_saving_fraction", "primary_objective_improvement_fraction",
                  "worst_outage_objective_improvement_fraction"):
            n = market.get(k)
            summary[k] = n if type(n) in (int, float) and math.isfinite(n) and -1e10 <= n <= 1 else None
        for k in ("base_weights", "peak_weights"):
            summary[k] = {sid: n for sid, n in (market.get(k) or {}).items()
                          if re.fullmatch(r"[1-9][0-9]{0,15}", sid) and number(n) is not None and n <= 1}
        summary["selected_bindings"] = {
            sid: ids for sid, ids in (market.get("selected_bindings") or {}).items() if sid in summary["peak_weights"]
            and isinstance(ids, list) and len(ids) == 2 and all(integer(i, 1) is not None for i in ids)
        }
        out["market_plan"] = summary
    return out


class Overview:
    def __init__(self, state, read_native, pool=PILOT, additional_pools=(), workspace=None):
        from live.dashboard.workspace import Catalog

        self.pool = pool
        self.state = Path(state)
        self.native_pools = {pool.model: self}
        for app in additional_pools:
            require(all(app.pool.model != other.pool.model and app.pool.group_id != other.pool.group_id and
                        app.pool.channel_id != other.pool.channel_id and app.state.resolve() != other.state.resolve()
                        for other in self.native_pools.values()))
            self.native_pools[app.pool.model] = app
        self.read_native = read_native
        config = Path(workspace)/'models.json' if workspace is not None else Path(
            os.getenv('WORKSPACE_CONFIG_PATH', self.state/'workspace-config/models.json'))
        require(config.name=='models.json')
        self.catalog = Catalog(config,self.native_pools)
        for child in self.native_pools.values():
            child.catalog = self.catalog

    def insights(self, hours, overview=None):
        from live.dashboard.insights import build_insights

        return build_insights(self.state, self.overview(hours) if overview is None else overview)

    def models(self, hours, primary=None):
        from live.dashboard import portfolio

        return portfolio.models(self, hours, primary)

    def model(self, name, hours, primary=None):
        from live.dashboard import portfolio

        return portfolio.model(self, name, hours, primary)

    def overview(self, hours):
        require(hours in (1, 6, 24))
        now = datetime.now(UTC)
        sources = {}
        inv = document(self.state / "inventory.json")
        try:
            scope = inventory_scope(inv, self.pool)
            sources["inventory"] = availability("ok", inv.get("verified_at"))
        except DATA_ERRORS:
            scope = {}
            sources["inventory"] = availability("unavailable")
        scope, snapshot, counters, sources["native"] = native_snapshot(self.read_native, scope, now, self.pool)
        now = datetime.now(UTC)
        route, roles = routing_view(self.state, scope, snapshot, sources["native"], now, sources, self.pool)
        sellers = {str(r["supplier_id"]) for r in scope.values()}
        history, route["last_feasible"], sources["history"] = history_view(self.state, sellers, now, hours, self.pool)
        scores, sources["scores"] = score_view(self.state, scope, route, now, self.pool)
        stats, edge, bills, requests = telemetry_view(self.state, scope, now, hours, sources, self.pool)
        policy = document(self.state / "pilot-policy.json")
        report = document(self.state / "status.json")
        if (report.get("model"), report.get("group_id")) != (self.pool.model, self.pool.group_id):
            report = {}
        reported = report.get("procurement")
        continuous = route.get("continuity_first") is True or (
            policy.get("model") == self.pool.model and policy.get("continuity_first") is True) or (
            report.get("profile") == "continuous" or report.get("procurement_mode") == "continuous" or
            isinstance(reported, dict) and reported.get("model") == self.pool.model and reported.get("profile") == "continuous")
        try:
            procurement = procurement_view(self.state, scope, self.pool, now=now, continuous=continuous, report=report)
        except DATA_ERRORS:
            procurement = None
            sources["procurement"] = availability("invalid")
        else:
            sources["procurement"] = availability((procurement or {}).get("read_status", "ok") if procurement else "missing",
                                                  (procurement or {}).get("as_of"))
        measured_budget = (procurement or {}).get("a6_budget") or {}
        continuous = continuous or (procurement or {}).get("profile") == "continuous"
        budget = {"profile": "continuous", "quota_per_usd": measured_budget.get("quota_per_usd")} if continuous else budget_view(self.state)
        if budget and measured_budget and not continuous:
            amounts = {row["allocated_lifetime_units"] for row in measured_budget.get("accounts", {}).values()}
            budget["per_key_units"] = amounts.pop() if len(amounts) == 1 else None
            budget.update({k: measured_budget.get(k) for k in ("used_units", "remaining_units", "allocated_lifetime_units", "unallocated_units")})
        if (
            stats["ledger_age_seconds"] is not None
            and route["interval_seconds"] is not None
            and stats["ledger_age_seconds"] > 2 * route["interval_seconds"] + 30
        ):
            sources["telemetry"] = availability("stale", stats["window_end"])
            for stream in ("edge", "receipts", "native_dispatch"):
                if sources[stream]["ok"]:
                    sources[stream] = availability("stale", stats["window_end"])
        if not sources["native_dispatch"]["ok"] or not sources["edge"]["ok"]:
            stats["native_new_attempts"] = None
        for key, field in (("slots", "concurrency"), ("busy", "busy")):
            values = [row[field] for row in counters.values()] if counters else []
            stats[key] = sum(values) if values and all(n is not None for n in values) else None
        stats["slots_unlimited"] = any(row["concurrency"] == 0 for row in counters.values()) if counters else None
        if stats["slots_unlimited"]:
            stats["slots"] = None
        merchants = []
        colors = self.catalog.colors()
        merchant_colors = {r['supplier_id']:r for r in colors['merchants']}
        for aid, binding in sorted(scope.items(), key=lambda pair: pair[1]["supplier_id"]):
            sid = str(binding["supplier_id"])
            row = {k: binding[k] for k in BINDING}
            row["share"] = (route["weights"] or {}).get(sid)
            row["effective_share"] = (route["effective_weights"] or {}).get(sid)
            row['selection_state'] = (route.get('selection_states') or {}).get(sid)
            row['role'] = roles.get(sid) if row['selection_state']=='selected' else None
            saved = merchant_colors.get(binding['supplier_id']) or {}
            row['selected'] = saved.get('selected')
            row['color'] = saved.get('display_color',colors['neutral'])
            row.update(
                (counters or {}).get(aid, dict.fromkeys(("schedulable", "concurrency", "busy", "priority")))
            )
            row.update(
                scores.get(
                    aid,
                    dict.fromkeys(
                        (
                            "tier",
                            "exclusion_reasons",
                            "market_p50_ttft_ms",
                            "modeled_capacity_per_hour",
                            "local_qualified",
                        )
                    ),
                )
            )
            row.update(
                activity(
                    None if edge is None else [e for e in edge if e["account_id"] == aid],
                    None if bills is None else [r for r in bills if r["account_id"] == aid],
                )
            )
            row["new_count"] = row["new_attempts"]
            if stats["native_new_attempts"] is None:
                row["native_new_attempts"] = None
            row["observed_new_share"] = (100 * row["native_new_attempts"] / stats["native_new_attempts"]
                                         if stats["native_new_attempts"] and row["native_new_attempts"] is not None else None)
            row["a6_quota"] = measured_budget.get("accounts", {}).get(sid)
            row["native_quota"] = ((procurement or {}).get("native_quotas") or {}).get("accounts", {}).get(sid)
            merchants.append(row)
        pressure, sources["pressure"] = pressure_view(self.state, scope, self.pool)
        expected_image = os.getenv("SUB2API_RUNTIME_IMAGE")
        if pressure and continuous and pressure.get("kind") == "isolated_native_direct" and (
                not expected_image or pressure.get("tested_image") != expected_image):
            pressure.update(archival=True, evidence_status="archived_native_image")
            sources["pressure"] = availability("archived", pressure.get("asof"))
        return {
            "generated_at": stamp(now),
            "model": self.pool.model,
            "protocol": self.pool.protocol,
            "group_id": self.pool.group_id,
            "channel_id": self.pool.channel_id,
            "hours": hours,
            "routing": route,
            "stats": stats,
            "merchants": merchants,
            "requests": requests,
            "history": history,
            "pressure": pressure,
            "availability": sources,
            "budget": budget,
            "procurement": procurement,
        }


STATIC = {
    "/": ("site/index.html", "text/html; charset=utf-8"),
    "/index.html": ("site/index.html", "text/html; charset=utf-8"),
}


ASSET_TYPES = {
    "js": "text/javascript; charset=utf-8", "css": "text/css; charset=utf-8",
    "woff2": "font/woff2", "woff": "font/woff", "ttf": "font/ttf",
    "png": "image/png", "svg": "image/svg+xml",
}


def public_asset(path):
    if path in STATIC:
        return STATIC[path]
    match = re.fullmatch(r"/assets/([A-Za-z0-9_-]{1,96}\.([a-z0-9]{2,5}))", path)
    if match and match[2] in ASSET_TYPES:
        return "site/assets/" + match[1], ASSET_TYPES[match[2]]
    return None


class Handler(BaseHTTPRequestHandler):
    timeout = 10
    server_version = "A6Dashboard/1"
    sys_version = ""

    def log_message(self, fmt, *args):
        # Request targets may contain an operator's pasted credential. Keep access logs empty.
        pass

    def reply(self, status, data=b"", mime="application/json; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
        )
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD" and data:
            self.wfile.write(data)

    def do_GET(self):
        try:
            host = self.headers.get_all("Host") or []
            if len(host) != 1 or not re.fullmatch(
                r"(?:127\.0\.0\.1|localhost)(?::[0-9]{1,5})?", host[0], re.IGNORECASE
            ):
                self.reply(403)
                return
            if (
                len(self.path) > 128
                or not self.path.startswith("/")
                or self.path.startswith("//")
                or "%" in self.path
                or "#" in self.path
                or self.headers.get("Content-Length", "0") != "0"
                or self.headers.get_all("Transfer-Encoding")
            ):
                self.reply(400)
                return
            target = urlsplit(self.path)
            if self.path == "/healthz":
                self.reply(200, b'{"status":"ok"}')
                return
            auth = self.headers.get_all("Authorization") or []
            if len(auth) != 1 or not auth[0].isascii() or not hmac.compare_digest(auth[0], self.server.authorization):
                self.reply(401)
                return
            asset = public_asset(target.path)
            if asset and not target.query:
                name, mime = asset
                with (HERE / name).open("rb") as f:
                    data = f.read((2 << 20) + 1)
                require(len(data) <= 2 << 20)
                self.reply(200, data, mime)
                return
            if target.path == "/favicon.ico" and not target.query:
                self.reply(204)
                return
            if target.path not in ("/api/overview", "/api/insights", "/api/models", "/api/model", "/api/colors", "/api/color-selections"):
                self.reply(404)
                return
            args = parse_qsl(target.query, keep_blank_values=True, max_num_fields=2)
            if target.path in ('/api/colors','/api/color-selections'):
                require(not args)
            query = dict(args)
            if len(query) != len(args) or set(query) - ({"model", "hours"} if target.path == "/api/model" else {"hours"}):
                self.reply(400)
                return
            require(query.get("hours", "24") in ("1", "6", "24"))
            hours = int(query.get("hours", "24"))
            if target.path == "/api/model":
                require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,78}", query.get("model", "")))
        except FileNotFoundError:
            self.reply(404)
            return
        except DATA_ERRORS:
            self.reply(400)
            return
        from live.dashboard.portfolio import UnknownModel
        try:
            if target.path == "/api/insights":
                body = self.server.insights_bytes(hours)
            elif target.path == "/api/models":
                body = self.server.portfolio_bytes(hours)
            elif target.path == "/api/model":
                body = self.server.portfolio_bytes(hours, query["model"])
            elif target.path == '/api/colors':
                body = json.dumps(self.server.app.catalog.colors(),ensure_ascii=False,allow_nan=False,separators=(',',':')).encode()
            elif target.path == '/api/color-selections':
                from live.dashboard.portfolio import color_selections

                body = json.dumps(color_selections(self.server.app),ensure_ascii=False,allow_nan=False,separators=(',',':')).encode()
            else:
                body = self.server.overview_bytes(hours)
        except UnknownModel:
            self.reply(404, b'{"error":"unknown_model"}')
            return
        except (ImportError, *DATA_ERRORS):
            self.reply(503, b'{"error":"observation_unavailable"}')
            return
        self.reply(200, body)

    def reject(self):
        self.reply(405)

    do_POST = do_PATCH = do_PUT = do_DELETE = do_CONNECT = do_TRACE = do_OPTIONS = do_HEAD = reject


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 32

    def __init__(self, app, port):
        self.app = app
        self.authorization = observer_authorization()
        self.capacity = threading.BoundedSemaphore(12)
        self.cache_lock = threading.Lock()
        self.cache = {}
        self.insights_lock = threading.Lock()
        self.insights_cache = {}
        super().__init__(("127.0.0.1", port), Handler)

    def process_request(self, req, peer):
        if not self.capacity.acquire(blocking=False):
            self.shutdown_request(req)
            return
        try:
            super().process_request(req, peer)
        except BaseException:
            self.capacity.release()
            raise

    def process_request_thread(self, req, peer):
        try:
            super().process_request_thread(req, peer)
        finally:
            self.capacity.release()

    def overview_bytes(self, hours):
        # Coalesce readers only until the committed native policy or an active native hold changes.
        with self.cache_lock:
            until, cached = self.cache.get(hours, (0, None))
            if time.monotonic() < until:
                return cached
            view = self.app.overview(hours)
            ttl = 2.0
            route = view["routing"]
            now = datetime.now(UTC)
            if route["native_verified_at"]:
                ttl = min(ttl, (instant(route["expires_at"]) - now).total_seconds())
                if ttl <= 0:
                    # The sources were valid at collection and expired while the ledgers were being read.
                    route.update(
                        state="expired", serving=False, effective_weights=None, native_verified_at=None
                    )
                    for merchant in view["merchants"]:
                        merchant["effective_share"] = None
                elif route.get("next_health_change_at"):
                    ttl = min(ttl, (instant(route["next_health_change_at"]) - now).total_seconds())
            data = json.dumps(view, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
            self.cache[hours] = (time.monotonic() + max(0, ttl), data)
            return data

    def insights_bytes(self, hours):
        with self.insights_lock:
            overview = json.loads(self.overview_bytes(hours))
            when = overview["generated_at"]
            previous, data = self.insights_cache.get(hours, (None, None))
            if previous != when:
                insights = self.app.insights(hours, overview)
                data = json.dumps(insights, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
                self.insights_cache[hours] = when, data
            return data

    def portfolio_bytes(self, hours, name=None):
        primary = None
        if name is None or name == self.app.pool.model:
            try:
                primary = json.loads(self.overview_bytes(hours))
            except DATA_ERRORS:
                pass
        doc = self.app.models(hours, primary) if name is None else self.app.model(name, hours, primary)
        return json.dumps(doc, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def make_server(app, port=8001):
    return Server(app, port)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--state", type=Path, required=True)
    p.add_argument("--admin-url", default=BROKER_ORIGIN)
    p.add_argument("--broker-key-file", type=Path, help="operator-owned file with a read-only SUB2API_ADMIN_KEY")
    p.add_argument("--native-pools", type=Path, help="deployment-owned JSON registry of additional dedicated native pool bindings")
    p.add_argument("--port", type=int, default=8001)
    p.add_argument('--workspace-config',type=Path,default=os.getenv('WORKSPACE_CONFIG_PATH','/run/a6-workspace/models.json'))
    args = p.parse_args()
    state = args.state.resolve()
    def read_native(pool):
        if args.broker_key_file:
            return Broker(args.admin_url, args.broker_key_file, pool)
        def unconfigured():
            raise ValueError("The native read broker is not configured.")
        return unconfigured

    pools = []
    if args.native_pools:
        from live.dashboard.portfolio import MAX_MODELS, model_key

        spec = document(args.native_pools.resolve())
        require(spec.get('version') == 1 and isinstance(spec.get('pools'),list) and len(spec['pools']) <= MAX_MODELS)
        for row in spec['pools']:
            pool = NativePool(row['model'],row['protocol'],row['group_id'],row['channel_id'])
            directory = state/'native-pools'/model_key(pool.model)
            require(directory.resolve() == directory and directory.is_dir())
            pools.append(Overview(directory, read_native(pool),pool))
    config = Path(args.workspace_config)
    require(config.is_absolute() and config.name=='models.json')
    with make_server(Overview(state, read_native(PILOT), additional_pools=pools, workspace=config.parent), args.port) as httpd:
        httpd.serve_forever()


if __name__ == "__main__":
    main()
