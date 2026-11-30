"""Public-market comparison and executable-solver evidence for one exact model."""

import hashlib
import json
import math
import statistics
from collections import Counter
from datetime import datetime, timezone
from urllib.parse import urlencode

from live.portfolio.risk import capacity_diagnostic
from live.portfolio.source import ORIGIN, SEARCH

import market
import optimize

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
    "local_streams_judged",
    "attribution_conflicts",
    "verified_success_price_factor",
)
BASE = (
    "model",
    "display_name",
    "aliases",
    "protocol",
    "mode",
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
        "badge": bounded(score.get("badge"))
        or bounded(raw.get("authenticity_guarantee_badge_key")),
        "bond_usd": num(raw.get("authenticity_guarantee_amount_usd")),
        "charge_type": bounded(raw.get("charge_type")),
        "pricing_currency": bounded(raw.get("pricing_currency")),
        "pricing_unit": bounded(raw.get("pricing_unit")),
        "price_micros": {k: num(raw.get(k)) for k in market.BID_FIELDS},
        "p50_ttft_ms": num(raw.get("p50_ttft_ms")) or None,
        "throughput_tps": num(raw.get("throughput_tps")),
        "cache_hit_state": bounded(raw.get("cache_hit_state")),
        "cache_index": reported_rate(
            raw.get("cache_hit_state"), raw.get("cache_hit_rate_24h")
        ),
        "sr_24h_state": bounded(raw.get("sr_24h_state")),
        "success_rate_24h": reported_rate(
            raw.get("sr_24h_state"), raw.get("success_rate_24h")
        ),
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
        public["audit"] = {
            k: v for k, v in score["audit"].items() if num(v) is not None
        }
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


def analyze(spec, snap, policy, catalog, previous):
    model = spec["model"]
    if snap.get("model") != model or any(
        r.get("model_name") != model for r in snap["items"]
    ):
        raise ValueError("market model differs from the registered canonical identity")
    trace = {}
    plan = {
        "model": model,
        "feasible": False,
        "reason": "no_exact_public_listings",
        "accounts": [],
        "failovers": {},
        "eligible": 0,
        "eligible_suppliers": 0,
    }
    score_rows, grid = [], []
    solver_status = "unlisted"
    if snap["items"]:
        try:
            grid = optimize.market_times(snap)[-6:]
            plan, score_rows = optimize.solve(
                snap, policy, previous=previous, trace=trace
            )
            solver_status = "feasible" if plan["feasible"] else "infeasible"
        except (ValueError, KeyError, RuntimeError, TypeError, ArithmeticError) as err:
            # Preserve actual quotes if A6 lacks a common rolling grid or the solver has no proof.
            solver_status = "insufficient_evidence" if not grid else "solver_error"
            plan.update(
                feasible=None,
                reason=solver_status,
                eligible=None,
                eligible_suppliers=None,
            )
            trace["error_type"] = type(err).__name__
    chosen = {r["listing_id"]: r for r in plan["accounts"]}
    scores = {r["listing_id"]: r for r in score_rows}
    rows = [
        listing(
            raw,
            scores.get(raw["listing_id"], {}),
            chosen.get(raw["listing_id"], {}),
            grid,
        )
        for raw in snap["items"]
    ]
    selected = [r for r in rows if r["listing_id"] in chosen]
    if selected:
        candidates = sorted(selected, key=lambda r: (-r["share"], r["supplier_id"]))
        basis = "portfolio_allocation"
    else:
        eligible = sorted(
            (r for r in rows if r["listing_id"] in scores and not r["exclusions"]),
            key=lambda r: (
                r["objective_per_attempt"]
                if r["objective_per_attempt"] is not None
                else r["cost_per_attempt"],
                r["listing_id"],
            ),
        )
        by_supplier = {}
        for row in eligible:
            by_supplier.setdefault(row["supplier_id"], row)
        candidates = list(by_supplier.values())[: policy["max_accounts"]]
        basis = "qualified_quotes_only"
    candidate_keys = (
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
    picks = [{k: r.get(k) for k in candidate_keys} for r in candidates]
    session = hashlib.sha256(
        json.dumps(
            [model, snap["asof"], plan.get("revision"), picks], sort_keys=True
        ).encode()
    ).hexdigest()[:20]
    active = spec["mode"] == "active"
    analysis = {
        k: plan.get(k)
        for k in (
            "model",
            "revision",
            "feasible",
            "eligible",
            "eligible_suppliers",
            "reason",
            "metrics",
            "selection_mode",
            "minimum_feasible_primary_usd",
            "failovers",
            "sensitivity",
        )
    }
    analysis.update(
        policy=policy,
        trace=trace,
        status=solver_status,
        accounts=selected,
        scope="public_market_hypothesis",
    )
    if snap.get("scope") == "full_public_search" and snap["items"] and score_rows:
        try:
            analysis["risk_comparison"] = capacity_diagnostic(
                snap, policy, plan, score_rows
            )
        except (ValueError, TypeError, ArithmeticError, RuntimeError):
            analysis["risk_comparison"] = {"status": "unavailable"}
    return {
        "version": 1,
        **{k: spec.get(k) for k in BASE},
        "official_url": spec.get("official_url"),
        "observed_at": dtstamp(snap["asof"]),
        "expires_at": dtstamp(snap["asof"] + spec["ttl_seconds"]),
        "market_status": "fresh" if rows else "unlisted",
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
            "exact_listings": len(rows),
            "suppliers": len({r["supplier_id"] for r in rows}),
            "protocol_counts": dict(Counter(r["protocol"] or "unknown" for r in rows)),
            "listings": rows,
            "summary": summary(rows),
            "grid": grid,
        },
        "analysis": analysis,
        "procurement": {
            "kind": "analysis_only",
            "state": "managed_by_active_controller"
            if active
            else (
                "awaiting_model_budget"
                if plan["feasible"]
                else "no_feasible_allocation"
            ),
            "authorized_usd": None if active else 0,
            "session_id": "analysis-" + session,
            "candidate_basis": basis,
            "candidates": picks,
        },
        "native": {
            "observed": False,
            "group_id": spec.get("group_id"),
            "channel_id": spec.get("channel_id"),
        },
    }
