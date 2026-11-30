"""Read-only operator projection of A6 public quotes and the exact scored native policy."""

import gzip
import math
import os
import re
from collections import defaultdict
from datetime import timedelta
from functools import lru_cache
from itertools import pairwise
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote, urlencode

from dispatch import native_pool
from dispatch import optimize
from dispatch import reconcile
from dispatch.dispatch_config import API_ORIGIN, MARKET_ORIGIN
from app.display_config import display_config
from . import common as view
from .native import inventory_scope

MODEL = view.MODEL
PROTOCOLS = ("responses", "chat", "messages")
SCOPES = ("full_public_search", "provisioned_only")
SNAPSHOTS = {"full_public_search": "market.json.gz", "provisioned_only": "market-provisioned.json.gz"}
MAX_LISTINGS = 1200
MAX_COMPRESSED = 2 << 20
MAX_SNAPSHOT = 8 << 20
A6_ORIGIN = API_ORIGIN
A6_SEARCH = MARKET_ORIGIN + "/api/marketplace/public/channels/search"


def workspace_links(pool):
    config = display_config()
    result = {}
    if config["api_origin"]:
        result.update(a6_market=A6_ORIGIN + "/?" + urlencode({"model": pool.model}) + "#/market",
                      a6_docs=A6_ORIGIN + "/#/docs?topic=user-dev-api")
    native = config["native_origin"]
    if native:
        result.update(sub2_groups=native + "/admin/groups", sub2_accounts=native + "/admin/accounts",
                      sub2_channel=native + "/admin/channels/pricing", sub2_usage=native + "/admin/usage",
                      sub2_group_ops=native + "/admin/ops?" + urlencode({"group_id": pool.group_id}))
    return result


PRICE_NAMES = ("input", "output", "cache_read", "cache_write", "per_request")
SCORE_NUMBERS = (
    "p_success",
    "cost_per_attempt",
    "local_lower",
    "capacity_per_hour",
    "local_outcomes",
    "local_streams_judged",
    "input_token_read_fraction",
    "verified_success_price_factor",
    "attribution_conflicts",
    "planning_ttft_ms",
    "local_capped_wait_sum_ms",
    "market_prior_ttft_ms",
    "latency_penalty_per_attempt_usd",
    "objective_per_attempt",
    "cost_without_market_cache_prior_usd",
    "cache_prior_fraction",
    "cache_local_weight",
    "cache_fraction_without_market",
)
POLICY_NUMBERS = (
    "target_success",
    "merchant_cap",
    "max_market_median_ttft_ms",
    "local_first_token_limit_ms",
    "minimum_market_cache_index",
    "minimum_samples_per_4h",
    "max_last_success_age_hours",
    "observed_traffic_fraction",
    "forecast_attempts_per_hour",
    "max_accounts",
    "input_million",
    "output_million",
    "cache_write_fraction",
    "unmeasured_cached_token_fraction",
    "failure_charge_fraction",
    "local_prior_attempts",
    "local_minimum_observations",
    "local_window_hours",
    "hard_local_floor",
    "replan_minimum_saving",
    "market_cache_reusable_fraction",
    "market_cache_prior_weight",
    "cache_prior_input_tokens",
    "latency_prior_streams",
    "latency_value_usd_per_second",
    "workload_prior_requests", "workload_prior_input_tokens", "workload_prior_output_tokens",
    "request_latency_value_usd_per_second",
)
AUDIT_NUMBERS = (
    "local_successes",
    "local_on_time",
    "metered_successes",
    "observed_input_tokens",
    "observed_cached_tokens",
    "completion_probability",
    "stream_probability",
    "workload_cost_usd",
    "failure_charge_multiplier",
    "current_quote_receipts", "current_quote_billed_usd", "current_quote_metered_usd",
    "request_input_tokens", "request_output_tokens",
)
OBSERVED = (
    "attempts",
    "completed",
    "new_attempts",
    "affinity_attempts",
    "native_attempts",
    "native_new_attempts", "observed_new_share",
    "legacy_attempts",
    "verified",
    "p50_ttft_ms",
    "p95_ttft_ms",
    "ttft_samples",
    "receipts",
    "settled_receipts",
    "spend_usd",
    "quota_units",
    "busy",
    "concurrency",
    "priority",
)
ERRORS = view.DATA_ERRORS + (EOFError,)


class ProjectionScope(NamedTuple):
    model: str
    protocol: str
    group_id: int
    channel_id: int


def projection_scope(overview):
    model = native_pool.model_name(overview.get("model"))
    route = overview.get("routing", {})
    fallback = view.PILOT if model == MODEL else None
    protocol = overview.get("protocol", fallback.protocol if fallback else None)
    group = view.integer(
        overview.get("group_id", route.get("group_id", fallback.group_id if fallback else None)), 1
    )
    channel = view.integer(
        overview.get("channel_id", route.get("channel_id", fallback.channel_id if fallback else None)), 1
    )
    view.require(protocol in PROTOCOLS and group and channel)
    return ProjectionScope(model, protocol, group, channel)


def ratio(x):
    x = view.number(x)
    return x if x is not None and x <= 1 else None


def yes_no(x):
    return x if type(x) is bool else None


def public_name(value, fallback):
    if not isinstance(value, str) or len(value) > 100 or not value.strip() or not value.isprintable():
        return fallback
    return value.strip()


def binding(row):
    return tuple(view.integer(row.get(k), 1) for k in view.BINDING[:3])


def raw_policy(raw, model=MODEL, protocol="responses"):
    """Project the selected model's operational policy fields."""
    if (
        not isinstance(raw, dict)
        or raw.get("model") != model
        or raw.get("protocol") != protocol
        or protocol not in PROTOCOLS
    ):
        return {}
    try:
        policy = {k: view.number(raw[k]) for k in POLICY_NUMBERS if k in raw}
        policy.update(
            model=model, protocol=protocol, minimum_badge=view.enum(raw["minimum_badge"], optimize.TIERS)
        )
        for k in ("require_n_minus_one", "require_local_qualification", "compare_selector_scenarios", "continuity_first"):
            if k in ("compare_selector_scenarios", "continuity_first") and k not in raw:
                continue
            policy[k] = yes_no(raw[k])
            view.require(policy[k] is not None)
        floors = raw["tier_share_floors"]
        view.require(isinstance(floors, dict) and floors.keys() <= optimize.TIERS.keys())
        policy["tier_share_floors"] = {k: ratio(v) for k, v in floors.items()}
        for field in ("channel_capacity_per_hour", "failure_domain_by_supplier"):
            values = raw.get(field, {})
            view.require(isinstance(values, dict) and len(values) <= MAX_LISTINGS)
            parsed = {}
            for k, v in values.items():
                view.require(re.fullmatch(r"[1-9][0-9]{0,14}", k))
                if field == "channel_capacity_per_hour":
                    parsed[k] = view.number(v)
                    view.require(parsed[k] is not None)
                else:
                    view.require(isinstance(v, str) and 0 < len(v) <= 256)
                    parsed[k] = v
            policy[field] = parsed
        optimize.validate(policy)
        return policy
    except ERRORS:
        return {}


def score_record(state, revision, asof, model=MODEL):
    if not revision or not asof:
        return {}
    for day in (asof.date(), asof.date() + timedelta(days=1)):
        rows, _ = view.journal(state / "logs" / day.isoformat() / "scores.jsonl", view.MAX_JOURNAL)
        for doc in reversed(rows):
            if (doc.get("model"), doc.get("revision"), view.instant(doc.get("market_asof"))) == (
                model,
                revision,
                asof,
            ):
                return doc
    return {}


def snapshot(state, scope, model=MODEL):
    try:
        path = state / SNAPSHOTS[scope]
        stat = path.stat()
        view.require(0 < stat.st_size <= MAX_COMPRESSED)
        return read_snapshot(path, scope, stat.st_ino, stat.st_size, stat.st_mtime_ns, model), "ok"
    except FileNotFoundError:
        return {}, "missing"
    except ERRORS:
        return {}, "invalid"


@lru_cache(maxsize=3)
def read_snapshot(path, scope, inode, size, mtime, model):
    with path.open("rb") as raw:
        opened = os.fstat(raw.fileno())
        view.require((opened.st_ino, opened.st_size, opened.st_mtime_ns) == (inode, size, mtime))
        with gzip.GzipFile(fileobj=raw) as stream:
            data = stream.read(MAX_SNAPSHOT + 1)
    view.require(len(data) <= MAX_SNAPSHOT)
    snap = reconcile.decode_json(data)
    items = snap["items"]
    view.require(
        snap.get("schema") == 1 and snap.get("model") == model and snap.get("scope", SCOPES[0]) == scope
    )
    view.require(
        isinstance(items, list) and len(items) == view.integer(snap.get("exact_listings")) <= MAX_LISTINGS
    )
    view.require(view.integer(snap.get("asof"), 1) and view.integer(snap.get("asof_end"), snap["asof"]))
    view.require(view.instant(snap["asof"]) is not None and view.instant(snap["asof_end"]) is not None)
    keys = [binding(r) for r in items]
    view.require(all(None not in k and r.get("model_name") == model for k, r in zip(keys, items)))
    view.require(len(set(keys)) == len(keys))
    # Keep row metadata private; only the explicit fields below leave this process.
    return snap


def grid_values(values):
    if (
        not isinstance(values, (list, tuple))
        or len(values) != 6
        or not all(view.integer(t, 1) for t in values)
    ):
        return []
    return list(values) if all(b - a == 7200 for a, b in pairwise(values)) else []


def grid_for(snap):
    try:
        return grid_values(optimize.market_times(snap)[-6:])
    except ERRORS:
        return []


def time_windows(grid):
    return [{"start": view.stamp(t), "end": view.stamp(t + 14400)} for t in grid[::2]]


def window_stats(score, raw, grid):
    counts, lowers = score.get("block_counts"), score.get("lcbs")
    series = raw.get("b24")
    buckets = (
        {b["t"]: b for b in series if isinstance(b, dict) and view.integer(b.get("t"), 1)}
        if isinstance(series, list)
        else None
    )
    result = []
    if counts is None and buckets is not None and grid:
        counts, lowers = [], []
        for pos in range(0, 6, 2):
            pair = [buckets.get(t, {}) for t in grid[pos : pos + 2]]
            if any(view.integer(b.get(k, 0)) is None for b in pair for k in ("k", "s")):
                return []
            k, n = sum(b.get("k", 0) for b in pair), sum(b.get("s", 0) for b in pair)
            if k > n:
                return []
            counts.append((k, n))
            lowers.append(optimize.wilson(k, n))
    if not isinstance(counts, (list, tuple)) or len(counts) != 3:
        return result
    for j, pair in enumerate(counts):
        if not isinstance(pair, (tuple, list)) or len(pair) != 2:
            return []
        k, n = (view.integer(v) for v in pair)
        if k is None or n is None or k > n:
            return []
        result.append(
            {
                "k": k,
                "n": n,
                "rate": k / n if n else None,
                "wilson": ratio(lowers[j])
                if isinstance(lowers, (tuple, list)) and len(lowers) == 3
                else None,
                "complete": all(t in buckets for t in grid[j * 2 : j * 2 + 2])
                if buckets is not None and grid
                else None,
            }
        )
    return result


def official_quote(supplier, channel=None, *, model=MODEL):
    if not display_config()["market_origin"]:
        return None
    # Public React accepts model before the hash. Its supplier/channel dialogs have no URL.
    query = dict(model=model, supplier_id=supplier, page=1, page_size=100, exclude_unavailable="false")
    if channel is not None:
        query["channel_id"] = channel
    return A6_SEARCH + "?" + urlencode(query)


def price_dimensions(source, currency, unit):
    source = source if isinstance(source, dict) else {}

    def price(key, per_request):
        value = view.number(source.get(key))
        if value is None or currency != "USD" or (not per_request and unit != "per_1m_tokens"):
            return None
        return value / 1_000_000

    return {name: price(key, name == "per_request") for name, key in zip(PRICE_NAMES, optimize.PRICE_KEYS)}


def public_row(key, raw, score, aid, grid, model=MODEL):
    sid, cid, lid = key
    currency = view.enum((raw or score).get("pricing_currency"), ("USD", "CNY", "EUR", "GBP"), "unknown")
    unit = view.enum((raw or score).get("pricing_unit"), ("per_1m_tokens", "per_request"), "unknown")
    raw_reasons = score.get("exclusions")
    exclusions = (
        [view.enum(v, view.EXCLUSIONS | {"procurement_quiesce"}, "other") for v in raw_reasons]
        if isinstance(raw_reasons, list) and len(raw_reasons) <= 32
        else None
    )
    cache_state = view.enum(
        score.get("market_cache_state", raw.get("cache_hit_state")),
        ("rate", "zero", "no_calls", "no_data"),
        "unknown",
    )
    cache_index = ratio(score.get("market_cache_index"))
    if cache_index is None and cache_state == "zero":
        cache_index = 0.0
    if (
        cache_index is None
        and cache_state == "rate"
        and view.integer(raw.get("cache_hit_rate_24h")) is not None
    ):
        cache_index = ratio(raw["cache_hit_rate_24h"] / 10000)
    badge = (
        "none"
        if raw.get("authenticity_guaranteed") is False
        else raw.get("authenticity_guarantee_badge_key")
        or ("certified" if raw.get("authenticity_guaranteed") else None)
    )
    available = None
    if raw and view.integer(raw.get("listing_availability")) is not None:
        available = (
            raw["listing_availability"] == 1
            and not raw.get("is_seed")
            and not raw.get("supplier_channel_disabled")
            and not raw.get("user_channel_disabled")
        )
    result = {
        "supplier_id": sid,
        "channel_id": cid,
        "listing_id": lid,
        "account_id": aid,
        "supplier_name": public_name(raw.get("supplier_name"), f"Supplier ID {sid}"),
        "channel_name": public_name(raw.get("channel_name"), f"Channel ID {cid}"),
        "model": model,
        "test_endpoint": view.enum(raw.get("test_endpoint"), PROTOCOLS),
        "merchant_url": official_quote(sid, model=model),
        "listing_url": official_quote(sid, cid, model=model),
        "available": available,
        "badge": view.enum(score.get("badge", badge), optimize.TIERS, "unknown"),
        "bond_usd": view.number(score.get("bond_usd", raw.get("authenticity_guarantee_amount_usd"))),
        "p50_ttft_ms": view.number(score.get("p50_ttft_ms", raw.get("p50_ttft_ms"))),
        "throughput_tps": view.number(score.get("throughput_tps", raw.get("throughput_tps"))),
        "cache_state": cache_state,
        "cache_index": cache_index if cache_state in ("rate", "zero") else None,
        "cache_constraint_index": cache_index,
        "pricing_currency": currency,
        "pricing_unit": unit,
        "charge_type": view.enum(
            (raw or score).get("charge_type"), ("per_token", "per_request", "mixed"), "unknown"
        ),
        "prices": price_dimensions(score.get("price_micros") or raw, currency, unit),
        "last_success_at": view.stamp(raw.get("last_success_at") or None),
        "windows": window_stats(score, raw, grid),
        "exclusions": exclusions,
    }
    for span in ("24h", "7d"):
        state = view.enum(raw.get(f"sr_{span}_state"), ("rate", "zero", "no_calls", "no_data"), "unknown")
        value = view.integer(raw.get(f"success_rate_{span}"))
        result[f"success_state_{span}"] = state
        result[f"success_rate_{span}"] = (
            ratio(value / 10000) if value is not None and state in ("rate", "zero") else None
        )
    return result


def public_market(snap, status, policy, by_key, now):
    result = {
        "status": status,
        "scope": SCOPES[0],
        "as_of": view.stamp(snap.get("asof")),
        "age_seconds": None,
        "public_total": view.integer(snap.get("public_search_total")),
        "exact_listings": None,
        "supplier_count": None,
        "windows": [],
        "listings": [],
    }
    if not snap:
        return result
    grid = grid_for(snap)
    scores = {}
    if grid and policy:
        try:
            inventory = [dict(zip(view.BINDING[:3], key), model=snap["model"], schedulable=True) for key in by_key]
            rows, _ = optimize.summarize(snap, policy, grid=grid, inventory=inventory if policy.get("continuity_first") else None)
            scores = {binding(r): r for r in rows}
        except ERRORS:
            result["status"] = "partial"
    else:
        result["status"] = "partial"
    listings = []
    for raw in snap["items"]:
        key = binding(raw)
        quote_score = scores.get(key, {})
        row = public_row(key, raw, quote_score, by_key.get(key), grid, snap["model"])
        row.update(
            market_mean=view.number(quote_score.get("p_success")),
            modeled_capacity_per_hour=view.number(quote_score.get("capacity_per_hour")),
            quote_cost_per_attempt_usd=view.number(quote_score.get("cost_per_attempt"))
            if "unsupported_price" not in (row["exclusions"] or [])
            else None,
        )
        row["modeled_cached_input_fraction"] = ratio(quote_score.get("input_token_read_fraction"))
        for k in (
            "planning_ttft_ms",
            "latency_penalty_per_attempt_usd",
            "cost_without_market_cache_prior_usd",
        ):
            row[k] = view.number(quote_score.get(k))
        obj = view.number(quote_score.get("objective_per_attempt"))
        row["objective_per_expected_delivery"] = (
            obj / row["market_mean"]
            if obj is not None and row["market_mean"] and row["quote_cost_per_attempt_usd"] is not None
            else None
        )
        if row["exclusions"] is not None:
            # This surface evaluates public evidence; local admission is shown on the scored decision.
            row["exclusions"] = [e for e in row["exclusions"] if e != "no_local_slo_evidence"]
            if row["account_id"] is None:
                row["exclusions"].append("not_provisioned")
        listings.append(row)
    result.update(
        exact_listings=len(listings),
        supplier_count=len({r["supplier_id"] for r in listings}),
        age_seconds=int((now - view.instant(snap["asof"])).total_seconds()),
        windows=time_windows(grid),
        listings=listings,
    )
    return result


def observed(row):
    # Input is the scope-checked, deduplicated /api/overview projection, never a broker DTO or a raw request.
    result = {key: view.number(row.get(key)) for key in OBSERVED}
    for key in (
        "metered_requests",
        "input_tokens",
        "output_tokens",
        "cached_input_tokens",
        "cache_token_sample_count",
        "cache_creation_input_tokens",
        "generated_tps",
        "tps_samples",
        "verified_completed_count",
        "verified_completed_spend_usd",
        "usd_per_verified_completed_request",
        "verified_completed_input_tokens",
        "verified_completed_output_tokens",
        "verified_completed_metered_count",
    ):
        result[key] = view.number(row.get(key))
    result["cache_read_fraction"] = ratio(row.get("cache_read_fraction"))
    result.update(
        spend_complete=yes_no(row.get("spend_complete")), schedulable=yes_no(row.get("schedulable"))
    )
    return result


def policy_for_decision(doc, report, current, pool):
    if "policy_inputs" in doc:
        return raw_policy(doc["policy_inputs"], pool.model, pool.protocol), "recorded"
    if current and report:
        overrides = report.get("policy_overrides", {})
        if isinstance(overrides, dict) and overrides.keys() <= current.keys():
            return raw_policy({**current, **overrides}, pool.model, pool.protocol), "current_configuration"
    return {}, "missing"


def sensitivity_view(raw, allowed=None):
    out = {}
    if not isinstance(raw, dict):
        return out
    keys = (
        "usd_per_expected_delivery",
        "objective_per_expected_delivery",
        "planning_ttft_ms",
        "predicted_success",
        "expected_cost_per_attempt_usd",
        "latency_penalty_per_attempt_usd",
        "modeled_cached_input_fraction",
        "cash_without_market_cache_prior_per_expected_delivery_usd",
        "worst_market_lower",
        "market_cache_index",
        "max_supplier_share",
    )
    for name in ("cash_only", "no_market_cache_prior"):
        case = raw.get(name)
        if not isinstance(case, dict):
            continue
        status = view.enum(case.get("status"), ("optimal", "infeasible", "unproven"))
        item = {"status": status, "accounts": []}
        for k in ("metrics", "under_configured_model"):
            m = case.get(k)
            item[k] = {key: view.number(m.get(key)) for key in keys} if isinstance(m, dict) else {}
        accounts = case.get("accounts", [])
        if not isinstance(accounts, list) or len(accounts) > 150:
            continue
        for r in accounts:
            if not isinstance(r, dict):
                continue
            key = binding(r)
            if (
                None not in key
                and (allowed is None or key in allowed)
                and ratio(r.get("share")) is not None
            ):
                item["accounts"].append(dict(zip(view.BINDING[:3], key), share=r["share"]))
        out[name] = item
    return out


def recorded_solver(record, domain_names, allowed=None):
    trace = record.get("solver_trace")
    trace = trace if isinstance(trace, dict) else {}
    result = {
        "status": "ok" if trace else "not_recorded",
        "selection_mode": view.enum(
            trace.get("selection_mode"), ("optimized", "previous_weights_revalidated")
        ),
        "steps": [],
        "objective_units": view.enum(trace.get("objective_units"), ("usd", "usd_equivalent", "usd_equivalent_per_request")),
        "sensitivity": sensitivity_view(trace.get("sensitivity"), allowed),
    }
    result["continuity_mode"] = view.enum(
        trace.get("continuity_mode"), ("full_demand", "reduced_demand", "infeasible")
    )
    for k in ("requested_forecast_per_hour", "usable_forecast_per_hour"):
        result[k] = view.number(trace.get(k))
    if trace.get("continuity_first") is True:
        result.update(continuity_state=view.enum(trace.get("continuity_state"), ("protected", "degraded")),
                      quality_shortfall=ratio(trace.get("quality_shortfall")), slow_share=ratio(trace.get("slow_share")),
                      normal_merchant_cap=ratio(trace.get("normal_merchant_cap")), merchant_cap=ratio(trace.get("merchant_cap")))
        workload = trace.get("workload") if isinstance(trace.get("workload"), dict) else {}
        source = view.enum(workload.get("source"), ("native_meter_and_prior", "configured_request_prior"))
        if source and workload.get("model") == record.get("model"):
            result["workload"] = {"source": source, **{k: view.number(workload.get(k)) for k in (
                "sample_requests", "input_tokens_per_request", "output_tokens_per_request", "input_million",
                "output_million", "latency_value_usd_per_second")}}
    result["demand_trials"] = []
    trials = trace.get("demand_trials")
    if isinstance(trials, list) and len(trials) <= 100:
        result["demand_trials"] = [
            {"demand": view.number(v.get("demand")), "feasible": yes_no(v.get("feasible"))}
            for v in trials
            if isinstance(v, dict)
        ]
    for k in (
        "minimum_feasible_primary_usd",
        "previous_usd",
        "minimum_saving",
        "previous_objective",
        "minimum_feasible_primary_objective",
    ):
        result[k] = view.number(trace.get(k))
    saving = trace.get("saving_fraction")
    result["saving_fraction"] = (
        saving if type(saving) in (int, float) and math.isfinite(saving) and abs(saving) <= 1e12 else None
    )
    steps = trace.get("steps", [])
    if not isinstance(steps, list) or len(steps) > 512:
        result["status"] = "invalid"
        return result
    for step in steps:
        if not isinstance(step, dict):
            result["status"] = "partial"
            continue
        stage = view.enum(step.get("stage"), ("primary", "n_minus_one", "revalidate_previous"))
        iteration = view.integer(step.get("iteration"))
        status = view.enum(
            step.get("status"), ("converged", "iterate", "infeasible", "no_candidates", "unproven")
        )
        domains = step.get("domains")
        if (
            not stage
            or not status
            or iteration is None
            or not isinstance(domains, list)
            or len(domains) > 100
        ):
            result["status"] = "partial"
            continue
        item = {
            "stage": stage,
            "iteration": iteration,
            "status": status,
            "domains": [domain_names[d] for d in domains if isinstance(d, str) and d in domain_names],
        }
        for k in (
            "lambda_usd",
            "numerator_usd",
            "denominator",
            "objective_usd",
            "cash_numerator_usd",
            "latency_numerator_usd_equivalent",
        ):
            item[k] = view.number(step.get(k))
        residual = step.get("residual_usd")
        item["residual_usd"] = (
            residual if type(residual) in (int, float) and abs(residual) <= 1e17 else None
        )
        result["steps"].append(item)
    return result


def public_domains(scores, policy, plan, scope):
    """Represent private ownership labels by their enrolled members while preserving common failures."""
    config = policy.get("failure_domain_by_supplier", {})
    members = defaultdict(set)
    selected = {binding(r): r for r in plan.get("accounts", [])}
    for key in scope.values():
        sid = key[0]
        for domain in (
            scores.get(key, {}).get("domain"),
            config.get(str(sid)),
            selected.get(key, {}).get("domain"),
            str(sid),
        ):
            if isinstance(domain, str) and 0 < len(domain) <= 256:
                members[domain].add(sid)
    enrolled = {str(k[0]) for k in scope.values()}
    labels = {name: name if name in enrolled else f"group-{min(ids)}" for name, ids in members.items()}
    if plan.get("source") == "native_commit":
        for key, row in selected.items():
            name = row["domain"]
            if name in enrolled or name.removeprefix("group-") in enrolled:
                labels[name] = name
                for raw in (scores.get(key, {}).get("domain"), config.get(str(key[0]))):
                    if isinstance(raw, str):
                        labels[raw] = name
    for row in (*scores.values(), *selected.values(), *plan.get("failovers", {}).values()):
        domain = row.get("domain")
        row["domain"] = labels.get(domain) if isinstance(domain, str) else None
    if policy:
        policy["failure_domain_by_supplier"] = {
            sid: labels[name] for sid, name in config.items() if sid in enrolled and name in labels
        }
    return labels


def economics(item, score, policy, share):
    windows = item["windows"]
    market_mean = sum(w["rate"] or 0 for w in windows) / 3 if len(windows) == 3 else None
    audit = score.get("audit") or {}
    audit = audit if isinstance(audit, dict) else {}
    result = {k: view.number(audit.get(k)) for k in AUDIT_NUMBERS}
    source = view.enum(
        score.get("cost_source"),
        ("quote_and_workload", "verified_success_bill_ratio", "complete_standardized_attempt_bills"),
    )
    result.update(
        market_mean=market_mean,
        cost_source=source,
        local_lower=item["local_lower"],
        cache_fraction_source=view.enum(
            score.get("cache_fraction_source"),
            (
                "workload_assumption",
                "observed_input_tokens",
                "market_reuse_prior",
                "market_and_observed_tokens",
                "workload_and_observed_tokens",
            ),
        ),
        input_token_read_fraction=item["input_token_read_fraction"],
        verified_success_price_factor=item["verified_success_price_factor"],
        effective_share_ceiling=None,
        assigned_attempts_per_hour=None,
        weighted_cost_usd=None,
        weighted_delivery=None,
        usd_per_expected_delivery=None,
        workload_components_usd=None,
        observed_cache_read_fraction=None,
        weighted_cost_per_hour_usd=None,
        weighted_deliveries_per_hour=None,
        ordinary_workload_cost_usd=None,
        modeled_cache_saving_usd=None,
        calibrated_workload_cost_usd=None,
        reasons=[],
    )
    c, p, cap = (item[k] for k in ("cost_per_attempt", "p_success", "capacity_per_hour"))
    for k in (
        "planning_ttft_ms",
        "market_prior_ttft_ms",
        "local_capped_wait_sum_ms",
        "latency_penalty_per_attempt_usd",
        "objective_per_attempt",
        "cost_without_market_cache_prior_usd",
        "cache_prior_fraction",
        "cache_local_weight",
        "cache_fraction_without_market",
    ):
        result[k] = view.number(score.get(k))
    objective = result["objective_per_attempt"]
    result["objective_per_expected_delivery"] = objective / p if objective is not None and p else None
    result["weighted_latency_penalty_usd_equivalent"] = (
        share * result["latency_penalty_per_attempt_usd"]
        if share is not None and result["latency_penalty_per_attempt_usd"] is not None
        else None
    )
    if c is not None and p:
        result["usd_per_expected_delivery"] = c / p
    if c is not None and share is not None:
        result["weighted_cost_usd"] = share * c
    if p is not None and share is not None:
        result["weighted_delivery"] = share * p
    if result["observed_input_tokens"] and result["observed_cached_tokens"] is not None:
        result["observed_cache_read_fraction"] = ratio(
            result["observed_cached_tokens"] / result["observed_input_tokens"]
        )
    if not policy:
        return result
    demand = policy["forecast_attempts_per_hour"]
    if cap is not None and demand:
        result["effective_share_ceiling"] = min(policy["merchant_cap"], cap / demand)
    if share is not None:
        result["assigned_attempts_per_hour"] = demand * share
        if result["weighted_cost_usd"] is not None:
            result["weighted_cost_per_hour_usd"] = demand * result["weighted_cost_usd"]
        if result["weighted_delivery"] is not None:
            result["weighted_deliveries_per_hour"] = demand * result["weighted_delivery"]
    prices = item["prices"]
    h = result["input_token_read_fraction"]
    if h is not None and prices["input"] is not None and prices["output"] is not None:
        w, inp, out = (policy[k] for k in ("cache_write_fraction", "input_million", "output_million"))
        parts = {
            "uncached_input": inp * (1 - h - w) * prices["input"],
            "cache_read": inp
            * h
            * (prices["input"] if prices["cache_read"] is None else prices["cache_read"]),
            "cache_write": inp
            * w
            * (prices["input"] if prices["cache_write"] is None else prices["cache_write"]),
            "output": out * prices["output"],
        }
        result["workload_components_usd"] = parts
        if result["workload_cost_usd"] is None:
            result["workload_cost_usd"] = sum(parts.values())
        base = inp * prices["input"] + out * prices["output"]
        result["ordinary_workload_cost_usd"] = base
        result["modeled_cache_saving_usd"] = base - result["workload_cost_usd"]
        calibration = result["verified_success_price_factor"]
        result["calibrated_workload_cost_usd"] = result["workload_cost_usd"] * (
            1 if calibration is None else calibration
        )
    if item["local_outcomes"] == 0:
        result["completion_probability"] = market_mean
    if item["local_streams_judged"] == 0:
        result["stream_probability"] = market_mean
    if result["completion_probability"] is not None and result["failure_charge_multiplier"] is None:
        q = result["completion_probability"]
        result["failure_charge_multiplier"] = q + policy["failure_charge_fraction"] * (1 - q)
    return result


def constraint(key, label, actual, op, limit, unit="fraction"):
    slack = actual - limit if op == ">=" else limit - actual if op == "<=" else -abs(actual - limit)
    return dict(
        key=key,
        label=label,
        actual=actual,
        op=op,
        limit=limit,
        unit=unit,
        slack=slack,
        passed=slack >= -1e-7,
        binding=abs(slack) <= 1e-7,
    )


def allocation_metrics(accounts, weights, policy, count, lost=None):
    """Evaluate the exact published fractions. Only rows carrying positive mass are needed for sums."""
    if not policy or not weights or abs(sum(weights.values()) - 1) > 1e-7:
        return {}, []
    active = [
        (a, weights.get(str(a["supplier_id"]), 0))
        for a in accounts
        if weights.get(str(a["supplier_id"]), 0) > 0
    ]
    if len(active) != sum(w > 0 for w in weights.values()) or any(
        a["domain"] is None
        or a["p_success"] is None
        or a["cost_per_attempt"] is None
        or a["cache_constraint_index"] is None
        or a["local_qualified"] is None
        or len(a["windows"]) != 3
        or any(w["wilson"] is None for w in a["windows"])
        for a, _ in active
    ):
        return {}, []
    rows = [
        {
            "p_success": a["p_success"],
            "cost_per_attempt": a["cost_per_attempt"],
            "supplier_id": a["supplier_id"],
            "domain": a["domain"],
            "lcbs": [win["wilson"] for win in a["windows"]],
            "planning_window_lowers": a.get("planning_window_lowers"),
            "market_cache_index": a["cache_constraint_index"],
            "badge_rank": optimize.TIERS.get(a["badge"], 0),
            "local_qualified": a["local_qualified"],
        }
        for a, _ in active
    ]
    w = [v for _, v in active]
    selector_nums = (
        "objective_per_attempt",
        "planning_ttft_ms",
        "latency_penalty_per_attempt_usd",
        "cost_without_market_cache_prior_usd",
        "input_token_read_fraction",
    )
    if all(all(a.get(k) is not None for k in selector_nums) for a, _ in active):
        for (a, _), row in zip(active, rows):
            row.update({k: a[k] for k in selector_nums})
    if not sum(r["p_success"] * x for r, x in zip(rows, w)):
        return {}, []
    metric_policy = policy
    if policy.get("continuity_first") and any(row["planning_window_lowers"] is None for row in rows):
        # Earlier continuous score journals recorded cash and market confidence without separate planning bounds.
        metric_policy = {**policy, "continuity_first": False}
    metrics = optimize.evaluate(rows, w, metric_policy)
    metrics["expected_cost_per_attempt_usd"] = sum(a["cost_per_attempt"] * x for a, x in active)
    metrics["expected_cost_per_hour_usd"] = (
        metrics["expected_cost_per_attempt_usd"] * policy["forecast_attempts_per_hour"]
    )
    metrics["expected_deliveries_per_hour"] = (
        metrics["predicted_success"] * policy["forecast_attempts_per_hour"]
    )
    domains = defaultdict(float)
    for a, x in active:
        domains[a["domain"]] += x
    if policy.get("continuity_first"):
        metrics["max_domain_share"] = max(domains.values())
    checks = [
        constraint("total_share", "常态份额合计" if lost is None else "接管份额合计", sum(w), "=", 1),
        constraint("merchant_cap", "最大故障域份额", max(domains.values()), "<=", policy["merchant_cap"]),
    ]
    planning_bounds = metrics.get("planning_window_lowers")
    bound_name = "规划下限" if planning_bounds is not None else "Wilson 下限"
    checks.extend(
        constraint(
            f"window_{i + 1}", f"第 {i + 1} 个四小时窗 {bound_name}", x, ">=", policy["target_success"]
        )
        for i, x in enumerate(planning_bounds if planning_bounds is not None else metrics["window_lowers"])
    )
    if any(
        (a["local_outcomes"] or 0) >= policy["local_minimum_observations"] and a["exclusions"] == []
        for a in accounts
    ):
        if all(a["local_lower"] is not None for a, _ in active):
            checks.append(
                constraint(
                    "local_lower",
                    "本地合格交付下限",
                    sum(a["local_lower"] * x for a, x in active),
                    ">=",
                    policy["target_success"],
                )
            )
    for tier, floor in policy["tier_share_floors"].items():
        actual = sum(x for r, x in zip(rows, w) if r["badge_rank"] >= optimize.TIERS[tier])
        checks.append(
            constraint(
                "tier_" + tier,
                {"gold": "金级", "silver": "银级", "bronze": "铜级", "certified": "认证", "none": "全部"}[
                    tier
                ]
                + "及以上份额",
                actual,
                ">=",
                floor,
            )
        )
    if policy["minimum_market_cache_index"]:
        checks.append(
            constraint(
                "cache_index",
                "组合市场缓存指数",
                metrics["market_cache_index"],
                ">=",
                policy["minimum_market_cache_index"],
            )
        )
    if not policy.get("continuity_first"):
        checks.append(constraint("accounts", "常态与备用共用账号数", count, "<=", policy["max_accounts"], "accounts"))
    if lost is not None:
        checks.append(constraint("outage_exposure", "故障域残留份额", domains.get(lost, 0), "=", 0))
    for a, x in active:
        if a["capacity_per_hour"] is not None:
            checks.append(
                constraint(
                    f"capacity_{a['supplier_id']}",
                    f"商户 {a['supplier_id']} 每小时承接量",
                    policy["forecast_attempts_per_hour"] * x,
                    "<=",
                    a["capacity_per_hour"],
                    "attempts_per_hour",
                )
            )
    return metrics, checks


def native_scope(state, overview, pool):
    try:
        inventory = inventory_scope(view.document(state / "inventory.json"), pool)
    except ERRORS:
        inventory = {}
    result = {}
    for row in overview.get("merchants", []):
        aid = view.integer(row.get("account_id"), 1)
        if aid is None:
            continue
        known = inventory.get(aid, {})
        key = binding({**known, **{k: v for k, v in row.items() if v is not None}})
        if None in key or (known and binding(known) != key) or aid in result:
            continue
        result[aid] = key
    return result


def approved_plan(state, route, scope, pool):
    revision = route.get("revision")
    try:
        view.require(view.rev(revision) and view.instant(route.get("observed_at")))
        if route.get("committed_plan") is not None:
            plan = route["committed_plan"]
            view.require(plan.get("model") == pool.model and plan.get("protocol") == pool.protocol)
            source = "native_commit"
        else:
            signed = view.document(state / "policy.json")
            view.require(signed.get("revision") == revision == reconcile.revision(signed["models"]))
            view.require(view.stamp(signed.get("observed_at")) == route["observed_at"])
            plan = signed["models"][pool.model]
            source = "controller_record_for_native_revision"
        view.require(plan.get("feasible", True) is route.get("feasible"))
        if (
            plan.get("feasible", True) is False
            and plan.get("accounts") == []
            and plan.get("failovers") == {}
        ):
            return {"accounts": [], "failovers": {}, "feasible": False, "source": source}
        eligible = {
            (pool.model, key[0]): dict(zip(view.BINDING, (*key, aid)), model=pool.model)
            for aid, key in scope.items()
        }
        normalized = reconcile.validate_plan(plan, eligible, expected_protocol=pool.protocol)
        view.require(
            all(r["account_id"] in scope and binding(r) == scope[r["account_id"]] for r in plan["accounts"])
        )
        return {**normalized, "source": source}
    except ERRORS:
        return {}


def decision_account(aid, key, score, raw, grid, selection, plan, measured, policy, eligible_trace, pool):
    row = public_row(key, raw, score, aid, grid, pool.model)
    row.update({k: view.number(score.get(k)) for k in SCORE_NUMBERS})
    planning = score.get("planning_window_lowers")
    if isinstance(planning, list) and len(planning) == 3 and all(ratio(value) is not None for value in planning):
        row["planning_window_lowers"] = planning
    for k in ("p_success", "local_lower", "input_token_read_fraction"):
        row[k] = ratio(row[k])
    selected = selection.get(key)
    role = (
        selected["role"]
        if selected
        else "draining"
        if any(r["account_id"] == aid for r in plan.get("draining_accounts", []))
        else "halted"
        if plan.get("feasible") is False
        else "excluded"
        if row["exclusions"]
        else "unselected"
        if plan
        else None
    )
    share = selected["share"] if selected else 0.0 if plan else None
    name = native_pool.account_name(key[0], pool.model)
    row.update(
        share=share,
        role=role,
        local_qualified=yes_no(score.get("local_qualified")),
        domain=selected["domain"] if selected else score.get("domain"),
        score_status="ok" if score else "missing",
        observed=observed(measured),
        quality_exceptions=["market_ttft_above_preference"]
        if "market_ttft_above_preference" in (score.get("quality_exceptions") or []) else [],
        native_account_name=name,
        native_account_url=(native + "?" + urlencode({"search": name, "group": pool.group_id}, quote_via=quote)
                            if (native := workspace_links(pool).get("sub2_accounts")) else None),
    )
    details = economics(row, score, policy, share)
    row["economics"] = details
    reasons = details["reasons"]
    if not score:
        reasons.append("本轮没有这个挂牌的评估记录。")
    elif row["exclusions"]:
        reasons.append("本轮评分记录列出了准入限制。")
    elif role == "standby":
        reasons.append("该账号保留为备用，常态首派目标为零。")
    elif role == "unselected":
        reasons.append("通过准入后，本轮方案未分配常态或单故障接管份额。")
    elif role == "primary" and policy:
        if abs(share - policy["merchant_cap"]) <= 1e-7:
            reasons.append("常态份额达到单一故障域的配置上限。")
        capacity = row["capacity_per_hour"]
        if capacity is not None and abs(share * policy["forecast_attempts_per_hour"] - capacity) <= 1e-7:
            reasons.append("所分配的每小时首派量达到该线路的规划容量。")
        if eligible_trace.get("selection_mode") == "previous_weights_revalidated":
            reasons.append("旧份额通过当前常态与故障约束校验，预测节约幅度低于换线门槛。")
        elif not reasons:
            reasons.append("此份额属于通过组合约束的常态解，费用和交付贡献列在下方。")
    return row


def build_insights(state, overview, *, ledger_state=None):
    state = Path(state)
    now = view.instant(overview["generated_at"])
    pool = projection_scope(overview)
    scope = native_scope(ledger_state if ledger_state is not None else state, overview, pool)
    by_key = {key: aid for aid, key in scope.items()}
    route = overview.get("routing", {})
    asof = view.instant(route.get("observed_at"))
    revision = route.get("revision")
    score_doc = score_record(state, revision, asof, pool.model)
    report = view.document(state / "status.json")
    allocation = report.get("allocation")
    if (
        (report.get("model"), report.get("group_id")) != (pool.model, pool.group_id)
        or not isinstance(allocation, dict)
        or allocation.get("revision") != revision
        or not revision
        or view.instant(report.get("market_asof")) != asof
    ):
        report = {}
    current = raw_policy(view.document(state / "pilot-policy.json"), pool.model, pool.protocol)
    policy, policy_source = policy_for_decision(score_doc, report, current, pool)
    snaps = {s: snapshot(state, s, pool.model) for s in SCOPES}
    market = public_market(*snaps[SCOPES[0]], current, by_key, now)
    which = view.enum(score_doc.get("market_scope") or report.get("market_scope"), SCOPES)
    source = {}
    if asof:
        matches = [
            (s, snap)
            for s, (snap, _) in snaps.items()
            if snap and view.instant(snap["asof"]) == asof and (which is None or which == s)
        ]
        if len(matches) == 1:
            which, source = matches[0]
    market["is_decision_source"] = bool(which == SCOPES[0] and source)
    grid = grid_values(score_doc.get("grid")) or grid_for(source)
    raw_by_key = {binding(r): r for r in source.get("items", [])}
    scores = {}
    rows = score_doc.get("scores")
    if isinstance(rows, list) and len(rows) <= 2 * len(scope):
        valid_scores = [
            r for r in rows if isinstance(r, dict) and r.get("model") == pool.model and binding(r) in by_key
        ]
        if len(valid_scores) == len({binding(r) for r in valid_scores}):
            scores = {binding(r): r for r in valid_scores}
    plan = approved_plan(state, route, scope, pool)
    domain_names = public_domains(scores, policy, plan, scope)
    selection = {binding(r): r for r in plan.get("accounts", [])}
    solver = recorded_solver(score_doc, domain_names, by_key)
    if (
        policy
        and solver["continuity_mode"] in ("full_demand", "reduced_demand")
        and solver["usable_forecast_per_hour"]
    ):
        policy = {**policy, "forecast_attempts_per_hour": solver["usable_forecast_per_hour"]}
    if policy and plan.get("continuity_first"):
        policy = {**policy, "merchant_cap": plan["merchant_cap"],
                  "forecast_attempts_per_hour": plan["usable_forecast_per_hour"]}
        workload = solver.get("workload") or {}
        if all(workload.get(k) is not None for k in ("input_million", "output_million", "latency_value_usd_per_second")):
            policy.update({k: workload[k] for k in ("input_million", "output_million", "latency_value_usd_per_second")})
    measured = {r["account_id"]: r for r in overview.get("merchants", []) if r.get("account_id") in scope}
    accounts = [
        decision_account(
            aid,
            key,
            scores.get(key, {}),
            raw_by_key.get(key, {}),
            grid,
            selection,
            plan,
            measured.get(aid, {}),
            policy,
            solver,
            pool,
        )
        for aid, key in sorted(scope.items())
    ]
    weights = {str(a["supplier_id"]): a["share"] for a in selection.values()}
    metrics, constraints = allocation_metrics(accounts, weights, policy, len(selection))
    scenarios = []
    for sid, backup in plan.get("failovers", {}).items():
        case_policy = dict(policy, merchant_cap=backup["merchant_cap"], forecast_attempts_per_hour=backup["usable_forecast_per_hour"]) if policy and "merchant_cap" in backup else policy
        metrics_s, checks_s = allocation_metrics(
            accounts, backup["weights"], case_policy, len(selection), backup["domain"]
        )
        scenarios.append(
            {
                "lost_supplier_id": int(sid),
                "lost_domain": backup["domain"],
                "weights": backup["weights"],
                "metrics": metrics_s,
                "merchant_cap": backup.get("merchant_cap"),
                "usable_forecast_per_hour": backup.get("usable_forecast_per_hour"),
                "constraints": checks_s,
            }
        )
    by_domain = {s["lost_domain"]: s["metrics"] for s in scenarios}
    solver["outage_aggregate"] = None
    if by_domain and None not in by_domain and all(m for m in by_domain.values()):
        cost = sum(m["expected_cost_per_attempt_usd"] for m in by_domain.values())
        deliveries = sum(m["predicted_success"] for m in by_domain.values())
        solver["outage_aggregate"] = {
            "scenario_count": len(by_domain),
            "total_expected_cost_usd": cost,
            "total_expected_deliveries": deliveries,
            "usd_per_expected_delivery": cost / deliveries,
            "worst_usd_per_expected_delivery": max(
                m["usd_per_expected_delivery"] for m in by_domain.values()
            ),
        }
        if all(m.get("latency_penalty_per_attempt_usd") is not None for m in by_domain.values()):
            penalty = sum(m["latency_penalty_per_attempt_usd"] for m in by_domain.values())
            solver["outage_aggregate"].update(
                total_latency_penalty_usd_equivalent=penalty,
                objective_per_expected_delivery=(cost + penalty) / deliveries,
            )
    # Historical score rows can outlive the exact targeted quote file, or the reverse. Preserve both observations.
    status = (
        "missing"
        if not score_doc
        else "ok"
        if plan and scope and len(scores) == len(scope) and grid and policy
        else "partial"
    )
    decision = {
        "status": status,
        "as_of": view.stamp(asof),
        "scope": which,
        "revision": view.rev(revision),
        "score_logged_at": view.stamp(score_doc.get("logged_at")),
        "weight_source": plan.get("source"),
        "has_exact_quote": bool(source),
        "feasible": yes_no(route.get("feasible")),
        "state": view.enum(
            route.get("state"),
            (
                "serving",
                "degraded",
                "failover",
                "halted",
                "expired",
                "unavailable",
                "health_unavailable",
                "native_mismatch",
            ),
        ),
        "policy": policy,
        "policy_source": policy_source,
        "windows": time_windows(grid),
        "solver": solver,
        "metrics": metrics,
        "constraints": constraints,
        "scenarios": scenarios,
        "accounts": accounts,
    }
    return {
        "generated_at": view.stamp(now),
        "hours": overview["hours"],
        "model": pool.model,
        "protocol": pool.protocol,
        "group_id": pool.group_id,
        "channel_id": pool.channel_id,
        "market": market,
        "decision": decision,
        "links": workspace_links(pool),
        "observation_window": {
            k: overview.get("stats", {}).get(k) for k in ("window_start", "window_end", "window_complete")
        },
        "availability": {
            k: {
                "status": view.enum(
                    v.get("status"),
                    ("ok", "partial", "stale", "unavailable", "missing", "invalid", "scope_mismatch"),
                    "unknown",
                ),
                "as_of": view.stamp(v.get("as_of")),
            }
            for k, v in overview.get("availability", {}).items()
            if k in ("edge", "receipts", "native", "telemetry", "scores")
        },
    }
