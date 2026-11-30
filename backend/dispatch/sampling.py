"""Collect native attempts, usage and token-scoped buyer settlements for each registered model."""

import argparse
import json
import math
import os
import re
import signal
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import httpx

from dispatch import a6_bind, billing_join as bj, reconcile as rc
from dispatch.broker.scope import (
    ENDPOINTS,
    IDENTITY,
    PROTOCOLS,
    model_hash,
    private_bytes,
    read_scopes,
    usage_in_pool,
)
from dispatch.dispatch_config import ACTIVE_MODEL, API_ORIGIN, CHANNEL_ID, GROUP_ID, native_origin
from dispatch.monitor import telemetry as tm
from dispatch.monitor.storage import lock, native_dispatch_window, save_lines

SOURCE_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    bj.SourceUnavailable,
    httpx.HTTPError,
)
BILL_FIELDS = (
    "status",
    "token_id",
    "actual_channel_id",
    "fallback_used",
    "route_evidence",
    "settlement",
    "quota_units",
    "cost_usd",
    "charge_id",
    "a6_request_sha256",
)
MONEY = ("quota_units", "cost_usd", "charge_id", "prompt_tokens", "completion_tokens")
SOURCES = ("native_dispatch", "native_usage", "native_ops")
KEYS = {
    "SUB2API_ADMIN_KEY",
    "SUB2API_ADMIN_TOKEN",
    "A6_USER_ID",
    "A6_SYSTEM_ACCESS_TOKEN",
    "A6_QUOTA_UNITS_PER_USD",
}


def credentials():
    values = {k: v for k, v in os.environ.items() if k in KEYS and v}
    path = os.getenv("A6_SAMPLING_CREDENTIALS_FILE") or os.getenv("A6_EXPOSURE_CREDENTIALS_FILE")
    if path:
        raw = private_bytes(path, 64 << 10).decode()
        if raw.lstrip().startswith("{"):
            supplied = rc.decode_json(raw)
        else:
            supplied = {}
            for line in raw.splitlines():
                k, equals, v = line.strip().partition("=")
                if k in KEYS and equals:
                    rc.need(k not in supplied, "duplicate sampling credential")
                    supplied[k] = v
        values.update({k: str(v) for k, v in supplied.items() if k in KEYS and v})
    return values


def response_json(client, address, *, headers, params=None):
    with client.stream("GET", address, headers=headers, params=params) as res:
        res.raise_for_status()
        buf = bytearray()
        for chunk in res.iter_bytes(64 << 10):
            rc.need(len(buf) + len(chunk) <= 8 << 20, "ledger response too large")
            buf.extend(chunk)
    return bj.decode(buf)


class NativeLedger:
    """Expose precisely the three GETs the accounting worker needs."""

    def __init__(self, config, http):
        key, token = config.get("SUB2API_ADMIN_KEY"), config.get("SUB2API_ADMIN_TOKEN")
        rc.need(bool(key) != bool(token), "expected one native read credential")
        self.headers = {"x-api-key": key} if key else {"Authorization": "Bearer " + token}
        self.http = http

    def call(self, method, path):
        rc.need(
            method == "GET"
            and path.partition("?")[0]
            in ("/admin/usage", "/admin/ops/requests", "/admin/ops/upstream-errors"),
            "unexpected native operation",
        )
        envelope = response_json(self.http, native_origin() + "/api/v1" + path, headers=self.headers)
        rc.need(
            type(envelope.get("code")) is int
            and envelope["code"] == 0
            and isinstance(envelope.get("data"), dict),
            "invalid native response",
        )
        return envelope["data"]


class BuyerLedger:
    def __init__(self, config, http):
        uid, key = config.get("A6_USER_ID"), config.get("A6_SYSTEM_ACCESS_TOKEN")
        rc.need(
            isinstance(uid, str) and re.fullmatch(r"[1-9][0-9]*", uid) and key, "buyer ledger unavailable"
        )
        self.http = http
        self.headers = {"New-Api-User": uid, "Authorization": key}

    def call(self, method, path, query=None):
        rc.need(
            method == "GET" and path in ("/api/log/self/incremental", "/api/status"),
            "unexpected buyer operation",
        )
        headers = self.headers if path == "/api/log/self/incremental" else {}
        envelope = response_json(self.http, API_ORIGIN + path, params=query, headers=headers)
        rc.need(
            envelope.get("success") is True and isinstance(envelope.get("data"), dict),
            "invalid buyer response",
        )
        return envelope["data"]


def read_rows(path, time_key, cutoff, pool):
    if not path.exists():
        return []
    rows = []
    with path.open("rb") as handle:
        for line in handle:
            row = rc.decode_json(line)
            bound = pool.accounts.get(row.get("account_id"))
            if (
                row.get("model") == pool.model
                and row.get("protocol") == pool.protocol
                and row.get("group_id") == pool.group_id
                and row.get("policy_channel_id") == pool.channel_id
                and bound
                and all(row.get(k) == bound[k] for k in IDENTITY)
                and row.get("token_id") == bound.get("token_id")
                and rc.instant(row[time_key]) >= cutoff
            ):
                rows.append(row)
    return rows


def call_source(states, name, fn):
    try:
        value = fn()
    except SOURCE_ERRORS:
        states[name] = False
        return None
    states[name] = True
    return value


def select_audit(rows, usage, pool):
    # Older Responses logs omitted the wire protocol. For other deployments require a matching native usage row.
    native_ids = {(r.get("request_id"), r["account_id"]) for r in usage}
    legacy = (pool.model, pool.protocol, pool.group_id, pool.channel_id) == (
        ACTIVE_MODEL,
        "responses",
        GROUP_ID,
        CHANNEL_ID,
    )
    by_id, conflicts = {}, set()
    for r in rows or ():
        aid = r.get("account_id")
        bound = pool.accounts.get(aid)
        rid = r.get("request_id")
        if not (
            bound
            and bj.identifier(rid)
            and rid == r.get("native_client_request_id")
            and r.get("source") == "sub2_native"
            and r.get("model") == pool.model
            and r.get("group_id") == pool.group_id
            and r.get("policy_channel_id") == pool.channel_id
            and all(type(r.get(k)) is int and r[k] == bound[k] for k in IDENTITY)
            and ("token_id" not in r or r["token_id"] == bound.get("token_id"))
        ):
            continue
        wire = r.get("protocol")
        if wire not in (PROTOCOLS[pool.protocol], pool.protocol):
            if wire is not None or not (legacy or ("client:" + rid, aid) in native_ids):
                continue
        if rid in by_id and r != by_id[rid]:
            conflicts.add(rid)
        by_id[rid] = r
    return [row for rid, row in by_id.items() if rid not in conflicts]


def native_usage(admin, pool, start, end, limit):
    # The native endpoint takes inclusive calendar dates. Stop descending pages once they predate the overlap.
    from urllib.parse import urlencode

    query = dict(
        group_id=pool.group_id,
        timezone="UTC",
        start_date=start.date().isoformat(),
        end_date=end.date().isoformat(),
        exact_total="true",
        sort_by="created_at",
        sort_order="desc",
        page_size=100,
    )
    seen, rows, total, previous = set(), [], None, None
    for page in range(1, limit + 1):
        data = admin.call("GET", "/admin/usage?" + urlencode(dict(query, page=page)))
        batch, count = data.get("items"), data.get("total")
        rc.need(
            bj.integer(count)
            and total in (None, count)
            and data.get("page") == page
            and data.get("page_size") == 100
            and isinstance(batch, list)
            and len(batch) == min(100, max(0, count - len(seen))),
            "incomplete native usage page",
        )
        total = count
        for row in batch:
            i = rc.positive_id(row.get("id"), "native usage row")
            when = rc.instant(row["created_at"])
            rc.need(i not in seen and (previous is None or when <= previous), "native usage moved")
            previous = when
            seen.add(i)
            if start <= when < end and usage_in_pool(row, pool):
                rows.append(dict(row, model=pool.model))
        if len(seen) == count or (previous and previous < start):
            return rows
    raise ValueError("native usage page limit reached")


def finalize_bill(info, bill_rows, unavailable):
    if info.get("a6_request_sha256"):
        info.setdefault("mismatch", info["status"] in bj.KNOWN_MISMATCH)
    if info.get("status") == "verified":
        matches = [r for r in bill_rows if r["token_id"] == info.get("token_id")]
        ids = {r["id"] for r in matches}
        if len(ids) == 1 and all(r.get("model_name") for r in matches):
            info["charge_id"] = ids.pop()
        else:
            info["status"] = "a6_ambiguous" if len(ids) != 1 else "a6_model_unknown"
    if info.get("token_id") in unavailable and info.get("status") == "a6_log_missing":
        info["status"] = "a6_read_unavailable"
    if info.get("status") != "verified":
        for k in MONEY:
            info.pop(k, None)


def scoped_failure_rows(inputs, edges, usage, inventory, tokens, pool):
    if inputs is None:
        return []
    requests, upstream = inputs
    upstream = [
        r
        for r in upstream
        if r.get("error_owner") == "provider"
        and r.get("phase") == "upstream"
        and r.get("model") == pool.model
        and r.get("upstream_model") in (None, "", pool.model)
        and r.get("inbound_endpoint") == ENDPOINTS[pool.protocol]
        and r.get("upstream_endpoint") in (None, "", ENDPOINTS[pool.protocol])
    ]
    # Every upstream error must refer to the same final request. Recovered failures are not extra attempts.
    by_id = {r["id"]: r for r in upstream}
    eligible = []
    final_by_id = {}
    for row in requests:
        r = by_id.get(row.get("error_id"))
        if not r or r.get("request_id") != row.get("request_id") or not bj.identifier(row.get("request_id")):
            continue
        if row.get("model") == pool.model:
            eligible.append(row)
            final_by_id[row["error_id"]] = row
    success = {(r["account_id"], r.get("request_id")) for r in usage}
    result = []
    for row in tm.provider_failures(eligible, upstream, edges, inventory, tokens):
        error_id = int(row["request_id"].removeprefix("ops-final-"))
        native = by_id[error_id]
        final = final_by_id[error_id]
        duration = final.get("duration_ms")
        row["duration_ms"] = duration if bj.integer(duration) else None
        if row["duration_ms"] is not None:
            row["ts"] = rc.stamp(rc.instant(final["created_at"]) - timedelta(milliseconds=duration))
        row["stream"] = final.get("stream") if type(final.get("stream")) is bool else None
        if row["stream"] is True and bj.integer(final.get("first_token_ms")):
            row["ttft_ms"] = final["first_token_ms"]
        rid = native["request_id"]
        if any((row["account_id"], ref) in success for ref in (rid, "client:" + rid)):
            continue
        row["request_id"] = tm.reference(row["request_id"])
        row["native_ref_sha256"] = tm.reference(rid.removeprefix("client:"))
        result.append(row)
    return result


def extra_meter(row, receipt):
    """Sub2API stores uncached input separately from cache reads and writes. Billing can record partial output."""
    request = row.get("request_id")
    if not bj.identifier(request):
        return None
    rid = tm.reference(request.removeprefix("client:"))
    duration = row.get("duration_ms")
    at = rc.instant(row["created_at"])
    if bj.integer(duration):
        at -= timedelta(milliseconds=duration)
    event = {k: receipt[k] for k in (*IDENTITY, "token_id")}
    event.update(
        request_id=rid,
        source="sub2api_usage",
        ts=rc.stamp(at),
        outcome="unknown",
        upstream_attempted=True,
        stream=row.get("stream"),
        native_ref_sha256=rid,
    )
    for source, out in (
        ("output_tokens", "output_tokens"),
        ("cache_read_tokens", "cached_input_tokens"),
        ("cache_creation_tokens", "cache_creation_input_tokens"),
        ("first_token_ms", "ttft_ms"),
        ("duration_ms", "duration_ms"),
    ):
        if bj.integer(row.get(source)):
            event[out] = row[source]
    parts = [row.get(k) for k in ("input_tokens", "cache_read_tokens", "cache_creation_tokens")]
    if all(bj.integer(v) for v in parts):
        event["input_tokens"] = sum(parts)
    event["billing_join"] = {
        **{k: receipt[k] for k in BILL_FIELDS if k in receipt},
        "count_attempt": True,
        "native_account_id": row["account_id"],
        "mismatch": receipt["status"] in bj.KNOWN_MISMATCH,
    }
    return event


def preserve_bill(current, previous):
    if not previous:
        return
    k = "billing_join"
    before, now = previous[k], current[k]
    if (
        before["status"] in ({"verified"} | bj.KNOWN_MISMATCH)
        and now["status"]
        in ("native_read_unavailable", "native_usage_missing", "a6_read_unavailable", "a6_log_missing")
        and now.get("a6_request_sha256") in (None, before.get("a6_request_sha256"))
    ):
        current[k] = dict(before, last_read_status=now["status"])


def restore_legacy_outcomes(state, pool, events, cutoff, end):
    """Keep pre-migration edge measurements when independently linked to the same paid native request."""
    if not pool.legacy_accounts or not (state / "enriched.jsonl").is_file():
        return

    def receipt_key(row):
        account = pool.accounts.get(row.get("account_id"))
        info = row.get("billing_join") or {}
        if (
            row.get("model") != pool.model
            or row.get("protocol", "responses") != "responses"
            or row.get("group_id", pool.group_id) != pool.group_id
            or row.get("policy_channel_id", pool.channel_id) != pool.channel_id
            or row.get("account_id") not in pool.legacy_accounts
            or not account
            or not all(row.get(k) == account[k] for k in IDENTITY)
            or row.get("token_id") != account.get("token_id")
            or row.get("token_id") != info.get("token_id")
            or info.get("native_account_id") != row["account_id"]
            or info.get("status") != "verified"
            or info.get("actual_channel_id") != account["channel_id"]
            or info.get("fallback_used") is not False
            or info.get("settlement") not in ("incremental", "exported_detail")
            or not re.fullmatch(r"[0-9a-f]{64}", info.get("a6_request_sha256") or "")
        ):
            return None
        return row["account_id"], row["token_id"], info["a6_request_sha256"]

    candidates = defaultdict(list)
    for event in events.values():
        if event.get("source") == "sub2api_usage" and (key := receipt_key(event)):
            candidates[key].append(event)
    if not candidates:
        return
    previous, ambiguous = {}, set()
    with (state / "enriched.jsonl").open("rb") as handle:
        for line in handle:
            old = rc.decode_json(line)
            if old.get("source") != "legacy_edge" or not cutoff <= rc.instant(old["ts"]) <= end:
                continue
            key = receipt_key(old)
            if key not in candidates:
                continue
            if key in previous and previous[key] != old:
                ambiguous.add(key)
            previous[key] = old
    for key, old in previous.items():
        if len(candidates[key]) != 1 or key in ambiguous:
            continue
        (current,) = candidates[key]
        # Preserve the new normalized request identity and the independently replayed native/A6 billing join.
        # Only the legacy edge observed this request's terminal outcome and wire timing.
        for name in (
            "plan_version",
            "route_kind",
            "stream",
            "http_status",
            "terminal",
            "outcome",
            "ttft_ms",
            "duration_ms",
            "upstream_attempted",
            "input_tokens",
            "output_tokens",
            "cached_input_tokens",
            "cache_creation_input_tokens",
            "fault_scope",
            "price_micros",
            "ts",
        ):
            if old.get(name) is not None:
                current[name] = old[name]
        current["source"] = "legacy_edge"


def collect(state, folder, pool, native, buyer, now, quota, window, limit):
    context = dict(
        model=pool.model, protocol=pool.protocol, group_id=pool.group_id, policy_channel_id=pool.channel_id
    )
    members = list(pool.accounts.values())
    tokens = {str(r["account_id"]): r["token_id"] for r in members if "token_id" in r}
    inventory = dict(
        version=1,
        accounts=members,
        verified_at=pool.verified_at,
        allow_unknown_tokens=True,
        tokens_by_account=True,
        **context,
    )
    end = now.replace(microsecond=0) - timedelta(seconds=15)
    cutoff = end - timedelta(hours=window)
    marker = folder / "telemetry.json"
    old = rc.read_json(marker) if marker.exists() else {}
    ownership = rc.revision(
        [[r.get(k) for k in (*IDENTITY, "token_id")] for r in sorted(members, key=lambda r: r["account_id"])]
    )
    if pool.legacy_accounts:
        # A worker that previously saw canonical rows only must replay the full history once.
        ownership = rc.revision([ownership, sorted(pool.legacy_accounts)])
    continuing = old.get("binding_revision") == ownership and all(old.get(k) == v for k, v in context.items())
    start = cutoff
    if continuing and old.get("complete_through"):
        start = max(cutoff, min(end, rc.instant(old["complete_through"])) - timedelta(minutes=15))
    states = {}
    old_sources = old.get("source_through", {}) if continuing else {}
    source_through = dict(old_sources)

    def since(stage):
        if stage not in source_through:
            return start
        return max(cutoff, min(end, rc.instant(source_through[stage])) - timedelta(minutes=15))

    receipts = {
        r["native_id"]: r for r in read_rows(folder / "native-receipts.jsonl", "created_at", cutoff, pool)
    }
    events = {r["request_id"]: r for r in read_rows(folder / "enriched.jsonl", "ts", cutoff, pool)}
    # Receipt delivery and usage ingestion can lag on different days. Retry unconfirmed joins
    # even after the normal overlap has moved forward. A stable routing mismatch is final evidence.
    unsettled = {
        "a6_log_missing",
        "a6_read_unavailable",
        "native_usage_missing",
        "native_read_unavailable",
        "a6_settlement_unconfirmed",
        "a6_consumption_missing",
    }
    pending_from = {}
    for item in [*receipts.values(), *events.values()]:
        info = item.get("billing_join", item)
        if item.get("token_id") and info.get("status") in unsettled:
            at = rc.instant(item.get("created_at", item.get("ts"))) - timedelta(seconds=30)
            tid = item["token_id"]
            pending_from[tid] = min(pending_from.get(tid, end), max(at, cutoff))
    usage_start = min([since("native_usage"), *pending_from.values()])
    usage = call_source(states, "native_usage", lambda: native_usage(native, pool, usage_start, end, limit))

    def audit():
        rc.need((state / "native-dispatch").is_dir(), "native audit unavailable")
        return native_dispatch_window(state, since("native_dispatch"), end, pool.model, 128 << 20)

    raw = call_source(states, "native_dispatch", audit)
    edges = select_audit(raw, usage or (), pool)
    inputs = call_source(
        states,
        "native_ops",
        lambda: tm.native_error_window(native, inventory, since("native_ops"), end, limit),
    )
    buyer_rows, unavailable, through, delays, pending = [], set(), [], [], False
    for stage in SOURCES:
        if states[stage]:
            source_through[stage] = rc.stamp(end)
    buyer_blocked = False
    for tid in tokens.values():
        if buyer_blocked:
            unavailable.add(tid)
            continue
        ledger_stage = f"buyer_{tid}"
        ledger_start = min(since(ledger_stage), pending_from.get(tid, end))
        try:
            detail = bj.incremental_window(
                lambda path, query: buyer.call("GET", path, query),
                int(ledger_start.timestamp()),
                math.ceil(end.timestamp()),
                limit,
                token_id=tid,
            )
        except SOURCE_ERRORS as exc:
            unavailable.add(tid)
            buyer_blocked = isinstance(exc, httpx.TransportError) or (
                isinstance(exc, httpx.HTTPStatusError)
                and (exc.response.status_code in (401, 429) or exc.response.status_code >= 500)
            )
            continue
        settled = min(end, datetime.fromtimestamp(detail["data_through"], timezone.utc))
        source_through[ledger_stage] = rc.stamp(settled)
        buyer_rows.extend(detail["rows"])
        through.append(detail["data_through"])
        delays.append(detail["settlement_delay_seconds"])
        pending |= detail["pending"]
    states["a6_billing"] = not unavailable and len(tokens) == len(members)
    joined = tm.join_window(edges, usage, buyer_rows, inventory, tokens, quota)
    bills = bj.index_rows(buyer_rows)
    native_by_id = {r["id"]: r for r in usage or ()}
    current_events = {}
    for evt in joined["events"]:
        rid = tm.reference(evt["request_id"])
        evt.pop("native_client_request_id", None)
        evt.pop("upstream_request_id", None)
        info = evt["billing_join"]
        upstream = info.pop("upstream_request_id", None)
        if upstream:
            info["a6_request_sha256"] = tm.reference(upstream)
        finalize_bill(info, bills(upstream), unavailable)
        evt.update(context, request_id=rid, native_ref_sha256=rid)
        if pool.protocol == "messages":
            # Anthropic's wire count excludes both cache buckets. OpenAI's wire count includes them.
            buckets = [
                evt.get(k) for k in ("input_tokens", "cached_input_tokens", "cache_creation_input_tokens")
            ]
            evt["input_tokens"] = sum(buckets) if all(bj.integer(v) for v in buckets) else None
        member = pool.accounts[evt["account_id"]]
        prices = member.get("price_micros")
        evt.pop("price_micros", None)
        if (
            pool.revision
            and evt.get("plan_version") == member.get("applied_revision") == pool.revision
            and member.get("pricing_currency") == "USD"
            and member.get("pricing_unit") == "per_1m_tokens"
            and member.get("charge_type") in ("token", "per_token")
            and isinstance(prices, dict)
            and all(bj.integer(prices.get(k)) for k in a6_bind.PRICE_FIELDS)
        ):
            evt["price_micros"] = {k: prices[k] for k in a6_bind.PRICE_FIELDS}
        before = events.get(rid)
        if before and all(evt.get(k) == before.get(k) for k in (*IDENTITY, "token_id", "ts", "plan_version")):
            preserve_bill(evt, before)
            if "price_micros" in before:
                evt.setdefault("price_micros", before["price_micros"])
        current_events[rid] = evt
    request_counts = Counter(r.get("request_id") for r in usage or ())
    for receipt in joined["ledger"]:
        row = native_by_id[receipt["native_id"]]
        receipt.update(context)
        receipt["native_account_id"] = row["account_id"]
        value = row.get("actual_cost")
        if type(value) in (float, int) and math.isfinite(value) and value >= 0:
            receipt["native_customer_actual_cost_usd"] = str(value)
        finalize_bill(receipt, bills(row.get("upstream_request_id")), unavailable)
        prior = receipts.get(receipt["native_id"])
        if (
            prior
            and prior["status"] in ({"verified"} | bj.KNOWN_MISMATCH)
            and receipt["status"] in ("a6_read_unavailable", "a6_log_missing")
            and all(
                receipt.get(k) == prior.get(k)
                for k in (*IDENTITY, "token_id", "native_request_sha256", "a6_request_sha256")
            )
        ):
            receipt.update(
                {k: prior[k] for k in BILL_FIELDS if k in prior}, last_read_status=receipt["status"]
            )
        receipts[receipt["native_id"]] = receipt
        meter = extra_meter(row, receipt)
        if not meter or request_counts[row.get("request_id")] != 1:
            continue
        rid = meter["request_id"]
        before = events.get(rid)
        if rid in current_events:
            # Fill gaps only from the same native usage identity. Wire timing wins.
            evt = current_events[rid]
            if evt["account_id"] == meter["account_id"]:
                for k in (
                    "input_tokens",
                    "output_tokens",
                    "cached_input_tokens",
                    "cache_creation_input_tokens",
                    "ttft_ms",
                ):
                    if evt.get(k) is None and k in meter:
                        evt[k] = meter[k]
            continue
        if before and before["source"] == "sub2_native":
            if all(before.get(k) == meter.get(k) for k in (*IDENTITY, "token_id")):
                updated = dict(before, billing_join=meter["billing_join"])
                preserve_bill(updated, before)
                current_events[rid] = updated
        else:
            current_events[rid] = dict(meter, **context)
    events.update(current_events)
    # Keep accounting of all token-scoped model charges, including ones that have no native receipt.
    charges = {
        (r["token_id"], r["charge_id"]): r
        for r in read_rows(folder / "charges.jsonl", "created_at", cutoff, pool)
    }
    by_token = {r["token_id"]: r for r in members if "token_id" in r}
    for bill in buyer_rows:
        if bill.get("model_name") != pool.model:
            continue
        b = by_token[bill["token_id"]]
        ident = (bill["token_id"], bill["id"])
        ref = tm.reference(bill.get("request_id"))
        old_charge = charges.get(ident)
        conflicts = set(old_charge.get("conflicting_references", [])) if old_charge else set()
        if old_charge and old_charge["a6_request_sha256"] != ref:
            conflicts.update((old_charge["a6_request_sha256"], ref))
        charges[ident] = dict(
            **context,
            **{k: b[k] for k in (*IDENTITY, "token_id")},
            charge_id=bill["id"],
            a6_request_sha256=ref,
            conflicting_references=sorted(r for r in conflicts if r),
            created_at=rc.stamp(datetime.fromtimestamp(bill["created_at"], timezone.utc)),
            quota_units=bill.get("quota"),
        )
    # Protect historical joins as well as this poll. Upstream IDs and individual charge IDs
    # are independent identities. Neither can attach one paid transaction to two attempts.
    owners, charge_owners = defaultdict(set), defaultdict(set)
    for r in receipts.values():
        if r.get("a6_request_sha256"):
            owners[(r.get("token_id"), r["a6_request_sha256"])].add(r["native_id"])
        if r.get("charge_id"):
            charge_owners[(r.get("token_id"), r["charge_id"])].add(r["native_id"])
    disputed = {(c["token_id"], ref) for c in charges.values() for ref in c.get("conflicting_references", ())}
    for info in [*receipts.values(), *(e["billing_join"] for e in events.values())]:
        ref_key = (info.get("token_id"), info.get("a6_request_sha256"))
        log_key = (info.get("token_id"), info.get("charge_id"))
        if ref_key in disputed or len(owners[ref_key]) > 1 or len(charge_owners[log_key]) > 1:
            info.update(status="a6_request_reused", mismatch=False)
            for k in MONEY:
                info.pop(k, None)
    restore_legacy_outcomes(state, pool, events, cutoff, end)
    failures = {r["request_id"]: r for r in read_rows(folder / "health-attempts.jsonl", "ts", cutoff, pool)}
    for error in scoped_failure_rows(inputs, edges, usage or (), inventory, tokens, pool):
        failures[error["request_id"]] = dict(error, **context)
    # An audit, final usage and an Ops error can arrive on different polls.
    failures = [r for r in failures.values() if r.get("native_ref_sha256") not in events]
    known_costs = defaultdict(Decimal)
    for r in receipts.values():
        if "native_customer_actual_cost_usd" in r:
            known_costs[str(r["supplier_id"])] += Decimal(r["native_customer_actual_cost_usd"])
    watermark = min(through, default=None)
    complete = all(states.values())
    completed = (
        min(end, datetime.fromtimestamp(watermark, timezone.utc))
        if complete and watermark is not None
        else None
    )
    previous_end = old.get("complete_through") if continuing else None
    report = dict(
        **context,
        status="observed" if complete else "partial",
        verified_at=rc.stamp(now),
        start=rc.stamp(cutoff),
        end=rc.stamp(end),
        sampled_from=rc.stamp(start),
        sources=states,
        complete_through=rc.stamp(completed) if completed else previous_end,
        source_through=source_through,
        binding_revision=ownership,
        native_dispatch_available=states["native_dispatch"],
        edge_attempts=len(events),
        native_usage_rows=len(receipts) if states["native_usage"] else None,
        native_receipt_status=dict(Counter(r["status"] for r in receipts.values())),
        edge_join_status=dict(Counter(r["billing_join"]["status"] for r in events.values())),
        provider_consumption_rows=len(charges) if states["a6_billing"] else None,
        provider_consumption_without_native=sum(
            (r["token_id"], r["a6_request_sha256"]) not in owners for r in charges.values()
        )
        if states["native_usage"] and states["a6_billing"]
        else None,
        provider_quota_units=sum(r["quota_units"] for r in charges.values())
        if states["a6_billing"] and all(bj.integer(r["quota_units"]) for r in charges.values())
        else None,
        native_customer_actual_cost_by_supplier={k: format(v, "f") for k, v in known_costs.items()},
        billing_unavailable_suppliers=sorted(
            r["supplier_id"] for r in members if r.get("token_id") in unavailable or not r.get("token_id")
        ),
        a6_data_through=watermark if states["a6_billing"] else None,
        a6_settlement_delay_seconds=max(delays, default=None),
        a6_settlement_pending=pending if states["a6_billing"] else None,
    )
    return (
        inventory,
        report,
        (
            ("enriched.jsonl", events.values()),
            ("health-attempts.jsonl", failures),
            ("native-receipts.jsonl", receipts.values()),
            ("charges.jsonl", charges.values()),
        ),
    )


def sample_model(
    state, spec, *, native=None, buyer=None, now=None, quota_per_usd=None, window_hours=24, max_pages=40
):
    state = Path(state)
    name = spec["model"]
    pool = read_scopes(state, include_legacy=False).get(name)
    if not pool or pool.protocol != spec.get("protocol"):
        return {"status": "unregistered", "model": name}
    folder = state / "models" / model_hash(name)[:24]
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    rc.need(
        type(window_hours) is int and 1 <= window_hours <= 14 * 24 and 1 <= max_pages <= 500,
        "invalid sample window",
    )
    with (
        lock(folder / ".sampling.lock"),
        httpx.Client(trust_env=False, follow_redirects=False, timeout=10) as http,
    ):
        if native is None or buyer is None:
            try:
                config = credentials()
            except (ValueError, OSError):
                config = {}
            if native is None:
                try:
                    native = NativeLedger(config, http)
                except ValueError:
                    pass
            if buyer is None:
                try:
                    buyer = BuyerLedger(config, http)
                except ValueError:
                    pass
            quota_per_usd = quota_per_usd or config.get("A6_QUOTA_UNITS_PER_USD")
            if quota_per_usd is None and buyer is not None:
                try:
                    status = buyer.call("GET", "/api/status")
                    if bj.integer(status.get("quota_per_unit"), 1):
                        quota_per_usd = status["quota_per_unit"]
                except SOURCE_ERRORS:
                    pass
        quota = Decimal(str(quota_per_usd)) if quota_per_usd is not None else None
        inventory, report, artifacts = collect(
            state, folder, pool, native, buyer, now or rc.now_utc(), quota, window_hours, max_pages
        )
        if read_scopes(state, include_legacy=False).get(name) != pool:
            return {"model": name, "status": "scope_changed"}
        rc.atomic_json(folder / "inventory.json", inventory)
        for filename, values in artifacts:
            save_lines(folder / filename, values)
        rc.atomic_json(folder / "telemetry.json", report)
        return report


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("watch", "once"))
    p.add_argument("--state", type=Path, required=True)
    p.add_argument("--interval", type=int, default=120)
    p.add_argument("--window-hours", type=int, default=24)
    args = p.parse_args(argv)
    if not (1 <= args.interval <= 86400 and 1 <= args.window_hours <= 336):
        p.error("invalid interval or window")
    os.umask(0o077)
    stop = threading.Event()
    if args.action == "watch":
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stop.set())

    def sample(pool):
        try:
            report = sample_model(
                args.state, {"model": pool.model, "protocol": pool.protocol}, window_hours=args.window_hours
            )
            status = report["status"]
        except Exception as exc:
            # Each registry and source is independent. Never log a remote exception body or URI.
            status = type(exc).__name__
        print(json.dumps({"model": pool.model, "status": status}), flush=True)
        return status

    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="native-telemetry") as workers:
        if args.action == "once":
            results = workers.map(sample, read_scopes(args.state, include_legacy=False).values())
            return int(any(status != "observed" for status in list(results)))
        running, next_poll = {}, {}
        while not stop.is_set():
            now = time.monotonic()
            for name, job in list(running.items()):
                if job.done():
                    job.result()
                    del running[name]
                    next_poll[name] = now + args.interval
            scopes = read_scopes(args.state, include_legacy=False)
            due = sorted(
                (next_poll.get(name, 0), name)
                for name in scopes
                if name not in running and next_poll.get(name, 0) <= now
            )
            for _, name in due[: 4 - len(running)]:
                running[name] = workers.submit(sample, scopes[name])
            stop.wait(1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
