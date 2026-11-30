"""Allowlisted projections of independent portfolio worker snapshots and scoped native data."""

import re
from datetime import datetime, timedelta
from functools import lru_cache
from hashlib import sha256
from statistics import median
from urllib.parse import urlencode, urlsplit

from dispatch.dispatch_config import MARKET_ORIGIN
from . import common as view

MAX_MODELS = 48
MAX_LISTINGS = 1500
MAX_MARKET = 8 << 20
IDENTITY = ("model", "protocol")
POOL_FIELDS = ("group_id", "channel_id")
MARKET_STATES = ("fresh", "stale", "source_unavailable", "unlisted", "pending")
PRICES = (
    "input_price_micros",
    "output_price_micros",
    "cache_read_price_micros",
    "cache_write_price_micros",
    "per_request_price_micros",
)
COUNTS = (
    "samples_24h",
    "market_sample_count",
    "recent_successes",
    "recent_attempts",
    "recent_window_hours",
    "last_success_at",
    "local_outcomes",
    "local_streams_judged",
    "attribution_conflicts",
)
LISTING_NUMBERS = (
    "bond_usd",
    "p50_ttft_ms",
    "throughput_tps",
    "capacity_per_hour",
    "cost_per_attempt",
    "planning_ttft_ms",
    "latency_penalty_per_attempt_usd",
    "objective_per_attempt",
    "market_prior_ttft_ms",
    "cost_without_market_cache_prior_usd",
    "workload_cost_usd",
    "verified_success_price_factor",
)
FRACTIONS = (
    "success_rate_24h",
    "cache_index",
    "p_success",
    "local_lower",
    "share",
    "input_token_read_fraction",
    "market_cache_index",
    "cache_prior_fraction",
    "cache_local_weight",
)
METRICS = (
    "usd_per_expected_delivery",
    "predicted_success",
    "worst_market_lower",
    "max_supplier_share",
    "market_cache_index",
    "certified_share",
    "qualified_share",
    "expected_cost_per_attempt_usd",
    "planning_ttft_ms",
    "latency_penalty_per_attempt_usd",
    "objective_per_expected_delivery",
    "cash_without_market_cache_prior_per_expected_delivery_usd",
    "modeled_cached_input_fraction",
)
SUMMARY_FIELDS = (
    "min_input_usd_per_m",
    "median_ttft_ms",
    "median_cache_index",
    "median_success_24h",
    "available_listings",
)
SCOPES = ("full_public_search", "provisioned_only", "tracked_listings")
PLAN_SCOPES = ("full_public_search", "public_market_hypothesis")
QUALITY_REASONS = {
    "market_ttft_above_preference", "thin_market_history_native_evidence", "recent_success_from_native",
    "ttft_from_native", "market_badge_below_preference", "market_first_token_unmeasured",
    "market_last_success_aged", "market_last_success_unmeasured", "market_history_below_preference",
    "insufficient_evidenced_capacity", "slow_merchant_required", "native_evidence_required",
    "portfolio_quality_target_unattainable", "normal_concentration_unattainable",
    "full_normal_outage_coverage_unavailable", "unmeasured_capacity",
}




def plan_revision(value):
    return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{16}|[0-9a-f]{20}", value) else None


def external_source(source, model):
    if not isinstance(source, dict):
        return None
    search = MARKET_ORIGIN + "/api/marketplace/public/channels/search?" + urlencode({"model": model})
    output = {
        "market_url": search if source.get("market_url") == search else None,
        "official_url": None,
        "catalog": {},
    }
    official = source.get("official_url")
    if isinstance(official, str) and len(official) <= 250:
        url = urlsplit(official)
        if (
            url.scheme == "https"
            and url.netloc
            in ("developers.openai.com", "platform.openai.com", "platform.claude.com", "docs.anthropic.com")
            and not url.query
            and not url.fragment
            and re.fullmatch(r"/[a-zA-Z0-9_./-]+", url.path)
            and ".." not in url.path
        ):
            output["official_url"] = official
    references = {
        "pricing": "/api/pricing",
        "hot": "/api/marketplace/hot-models",
        "price_range": f"/api/marketplace/platform-models/{model}/price-range",
    }
    for key, path in references.items():
        block = (source.get("catalog") or {}).get(key)
        if not isinstance(block, dict) or block.get("source_url") != MARKET_ORIGIN + path:
            continue
        status = view.enum(block.get("status"), ("listed", "unlisted", "unavailable"))
        raw = block.get("record")
        record = None
        if (
            status == "listed"
            and isinstance(raw, dict)
            and raw.get("model_name", raw.get("platform_model")) == model
        ):
            record = {"platform_model" if key == "price_range" else "model_name": model}
            for k in (
                "listing_count",
                "usage_rank",
                "vendor_id",
                "quota_type",
                "min_input_price_micros",
                "min_per_request_price_micros",
                *(p.replace("_micros", f"_{edge}_micros") for p in PRICES for edge in ("min", "max")),
            ):
                if k in raw:
                    record[k] = view.integer(raw[k])
            for k in ("brand", "category", "charge_type", "pricing_currency"):
                if k in raw:
                    record[k] = label(raw[k])
            endpoints = raw.get("supported_endpoint_types")
            if isinstance(endpoints, list) and len(endpoints) <= 50:
                record["supported_endpoint_types"] = [p for p in endpoints if protocol(p)]
        output["catalog"][key] = {
            "source_url": MARKET_ORIGIN + path,
            "observed_at": view.stamp(block.get("observed_at")),
            "status": status,
            "record": record,
        }
    return output


def model_key(model):
    return sha256(model.encode("utf-8")).hexdigest()[:24]


def label(value, fallback=None):
    if isinstance(value, str) and 0 < len(value.strip()) <= 100 and value.isprintable():
        return value.strip()
    return fallback


def identifier(value):
    return value if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,78}", value) else None


def protocol(value):
    return value if isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", value) else None


def boolean(value):
    return value if type(value) is bool else None


def fraction(value):
    value = view.number(value)
    return value if value is not None and value <= 1 else None


def public_rows(value, limit=MAX_LISTINGS):
    view.require(isinstance(value, list) and len(value) <= limit and all(isinstance(x, dict) for x in value))
    return value


def registered(row):
    model = identifier(row["model"])
    view.require(model and row.get("key") == model_key(model))
    proto = view.enum(row["protocol"], ("chat", "messages", "responses"))
    group, channel = (view.integer(row.get(k), 1) for k in POOL_FIELDS)
    view.require(proto and (group and channel or all(row.get(k) is None for k in POOL_FIELDS)))
    aliases = row.get("aliases", [])
    view.require(isinstance(aliases, list) and len(aliases) <= 24)
    return {
        "model": model,
        "display_name": label(row.get("display_name"), model),
        "protocol": proto,
        "group_id": group,
        "channel_id": channel,
        "key": model_key(model),
        "aliases": [a for a in aliases if identifier(a)],
        "interval_seconds": view.integer(row.get("interval_seconds"), 1),
    }


def file_id(path, cap):
    view.require(path.resolve() == path.absolute())
    stat = path.stat()
    view.require(0 < stat.st_size <= cap)
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


@lru_cache(maxsize=12)
def frozen_json(path, identity, cap):
    with path.open("rb") as handle:
        raw = handle.read(cap + 1)
    view.require(len(raw) <= cap and file_id(path, cap) == identity)
    result = view.reconcile.decode_json(raw)
    view.require(isinstance(result, dict) and type(result.get("version")) is int and result["version"] == 1)
    return result


def registry(app):
    return app.catalog.models()


def listing(row, model):
    view.require(row.get("model") == model)
    ids = {f: view.integer(row.get(f), 1) for f in view.BINDING[:3]}
    view.require(all(ids.values()))
    price = row.get("price_micros") or {}
    view.require(isinstance(price, dict))
    info = {
        **ids,
        "model": model,
        "protocol": protocol(row.get("protocol")),
        "supplier_name": label(row.get("supplier_name")),
        "channel_name": label(row.get("channel_name")),
        "badge": view.enum(
            row.get("badge"),
            ("verified", "certified", "bonded", "gold", "silver", "bronze", "none", "unverified", "guaranteed"),
        ),
        "cache_hit_state": view.enum(
            row.get("cache_hit_state"), ("zero", "rate", "unknown", "not_supported", "no_data", "no_calls")
        ),
        "available": boolean(row.get("available")),
        "authenticity_guaranteed": boolean(row.get("authenticity_guaranteed")),
        "is_seed": boolean(row.get("is_seed")),
        "listing_availability": view.integer(row.get("listing_availability")),
        "local_qualified": boolean(row.get("local_qualified")),
        "cost_source": view.enum(
            row.get("cost_source"),
            ("quote_and_workload", "verified_success_bill_ratio", "complete_standardized_attempt_bills"),
        ),
        "cache_fraction_source": protocol(row.get("cache_fraction_source")),
        "role": view.enum(row.get("role"), ("primary", "standby", "excluded", "unselected")),
        "pricing_currency": view.enum(row.get("pricing_currency"), ("USD", "CNY", "EUR", "GBP")),
        "pricing_unit": protocol(row.get("pricing_unit")),
        "charge_type": protocol(row.get("charge_type")),
        "price_micros": {key: view.integer(price.get(key)) for key in PRICES},
        "exclusions": sorted({view.enum(v, view.EXCLUSIONS, "other") for v in row.get("exclusions", [])}),
    }
    info.update(
        last_sample_at=view.stamp(row.get("last_sample_at")),
        capacity_source=view.enum(row.get("capacity_source"), (
            "observed_market_traffic", "settled_native_completions", "unmeasured_demand_prior"
        )),
        quality_exceptions=[reason for reason in row.get("quality_exceptions", []) if reason in QUALITY_REASONS],
    )
    info.update({k: view.integer(row.get(k)) for k in COUNTS})
    info.update({k: view.number(row.get(k)) for k in LISTING_NUMBERS})
    info.update({k: fraction(row.get(k)) for k in FRACTIONS})
    if info["p50_ttft_ms"] == 0:
        info["p50_ttft_ms"] = None
    if info["cache_hit_state"] == "zero":
        info["cache_index"] = 0
    elif info["cache_hit_state"] != "rate":
        info["cache_index"] = None
    windows = []
    for window in public_rows(row.get("windows") or [], 6):
        start, end = view.instant(window.get("start")), view.instant(window.get("end"))
        k, n = view.integer(window.get("k")), view.integer(window.get("n"))
        covered = boolean(window.get("complete"))
        if start and end and start < end and (covered is False or k is not None and n is not None and k <= n):
            windows.append(
                {"start": view.stamp(start), "end": view.stamp(end), "k": k, "n": n, "complete": covered}
            )
    info["windows"] = windows
    quote = row.get("official_price")
    if isinstance(quote, dict):
        info["official_price"] = {k: view.number(v) for k, v in quote.items() if k in PRICES}
        for k in ("source", "provider_id", "model_id", "last_updated"):
            val = quote.get(k)
            if view.number(val) is not None or identifier(val):
                info["official_price"][k] = val
    audit = row.get("audit")
    if isinstance(audit, dict):
        try:
            from dispatch.observer.insights import AUDIT_NUMBERS
        except ImportError:
            pass
        else:
            info["audit"] = {k: view.number(audit[k]) for k in AUDIT_NUMBERS if k in audit}
    return info


def measures(values):
    if not isinstance(values, dict):
        return None
    result = {k: view.number(values.get(k)) for k in METRICS}
    lows = values.get("window_lowers")
    result["window_lowers"] = [fraction(v) for v in lows] if isinstance(lows, list) and len(lows) <= 3 else []
    return result


def weights(raw, sellers):
    if not isinstance(raw, dict):
        return {}
    return {sid: fraction(v) for sid, v in raw.items() if sid in sellers and fraction(v) is not None}


def policy_view(raw, entry, sellers=()):
    from dispatch.observer.insights import raw_policy

    policy = raw_policy(raw, entry["model"], entry["protocol"])
    if not policy:
        return None
    domains = policy.pop("failure_domain_by_supplier", {})
    grouped = {}
    for sid, domain in domains.items():
        if sid in sellers:
            grouped.setdefault(domain, []).append(sid)
    policy["failure_domain_by_supplier"] = {
        sid: members[0] if len(members) == 1 else f"group-{min(map(int, members))}"
        for members in grouped.values()
        for sid in members
    }
    return policy


def risk_view(raw, sellers):
    if not isinstance(raw, dict):
        return None
    result = {
        key: view.integer(raw.get(key))
        for key in ("eligible_domains", "minimum_domains", "minimum_surviving_domains", "domain_shortfall")
    }
    result["required_cap_if_one_lost"] = fraction(raw.get("required_cap_if_one_lost"))
    result["rows"] = []
    for r in public_rows(raw.get("rows") or [], 12):
        name = view.enum(r.get("label"), ("single_loss_cap_50", "single_loss_cap_100", "normal_only_cap_50"))
        if name is None:
            continue
        result["rows"].append(
            {
                "label": name,
                "n_minus_one": boolean(r.get("n_minus_one")),
                "merchant_cap": fraction(r.get("merchant_cap")),
                "feasible": boolean(r.get("feasible")),
                **{
                    k: view.number(r.get(k))
                    for k in ("forecast_per_hour", "usd_per_expected_delivery", "expected_ttft_ms")
                },
                "weights": [
                    {"supplier_id": v["supplier_id"], "share": fraction(v["share"])}
                    for v in public_rows(r.get("weights") or [], 128)
                    if str(v.get("supplier_id")) in sellers and fraction(v.get("share")) is not None
                ],
            }
        )
    return result


def analysis_view(raw, entry, rows):
    from dispatch.observer.insights import recorded_solver, sensitivity_view

    if not isinstance(raw, dict):
        return None
    view.require(raw.get("model", entry["model"]) == entry["model"]
                 and raw.get("protocol", entry["protocol"]) == entry["protocol"])
    by_binding = {tuple(r[k] for k in view.BINDING[:3]): r for r in rows}
    sellers = {str(r["supplier_id"]) for r in rows}
    active = []
    for acc in public_rows(raw.get("accounts") or [], 128):
        chosen = by_binding.get(tuple(acc.get(k) for k in view.BINDING[:3]))
        if raw.get("feasible") is True:
            view.require(chosen and chosen["protocol"] in (None, entry["protocol"]))
        if chosen:
            active.append(
                {
                    **{k: chosen[k] for k in view.BINDING[:3]},
                    "model": entry["model"],
                    "share": fraction(acc.get("share")),
                    "role": view.enum(acc.get("role"), ("primary", "standby")),
                    **{
                        k: view.number(acc.get(k))
                        for k in (*LISTING_NUMBERS, *FRACTIONS)
                        if k not in ("share",)
                    },
                }
            )
    failovers = {}
    domain_names = {s: s for s in sellers}
    for sid, case in (raw.get("failovers") or {}).items():
        if sid in sellers and isinstance(case, dict):
            domain = case.get("domain")
            if isinstance(domain, str):
                domain_names.setdefault(domain, f"group-{sid}")
            failovers[sid] = {
                "domain": domain_names.get(domain),
                "weights": weights(case.get("weights"), sellers),
                "metrics": measures(case.get("metrics")),
            }
    reason = raw.get("reason")
    if reason not in (
        *view.EXCLUSIONS, "no_exact_model_protocol_listings", "no_tradeable_capacity",
        "no_feasible_allocation",
        "unlisted",
        "no_candidates",
        "source_unavailable",
        "solver_error",
        "insufficient_evidence",
        "no_exact_public_listings",
        "infeasible under market evidence, trust, concentration, capacity and configured outage scenarios",
    ):
        reason = "infeasible" if raw.get("feasible") is False else None
    telemetry = raw.get("telemetry") or {}
    workload = raw.get("workload") or {}
    t_source = view.enum(telemetry.get("source"), ("native_and_market", "public_market"))
    w_source = view.enum(workload.get("source"), ("native_meter_and_prior", "configured_request_prior"))
    return {
        "model": entry["model"],
        "protocol": entry["protocol"],
        "continuity_state": view.enum(raw.get("continuity_state"), ("protected", "degraded")),
        "continuity_first": boolean(raw.get("continuity_first")),
        "continuity_reasons": [reason for reason in raw.get("continuity_reasons", []) if reason in QUALITY_REASONS],
        "requested_forecast_per_hour": view.number(raw.get("requested_forecast_per_hour")),
        "usable_forecast_per_hour": view.number(raw.get("usable_forecast_per_hour")),
        "workload": {
            "source": w_source,
            **{k: view.number(workload.get(k)) for k in ("sample_requests", "observed_input_tokens", "observed_output_tokens",
                "prior_requests", "prior_input_tokens", "prior_output_tokens", "input_tokens_per_request",
                "output_tokens_per_request", "latency_value_usd_per_second", "prior_attempts_per_hour",
                "observed_last_hour", "load_local_weight", "forecast_attempts_per_hour")},
        } if w_source and workload.get("model") == entry["model"] else None,
        "telemetry": {
            "source": t_source, "last_sample_at": view.stamp(telemetry.get("last_sample_at")),
            **{k: view.integer(telemetry.get(k)) for k in ("sample_requests", "meter_only_requests", "failed_requests", "verified_receipts")},
        } if t_source else None,
        "model_verified": raw.get("model") == entry["model"],
        "scope": view.enum(raw.get("scope"), PLAN_SCOPES),
        "status": view.enum(
            raw.get("status"), ("feasible", "infeasible", "unlisted", "insufficient_evidence", "solver_error")
        ),
        "selection_mode": view.enum(raw.get("selection_mode"), ("optimized", "previous_weights_revalidated")),
        "minimum_feasible_primary_usd": view.number(raw.get("minimum_feasible_primary_usd")),
        "sensitivity": sensitivity_view(raw.get("sensitivity"), by_binding),
        "risk_comparison": risk_view(raw.get("risk_comparison"), sellers),
        "policy": policy_view(raw.get("policy"), entry, sellers),
        "feasible": boolean(raw.get("feasible")),
        "eligible": view.integer(raw.get("eligible")),
        "eligible_suppliers": view.integer(raw.get("eligible_suppliers")),
        "reason": reason,
        "revision": plan_revision(raw.get("revision")),
        "metrics": measures(raw.get("metrics")),
        "accounts": active,
        "failovers": failovers,
        "trace": recorded_solver({"model": entry["model"], "solver_trace": raw.get("trace")}, domain_names, by_binding),
    }


def sample_signals(rows):
    observed = [r["available"] for r in rows if r["available"] is not None]
    available = [r for r in rows if r["available"] is True]
    comparable = [
        r["price_micros"]
        for r in available
        if r["charge_type"] == "per_token"
        and r["pricing_currency"] == "USD"
        and r["pricing_unit"] == "per_1m_tokens"
    ]
    inputs = [r["input_price_micros"] / 1e6 for r in comparable if r["input_price_micros"] is not None]
    outputs = [r["output_price_micros"] / 1e6 for r in comparable if r["output_price_micros"] is not None]
    signals = {
        "population": "available_listings",
        "lowest_input_usd_per_million": min(inputs, default=None),
        "lowest_output_usd_per_million": min(outputs, default=None),
        "priced_listings": sum(
            r["input_price_micros"] is not None and r["output_price_micros"] is not None for r in comparable
        ),
        "available_listings": sum(observed) if observed else None,
        "availability_sample_count": len(observed),
    }
    for key, name, count in (
        ("p50_ttft_ms", "median_p50_ttft_ms", "ttft_listings"),
        ("success_rate_24h", "median_success_rate_24h", "success_listings"),
        ("cache_index", "median_cache_index", "cache_listings"),
    ):
        values = [row[key] for row in available if row[key] is not None]
        signals[name] = median(values) if values else None
        signals[count] = len(values)
    return signals


def extract_current(path, entry):
    cap = MAX_MARKET
    info = file_id(path, cap)
    return project_current(path, info, tuple(entry[k] for k in IDENTITY))


@lru_cache(maxsize=12)
def project_current(path, info, identity):
    raw = frozen_json(path, info, MAX_MARKET)
    view.require(tuple(raw.get(k) for k in IDENTITY) == identity)
    entry = dict(zip(IDENTITY, identity))
    current = {k: view.stamp(raw.get(k)) for k in ("observed_at", "expires_at", "last_attempt_at")}
    current["watch_enabled"] = boolean(raw.get("watch_enabled"))
    current["schedule_status"] = view.enum(raw.get("schedule_status"), ("scheduled", "paused", "archived"))
    current["applied_registry_revision"] = view.integer(raw.get("registry_revision"))
    current["market_status"] = view.enum(raw.get("market_status"), MARKET_STATES)
    view.require(current["market_status"])
    market = raw.get("market")
    rows = []
    result = None
    analysis = None
    analysis_status = "unavailable"
    signals = None
    if market is not None:
        view.require(isinstance(market, dict))
        rows = [listing(r, entry["model"]) for r in public_rows(market.get("listings") or [])]
        unique = {tuple(r[k] for k in view.BINDING[:3]) for r in rows}
        view.require(len(unique) == len(rows) and view.integer(market.get("exact_listings")) == len(rows))
        observed = view.instant(current["observed_at"])
        exp = view.instant(current["expires_at"])
        view.require(observed and exp and observed < exp and view.instant(market.get("asof")))
        protocols = market.get("protocol_counts") or {}
        grid = market.get("grid") or []
        signals = sample_signals(rows)
        result = {
            "asof": market["asof"],
            "asof_end": view.integer(market.get("asof_end")),
            "grid": [t for t in grid if view.integer(t) is not None]
            if isinstance(grid, list) and len(grid) <= 6
            else [],
            "summary": {
                "available_listings": signals["available_listings"],
                "min_input_usd_per_m": signals["lowest_input_usd_per_million"],
                "median_ttft_ms": signals["median_p50_ttft_ms"],
                "median_cache_index": signals["median_cache_index"],
                "median_success_24h": signals["median_success_rate_24h"],
            },
            "scope": view.enum(market.get("scope"), SCOPES),
            "public_search_total": view.integer(market.get("public_search_total")),
            "exact_listings": len(rows),
            "suppliers": len({r["supplier_id"] for r in rows}),
            "listings": rows,
            "protocol_counts": {
                p: view.integer(n) for p, n in protocols.items() if protocol(p) and view.integer(n) is not None
            },
        }
        try:
            analysis = analysis_view(raw.get("analysis"), entry, rows)
            if analysis:
                analysis_status = "ok"
        except (ImportError, *view.DATA_ERRORS):
            analysis_status = "invalid"
    try:
        procurement = buying_plan(raw.get("procurement"), rows)
    except view.DATA_ERRORS:
        procurement = None
    try:
        source = external_source(raw.get("source"), entry["model"])
    except view.DATA_ERRORS:
        source = None
    return {
        **current,
        "market": result,
        "analysis": analysis,
        "analysis_status": analysis_status,
        "procurement": procurement,
        "source": source,
        "market_signals": signals,
    }


def buying_plan(funding, rows):
    if not isinstance(funding, dict) or funding.get("kind") != "allocation":
        return None
    state = view.enum(funding.get("state"), ("ready", "infeasible"))
    if not state:
        return None
    candidates = public_rows(funding.get("candidates") or [], 128)
    if state == "infeasible":
        return {"kind": "allocation", "state": state, "candidates": []} if not candidates else None
    if not candidates or funding.get("candidate_basis") != "portfolio_allocation":
        return None
    listed = {tuple(row[k] for k in view.BINDING[:3]): row for row in rows}
    proposals = []
    seen = set()
    for candidate in candidates:
        key = tuple(view.integer(candidate.get(k), 1) for k in view.BINDING[:3])
        quote = listed.get(key)
        share = fraction(candidate.get("share"))
        role = candidate.get("role")
        if quote is None or key[0] in seen or share is None or role != ("primary" if share else "standby"):
            return None
        seen.add(key[0])
        row = {k: quote[k] for k in (
            *view.BINDING[:3], "price_micros", "supplier_name", "channel_name", "pricing_unit",
            "pricing_currency", "charge_type", "protocol", "p50_ttft_ms", "capacity_per_hour",
            "p_success", "cost_per_attempt", "objective_per_attempt",
        )}
        proposals.append({**row, "share": share, "role": role})
    if abs(sum(row["share"] for row in proposals) - 1) > 1e-6:
        return None
    return {"kind": "allocation", "state": state, "candidate_basis": "portfolio_allocation", "candidates": proposals}


def observed_market(state, entry, now):
    directory = state / "portfolio/models" / entry["key"]
    try:
        data = extract_current(directory / "current.json", entry)
    except FileNotFoundError:
        return None, view.availability("missing")
    except view.DATA_ERRORS:
        return None, view.availability("invalid")
    recorded = data["market_status"]
    latest = (
        "failed"
        if recorded in ("source_unavailable", "stale")
        else "pending"
        if recorded == "pending"
        else "ok"
    )
    expiry = view.instant(data["expires_at"])
    seen = view.instant(data["observed_at"])
    freshness = "missing"
    state_code = recorded
    if data["market"] is not None and seen and expiry:
        if seen > now:
            freshness, state_code = "future", "source_unavailable"
        elif now >= expiry:
            freshness, state_code = "expired", "stale"
        else:
            freshness = "fresh"
            state_code = "fresh" if data["market"]["exact_listings"] else "unlisted"
    return {
        **data,
        "procurement": data["procurement"] if freshness == "fresh" else None,
        "analysis_status": "stale" if data["analysis_status"] == "ok" and freshness != "fresh" else data["analysis_status"],
        "model": entry["model"],
        "display_name": entry["display_name"],
        "aliases": entry["aliases"],
        "protocol": entry["protocol"],
        "group_id": entry["group_id"],
        "channel_id": entry["channel_id"],
        "market_status": state_code,
        "data_freshness": freshness,
        "latest_collection": latest,
    }, view.availability("ok" if state_code in ("fresh", "unlisted") else state_code, data["observed_at"])


def history(state, entry, hours, now):
    path = state / "portfolio/models" / entry["key"] / "history.jsonl"
    if path.resolve() != path.absolute():
        return [], view.availability("invalid")
    rows, status = view.journal(path, 4 << 20)
    start = now - timedelta(hours=hours)
    series = {}
    for r in rows:
        ts = view.instant(r.get("ts"))
        if r.get("model") != entry["model"] or r.get("protocol", entry["protocol"]) != entry["protocol"] or not ts or not start <= ts <= now:
            continue
        summary = r.get("summary") or {}
        if not isinstance(summary, dict):
            status = "partial"
            continue
        raw_weights = r.get("weights") or {}
        if not isinstance(raw_weights, dict) or len(raw_weights) > 128:
            status = "partial"
            continue
        series[ts] = {
            "model": entry["model"],
            "ts": view.stamp(ts),
            "market_asof": view.integer(r.get("market_asof")),
            "market_status": view.enum(r.get("market_status"), MARKET_STATES),
            "scope": view.enum(r.get("scope"), SCOPES),
            **{k: view.integer(r.get(k)) for k in ("exact_listings", "suppliers", "eligible")},
            "feasible": boolean(r.get("feasible")),
            "revision": plan_revision(r.get("revision")),
            "metrics": measures(r.get("metrics")),
            "summary": {k: view.number(summary.get(k)) for k in SUMMARY_FIELDS},
            "weights": weights(raw_weights, {s for s in raw_weights if re.fullmatch(r"[1-9][0-9]{0,15}", s)}),
            "procurement_state": view.enum(r.get("procurement_state"), ("ready", "infeasible")),
        }
    return [series[k] for k in sorted(series)], view.availability(status, max(series, default=None))


def measured(overview, enrolled):
    absent = "unavailable" if enrolled else "not_onboarded"
    route = (overview or {}).get("routing") or {}
    stats = (overview or {}).get("stats") or {}
    native = absent
    if route.get("serving") is True:
        native = "degraded" if route.get("state") == "degraded" else "serving"
    elif route.get("serving") is False and route.get("state") in ("halted", "expired"):
        native = "halted"
    stale = ((overview or {}).get("availability", {}).get("telemetry") or {}).get("status") == "stale"
    if stale:
        stats = {}
    attempts = stats.get("attempts")
    outcomes = stats.get("outcome_samples", attempts)
    usage = "stale" if stale else absent if attempts is None else "observed" if attempts else "no_observed_usage"
    return {
        "native_status": native,
        "usage_status": usage,
        "continuity_state": route.get("continuity_state"),
        "target_basis": route.get("target_basis"),
        "observed_new_attempts": stats.get("native_new_attempts"),
        "dispatched": attempts,
        "completed": stats.get("completed"),
        "verified_receipts": stats.get("settled_receipts"),
        "settled_amount_usd": stats.get("spend_usd"),
        "spend_complete": stats.get("spend_complete"),
        "outcome_samples": outcomes,
        "meter_only_requests": stats.get("meter_only_requests"),
        "success_rate": stats.get("completed") / outcomes
        if outcomes and stats.get("completed") is not None
        else None,
        "p50_ttft_ms": stats.get("p50_ttft_ms"),
        "cache_read_fraction": stats.get("cache_read_fraction"),
    }


def bound_overview(bound, entry, hours, primary=None):
    if not bound:
        return None
    try:
        if primary is not None and all(primary.get(k) == getattr(bound.pool, k) for k in (*IDENTITY, *POOL_FIELDS)):
            return primary
        return bound.overview(hours, interval=entry["interval_seconds"])
    except view.DATA_ERRORS:
        return None


def workspace_fields(entry, doc, source, colors):
    data = doc or {}
    actual = data.get("watch_enabled")
    applied = data.get("applied_registry_revision")
    schedule = data.get("schedule_status")
    desired = entry["enabled"]
    intent = entry.get("model_revision")
    matches = applied is not None and intent is not None and applied >= intent
    if source["source"] == "bootstrap":
        status = "bootstrap"
    elif source["status"] != "ok":
        status = "catalog_unavailable"
    elif entry["archived"]:
        status = "applied" if schedule == "archived" and actual is False and matches else "archive_pending"
    elif not desired:
        status = "applied" if schedule == "paused" and actual is False and matches else "disable_pending"
    elif schedule != "scheduled" or actual is not True:
        status = "enable_pending"
    else:
        status = "applied" if matches else "pending_revision"
    vendor = entry["vendor"]
    profile = next((r for r in colors["vendors"] if r["key"] == vendor), None) or {}
    return {
        "exposure": entry.get("exposure"),
        "vendor_name": entry["vendor_name"],
        "ttl_seconds": entry["ttl_seconds"],
        "vendor_profile": {
            "key": vendor,
            "label": entry["vendor_name"],
            "color": profile.get("color", colors["neutral"]),
        },
        **{
            k: entry[k]
            for k in (
                "vendor",
                "provider",
                "official_url",
                "enabled",
                "desired_enabled",
                "archived",
                "archived_at",
                "model_revision",
                "registry_revision",
            )
        },
        "vendor_label": profile.get("label"),
        "vendor_color": profile.get("color", colors["neutral"]),
        "color": profile.get("color", colors["neutral"]),
        "source_status": source["status"],
        "watch_enabled": actual,
        "schedule_status": schedule,
        "applied_registry_revision": applied,
        "configuration_status": status,
    }


def plan_suppliers(accounts, failovers, continuous=False):
    selected = {}
    for row in public_rows(accounts, 150):
        ids = tuple(view.integer(row.get(k), 1) for k in view.BINDING[:3])
        role, share = row.get("role"), fraction(row.get("share"))
        view.require(
            all(ids)
            and ids[0] not in selected
            and share is not None
            and role == ("primary" if share > 0 else "standby")
        )
        selected[ids[0]] = share
    view.require(selected and abs(sum(selected.values()) - 1) <= 1e-6)
    primary = {sid for sid, share in selected.items() if share > 0}
    reserves = {r["supplier_id"] for r in accounts if continuous and r["role"] == "standby"
                and view.number(r.get("capacity_per_hour"))}
    view.require(isinstance(failovers, dict))
    for failed, case in failovers.items():
        view.require(failed.isdigit() and int(failed) in selected)
        vector = case["weights"]
        view.require(isinstance(vector, dict) and vector and len(vector) <= len(selected))
        for sid, share in vector.items():
            view.require(sid.isdigit() and int(sid) in selected and fraction(share) is not None)
            if share > 0 and int(sid) not in primary:
                reserves.add(int(sid))
        view.require(abs(sum(vector.values()) - 1) <= 1e-6 and not vector.get(failed))
    return primary, reserves


def color_selections(app):
    entries, registry_source = registry(app)
    result = []
    bindings = app.scoped_bindings()
    for name, entry in entries.items():
        if entry["archived"]:
            continue
        now = datetime.now(view.UTC)
        bound = app.bound_pool(entry, bindings)
        native = bound is not None
        row = {
            "model": name,
            "source": "native" if native else "market",
            "status": "unavailable",
            "observed_at": None,
            "expires_at": None,
            "supplier_ids": [],
            "primary_supplier_ids": [],
            "reserve_supplier_ids": [],
            "selection_basis": None,
        }
        result.append(row)
        if registry_source["status"] not in ("ok", "bootstrap"):
            continue
        try:
            if not entry["enabled"] or entry["archived"]:
                row.update(
                    status="verified",
                    observed_at=view.stamp(now),
                    expires_at=view.stamp(now + timedelta(minutes=2)),
                    selection_basis="catalog_disabled",
                )
                continue
            if native:
                overview = bound.overview(1)
                route = overview["routing"]
                continuous = route.get("continuity_first") is True
                observed = view.instant(route["native_verified_at"])
                expires = view.instant(route.get("target_valid_until") or route["expires_at"])
                view.require(
                    (overview["availability"]["native"]["ok"] if continuous else overview["availability"]["policy"]["ok"]) is True
                    and observed
                    and expires
                    and observed <= datetime.now(view.UTC) + timedelta(seconds=5)
                    and expires > datetime.now(view.UTC)
                )
                row.update(observed_at=view.stamp(observed), expires_at=view.stamp(expires))
                plan = route["committed_plan"]
                view.require(
                    isinstance(plan, dict)
                    and plan.get("model") == name
                    and plan.get("protocol") == entry["protocol"]
                )
                basis = "native_committed_plan"
                hard = {
                    sid
                    for sid in (overview.get("procurement") or {}).get("depleted_suppliers", [])
                    if view.integer(sid, 1)
                }
            else:
                doc, source = observed_market(app.state, entry, now)
                view.require(
                    doc
                    and source["ok"]
                    and doc["data_freshness"] == "fresh"
                    and doc["market"]["scope"] == "full_public_search"
                )
                if registry_source["status"] == "ok":
                    view.require(
                        doc.get("watch_enabled") is True
                        and doc.get("schedule_status") == "scheduled"
                        and view.integer(doc.get("applied_registry_revision"), 1) is not None
                        and doc["applied_registry_revision"] >= entry["model_revision"]
                    )
                plan = doc["analysis"]
                view.require(
                    isinstance(plan, dict)
                    and plan.get("scope") in PLAN_SCOPES
                    and plan.get("model") == name
                    and plan.get("model_verified") is True
                )
                row.update(observed_at=doc["observed_at"], expires_at=doc["expires_at"])
                basis, hard = "fresh_market_plan", set()
            row["source_expires_at"] = row["expires_at"]
            max_age = min(entry.get("ttl_seconds") or 900, 3600)
            cutoff = min(
                view.instant(row["expires_at"]), view.instant(row["observed_at"]) + timedelta(seconds=max_age)
            )
            view.require(cutoff > datetime.now(view.UTC))
            row["expires_at"] = view.stamp(cutoff)
            if plan.get("feasible") is False:
                row.update(status="verified", selection_basis=basis)
                continue
            view.require(plan.get("feasible") is True)
            primary, reserve = plan_suppliers(plan.get("accounts"), plan.get("failovers"), plan.get("continuity_first") is True)
            primary -= hard
            reserve -= hard
            row.update(
                status="verified",
                selection_basis=basis,
                supplier_ids=sorted(primary | reserve),
                primary_supplier_ids=sorted(primary),
                reserve_supplier_ids=sorted(reserve),
            )
        except (ImportError, *view.DATA_ERRORS):
            continue
    return {
        "version": 1,
        "as_of": view.stamp(datetime.now(view.UTC)),
        "registry_revision": registry_source["revision"],
        "models": result,
    }


def models(app, hours, primary=None):
    view.require(hours in (1, 6, 24))
    now = datetime.now(view.UTC)
    entries, source = registry(app)
    summaries = []
    archived = []
    colors = app.catalog.colors(selected_only=True)
    main = None
    bindings = app.scoped_bindings()
    for name, entry in entries.items():
        bound = app.bound_pool(entry, bindings)
        native = bound_overview(bound, entry, hours, primary)
        if name == app.pool.model:
            main = native
        doc, observed = observed_market(app.state, entry, now)
        market = (doc or {}).get("market") or {}
        analysis = (doc or {}).get("analysis") or {}
        trace = analysis.get("trace") or {}
        target = archived if entry["archived"] else summaries
        target.append(
            {
                **{k: entry[k] for k in (*IDENTITY, "display_name", "aliases", "interval_seconds")},
                **{k: getattr(bound.pool, k) if bound else None for k in POOL_FIELDS},
                **measured(native, bound is not None),
                **workspace_fields(entry, doc, source, colors),
                "market_status": doc["market_status"] if doc else "source_unavailable",
                "market_as_of": (doc or {}).get("observed_at"),
                "market_expires_at": (doc or {}).get("expires_at"),
                "market_last_attempt_at": (doc or {}).get("last_attempt_at"),
                "data_freshness": (doc or {}).get("data_freshness", "missing"),
                "latest_collection": (doc or {}).get("latest_collection", "unavailable"),
                "exact_listings": market.get("exact_listings"),
                "listed_suppliers": market.get("suppliers"),
                "eligible_suppliers": analysis.get("eligible_suppliers"),
                "eligible_listings": analysis.get("eligible"),
                "market_feasible": analysis.get("feasible"),
                "selection_mode": trace.get("selection_mode"),
                "market_signals": (doc or {}).get("market_signals"),
                "sources": {
                    "market": observed,
                    "usage": ((native or {}).get("availability") or {}).get("telemetry"),
                },
            }
        )
    stats = (main or {}).get("stats") or {}
    global_data = {
        "primary_model": app.pool.model if main else None,
        "budget": (main or {}).get("budget"),
        "procurement": (main or {}).get("procurement"),
        "native_pools": sum(m["group_id"] is not None for m in summaries),
        "market_models": len(summaries),
        "enabled_models": sum(m["enabled"] for m in summaries),
        "colors": colors,
        "settings_links": {
            "models": "/api/workspace/models",
            "merchant_colors": "/api/workspace/merchant-colors",
        },
        "served_models": sum(m["native_status"] in ("serving", "degraded") for m in summaries),
        "observed_native_groups": [
            {
                "model": m["model"],
                "group_id": m["group_id"],
                "channel_id": m["channel_id"],
                "status": m["native_status"],
            }
            for m in summaries
            if m["group_id"] is not None
        ],
        "primary_native_slots": stats.get("slots"),
        "primary_native_busy": stats.get("busy"),
    }
    return {
        "as_of": view.stamp(now),
        "hours": hours,
        "models": summaries,
        "archived_models": archived,
        "registry_revision": source["revision"],
        "global": global_data,
        "sources": {"registry": source},
    }


class UnknownModel(Exception):
    pass


def model(app, name, hours, primary=None):
    view.require(hours in (1, 6, 24))
    now = datetime.now(view.UTC)
    entries, source = registry(app)
    if name not in entries:
        raise UnknownModel()
    entry = entries[name]
    colors = app.catalog.colors(selected_only=True)
    bound = app.bound_pool(entry)
    native = bound_overview(bound, entry, hours, primary)
    doc, market_source = observed_market(app.state, entry, now)
    series, history_source = history(app.state, entry, hours, now)
    insights = None
    if native is not None:
        try:
            insights = bound.insights(hours, native)
        except (ImportError, *view.DATA_ERRORS):
            pass
    return {
        "as_of": view.stamp(now),
        "hours": hours,
        **{k: entry[k] for k in (*IDENTITY, "aliases", "display_name")},
        **{k: getattr(bound.pool, k) if bound else None for k in POOL_FIELDS},
        **measured(native, bound is not None),
        **workspace_fields(entry, doc, source, colors),
        "colors": colors,
        "overview": native,
        "insights": insights,
        "market_expires_at": (doc or {}).get("expires_at"),
        "market_last_attempt_at": (doc or {}).get("last_attempt_at"),
        "data_freshness": (doc or {}).get("data_freshness", "missing"),
        "latest_collection": (doc or {}).get("latest_collection", "unavailable"),
        "market": {**doc, "history": series} if doc else None,
        "history": series,
        "sources": {
            "registry": source,
            "market": market_source,
            "analysis": view.availability(
                (doc or {}).get("analysis_status", "unavailable"), (doc or {}).get("observed_at")
            ),
            "market_history": history_source,
            "native": ((native or {}).get("availability") or {}).get(
                "native", view.availability("not_onboarded" if bound is None else "unavailable")
            ),
            "insights": view.availability("ok" if insights else "unavailable" if native else "not_onboarded"),
        },
    }
