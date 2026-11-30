"""Match frozen usage windows and settled receipts to one model and native binding."""

import math
from datetime import timedelta
from decimal import Decimal

from dispatch import billing_join

from .common import (
    BILLING_STATUS,
    BINDING,
    DATA_ERRORS,
    MAX_LEDGER,
    OUTCOMES,
    PILOT,
    SETTLED,
    TERMINALS,
    availability,
    document,
    enum,
    instant,
    integer,
    journal,
    money,
    number,
    require,
    rev,
    stamp,
)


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


def edge_rows(rows, scope, start, end, pool=PILOT, *, allow_legacy=True):
    projected, seen, valid = [], set(), True
    for row in rows:
        if (row.get("model") != pool.model or row.get("protocol", pool.protocol) != pool.protocol
                or row.get("group_id", pool.group_id if allow_legacy else None) != pool.group_id
                or row.get("policy_channel_id", pool.channel_id) != pool.channel_id):
            valid = False
            continue
        try:
            require(scoped(row, scope))
            ts, duration = instant(row.get("ts")), number(row.get("duration_ms"))
            source = enum(row.get("source", "legacy_edge"), ("legacy_edge", "sub2_native", "sub2api_usage"), "unknown")
            # Native meter-only rows can have a billing timestamp without a recorded duration or outcome.
            require(ts is not None and (duration is not None and duration < 31 * 86400000
                                        or source == "sub2api_usage" and row.get("duration_ms") is None))
            # The monitor retains an edge row by its completion instant, while ts is the admission instant.
            finish = ts + timedelta(milliseconds=duration or 0)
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
                source=source,
                plan_version=rev(row.get("plan_version")),
                upstream_attempted=row.get("upstream_attempted") if type(row.get("upstream_attempted")) is bool else None,
                terminal=enum(row.get("terminal"), TERMINALS),
                stream=row.get("stream") if type(row.get("stream")) is bool else None,
                duration_ms=duration,
                input_tokens=integer(row.get("input_tokens")),
                output_tokens=integer(row.get("output_tokens")),
                cached_input_tokens=integer(row.get("cached_input_tokens")),
                cache_creation_input_tokens=integer(row.get("cache_creation_input_tokens")),
                outcome="unknown" if source == "sub2api_usage" else enum(row.get("outcome"), OUTCOMES, "unknown"),
                ttft_ms=number(row.get("ttft_ms")) if row.get("stream") is True else None,
                **bill_fields(bill, row, edge=True),
            )
            projected.append(item)
        except DATA_ERRORS:
            valid = False
    return projected, valid


def receipt_rows(rows, scope, start, end, pool=PILOT, *, allow_legacy=False):
    by_native, by_charge, valid = {}, {}, True
    for row in rows:
        if (row.get("model", pool.model if allow_legacy else None) != pool.model
                or row.get("group_id", pool.group_id if allow_legacy else None) != pool.group_id
                or row.get("protocol", pool.protocol) != pool.protocol
                or row.get("policy_channel_id", pool.channel_id) != pool.channel_id):
            valid = False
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
            "outcome_samples",
            "meter_only_requests",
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
        outcomes = [e["outcome"] for e in edges if e["outcome"] in OUTCOMES]
        out.update(
            attempts=len(edges),
            meter_only_requests=sum(e["source"] == "sub2api_usage" for e in edges),
            outcome_samples=len(outcomes),
            completed=outcomes.count("success") if outcomes or not edges else None,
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


def telemetry_view(state, scope, now, hours, sources, pool=PILOT, *, allow_legacy=False):
    path = state / "telemetry.json"
    tele = document(path)
    identity = (tele.get('model'), tele.get('group_id'))
    historical_pilot = allow_legacy and pool == PILOT and identity == (None, None)
    if ((not historical_pilot and identity != (pool.model, pool.group_id))
            or tele.get("protocol", pool.protocol) != pool.protocol
            or tele.get("policy_channel_id") not in (None, pool.channel_id)):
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
        preview, evalid = edge_rows(raw_edge, scope, window_start, end, pool=pool, allow_legacy=allow_legacy)
        projected, bvalid = receipt_rows(raw_bills, scope, window_start, end, pool=pool, allow_legacy=allow_legacy)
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
        reads = tele.get("sources")
        if es == "ok" and isinstance(reads, dict) and any(reads.get(k) is False for k in ("native_dispatch", "native_usage")):
            es = "partial" if preview else "source_unavailable"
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
        interval_seconds=integer(tele.get("interval_seconds"), 1),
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
        if bills == []:
            stats["spend_usd"] = stats["quota_units"] = None
    requests = sorted(preview, key=lambda r: instant(r["ts"]), reverse=True)[:64]
    return stats, edges, bills, requests
