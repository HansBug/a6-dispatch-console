"""Allocate observed service capacity and record which outage guarantees it supports."""

import hashlib
import json
import math
import os
import warnings
from collections import Counter

import numpy as np
from scipy.optimize import OptimizeWarning, linprog

from dispatch import optimize


def mix_case(rows, p, request, previous=None):
    """Solve one fixed family in priority order. All money uses one actual request."""
    capacity = np.array([r["capacity_per_hour"] for r in rows])
    demand = min(request, math.fsum(capacity))
    if not demand:
        return None
    n = len(rows)
    caps = np.minimum(capacity / demand, 1.0)
    normal = p["merchant_cap"]
    # Variables are the per-binding attempt shares, largest quality shortfall,
    # and the maximum domain share. First serve as much work as is evidenced.
    bounds = [(0.0, c) for c in caps] + [(0.0, 1.0), (normal, 1.0)]
    A, b = [], []
    excepted = np.array([bool(r["quality_exceptions"]) for r in rows])
    exception_share = max(0.0, 1 - math.fsum(caps[~excepted]))
    if any(excepted):
        A.append([*excepted, 0, 0])
        b.append(exception_share)
    slow = np.array(["market_ttft_above_preference" in r["quality_exceptions"] for r in rows])
    slow_share = max(0.0, 1 - math.fsum(caps[~slow]))
    if any(slow) and not np.array_equal(slow, excepted):
        A.append([*slow, 0, 0])
        b.append(slow_share)
    floors = [(p["target_success"], [r["planning_window_lowers"][i] for r in rows]) for i in range(3)]
    if any(r["local_outcomes"] >= p["local_minimum_observations"] for r in rows):
        floors.append((p["target_success"], [r["local_lower"] for r in rows]))
    for tier, minimum in p["tier_share_floors"].items():
        floors.append((minimum, [r["badge_rank"] >= optimize.TIERS[tier] for r in rows]))
    for target, scores in floors:
        A.append([-float(v) for v in scores] + [-1, 0])
        b.append(-target)
    for domain in sorted({r["domain"] for r in rows}):
        A.append([r["domain"] == domain for r in rows] + [0, -1])
        b.append(0)
    A, b = np.array(A), np.array(b)
    options = {"primal_feasibility_tolerance": 1e-9, "dual_feasibility_tolerance": 1e-9}
    threads = os.getenv("A6_HIGHS_THREADS")
    if threads is not None:
        if not threads.isascii() or not threads.isdecimal() or not 1 <= int(threads) <= 2**31 - 1:
            raise ValueError("A6_HIGHS_THREADS must be a positive solver thread count")
        options["threads"] = int(threads)

    def minimum(objective):
        with warnings.catch_warnings():
            warnings.filterwarnings(
                "ignore", category=OptimizeWarning, message=r"Unrecognized options detected: .*threads.*"
            )
            result = linprog(
                objective,
                A_ub=A,
                b_ub=b,
                A_eq=[[*np.ones(n), 0, 0]],
                b_eq=[1],
                bounds=bounds,
                method="highs",
                options=options,
            )
        if not result.success:
            raise RuntimeError(f"fixed-market optimization did not prove optimum: {result.message}")
        return result.x

    quality_gap = float(np.clip(minimum([*np.zeros(n), 1, 0])[-2], 0, 1))
    bounds[-2] = (quality_gap, quality_gap)
    cap = float(np.clip(minimum([*np.zeros(n), 0, 1])[-1], normal, 1))
    bounds[-1] = (cap, cap)
    objective = np.array([r["objective_per_attempt"] for r in rows])
    cash = np.array([r["cost_per_attempt"] for r in rows])
    good = np.array([r["p_success"] for r in rows])
    rate = 0.0
    steps = []
    for iteration in range(1, 16):
        coef = objective - rate * good
        scale = np.max(np.abs(coef)) or 1.0
        w = minimum([*(coef / scale), 0, 0])[:n]
        delivered = float(good @ w)
        if delivered <= 0:
            raise ValueError("fixed market has zero expected delivery")
        numerator = float(objective @ w)
        expected_cash = float(cash @ w)
        next_rate = numerator / delivered
        converged = math.isclose(next_rate, rate, rel_tol=1e-10, abs_tol=1e-15)
        steps.append(
            {
                "iteration": iteration,
                "lambda_usd": rate,
                "numerator_usd": numerator,
                "denominator": delivered,
                "residual_usd": numerator - rate * delivered,
                "objective_usd": next_rate,
                "cash_numerator_usd": expected_cash,
                "latency_numerator_usd_equivalent": numerator - expected_cash,
                "status": "converged" if converged else "iterate",
            }
        )
        if converged:
            break
        rate = next_rate
    else:
        raise RuntimeError("fixed-market fractional optimization did not converge")
    optimum = next_rate
    old_cost = None
    selected = "optimized"
    if previous and p.get("replan_minimum_saving", 0):
        prior = np.array(
            [previous.get((r["supplier_id"], r["channel_id"], r["listing_id"]), 0) for r in rows],
            dtype=float,
        )
        if (
            abs(sum(prior) - 1) < 1e-8
            and np.all(prior >= 0)
            and np.all(prior <= caps + 1e-9)
            and np.all(A @ [*prior, quality_gap, cap] <= b + 1e-9)
            and good @ prior > 0
        ):
            old_cost = float(objective @ prior) / float(good @ prior)
            if old_cost and (old_cost - optimum) / old_cost < p["replan_minimum_saving"]:
                w, selected = prior, "previous_weights_revalidated"
    weights = {str(r["supplier_id"]): float(x) for r, x in zip(rows, w) if x > 0}
    return {
        "weights": weights,
        "merchant_cap": cap,
        "usable_forecast_per_hour": demand,
        "slow_share": slow_share,
        "quality_exception_share": exception_share,
        "quality_shortfall": quality_gap,
        "metrics": optimize.evaluate(rows, w, p),
        "minimum_objective": optimum,
        "previous_objective": old_cost,
        "selection_mode": selected,
        "steps": steps,
    }


def normal_at(case, demand, cap):
    return (
        case is not None
        and math.isclose(case["usable_forecast_per_hour"], demand, rel_tol=1e-10)
        and case["quality_exception_share"] <= 1e-9
        and case["quality_shortfall"] <= 1e-9
        and case["merchant_cap"] <= cap + 1e-9
    )


def fixed_mix(rows, p, previous=None):
    """A nominal domain may be primary in protected mode only if its loss is covered."""
    demand = min(p["forecast_attempts_per_hour"], math.fsum(r["capacity_per_hour"] for r in rows))
    outages = {
        domain: mix_case([r for r in rows if r["domain"] != domain], p, demand)
        for domain in sorted({r["domain"] for r in rows})
    }
    robust = [r for r in rows if normal_at(outages[r["domain"]], demand, p["merchant_cap"])]
    primary = mix_case(robust, p, demand, previous)
    protected = normal_at(primary, demand, p["merchant_cap"])
    if not protected:
        primary = mix_case(rows, p, demand, previous)
    return primary, outages, protected


def price_sensitivity(eligible, outages, protected, demand, p):
    # Cash/cache counterfactuals keep the same feasible capacity, quality and protection tier.
    allowed = [
        r for r in eligible if not protected or normal_at(outages[r["domain"]], demand, p["merchant_cap"])
    ]
    alternatives = {}
    for name in ("cash_only", "no_market_cache_prior"):
        adjusted = []
        for row in allowed:
            changed = row.copy()
            if name == "cash_only":
                changed["latency_penalty_per_attempt_usd"] = 0
            else:
                changed["cost_per_attempt"] = row["cost_without_market_cache_prior_usd"]
                changed["input_token_read_fraction"] = row["cache_fraction_without_market"]
            changed["objective_per_attempt"] = (
                changed["cost_per_attempt"] + changed["latency_penalty_per_attempt_usd"]
            )
            adjusted.append(changed)
        alternative = mix_case(adjusted, p, demand)
        weights = [alternative["weights"].get(str(r["supplier_id"]), 0) for r in eligible]
        accounts = [
            {k: r[k] for k in ("supplier_id", "channel_id", "listing_id")} | {"share": share}
            for r, share in zip(eligible, weights)
            if share > 0
        ]
        alternatives[name] = {
            "status": "optimal",
            "accounts": accounts,
            "metrics": alternative["metrics"],
            "under_configured_model": optimize.evaluate(eligible, weights, p),
        }
    return alternatives


def verified_drains(rows, inventory, events, previous, snap, p):
    """Keep an existing pin usable for affinity while it lacks new-order sample depth."""
    if not previous or previous.get("model") != snap["model"]:
        return []
    identity = ("supplier_id", "channel_id", "listing_id")
    held = {
        tuple(r[k] for k in identity): r
        for r in [*previous.get("accounts", []), *previous.get("draining_accounts", [])]
    }
    bindings = {tuple(r[k] for k in identity): r for r in inventory if r.get("schedulable") is True}
    admitted = {r["supplier_id"] for r in rows if not r["exclusions"]}
    start = snap["asof_end"] - 3600 * p["local_window_hours"]
    drains = []
    for row in rows:
        key = tuple(row[k] for k in identity)
        if (row["supplier_id"] in admitted or key not in held or key not in bindings
                or not set(row["exclusions"]) <= {"thin_or_missing_window", "no_local_slo_evidence"}):
            continue
        bound = bindings[key]
        if (type(bound.get("account_id")) is not int or bound["account_id"] <= 0
                or any(held[key][k] != bound.get(k) for k in ("account_id", "token_id") if k in held[key])):
            continue
        for receipt in (events or {}).get((row["channel_id"], row["listing_id"], row["supplier_id"]), []):
            if (receipt.get("model") != snap["model"] or receipt.get("outcome") != "success"
                    or receipt.get("source") not in ("sub2_native", "legacy_edge")
                    or (receipt.get("billing_join") or {}).get("status") != "verified"
                    or optimize.attribution_conflict(receipt, row["channel_id"])):
                continue
            try:
                at = optimize.ts(receipt["ts"])
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            if start <= at <= snap["asof_end"]:
                drains.append({k: bound[k] for k in (*identity, "model", "account_id", "token_id") if k in bound})
                break
    return sorted(drains, key=lambda r: r["supplier_id"])


def fixed_plan(snap, p, events=None, inventory=None, grid=None, previous=None, *, trace=None):
    inventory = list(inventory or ())
    workload = optimize.request_workload(snap, p, events)
    rows, grid = optimize.summarize(
        snap, p, events, inventory, grid, audit=trace is not None, workload=workload
    )
    counts = Counter(r["supplier_id"] for r in rows if not r["exclusions"])
    for r in rows:
        if not r["exclusions"] and counts[r["supplier_id"]] > 1:
            r["exclusions"].append("ambiguous_fixed_binding")
    eligible = [r for r in rows if not r["exclusions"]]
    requested = p["forecast_attempts_per_hour"]
    usable = min(requested, math.fsum(r["capacity_per_hour"] for r in eligible))
    mode = "infeasible" if not usable else "full_demand" if usable == requested else "reduced_demand"
    plan = {
        "schema": 1,
        "model": snap["model"],
        "protocol": p["protocol"],
        "asof": snap["asof"],
        "grid": grid,
        "continuity_first": True,
        "normal_merchant_cap": p["merchant_cap"],
        "merchant_cap": p["merchant_cap"],
        "target_success": p["target_success"],
        "eligible": len(eligible),
        "eligible_suppliers": len(eligible),
        "workload": workload,
        "feasible": bool(usable),
        "accounts": [],
        "failovers": {},
        "draining_accounts": [],
        "requested_forecast_per_hour": requested,
        "usable_forecast_per_hour": usable,
        "continuity_mode": mode,
        "demand_trials": [{"demand": requested, "feasible": usable == requested and usable > 0}],
    }
    if usable and requested != usable:
        plan["demand_trials"].append({"demand": usable, "feasible": True})
    if trace is not None:
        trace.clear()
        trace.update(
            steps=[],
            minimum_saving=p.get("replan_minimum_saving", 0),
            minimum_feasible_primary_usd=None,
            selection_mode=None,
            previous_usd=None,
            saving_fraction=None,
        )
    if usable:
        plan["draining_accounts"] = verified_drains(rows, inventory, events, previous, snap, p)
        prior = {}
        if previous and previous.get("model") == snap["model"] and previous.get("feasible", True):
            prior = {
                (r["supplier_id"], r["channel_id"], r["listing_id"]): r["share"]
                for r in previous["accounts"]
                if r["share"] > 0
            }
        base, outages, protected = fixed_mix(eligible, p, prior)
        state = "protected" if protected else "degraded"
        plan.update(
            continuity_state=state,
            publication_basis=state + "_at_maximum_service",
            merchant_cap=base["merchant_cap"],
            metrics=base["metrics"],
            slow_share=base["slow_share"],
            quality_exception_share=base["quality_exception_share"],
            quality_shortfall=base["quality_shortfall"],
            selection_mode=base["selection_mode"],
            minimum_feasible_primary_objective=base["minimum_objective"],
            minimum_feasible_primary_usd=base["minimum_objective"]
            if not workload["latency_value_usd_per_second"]
            else None,
        )
        for row in eligible:
            sid = str(row["supplier_id"])
            share = base["weights"].get(sid, 0.0)
            plan["accounts"].append(
                dict(
                    {k: v for k, v in row.items() if k not in ("audit", "exclusions")},
                    share=share,
                    role="primary" if share else "standby",
                )
            )
            case = outages[row["domain"]]
            if share and case:
                plan["failovers"][sid] = dict(
                    domain=row["domain"],
                    **{
                        k: case[k]
                        for k in (
                            "weights",
                            "metrics",
                            "merchant_cap",
                            "usable_forecast_per_hour",
                            "slow_share",
                            "quality_exception_share",
                            "quality_shortfall",
                        )
                    },
                )
        plan["accounts"].sort(key=lambda r: (-r["share"], r["supplier_id"]))
        reasons = []
        if usable < requested:
            reasons.append("insufficient_evidenced_capacity")
        if base["slow_share"] > 1e-9:
            reasons.append("slow_merchant_required")
        if any(r["share"] and r.get("native_capacity_evidence", {}).get("qualified") and r["quality_exceptions"]
               for r in plan["accounts"]):
            reasons.append("native_evidence_required")
        if base["quality_shortfall"] > 1e-9:
            reasons.append("portfolio_quality_target_unattainable")
        if base["merchant_cap"] > p["merchant_cap"] + 1e-9:
            reasons.append("normal_concentration_unattainable")
        if not protected:
            reasons.append("full_normal_outage_coverage_unavailable")
        plan["continuity_reasons"] = reasons
        if p.get("compare_selector_scenarios"):
            alternatives = price_sensitivity(eligible, outages, protected, usable, p)
            plan["sensitivity"] = alternatives
            plan["minimum_feasible_primary_usd"] = alternatives["cash_only"]["metrics"][
                "usd_per_expected_delivery"
            ]
        if trace is not None:
            old = base["previous_objective"]
            trace.update(
                previous_objective=old,
                objective_units="usd_equivalent",
                saving_fraction=(old - base["minimum_objective"]) / old if old else None,
            )
            trace["steps"].extend(dict(stage="primary", domains=[], **step) for step in base["steps"])
            active_domains = sorted({r["domain"] for r in plan["accounts"] if r["share"] > 0})
            for domain in active_domains:
                case = outages[domain]
                if case:
                    trace["steps"].extend(
                        dict(stage="n_minus_one", domains=[domain], **step) for step in case["steps"]
                    )
    else:
        plan["reason"] = plan["publication_basis"] = (
            "no_tradeable_capacity" if requested else "zero_requested_demand"
        )
    if trace is not None:
        trace.update(
            {
                k: v
                for k, v in plan.items()
                if k
                in (
                    "continuity_first",
                    "continuity_state",
                    "continuity_mode",
                    "demand_trials",
                    "publication_basis",
                    "requested_forecast_per_hour",
                    "usable_forecast_per_hour",
                    "workload",
                    "quality_shortfall",
                    "slow_share",
                    "quality_exception_share",
                    "continuity_reasons",
                    "normal_merchant_cap",
                    "merchant_cap",
                    "sensitivity",
                    "selection_mode",
                    "minimum_feasible_primary_objective",
                    "minimum_feasible_primary_usd",
                )
            }
        )
    digest = json.dumps(plan, sort_keys=True, separators=(",", ":"), allow_nan=False)
    plan["revision"] = hashlib.sha256(digest.encode()).hexdigest()[:20]
    return plan, rows


def solve(snap, p, events=None, inventory=None, grid=None, previous=None, *, trace=None):
    """Use the requested rate first, then search whole attempts/hour at fixed safety policy."""
    optimize.validate(p)
    if p.get("continuity_first"):
        return optimize.solve(snap, p, events, inventory, grid, previous, trace=trace)
    requested = p["forecast_attempts_per_hour"]
    if isinstance(requested, bool) or not math.isfinite(requested):
        raise ValueError("forecast must be finite")
    trials = []

    def trial(demand):
        policy = dict(p, forecast_attempts_per_hour=demand)
        details = {}
        kwargs = {"trace": details} if trace is not None else {}
        plan, rows = optimize.solve(snap, policy, events, inventory, grid, previous, **kwargs)
        trials.append({"demand": demand, "feasible": plan["feasible"]})
        return plan, rows, details

    selected = trial(requested)
    usable = requested if selected[0]["feasible"] else 0
    if not usable and requested > 1:
        # Every capacity constraint has the form D*x <= c. Other hard constraints
        # are identical across trials, so feasibility is monotone in D.
        low, high = 1, math.ceil(requested) - 1
        while low <= high:
            demand = (low + high) // 2
            candidate = trial(demand)
            if candidate[0]["feasible"]:
                usable, selected, low = demand, candidate, demand + 1
            else:
                high = demand - 1
    plan, rows, details = selected
    mode = "full_demand" if usable == requested else "reduced_demand" if usable else "infeasible"
    basis = {
        "full_demand": "requested_demand_all_constraints",
        "reduced_demand": "highest_feasible_whole_demand_all_constraints",
        "infeasible": "no_feasible_whole_demand",
    }[mode]
    summary = {
        "continuity_mode": mode,
        "publication_basis": basis,
        "requested_forecast_per_hour": requested,
        "usable_forecast_per_hour": usable,
        "demand_trials": trials,
    }
    plan.update(summary)
    if trace is not None:
        trace.clear()
        trace.update(details, **summary)
    return plan, rows
