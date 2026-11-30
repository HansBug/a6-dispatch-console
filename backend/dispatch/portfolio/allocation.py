"""Choose one contract per merchant from the whole exact-protocol A6 market."""

import hashlib
import json
import math
from collections import Counter

from dispatch import adaptive_allocation, optimize
from dispatch.portfolio.risk import capacity_diagnostic


def forecast(snap, policy, events):
    """Shrink one hour of observed model demand toward the configured arrival rate."""
    all_events = [row for batch in events.values() for row in batch]
    count = sum(snap["asof_end"] - 3600 < optimize.ts(row["ts"]) <= snap["asof_end"] for row in all_events)
    prior = policy["forecast_attempts_per_hour"]
    amount = count / (count + policy["local_prior_attempts"])
    return {
        "prior_attempts_per_hour": prior,
        "observed_last_hour": count,
        "load_local_weight": amount,
        "forecast_attempts_per_hour": math.ceil(prior * (1 - amount) + count * amount) if prior else 0,
    }


def roster(rows, policy):
    """Choose a fixed binding per seller for the continuity solver after the protected MILP."""
    demand = policy["forecast_attempts_per_hour"]

    def rank(row):
        return (
            bool(row["quality_exceptions"]),
            max(0.0, policy["target_success"] - min(row["planning_window_lowers"])),
            -min(row["capacity_per_hour"], demand * policy["merchant_cap"]),
            row["objective_per_attempt"] / row["p_success"],
            row["listing_id"],
        )

    selected = {}
    for row in sorted((r for r in rows if not r["exclusions"]), key=rank):
        selected.setdefault(row["supplier_id"], row)
    # Spend the account limit on independent domains before further sellers in the same domain.
    domains, additional = {}, []
    for row in selected.values():
        if row["domain"] in domains:
            additional.append(row)
        else:
            domains[row["domain"]] = row
    return [*domains.values(), *additional][: policy["max_accounts"]]


def buyer_terms(row):
    tier = row["badge"] if row["badge"] in optimize.TIERS else "certified"
    quote_only = any(
        reason.startswith("market_")
        for reason in row.get("quality_exceptions", [])
        if reason != "market_ttft_above_preference"
    )
    return {
        "minimum_badge": tier,
        "buyer_requirements": {
            "minimum_badge": tier,
            "authenticity_guaranteed": tier != "none",
            "allow_quote_only": quote_only,
        },
    }


def allocate(snap, policy, events, previous, expires_at, *, grid=None):
    workload = optimize.request_workload(snap, policy, events)
    workload.update(forecast(snap, policy, events))
    p = dict(
        policy,
        forecast_attempts_per_hour=workload["forecast_attempts_per_hour"],
        **{k: workload[k] for k in ("input_million", "output_million", "latency_value_usd_per_second")},
    )
    optimize.validate(p)
    if previous and (previous.get("model") != snap["model"] or previous.get("protocol") != p["protocol"]):
        previous = None
    # Public tuples may be procured. Only a unique observed account/token pair can prove native capacity.
    bindings = {}
    for row in snap["items"]:
        sid, cid, lid = (row[k] for k in ("supplier_id", "channel_id", "listing_id"))
        binding = {
            "model": snap["model"],
            "supplier_id": sid,
            "channel_id": cid,
            "listing_id": lid,
            "schedulable": True,
        }
        proven = {
            (r["account_id"], r["token_id"])
            for r in events.get((cid, lid, sid), [])
            if r.get("verified_receipt") and r.get("source") == "sub2_native"
        }
        if len(proven) == 1:
            binding["account_id"], binding["token_id"] = proven.pop()
        bindings[lid] = binding
    identities = list(bindings.values())
    continuity = dict(p, continuity_first=True)
    scores, grid = optimize.summarize(
        snap, continuity, events, identities, grid=grid, audit=True, workload=workload
    )
    candidates = roster(scores, p)
    normal_domains = {r["domain"] for r in scores if not r["exclusions"] and not r["quality_exceptions"]}
    minimum_domains = math.ceil(1 / p["merchant_cap"] - 1e-12) + 1
    trace = {}
    plan = None
    if p["forecast_attempts_per_hour"] > 0 and len(grid) == 6 and len(normal_domains) >= minimum_domains:
        strict = dict(p, continuity_first=False, require_n_minus_one=True)
        protected, strict_scores = optimize.solve(
            snap, strict, events, grid=grid, previous=previous, trace=trace
        )
        if protected["feasible"]:
            plan, scores = protected, strict_scores
            plan.update(
                continuity_state="protected",
                continuity_reasons=[],
                normal_merchant_cap=p["merchant_cap"],
                requested_forecast_per_hour=p["forecast_attempts_per_hour"],
                usable_forecast_per_hour=p["forecast_attempts_per_hour"],
                publication_basis="requested_demand_all_constraints",
                continuity_mode="full_demand",
            )
    if plan is None:
        if not candidates and snap["items"]:
            continuity["allow_public_quote_prior"] = True
            scores, grid = optimize.summarize(
                snap, continuity, events, identities, grid=grid, audit=True, workload=workload
            )
            candidates = roster(scores, p)
        members = [bindings[r["listing_id"]] for r in candidates]
        plan, _ = adaptive_allocation.fixed_plan(
            snap, continuity, events, members, grid, previous, trace=trace
        )
        plan["draining_accounts"] = [
            {k: row[k] for k in ("model", "supplier_id", "channel_id", "listing_id")}
            for row in plan["draining_accounts"]
        ]
        if plan["feasible"]:
            used = {r["supplier_id"] for r in plan["accounts"] if r["share"] > 0}
            for scenario in plan["failovers"].values():
                used.update(int(sid) for sid, share in scenario["weights"].items() if share > 0)
            plan["accounts"] = [r for r in plan["accounts"] if r["supplier_id"] in used]
            if continuity.get("allow_public_quote_prior"):
                plan["continuity_state"] = "degraded"
                plan["continuity_reasons"].extend(
                    sorted({reason for r in plan["accounts"] for reason in r["quality_exceptions"]})
                )
            if any(r.get("capacity_source") == "unmeasured_demand_prior" for r in plan["accounts"]):
                plan["continuity_reasons"].append("unmeasured_capacity")
            cases = [plan, *plan["failovers"].values()]
            if any(
                c["metrics"]["market_cache_index"] + 1e-8 < p["minimum_market_cache_index"] for c in cases
            ):
                plan["continuity_reasons"].append("market_cache_target_unattainable")
            if plan["continuity_reasons"]:
                plan["continuity_state"] = "degraded"
            plan["publication_basis"] = plan["continuity_state"] + "_within_selected_capacity"

    for row in plan["accounts"]:
        row.update(buyer_terms(row))
    if plan["feasible"]:
        demand = plan["usable_forecast_per_hour"]
        primaries = [str(r["supplier_id"]) for r in plan["accounts"] if r["share"] > 0]
        scenarios = [plan["failovers"].get(sid) for sid in primaries]
        plan["outage_coverage"] = {
            "primary_suppliers": len(primaries),
            "covered_suppliers": sum(bool(c) for c in scenarios),
            "full_demand_normal_cap": sum(
                bool(c)
                and c.get("merchant_cap", p["merchant_cap"]) <= p["merchant_cap"] + 1e-8
                and c.get("usable_forecast_per_hour", demand) + 1e-8 >= p["forecast_attempts_per_hour"]
                for c in scenarios
            ),
            "worst_usable_forecast_per_hour": min(
                (c.get("usable_forecast_per_hour", demand) if c else 0 for c in scenarios), default=0
            ),
        }
    raw_counts = Counter(reason for row in scores for reason in row["exclusions"])
    if not plan["feasible"]:
        if not p["forecast_attempts_per_hour"]:
            plan["reason"] = "zero_requested_demand"
        elif not snap["items"]:
            plan["reason"] = "no_exact_model_protocol_listings"
        elif len(raw_counts) == 1:
            plan["reason"] = next(iter(raw_counts))
        else:
            plan["reason"] = "no_tradeable_capacity"
    plan.update(
        workload=workload,
        expires_at=expires_at,
        eligible=sum(not r["exclusions"] for r in scores),
        eligible_suppliers=len({r["supplier_id"] for r in scores if not r["exclusions"]}),
        eligible_domains=len(
            {r["domain"] for r in scores if not r["exclusions"] and r.get("domain") is not None}
        ),
    )
    trace["exclusion_counts"] = dict(raw_counts)
    risk = (
        capacity_diagnostic(snap, p, plan, scores)
        if p["forecast_attempts_per_hour"]
        else {"status": "zero_requested_demand"}
    )
    plan["revision"] = revision(plan)
    return plan, scores, grid, trace, risk


def revision(plan):
    data = {k: v for k, v in plan.items() if k != "revision"}
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()[:20]
