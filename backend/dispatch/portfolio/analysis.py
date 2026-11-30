"""Public-market comparison and executable-solver evidence for one exact model."""

import math
import statistics
from collections import Counter
from datetime import datetime, timezone
from urllib.parse import urlencode

from dispatch.portfolio.allocation import allocate, buyer_terms, revision
from dispatch.portfolio.incumbents import identity
from dispatch.portfolio.source import ORIGIN, SEARCH

from dispatch import market
from dispatch import optimize

NUMBERS = (
    "p_success",
    "local_lower",
    "capacity_per_hour",
    "cost_per_attempt",
    "planning_ttft_ms",
    "latency_penalty_per_attempt_usd",
    "objective_per_attempt",
    "cost_without_market_cache_prior_usd",
    "cache_prior_fraction",
    "cache_local_weight",
    "input_token_read_fraction",
    "local_outcomes",
    "local_failures",
    "verified_receipts",
    "calibrated_receipts",
    "local_latency_samples",
    "reliability_local_weight",
    "latency_local_weight",
    "price_local_weight",
    "market_prior_ttft_ms",
    "local_streams_judged",
    "attribution_conflicts",
    "verified_success_price_factor",
)
BASE = (
    "model",
    "display_name",
    "aliases",
    "protocol",
    "group_id",
    "channel_id",
    "key",
    "interval_seconds",
)


def dtstamp(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat().replace("+00:00", "Z")


def num(x):
    return x if type(x) in (float, int) and math.isfinite(x) and x >= 0 else None


def bounded(s):
    return s if isinstance(s, str) and 0 < len(s) <= 160 and s.isprintable() else None


def fraction(x):
    return x / 10000 if type(x) is int and 0 <= x <= 10000 else None


def reported_rate(state, value):
    if state == "zero":
        return 0.0
    return fraction(value) if state == "rate" else None


def windows(raw, grid):
    buckets = {b["t"]: b for b in raw.get("b24") or []}
    out = []
    for i in range(0, len(grid), 2):
        pair = [buckets.get(t) for t in grid[i : i + 2]]
        good = len(pair) == 2 and all(
            isinstance(b, dict)
            and type(b.get("s")) is int
            and type(b.get("k", 0)) is int
            and 0 <= b.get("k", 0) <= b["s"]
            for b in pair
        )
        out.append(
            {
                "start": dtstamp(grid[i]),
                "end": dtstamp(grid[i] + 14400),
                "complete": good,
                "k": sum(b.get("k", 0) for b in pair) if good else None,
                "n": sum(b["s"] for b in pair) if good else None,
            }
        )
    return out


def listing(raw, score, chosen, grid):
    ids = {k: raw[k] for k in market.IDENTITY_FIELDS}
    public = {
        **ids,
        "model": raw["model_name"],
        "protocol": bounded(raw.get("test_endpoint")),
        "supplier_name": bounded(raw.get("supplier_name")),
        "channel_name": bounded(raw.get("channel_name")),
        "available": raw.get("listing_availability") == 1
        and not raw.get("supplier_channel_disabled")
        and not raw.get("user_channel_disabled")
        and not raw.get("is_seed"),
        "is_seed": bool(raw.get("is_seed")),
        "listing_availability": raw.get("listing_availability"),
        "authenticity_guaranteed": raw.get("authenticity_guaranteed") is True,
        "badge": bounded(score.get("badge")) or bounded(raw.get("authenticity_guarantee_badge_key")),
        "bond_usd": num(raw.get("authenticity_guarantee_amount_usd")),
        "charge_type": bounded(raw.get("charge_type")),
        "pricing_currency": bounded(raw.get("pricing_currency")),
        "pricing_unit": bounded(raw.get("pricing_unit")),
        "price_micros": {k: num(raw.get(k)) for k in market.BID_FIELDS},
        "p50_ttft_ms": num(raw.get("p50_ttft_ms")) or None,
        "throughput_tps": num(raw.get("throughput_tps")),
        "cache_hit_state": bounded(raw.get("cache_hit_state")),
        "cache_index": reported_rate(raw.get("cache_hit_state"), raw.get("cache_hit_rate_24h")),
        "sr_24h_state": bounded(raw.get("sr_24h_state")),
        "success_rate_24h": reported_rate(raw.get("sr_24h_state"), raw.get("success_rate_24h")),
        "market_sample_count": num(raw.get("sample_count")),
        "last_success_at": num(raw.get("last_success_at")),
        "windows": windows(raw, grid),
        "samples_24h": None,
        "recent_window_hours": None,
        "recent_successes": None,
        "recent_attempts": None,
        "exclusions": score.get("exclusions", []),
        "role": chosen.get("role"),
        "share": chosen.get("share", 0),
        **{k: num(score.get(k)) for k in NUMBERS},
        **{
            k: score.get(k)
            for k in (
                "cost_source",
                "cache_fraction_source",
                "domain",
                "local_qualified",
            )
        },
    }
    if len(public["windows"]) == 3 and all(w["complete"] for w in public["windows"]):
        public.update(
            recent_window_hours=12,
            recent_successes=sum(w["k"] for w in public["windows"]),
            recent_attempts=sum(w["n"] for w in public["windows"]),
        )
    quote = raw.get("official_price") or {}
    public["official_price"] = {
        k: quote[k]
        for k in (
            "source",
            "provider_id",
            "model_id",
            "last_updated",
            *market.BID_FIELDS,
        )
        if k in quote and (bounded(quote[k]) is not None or num(quote[k]) is not None)
    }
    if isinstance(score.get("audit"), dict):
        public["audit"] = {k: v for k, v in score["audit"].items() if num(v) is not None}
    return public


def summary(rows):
    available = [r for r in rows if r["available"]]
    signals = {}
    for label, key in (
        ("ttft", "p50_ttft_ms"),
        ("cache", "cache_index"),
        ("success", "success_rate_24h"),
    ):
        values = [r[key] for r in available if num(r.get(key)) is not None]
        signals[label] = (statistics.median(values) if values else None, len(values))
    inputs = [
        r["price_micros"]["input_price_micros"] / 1e6
        for r in available
        if r["pricing_currency"] == "USD"
        and r["pricing_unit"] == "per_1m_tokens"
        and r["charge_type"] == "per_token"
        and num(r["price_micros"]["input_price_micros"]) is not None
    ]
    return {
        "available_listings": len(available),
        "min_input_usd_per_m": min(inputs, default=None),
        "median_ttft_ms": signals["ttft"][0],
        "ttft_observed": signals["ttft"][1],
        "median_cache_index": signals["cache"][0],
        "cache_observed": signals["cache"][1],
        "median_success_24h": signals["success"][0],
        "success_observed": signals["success"][1],
    }


def market_input(raw, asof):
    """A malformed auxiliary signal cannot establish public health or invalidate another seller's quote."""
    row = raw.copy()
    row["authenticity_guaranteed"] = raw.get("authenticity_guaranteed") is True
    if type(row.get("listing_availability")) is not int:
        row["listing_availability"] = None
    buckets, invalid = optimize.market_buckets(raw)
    row["invalid_market_counts"] = invalid
    row["b24"] = [b for t, b in sorted(buckets.items()) if asof - 14 * 3600 < t <= asof]
    for key in (
        "last_success_at",
        "last_failure_at",
        "p50_ttft_ms",
        "throughput_tps",
        "authenticity_guarantee_amount_usd",
    ):
        row[key] = num(row.get(key))
    for key in ("cache_hit_rate_24h", "success_rate_24h"):
        if fraction(row.get(key)) is None:
            row[key] = None
    if not isinstance(row.get("official_price"), dict):
        row["official_price"] = {}
    for key in ("pricing_currency", "pricing_unit", "charge_type", "authenticity_guarantee_badge_key"):
        row[key] = bounded(row.get(key))
    return row


def allocation_summary(plan):
    fields = (
        "model",
        "protocol",
        "asof",
        "expires_at",
        "revision",
        "feasible",
        "reason",
        "metrics",
        "continuity_state",
        "continuity_reasons",
        "eligible",
        "eligible_suppliers",
        "eligible_domains",
        "merchant_cap",
        "normal_merchant_cap",
        "outage_coverage",
        "requested_forecast_per_hour",
        "usable_forecast_per_hour",
        "failovers",
    )
    return {
        **{k: plan[k] for k in fields if k in plan},
        "accounts": [
            {k: row[k] for k in ("model", *market.IDENTITY_FIELDS, "share", "role", "domain")}
            for row in plan["accounts"]
        ],
    }


def plan_detail(spec, snap, policy, catalog, previous=None, events=None, incumbents=None):
    """Build the public chart document and the exact plan staged for subsequent deployment."""
    model, protocol = spec["model"], spec["protocol"]
    if snap.get("model") != model or snap.get("scope") != "full_public_search":
        raise ValueError("invalid market scope")
    policy = {"price_prior_receipts": policy["local_prior_attempts"], **policy}
    matches = [
        market_input(row, snap["asof"])
        for row in snap["items"]
        if row.get("model_name") == model and row.get("test_endpoint") == protocol
    ]
    filtered = dict(snap, items=matches)
    events = events or {}
    expiry = dtstamp(snap["asof"] + spec["ttl_seconds"])
    target, scores, grid, trace, risk = allocate(
        filtered, policy, events, None if incumbents else previous, expiry
    )
    target_summary = allocation_summary(target)
    target_accounts = {identity(r): r for r in target["accounts"]}
    plan = target.copy()
    enrollment, blocked, rechecks = [], [], []
    recovery = None
    binding_summary = {"binding_source": None}
    scope = "full_public_search"
    if incumbents:
        scope = "bound_pool"
        binding_summary = incumbents.summary()
        by_seller = {sid: (cid, lid) for sid, cid, lid in incumbents.available}
        owned_sellers = {sid for sid, _, _ in incumbents.registered}
        for key, row in target_accounts.items():
            if key not in incumbents.available:
                sid, _, _ = key
                if sid in owned_sellers:
                    alternate = dict(row, reason="binding_unavailable")
                    if sid in by_seller:
                        alternate.update(
                            reason="existing_merchant_binding",
                            bound_channel_id=by_seller[sid][0],
                            bound_listing_id=by_seller[sid][1],
                        )
                    blocked.append(alternate)
                else:
                    enrollment.append(row)
        # Solve independently including exact zero-share bindings that can be used in outage recourse.
        held = dict(filtered, items=[r for r in matches if identity(r) in incumbents.available])
        plan, bound_scores, _, trace, risk = allocate(held, policy, events, previous, expiry, grid=grid)
        ranked = {r["listing_id"]: r for r in scores}
        ranked.update({r["listing_id"]: r for r in bound_scores})
        scores = list(ranked.values())
        # Recover the original contract in place, even when it is not an attractive global target.
        for row in scores:
            key = identity(row)
            if (
                key in incumbents.registered
                and key[0] not in by_seller
                and not {
                    "unsupported_price",
                    "unavailable_or_identity",
                    "protocol_unverified",
                    "cooldown_or_open",
                    "reported_no_success",
                }.intersection(row["exclusions"])
            ):
                public_quotes = {
                    k: row[k]
                    for k in (
                        "model",
                        *market.IDENTITY_FIELDS,
                        "charge_type",
                        "pricing_unit",
                        "pricing_currency",
                        "price_micros",
                        "badge",
                    )
                }
                rechecks.append(dict(public_quotes, **buyer_terms(row)))

        # When the global optimum relies on an unavailable incumbent, it may not contain any newcomer.
        # Find new supply against the surviving contracts instead of endlessly retrying that optimum.
        if (not plan["feasible"] or plan.get("continuity_state") == "degraded") and blocked:
            candidates = [r for r in matches if r["supplier_id"] not in owned_sellers]
            if candidates:
                prospective = dict(filtered, items=held["items"] + candidates)
                future = allocate(prospective, policy, events, None, expiry, grid=grid)[0]
                queued = {r["supplier_id"] for r in enrollment}
                enrollment.extend(
                    dict(r, enrollment_basis="recovery_capacity")
                    for r in future["accounts"]
                    if r["supplier_id"] not in owned_sellers and r["supplier_id"] not in queued
                )
        if not plan["feasible"]:
            if target["feasible"] or enrollment or rechecks:
                plan["reason"] = "no_tradeable_bound_capacity"
            if enrollment or rechecks:
                recovery = {
                    "model": model,
                    "protocol": protocol,
                    "asof": snap["asof"],
                    "expires_at": expiry,
                    "scope": scope,
                    **binding_summary,
                    "enrollment_targets": enrollment,
                    "binding_rechecks": rechecks,
                }
    target_summary["blocked_alternatives"] = blocked
    plan.update(
        allocation_scope=scope,
        market_target_revision=target["revision"],
        enrollment_targets=enrollment,
        binding_rechecks=rechecks,
    )
    plan["revision"] = revision(plan)
    executable_summary = dict(allocation_summary(plan), scope=scope, **binding_summary)
    selected = {row["listing_id"]: row for row in plan["accounts"]}
    ranked = {row["listing_id"]: row for row in scores}
    listings = []
    for raw in matches:
        lid = raw["listing_id"]
        row = listing(raw, ranked[lid], selected.get(lid, {}), grid)
        market_pick = target_accounts.get(identity(raw), {})
        row.update(
            market_target_share=market_pick.get("share", 0), market_target_role=market_pick.get("role")
        )
        samples = events.get((raw["channel_id"], lid, raw["supplier_id"]), [])
        row["last_sample_at"] = dtstamp(max(optimize.ts(r["ts"]) for r in samples)) if samples else None
        row["capacity_source"] = ranked[lid].get("capacity_source", "observed_market_traffic")
        row["quality_exceptions"] = ranked[lid].get("quality_exceptions", [])
        listings.append(row)
    accounts = sorted(
        (r for r in listings if r["listing_id"] in selected), key=lambda r: (-r["share"], r["supplier_id"])
    )
    used_samples = [r for batch in events.values() for r in batch]
    times = [optimize.ts(r["ts"]) for r in used_samples]
    attempts = [r for r in used_samples if r.get("outcome") != "unknown"]
    telemetry = {
        "source": "native_and_market" if used_samples else "public_market",
        "sample_requests": len(attempts),
        "meter_only_requests": len(used_samples) - len(attempts),
        "failed_requests": sum(r["outcome"] != "success" for r in attempts),
        "verified_receipts": sum(r["verified_receipts"] for r in scores),
        "last_sample_at": dtstamp(max(times)) if times else None,
    }
    feasible = plan["feasible"]
    analysis = {
        **plan,
        "accounts": accounts,
        "scope": "full_public_search",
        "policy": policy,
        "trace": trace,
        "exclusion_counts": trace["exclusion_counts"],
        "telemetry": telemetry,
        "risk_comparison": risk,
        "market_target": target_summary,
        "recovery": recovery,
        "executable": executable_summary,
        "status": "feasible" if feasible else "infeasible",
    }
    candidates = [
        {
            k: r.get(k)
            for k in (
                *market.IDENTITY_FIELDS,
                "supplier_name",
                "channel_name",
                "role",
                "share",
                "price_micros",
                "pricing_currency",
                "pricing_unit",
                "p50_ttft_ms",
                "p_success",
                "cost_per_attempt",
                "objective_per_attempt",
                "capacity_per_hour",
                "badge",
                "domain",
                "protocol",
            )
        }
        for r in accounts
    ]
    detail = {
        "version": 1,
        **{k: spec.get(k) for k in BASE},
        "official_url": spec.get("official_url"),
        "observed_at": dtstamp(snap["asof"]),
        "expires_at": expiry,
        "market_status": "fresh" if matches else "unlisted",
        "source": {
            "market_url": ORIGIN + SEARCH + "?" + urlencode({"model": model}),
            "official_url": spec.get("official_url"),
            "catalog": catalog,
        },
        "market": {
            "asof": snap["asof"],
            "asof_end": snap["asof_end"],
            "scope": snap["scope"],
            "public_search_total": snap["public_search_total"],
            "exact_listings": len(listings),
            "suppliers": len({r["supplier_id"] for r in listings}),
            "protocol_counts": dict(Counter(r["protocol"] for r in listings)),
            "listings": listings,
            "summary": summary(listings),
            "grid": grid,
        },
        "analysis": analysis,
        "procurement": {
            "kind": "allocation",
            "state": "ready" if feasible else "infeasible",
            "session_id": plan["revision"],
            "candidate_basis": "portfolio_allocation" if feasible else None,
            "candidates": candidates,
            "reason": plan.get("reason"),
        },
        "native": {
            "observed": bool(used_samples),
            "group_id": spec.get("group_id"),
            "channel_id": spec.get("channel_id"),
        },
    }
    return {
        "status": "ready" if feasible else "infeasible",
        "plan": plan if feasible else None,
        "reason": plan.get("reason"),
        "evidence": detail,
    }


def analyze(spec, snap, policy, catalog, previous=None, events=None, incumbents=None):
    return plan_detail(spec, snap, policy, catalog, previous, events, incumbents)["evidence"]
