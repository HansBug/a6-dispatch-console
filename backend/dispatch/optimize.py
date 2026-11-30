"""Constrained supplier allocation and simultaneous, credential-consistent N-1 recourse."""

import hashlib
import json
import math
import os
import statistics
import warnings
from collections import defaultdict

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp
from scipy.sparse import coo_matrix

from dispatch.reconcile import instant

TIERS = {"none": 0, "certified": 1, "bronze": 2, "silver": 3, "gold": 4}
PRICE_KEYS = (
    "input_price_micros",
    "output_price_micros",
    "cache_read_price_micros",
    "cache_write_price_micros",
    "per_request_price_micros",
)


def ts(iso):
    return instant(iso).timestamp()


def validate(p):
    if type(p.get("continuity_first", False)) is not bool:
        raise ValueError("invalid continuity setting")
    for key, default in (
        ("workload_prior_requests", 4),
        ("workload_prior_input_tokens", 1024),
        ("workload_prior_output_tokens", 256),
        ("request_latency_value_usd_per_second", 0.00001),
    ):
        value = p.get(key, default)
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ValueError(f"invalid {key}")
        if key in ("workload_prior_requests", "workload_prior_input_tokens") and not value:
            raise ValueError(f"{key} must be positive")
    if "price_prior_receipts" in p and (type(p["price_prior_receipts"]) not in (int, float)
            or not math.isfinite(p["price_prior_receipts"]) or p["price_prior_receipts"] <= 0):
        raise ValueError("invalid receipt prior strength")
    forecast = p["forecast_attempts_per_hour"]
    if (type(forecast) not in (int, float) or not math.isfinite(forecast) or forecast < 0
            or (not forecast and not p.get("continuity_first"))):
        raise ValueError("invalid forecast")
    for key in (
        "market_cache_reusable_fraction",
        "market_cache_prior_weight",
        "cache_prior_input_tokens",
        "latency_prior_streams",
        "latency_value_usd_per_second",
    ):
        if key in p:
            val = p[key]
            if type(val) not in (int, float) or not math.isfinite(val) or val < 0:
                raise ValueError(f"invalid {key}")
    if (
        p.get("market_cache_reusable_fraction", 0) > 1
        or p.get("market_cache_prior_weight", 1) > 1
        or p.get("cache_prior_input_tokens", 65536) <= 0
        or p.get("latency_prior_streams", 20) <= 0
    ):
        raise ValueError("invalid cache or latency prior")
    if (
        "compare_selector_scenarios" in p
        and type(p["compare_selector_scenarios"]) is not bool
    ):
        raise ValueError("invalid sensitivity setting")
    for key in ("merchant_cap", "target_success", "observed_traffic_fraction"):
        if not 0 < p[key] <= 1:
            raise ValueError(f"{key} must be in (0,1]")
    for key in (
        "minimum_market_cache_index",
        "unmeasured_cached_token_fraction",
        "cache_write_fraction",
        "failure_charge_fraction",
    ):
        if not 0 <= p[key] <= 1:
            raise ValueError(f"{key} out of range")
    if p["unmeasured_cached_token_fraction"] + p["cache_write_fraction"] > 1:
        raise ValueError("read and write fractions must be disjoint")
    if p["minimum_badge"] not in TIERS or any(
        k not in TIERS or not 0 <= v <= 1 for k, v in p["tier_share_floors"].items()
    ):
        raise ValueError("invalid certification policy")
    for key in (
        "minimum_samples_per_4h",
        "max_accounts",
        "input_million",
        "max_market_median_ttft_ms",
        "local_first_token_limit_ms",
        "local_prior_attempts",
        "local_minimum_observations",
        "local_window_hours",
        "max_last_success_age_hours",
    ):
        if not p[key] > 0:
            raise ValueError(f"{key} must be positive")
    if p["output_million"] < 0:
        raise ValueError("negative output volume")
    if (
        not 0 <= p.get("replan_minimum_saving", 0) < 1
        or not 0 <= p.get("hard_local_floor", 0) <= 1
    ):
        raise ValueError("invalid stability or local floor")
    if any(
        not math.isfinite(v) or v < 0
        for v in p.get("channel_capacity_per_hour", {}).values()
    ):
        raise ValueError("invalid verified channel capacity")


def wilson(k, n):
    if n <= 0:
        return 0.0
    z = 1.6448536269514722
    p = k / n
    z2 = z * z
    return max(
        0.0,
        (p + z2 / (2 * n) - z * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n)))
        / (1 + z2 / n),
    )


def local_stats(path, model, asof, p):
    by = defaultdict(list)
    if not path:
        return by
    seen = set()
    with open(path, encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            try:
                r = json.loads(line)
                t = ts(r["ts"])
                key = (
                    int(r["channel_id"]),
                    int(r["listing_id"]),
                    int(r["supplier_id"]),
                )
            except (KeyError, TypeError, ValueError):
                continue
            rid = r.get("request_id")
            if (
                not rid
                or rid in seen
                or r.get("model") != model
                or not asof - p["local_window_hours"] * 3600 <= t <= asof
            ):
                continue
            if r.get("outcome") == "client_abort" or r.get("outcome") not in {
                "success",
                "response_failed",
                "incomplete",
                "upstream_error",
                "transport_error",
                "upstream_abort",
            }:
                continue
            # An explicitly attributed last mile/customer error is measured separately.
            join = r.get("billing_join") or {}
            if join.get("count_attempt") is False:
                continue
            scope = r.get("fault_scope")
            if scope in ("customer", "ingress", "site_egress", "platform_outage"):
                continue
            if not scope and r.get("http_status") in (
                400,
                401,
                403,
                404,
                405,
                409,
                413,
                422,
            ):
                continue
            seen.add(rid)
            by[key].append(r)
    return by


def attribution_conflict(event, channel):
    join = event.get("billing_join") or {}
    actual = join.get("actual_channel_id", event.get("actual_channel_id"))
    return (
        join.get("mismatch") is True
        or join.get("fallback_used") is True
        or event.get("smart_route_fallback_used") is True
        or (actual is not None and str(actual) != str(channel))
    )


def request_workload(snap, p, events):
    """Estimate a common per-request basket from the model's rolling native meter."""
    requests = inputs = outputs = 0
    start = snap["asof_end"] - p["local_window_hours"] * 3600
    seen = set()
    for (channel, _, _), samples in (events or {}).items():
        for row in samples:
            meter_only = (p.get("price_prior_receipts") and row.get("source") == "sub2api_usage"
                          and row.get("outcome") == "unknown")
            if (not (meter_only or row.get("source") == "sub2_native" and row.get("outcome") == "success")
                    or row.get("model") != snap["model"] or row.get("upstream_attempted") is False
                    or attribution_conflict(row, channel)):
                continue
            rid = row.get("request_id")
            inp, out = row.get("input_tokens"), row.get("output_tokens")
            if (not isinstance(rid, str) or not rid or rid in seen
                    or type(inp) is not int or inp <= 0 or type(out) is not int or out < 0):
                continue
            try:
                at = ts(row["ts"])
            except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
                continue
            if not start <= at <= snap["asof_end"]:
                continue
            seen.add(rid)
            requests += 1
            inputs += inp
            outputs += out
    prior = p.get("workload_prior_requests", 4)
    prior_input = p.get("workload_prior_input_tokens", 1024)
    prior_output = p.get("workload_prior_output_tokens", 256)
    inp = (inputs + prior * prior_input) / (requests + prior)
    out = (outputs + prior * prior_output) / (requests + prior)
    return dict(
        source="native_meter_and_prior" if requests else "configured_request_prior",
        model=snap["model"], window_start=start, window_end=snap["asof_end"],
        sample_requests=requests, observed_input_tokens=inputs, observed_output_tokens=outputs,
        prior_requests=prior, prior_input_tokens=prior_input, prior_output_tokens=prior_output,
        input_tokens_per_request=inp, output_tokens_per_request=out,
        input_million=inp / 1e6, output_million=out / 1e6,
        latency_value_usd_per_second=p.get("request_latency_value_usd_per_second", 0.00001),
    )


def matched_charge(event, current_prices):
    """Return the USD receipt and the same request valued at its exact current quote."""
    join = event.get("billing_join") or {}
    if (
        join.get("status") != "verified"
        or event.get("price_micros") != current_prices
    ):
        return None
    try:
        actual = float(join["cost_usd"])
        inp = event["input_tokens"]
        out = event["output_tokens"]
        read = event["cached_input_tokens"]
        write = event.get("cache_creation_input_tokens", 0)
        if (
            any(type(v) is not int or v < 0 for v in (inp, out, read, write))
            or read + write > inp
        ):
            return None
        # A price is in micro-USD per one million tokens. A missing cache rate is unknown.
        quantities = (inp - read - write, out, read, write)
        if any(
            n > 0 and current_prices.get(k) is None
            for n, k in zip(quantities, PRICE_KEYS[:4])
        ):
            return None
        quote = (
            sum(
                n * (current_prices[k] or 0)
                for n, k in zip(quantities, PRICE_KEYS[:4])
            )
            / 1e12
        )
        if quote <= 0 or actual < 0 or not math.isfinite(actual):
            return None
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    return actual, quote


def success_price_factor(samples, current_prices, minimum):
    """Legacy calibration requires complete verified coverage of the success sample."""
    if len(samples) < minimum:
        return None
    pairs = [matched_charge(event, current_prices) for event in samples]
    if not all(pairs):
        return None
    return sum(v[0] for v in pairs) / sum(v[1] for v in pairs)


def market_buckets(raw):
    """Validate each two-hour observation before adding it to any reliability window."""
    rows = raw.get("b24")
    if rows is None:
        return {}, False
    if not isinstance(rows, list):
        return {}, True
    by = {}
    invalid = False
    for row in rows:
        if not isinstance(row, dict):
            invalid = True
            continue
        t, n, k = row.get("t"), row.get("s"), row.get("k", 0)
        if any(type(v) is not int for v in (t, n, k)) or t < 0 or not 0 <= k <= n or t in by:
            invalid = True
            continue
        by[t] = row
    return by, invalid


def market_times(snap):
    grid = sorted(
        {
            t
            for r in snap["items"]
            for t in market_buckets(r)[0]
            if t + 7200 <= snap["asof"]
        }
    )
    if len(grid) < 6 or any(b - a != 7200 for a, b in zip(grid[-6:-1], grid[-5:])):
        raise ValueError("missing six consecutive completed 2h windows")
    return grid


def cache_estimate(p, state, index, samples):
    """Shrink an explicit workload prior by the number of locally metered input tokens."""
    ordinary = p["unmeasured_cached_token_fraction"]
    inp = sum(r["input_tokens"] for r in samples)
    cached = sum(r["cached_input_tokens"] for r in samples)
    if "market_cache_reusable_fraction" in p:
        strength = p.get("cache_prior_input_tokens", 65536)
        weight = (
            p.get("market_cache_prior_weight", 1) if state in ("rate", "zero") else 0
        )
        prior = (
            ordinary * (1 - weight)
            + weight * p["market_cache_reusable_fraction"] * index
        )
        local_weight = inp / (inp + strength)
        h = (cached + prior * strength) / (inp + strength)
        # Turning off the public signal retains the baseline workload and exactly the same local data.
        h_without_market = (cached + ordinary * strength) / (inp + strength)
        if weight:
            src = "market_and_observed_tokens" if inp else "market_reuse_prior"
        else:
            src = "workload_and_observed_tokens" if inp else "workload_assumption"
    else:
        local_weight = float(
            bool(inp and len(samples) >= p["local_minimum_observations"])
        )
        h = cached / inp if local_weight else ordinary
        h_without_market, prior = h, ordinary
        src = "observed_input_tokens" if local_weight else "workload_assumption"
    limit = 1 - p["cache_write_fraction"]
    return (
        min(h, limit),
        min(h_without_market, limit),
        prior,
        local_weight,
        src,
        inp,
        cached,
    )


def first_token_estimate(p, market_ms, streams):
    """Planning proxy: published median is the cold prior; missing/local late first tokens consume the deadline."""
    deadline = p["local_first_token_limit_ms"]
    prior = (
        min(deadline, market_ms)
        if type(market_ms) in (int, float) and 0 < market_ms < math.inf
        else deadline
    )
    strength = p.get("latency_prior_streams", p["local_prior_attempts"])
    waits = [r.get("ttft_ms") for r in streams]
    capped = sum(
        min(v, deadline) if type(v) in (float, int) and 0 <= v < math.inf else deadline
        for v in waits
    )
    return (strength * prior + capped) / (strength + len(waits)), capped, prior


def settled_native_capacity(bound, samples, asof, p):
    """Measure recent good completions on this exact account and independently settled A6 route."""
    hours = min(4, p["local_window_hours"], p["max_last_success_age_hours"])
    start = asof - hours * 3600
    minimum = max(3, p["local_minimum_observations"])
    attempts, charges = set(), set()
    successful_waits = []
    good = 0
    for row in samples:
        if (not bound or type(bound.get("account_id")) is not int or type(bound.get("token_id")) is not int
                or row.get("source") != "sub2_native" or row.get("upstream_attempted") is not True
                or any(row.get(k) != bound[k] for k in
                       ("model", "supplier_id", "channel_id", "listing_id", "account_id", "token_id"))
                or row.get("outcome") not in {"success", "response_failed", "incomplete", "upstream_error",
                                             "transport_error", "upstream_abort"}):
            continue
        rid = row.get("request_id")
        if not isinstance(rid, str) or not rid or rid in attempts:
            continue
        try:
            at = ts(row["ts"])
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if not start <= at <= asof:
            continue
        # Failed attempts and unsettled calls also count in the reliability denominator.
        attempts.add(rid)
        join = row.get("billing_join") or {}
        charge = join.get("a6_request_sha256") or join.get("upstream_request_id")
        if (row["outcome"] != "success" or join.get("status") != "verified"
                or join.get("settlement") not in ("incremental", "exported_detail")
                or join.get("native_account_id") != bound["account_id"] or join.get("token_id") != bound["token_id"]
                or join.get("actual_channel_id") != bound["channel_id"] or join.get("fallback_used") is not False
                or attribution_conflict(row, bound["channel_id"])
                or not isinstance(charge, str) or not charge or charge in charges):
            continue
        charges.add(charge)
        if row.get("stream") is True:
            wait = row.get("ttft_ms")
            if type(wait) not in (int, float) or not math.isfinite(wait) or wait < 0:
                continue
            successful_waits.append(wait)
            if wait > p["local_first_token_limit_ms"]:
                continue
        elif row.get("stream") is not False:
            continue
        good += 1
    lower = wilson(good, len(attempts))
    return {
        "window_start": start, "window_end": asof, "hours": hours, "attempts": len(attempts),
        "settled_successes": len(charges), "good": good, "lower": lower,
        "capacity_per_hour": good / hours,
        "qualified": good >= minimum and lower >= p.get("hard_local_floor", 0),
        "median_ttft_ms": statistics.median(successful_waits) if len(successful_waits) >= minimum else None,
    }


def summarize(snap, p, events=None, inventory=None, grid=None, *, audit=False, workload=None):
    continuity = p.get("continuity_first", False)
    if continuity:
        workload = workload or request_workload(snap, p, events)
        p = dict(p, **{k: workload[k] for k in ("input_million", "output_million",
                                                "latency_value_usd_per_second")})
        inventory = () if inventory is None else inventory
        if not snap["items"]:
            return [], list(grid or ())
    if grid is None or (not continuity and not grid):
        try:
            grid = market_times(snap)[-6:]
        except ValueError:
            if not continuity:
                raise
            grid = []
    grid = list(grid)
    if (grid or not continuity) and (len(grid) != 6 or any(b - a != 7200 for a, b in zip(grid, grid[1:]))):
        raise ValueError("need exactly six consecutive 2h buckets")
    out = []
    events = events or {}
    allowed = (
        None
        if inventory is None
        else {
            (
                str(r["model"]),
                int(r["supplier_id"]),
                int(r["channel_id"]),
                int(r["listing_id"]),
            ): r
            for r in inventory
            if r.get("schedulable") is True
        }
    )
    for raw in snap["items"]:
        reasons = []
        quality_exceptions = []
        merchant = int(raw.get("supplier_id") or 0)
        channel = int(raw.get("channel_id") or 0)
        listing = int(raw["listing_id"])
        badge = (
            "none"
            if not raw.get("authenticity_guaranteed")
            else str(raw.get("authenticity_guarantee_badge_key") or "certified")
        )
        rank = TIERS.get(badge, 1 if raw.get("authenticity_guaranteed") else 0)
        dim = {k: raw.get(k) for k in PRICE_KEYS}
        complete_prices = continuity or "price_prior_receipts" in p
        incomplete_quote = complete_prices and any(type(v) is not int or v < 0 for v in dim.values())
        if incomplete_quote:
            # Keep the bad offer in the public audit without evaluating non-numeric rates.
            dim = {k: v if type(v) is int and v >= 0 else None for k, v in dim.items()}
        if (
            merchant <= 0
            or channel <= 0
            or raw.get("model_name") != snap["model"]
            or raw.get("is_seed")
            or raw.get("listing_availability") != 1
            or raw.get("user_channel_disabled")
            or raw.get("supplier_channel_disabled")
        ):
            reasons.append("unavailable_or_identity")
        if raw.get("test_endpoint") != p["protocol"]:
            reasons.append("protocol_unverified")
        cooling = (
            (raw.get("cooldown_status") or {}).get("state")
            if isinstance(raw.get("cooldown_status"), dict)
            else raw.get("cooldown_status")
        )
        circuit = (
            (raw.get("circuit_status") or {}).get("state")
            if isinstance(raw.get("circuit_status"), dict)
            else raw.get("circuit_status")
        )
        if cooling in ("cooling", "open", "disabled") or circuit in (
            "open",
            "cooling",
            "blocked",
            "half_open",
        ):
            reasons.append("cooldown_or_open")
        if (
            allowed is not None
            and (snap["model"], merchant, channel, listing) not in allowed
        ):
            reasons.append("not_provisioned")
        if rank < TIERS[p["minimum_badge"]]:
            reasons.append("badge_below_floor")
        if (
            incomplete_quote
            or raw.get("charge_type") != "per_token"
            or raw.get("pricing_currency") != "USD"
            or raw.get("pricing_unit") != "per_1m_tokens"
            or any((dim[k] or 0) <= 0 for k in PRICE_KEYS[:2])
            or any(v is not None and v < 0 for v in dim.values())
            or (dim["per_request_price_micros"] or 0) > 0
        ):
            reasons.append("unsupported_price")
        median = raw.get("p50_ttft_ms")
        known_median = type(median) in (int, float) and math.isfinite(median) and median > 0
        if not known_median or median > p["max_market_median_ttft_ms"]:
            if continuity and known_median:
                quality_exceptions.append("market_ttft_above_preference")
            else:
                reasons.append("market_ttft_missing_or_slow")
        if (
            not 0
            <= snap["asof_end"] - (raw.get("last_success_at") or 0)
            <= 3600 * p["max_last_success_age_hours"]
        ):
            reasons.append("last_success_stale")
        samples = events.get((channel, listing, merchant), [])
        meters = [r for r in samples if p.get("price_prior_receipts") and r.get("source") == "sub2api_usage"
                  and r.get("outcome") == "unknown" and not attribution_conflict(r, channel)]
        sampled = [r for r in samples if r.get("outcome") != "unknown"]
        by, invalid_counts = market_buckets(raw)
        if invalid_counts or raw.get("invalid_market_counts"):
            reasons.append("invalid_market_counts")
        counts = []
        lcbs = []
        thin_windows = []
        for pos in range(0, 6, 2):
            group = [by.get(t, {}) for t in grid[pos : pos + 2]]
            n = sum(b.get("s", 0) for b in group)
            k = sum(b.get("k", 0) for b in group)
            if not 0 <= k <= n:
                raise ValueError("invalid A6 success counts")
            thin = len(group) != 2 or any(not b for b in group) or n < p["minimum_samples_per_4h"]
            thin_windows.append(thin)
            if thin:
                if "thin_or_missing_window" not in reasons:
                    reasons.append("thin_or_missing_window")
            counts.append((k, n))
            lcbs.append(wilson(k, n))
        pm = sum(k / n if n else 0 for k, n in counts) / 3
        capacity = p["observed_traffic_fraction"] * min(n for _, n in counts) / 4
        capacity_source = "observed_market_traffic"
        planning_lowers = lcbs
        native_evidence = None
        if continuity and (any(thin_windows) or "last_success_stale" in reasons or not known_median):
            binding = allowed.get((snap["model"], merchant, channel, listing))
            native_evidence = settled_native_capacity(binding, sampled, snap["asof_end"], p)
            if native_evidence["qualified"]:
                if any(thin_windows):
                    reasons.remove("thin_or_missing_window")
                    quality_exceptions.append("thin_market_history_native_evidence")
                    capacity, capacity_source = native_evidence["capacity_per_hour"], "settled_native_completions"
                    planning_lowers = [native_evidence["lower"] if thin else lower
                                       for lower, thin in zip(lcbs, thin_windows)]
                    native_rate = native_evidence["good"] / native_evidence["attempts"]
                    pm = sum(native_rate if thin else k / n
                             for (k, n), thin in zip(counts, thin_windows)) / len(counts)
                if "last_success_stale" in reasons:
                    reasons.remove("last_success_stale")
                    quality_exceptions.append("recent_success_from_native")
                if not known_median and native_evidence["median_ttft_ms"] is not None:
                    reasons.remove("market_ttft_missing_or_slow")
                    quality_exceptions.append("ttft_from_native")
                    if native_evidence["median_ttft_ms"] > p["max_market_median_ttft_ms"]:
                        quality_exceptions.append("market_ttft_above_preference")
        if continuity and p.get("allow_public_quote_prior"):
            if "badge_below_floor" in reasons:
                reasons.remove("badge_below_floor")
                quality_exceptions.append("market_badge_below_preference")
            if not known_median and "market_ttft_missing_or_slow" in reasons:
                reasons.remove("market_ttft_missing_or_slow")
                quality_exceptions.append("market_first_token_unmeasured")
            last_success = raw.get("last_success_at") or 0
            last_failure = raw.get("last_failure_at") or 0
            if ("last_success_stale" in reasons and last_success <= snap["asof_end"]
                    and last_failure <= last_success):
                reasons.remove("last_success_stale")
                quality_exceptions.append("market_last_success_aged" if last_success else "market_last_success_unmeasured")
            if "thin_or_missing_window" in reasons:
                reasons.remove("thin_or_missing_window")
                quality_exceptions.append("market_history_below_preference")
                n = sum(n for _, n in counts)
                rate = raw.get("success_rate_24h")
                public_rate = (rate / 10000 if raw.get("sr_24h_state") == "rate"
                               and type(rate) is int and 0 <= rate <= 10000 else None)
                pm = sum(k for k, _ in counts) / n if n else (
                    public_rate if public_rate is not None else p["target_success"])
                if capacity <= 0:
                    capacity = p["forecast_attempts_per_hour"]
                    capacity_source = "unmeasured_demand_prior"
                planning_lowers = [0.0 if thin else lower for thin, lower in zip(thin_windows, lcbs)]
        if p.get("price_prior_receipts") and (raw.get("sr_24h_state") == "zero"
                or raw.get("sr_24h_state") == "rate" and raw.get("success_rate_24h") == 0):
            reasons.append("reported_no_success")
        capacity = min(
            capacity, p.get("channel_capacity_per_hour", {}).get(str(channel), capacity)
        )
        if continuity and capacity <= 0:
            reasons.append("no_evidenced_capacity")
        state = raw.get("cache_hit_state")
        ci = (
            min(1, max(0, (raw.get("cache_hit_rate_24h") or 0) / 10000))
            if state == "rate"
            else 0.0
        )
        conflicts = sum(attribution_conflict(r, channel) for r in samples)
        if conflicts:
            reasons.append("billing_attribution_conflict")
        total = len(sampled)
        success = sum(r.get("outcome") == "success" for r in sampled)
        # For a streaming product a missing first token cannot establish on-time delivery.
        judged = [r for r in sampled if r.get("stream") is True]
        measured_waits = [*judged, *(r for r in meters if r.get("stream") is True
                           and type(r.get("ttft_ms")) in (int, float) and 0 <= r["ttft_ms"] < math.inf)]
        good = sum(
            r.get("outcome") == "success"
            and isinstance(r.get("ttft_ms"), (int, float))
            and 0 <= r["ttft_ms"] <= p["local_first_token_limit_ms"]
            for r in judged
        )
        q = (p["local_prior_attempts"] * pm + success) / (
            p["local_prior_attempts"] + total
        )
        qualified = len(judged) >= p["local_minimum_observations"]
        if p["require_local_qualification"] and not qualified:
            reasons.append("no_local_slo_evidence")
        stream_delivery = (p["local_prior_attempts"] * pm + good) / (
            p["local_prior_attempts"] + len(judged)
        )
        reliability = min(q, stream_delivery)
        if continuity and reliability <= 0:
            reasons.append("no_evidenced_delivery")
        local_lcb = wilson(good, len(judged)) if qualified else min(lcbs)
        completed_evidence = total >= p["local_minimum_observations"]
        if completed_evidence:
            local_lcb = min(local_lcb, wilson(success, total))
        if completed_evidence and local_lcb < p.get("hard_local_floor", 0):
            reasons.append("local_deadline_or_completion_below_floor")
        met = [
            r
            for r in [*sampled, *meters]
            if r.get("outcome") in ("success", "unknown")
            and type(r.get("input_tokens")) in (int, float)
            and type(r.get("cached_input_tokens")) in (int, float)
            and math.isfinite(r["input_tokens"])
            and 0 <= r["cached_input_tokens"] <= r["input_tokens"]
            and r["input_tokens"] > 0
        ]
        (
            h,
            h_without_market,
            h_prior,
            local_weight,
            src,
            metered_input,
            metered_cached,
        ) = cache_estimate(p, state, ci, met)
        wr = p["cache_write_fraction"]
        ip = (dim["input_price_micros"] or 0) / 1e6
        op = (dim["output_price_micros"] or 0) / 1e6
        rd = (
            ip
            if dim["cache_read_price_micros"] is None
            else dim["cache_read_price_micros"] / 1e6
        )
        wp = (
            ip
            if dim["cache_write_price_micros"] is None
            else dim["cache_write_price_micros"] / 1e6
        )
        cost = (
            p["input_million"] * ((1 - h - wr) * ip + h * rd + wr * wp)
            + p["output_million"] * op
        )
        workload_cost = cost
        successes = [r for r in sampled if r.get("outcome") == "success"]
        price_weight = 0.0
        if continuity or "price_prior_receipts" in p:
            comparable = [*successes, *meters]
            if "price_prior_receipts" in p:
                # A verified but meter-only request lacks a decision revision. A6's explicit last
                # change time can independently place that request inside the current public tariff.
                changed_at = raw.get("last_price_change_at")
                if type(changed_at) is int and 0 < changed_at <= snap["asof"]:
                    comparable = [dict(r, price_micros=dim) if r.get("price_micros") is None and
                                  r.get("verified_receipt") and changed_at <= ts(r["ts"]) <= snap["asof_end"]
                                  else r for r in comparable]
            charges = [pair for r in comparable if (pair := matched_charge(r, dim)) is not None]
            billed_usd = math.fsum(pair[0] for pair in charges)
            quoted_usd = math.fsum(pair[1] for pair in charges)
            calibrated = (billed_usd / quoted_usd
                          if len(charges) >= p["local_minimum_observations"] else None)
            if "price_prior_receipts" in p:
                price_weight = len(charges) / (len(charges) + p["price_prior_receipts"])
                # At the same price schedule, compare each actual debit with its measured token basket.
                # The prior is a ratio of one, so a lone receipt cannot replace the public quote.
                calibrated = (1 + price_weight * (billed_usd / quoted_usd - 1)) if charges else None
        else:
            calibrated = success_price_factor(successes, dim, p["local_minimum_observations"])
        cost_source = "quote_and_workload"
        if calibrated is not None:
            cost *= calibrated
            cost_source = "verified_success_bill_ratio" if "price_prior_receipts" not in p else "quote_and_settled_bills"
        failure_charge_multiplier = q + p["failure_charge_fraction"] * (1 - q)
        cost *= failure_charge_multiplier
        receipts = [
            r["standardized_attempt_usd"]
            for r in sampled
            if r.get("billing_reconciled") is True
            and isinstance(r.get("standardized_attempt_usd"), (int, float))
            and r["standardized_attempt_usd"] >= 0
        ]
        if not continuity and "price_prior_receipts" not in p and len(receipts) >= p["local_minimum_observations"] and len(receipts) == len(
            sampled
        ):
            cost = statistics.mean(receipts)
            cost_source = "complete_standardized_attempt_bills"
        out.append(
            dict(
                supplier_id=merchant,
                channel_id=channel,
                listing_id=listing,
                model=snap["model"],
                domain=str(
                    p.get("failure_domain_by_supplier", {}).get(
                        str(merchant), str(merchant)
                    )
                ),
                badge=badge,
                badge_rank=rank,
                bond_usd=raw.get("authenticity_guarantee_amount_usd"),
                p50_ttft_ms=raw.get("p50_ttft_ms"),
                throughput_tps=raw.get("throughput_tps"),
                market_cache_state=state,
                market_cache_index=ci,
                input_token_read_fraction=h,
                cache_fraction_source=src,
                local_outcomes=total,
                local_streams_judged=len(judged),
                local_qualified=qualified,
                lcbs=lcbs,
                block_counts=counts,
                local_lower=local_lcb,
                p_success=reliability,
                cost_per_attempt=cost,
                cost_source=cost_source,
                verified_success_price_factor=calibrated,
                attribution_conflicts=conflicts,
                capacity_per_hour=capacity,
                price_micros=dim,
                pricing_currency=raw.get("pricing_currency"),
                pricing_unit=raw.get("pricing_unit"),
                charge_type=raw.get("charge_type"),
                exclusions=reasons,
            )
        )
        if "price_prior_receipts" in p:
            out[-1].update(
                price_local_weight=price_weight, calibrated_receipts=len(charges),
                verified_receipts=sum(bool(r.get("verified_receipt")) for r in samples), local_failures=total-success,
                reliability_local_weight=total / (total + p["local_prior_attempts"]),
                local_latency_samples=len(measured_waits),
                latency_local_weight=len(measured_waits) / (len(measured_waits) + p.get("latency_prior_streams", p["local_prior_attempts"])),
            )
        if continuity:
            out[-1]["quality_exceptions"] = quality_exceptions
            out[-1]["capacity_source"] = capacity_source
            out[-1]["planning_window_lowers"] = planning_lowers
            if native_evidence is not None:
                out[-1]["native_capacity_evidence"] = native_evidence
        if "latency_value_usd_per_second" in p or "market_cache_reusable_fraction" in p:
            wait, local_wait_sum, prior_wait = first_token_estimate(
                p, raw.get("p50_ttft_ms"), measured_waits
            )
            penalty = p.get("latency_value_usd_per_second", 0) * wait / 1000
            without_market = cost
            if cost_source != "complete_standardized_attempt_bills":
                charge_factor = failure_charge_multiplier * (
                    1 if calibrated is None else calibrated
                )
                without_market += (
                    p["input_million"]
                    * (h_without_market - h)
                    * (rd - ip)
                    * charge_factor
                )
            out[-1].update(
                planning_ttft_ms=wait,
                local_capped_wait_sum_ms=local_wait_sum,
                market_prior_ttft_ms=prior_wait,
                latency_penalty_per_attempt_usd=penalty,
                objective_per_attempt=cost + penalty,
                cost_without_market_cache_prior_usd=without_market,
                cache_prior_fraction=h_prior,
                cache_local_weight=local_weight,
                cache_fraction_without_market=h_without_market,
            )
        if audit:
            out[-1]["audit"] = dict(
                local_successes=success,
                local_on_time=good,
                metered_successes=len(met),
                observed_input_tokens=metered_input,
                observed_cached_tokens=metered_cached,
                completion_probability=q,
                stream_probability=stream_delivery,
                workload_cost_usd=workload_cost,
                failure_charge_multiplier=failure_charge_multiplier,
            )
            if continuity:
                out[-1]["audit"].update(
                    current_quote_receipts=len(charges), current_quote_billed_usd=billed_usd,
                    current_quote_metered_usd=quoted_usd,
                    request_input_tokens=workload["input_tokens_per_request"],
                    request_output_tokens=workload["output_tokens_per_request"],
                )
    return out, grid


def program(
    a, p, losses, objective_scenarios, base_fixed=None, *, trace=None, stage="primary"
):
    n = len(a)
    m = len(losses)
    size = n * (m + 1)
    z0 = n * m
    if not n:
        if trace is not None:
            trace.append(
                dict(stage=stage, domains=[], iteration=0, status="no_candidates")
            )
        return None
    lo = np.zeros(size)
    hi = np.ones(size)
    coef = []
    ri = []
    ci = []
    lower = []
    upper = []

    def constraint(pairs, l=-np.inf, u=np.inf):
        row = len(lower)
        lower.append(l)
        upper.append(u)
        for col, val in pairs:
            if val:
                ri.append(row)
                ci.append(col)
                coef.append(val)

    groups = defaultdict(list)
    domains = defaultdict(list)
    for i, r in enumerate(a):
        groups[r["supplier_id"]].append(i)
        domains[r["domain"]].append(i)
    for members in groups.values():
        constraint([(z0 + i, 1.0) for i in members], u=1.0)
    constraint([(z0 + i, 1.0) for i in range(n)], u=p["max_accounts"])
    for s, failure in enumerate(losses):
        off = s * n
        constraint([(off + i, 1.0) for i in range(n)], 1.0, 1.0)
        for members in domains.values():
            constraint([(off + i, 1.0) for i in members], u=p["merchant_cap"])
        # Domains can contain several merchants. The per-domain cap implies the per-merchant cap.
        for t in range(3):
            constraint(
                [(off + i, r["lcbs"][t]) for i, r in enumerate(a)],
                l=p["target_success"],
            )
        if any(r["local_outcomes"] >= p["local_minimum_observations"] for r in a):
            constraint(
                [(off + i, r["local_lower"]) for i, r in enumerate(a)],
                l=p["target_success"],
            )
        for tier, minimum in p["tier_share_floors"].items():
            constraint(
                [
                    (off + i, 1.0)
                    for i, r in enumerate(a)
                    if r["badge_rank"] >= TIERS[tier]
                ],
                l=minimum,
            )
        if p["minimum_market_cache_index"]:
            constraint(
                [(off + i, r["market_cache_index"]) for i, r in enumerate(a)],
                l=p["minimum_market_cache_index"],
            )
        for i, r in enumerate(a):
            cap = min(
                p["merchant_cap"],
                r["capacity_per_hour"] / p["forecast_attempts_per_hour"],
            )
            if failure == r["domain"]:
                cap = 0.0
            if s == 0 and base_fixed is not None:
                lo[off + i] = hi[off + i] = base_fixed[i]
            constraint([(off + i, 1.0), (z0 + i, -cap)], u=0.0)
    mat = coo_matrix((coef, (ri, ci)), shape=(len(lower), size)).tocsc()
    pvec = np.array([r["p_success"] for r in a])
    cvec = np.array([r["cost_per_attempt"] for r in a])
    objective_vec = np.array(
        [r.get("objective_per_attempt", r["cost_per_attempt"]) for r in a]
    )
    options = {"time_limit": 45.0, "mip_rel_gap": 1e-9}
    native_threads = os.getenv("A6_HIGHS_THREADS")
    if native_threads is not None:
        if (
            not native_threads.isascii()
            or not native_threads.isdecimal()
            or not 1 <= int(native_threads) <= 2**31 - 1
        ):
            raise ValueError("A6_HIGHS_THREADS must be a positive solver thread count")
        options["threads"] = int(native_threads)
    lam = 0.0
    for iteration in range(1, 16):
        cost = np.zeros(size)
        for s in objective_scenarios:
            cost[s * n : (s + 1) * n] = objective_vec - lam * pvec
        with warnings.catch_warnings():
            # SciPy 1.15 passes this supported native HiGHS option through verbatim.
            if native_threads is not None:
                warnings.filterwarnings(
                    "ignore",
                    category=RuntimeWarning,
                    message=r"Unrecognized options detected: \{'threads'\}\. These will be passed to HiGHS verbatim\.",
                )
            result = milp(
                cost,
                integrality=np.r_[np.zeros(z0), np.ones(n)],
                bounds=Bounds(lo, hi),
                constraints=LinearConstraint(mat, lower, upper),
                options=options,
            )
        observation = None
        if trace is not None:
            observation = dict(
                stage=stage,
                domains=[d for d in losses if d is not None],
                iteration=iteration,
                lambda_usd=float(lam),
                status="infeasible" if result.status == 2 else "unproven",
            )
            trace.append(observation)
        if result.status == 2:
            return None
        if not result.success:
            raise RuntimeError(f"optimizer did not prove optimum: {result.message}")
        x = result.x[:z0].reshape((m, n))
        num = sum(objective_vec @ x[s] for s in objective_scenarios)
        den = sum(pvec @ x[s] for s in objective_scenarios)
        if den <= 0:
            raise ValueError("zero expected delivery")
        residual = num - lam * den
        converged = abs(residual) <= 1e-9 * max(1.0, num)
        if observation is not None:
            cash = float(sum(cvec @ x[s] for s in objective_scenarios))
            observation.update(
                numerator_usd=float(num),
                denominator=float(den),
                residual_usd=float(residual),
                objective_usd=float(num / den),
                cash_numerator_usd=cash,
                latency_numerator_usd_equivalent=float(num) - cash,
                status="converged" if converged else "iterate",
            )
        if converged:
            return x
        lam = num / den
    raise RuntimeError("fractional optimization did not converge")


def evaluate(a, w, p):
    pmean = sum(x * r["p_success"] for x, r in zip(w, a))
    expected = sum(x * r["cost_per_attempt"] for x, r in zip(w, a))
    by = defaultdict(float)
    for x, r in zip(w, a):
        by[r["supplier_id"]] += x
    bounds = [sum(x * r["lcbs"][i] for x, r in zip(w, a)) for i in range(3)]
    result = dict(
        usd_per_expected_delivery=expected / pmean,
        predicted_success=pmean,
        window_lowers=bounds,
        worst_market_lower=min(bounds),
        max_supplier_share=max(by.values()),
        market_cache_index=sum(x * r["market_cache_index"] for x, r in zip(w, a)),
        certified_share=sum(
            x for x, r in zip(w, a) if r["badge_rank"] >= TIERS["certified"]
        ),
        qualified_share=sum(x for x, r in zip(w, a) if r["local_qualified"]),
    )
    if p.get("continuity_first"):
        domains = defaultdict(float)
        for share, row in zip(w, a):
            domains[row["domain"]] += share
        result["max_domain_share"] = max(domains.values())
        result["planning_window_lowers"] = [
            sum(share * row["planning_window_lowers"][i] for share, row in zip(w, a)) for i in range(3)
        ]
    if any("objective_per_attempt" in r for r in a):
        wait = sum(x * r["planning_ttft_ms"] for x, r in zip(w, a))
        penalty = sum(x * r["latency_penalty_per_attempt_usd"] for x, r in zip(w, a))
        no_market = sum(
            x * r["cost_without_market_cache_prior_usd"] for x, r in zip(w, a)
        )
        result.update(
            expected_cost_per_attempt_usd=expected,
            planning_ttft_ms=wait,
            latency_penalty_per_attempt_usd=penalty,
            objective_per_expected_delivery=(expected + penalty) / pmean,
            cash_without_market_cache_prior_per_expected_delivery_usd=no_market / pmean,
            modeled_cached_input_fraction=sum(
                x * r["input_token_read_fraction"] for x, r in zip(w, a)
            ),
        )
    return result


def solve(
    snap, p, events=None, inventory=None, grid=None, previous=None, *, trace=None
):
    validate(p)
    if p["model"] != snap["model"]:
        raise ValueError("policy and snapshot model differ")
    if p.get("continuity_first"):
        from dispatch.adaptive_allocation import fixed_plan

        return fixed_plan(snap, p, events, inventory, grid, previous, trace=trace)
    allrows, grid = summarize(snap, p, events, inventory, grid, audit=trace is not None)
    steps = None
    threshold = p.get("replan_minimum_saving", 0.0)
    if trace is not None:
        steps = []
        trace.update(
            steps=steps,
            minimum_saving=threshold,
            selection_mode=None,
            minimum_feasible_primary_usd=None,
            previous_usd=None,
            saving_fraction=None,
        )
    a = [r for r in allrows if not r["exclusions"]]
    base = dict(
        schema=1,
        model=snap["model"],
        protocol=p["protocol"],
        asof=snap["asof"],
        grid=grid,
        merchant_cap=p["merchant_cap"],
        target_success=p["target_success"],
        eligible=len(a),
        eligible_suppliers=len({r["supplier_id"] for r in a}),
        accounts=[],
        failovers={},
        feasible=False,
    )
    losses = [None]
    scenarios = None
    for _ in range(len(a) + 2):
        x = program(a, p, losses, [0], trace=steps)
        if x is None:
            base["reason"] = (
                "infeasible under market evidence, trust, concentration, capacity and configured outage scenarios"
            )
            return base, allrows
        main = x[0].copy()
        if not p["require_n_minus_one"]:
            scenarios = x
            break
        add = sorted(
            {
                r["domain"]
                for i, r in enumerate(a)
                if main[i] > 1e-7 and r["domain"] not in losses
            }
        )
        losses += add
        if len(losses) == 1:
            raise RuntimeError("empty exposed domains")
        scenarios = program(
            a,
            p,
            losses,
            list(range(1, len(losses))),
            main,
            trace=steps,
            stage="n_minus_one",
        )
        if scenarios is not None:
            break
        if not add:
            raise RuntimeError("solver inconsistency on frozen feasible base")
    if scenarios is None:
        raise RuntimeError("could not establish robust plan")
    selected_by = "optimized"
    best = evaluate(a, scenarios[0], p)
    objective_field = (
        "objective_per_expected_delivery"
        if "objective_per_expected_delivery" in best
        else "usd_per_expected_delivery"
    )
    optimum = best[objective_field]
    if (
        threshold
        and previous
        and previous.get("model") == snap["model"]
        and previous.get("feasible", True) is True
    ):
        weights = {
            (r["supplier_id"], r["channel_id"], r["listing_id"]): r["share"]
            for r in previous["accounts"]
            if r["share"] > 1e-7
        }
        prior = np.array(
            [
                weights.get((r["supplier_id"], r["channel_id"], r["listing_id"]), 0.0)
                for r in a
            ]
        )
        if abs(sum(prior) - 1) < 1e-7:
            prior_metrics = evaluate(a, prior, p)
            old_cost = prior_metrics[objective_field]
            if trace is not None and old_cost > 0:
                trace.update(
                    previous_usd=float(prior_metrics["usd_per_expected_delivery"]),
                    previous_objective=float(old_cost),
                    saving_fraction=float((old_cost - optimum) / old_cost),
                )
            if old_cost > 0 and (old_cost - optimum) / old_cost < threshold:
                old_losses = [None]
                if p["require_n_minus_one"]:
                    old_losses += sorted(
                        {r["domain"] for i, r in enumerate(a) if prior[i] > 1e-7}
                    )
                objective = list(range(1, len(old_losses))) or [0]
                retained = program(
                    a,
                    p,
                    old_losses,
                    objective,
                    prior,
                    trace=steps,
                    stage="revalidate_previous",
                )
                if retained is not None:
                    losses, scenarios = old_losses, retained
                    selected_by = "previous_weights_revalidated"
    w = scenarios[0]
    base["feasible"] = True
    base["metrics"] = evaluate(a, w, p)
    base["selection_mode"] = selected_by
    base["minimum_feasible_primary_usd"] = (
        None if p.get("latency_value_usd_per_second") else optimum
    )
    if objective_field == "objective_per_expected_delivery":
        base["minimum_feasible_primary_objective"] = float(optimum)
    if trace is not None:
        trace.update(
            selection_mode=selected_by,
            minimum_feasible_primary_usd=base["minimum_feasible_primary_usd"],
            minimum_feasible_primary_objective=float(optimum),
            objective_units="usd_equivalent"
            if p.get("latency_value_usd_per_second")
            else "usd",
        )
    active = {r["domain"] for i, r in enumerate(a) if w[i] > 1e-7}
    utilized = {i for i in range(len(a)) if w[i] > 1e-7}
    for s, domain in enumerate(losses[1:], 1):
        if domain not in active:
            continue
        v = scenarios[s]
        mix = {
            str(r["supplier_id"]): float(v[i]) for i, r in enumerate(a) if v[i] > 1e-7
        }
        for i, r in enumerate(a):
            if v[i] > 1e-7:
                utilized.add(i)
            if w[i] > 1e-7 and r["domain"] == domain:
                base["failovers"][str(r["supplier_id"])] = {
                    "domain": domain,
                    "weights": mix,
                    "metrics": evaluate(a, v, p),
                }
    for i in sorted(utilized, key=lambda i: (-w[i], a[i]["supplier_id"])):
        row = {k: v for k, v in a[i].items() if k not in ("exclusions", "audit")}
        row.update(
            share=float(max(0, w[i])), role="primary" if w[i] > 1e-7 else "standby"
        )
        base["accounts"].append(row)
    if (
        p.get("compare_selector_scenarios")
        and objective_field == "objective_per_expected_delivery"
    ):
        comparisons = {}
        for name, setting in (
            ("cash_only", "latency_value_usd_per_second"),
            ("no_market_cache_prior", "market_cache_prior_weight"),
        ):
            changed = dict(p, compare_selector_scenarios=False)
            changed[setting] = 0
            try:
                counter, _ = solve(snap, changed, events, inventory, grid)
            except RuntimeError:
                comparisons[name] = {"status": "unproven"}
                continue
            if not counter["feasible"]:
                comparisons[name] = {"status": "infeasible"}
                continue
            rows = [
                {k: r[k] for k in ("supplier_id", "channel_id", "listing_id", "share")}
                for r in counter["accounts"]
                if r["share"] > 0
            ]
            by_id = {
                (r["supplier_id"], r["channel_id"], r["listing_id"]): r["share"]
                for r in rows
            }
            weights = [
                by_id.get((r["supplier_id"], r["channel_id"], r["listing_id"]), 0)
                for r in a
            ]
            comparisons[name] = {
                "status": "optimal",
                "accounts": rows,
                "metrics": counter["metrics"],
                "under_configured_model": evaluate(a, weights, p),
            }
            if name == "cash_only":
                base["minimum_feasible_primary_usd"] = counter[
                    "minimum_feasible_primary_usd"
                ]
        base["sensitivity"] = comparisons
        if trace is not None:
            trace.update(
                sensitivity=comparisons,
                minimum_feasible_primary_usd=base["minimum_feasible_primary_usd"],
            )
    digest = json.dumps(base, sort_keys=True, separators=(",", ":"), allow_nan=False)
    base["revision"] = hashlib.sha256(digest.encode()).hexdigest()[:20]
    return base, allrows
