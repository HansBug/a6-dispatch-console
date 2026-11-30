from datetime import datetime, timezone

import pytest

from dispatch import adaptive_allocation, optimize
from dispatch.portfolio.risk import capacity_diagnostic


def test_highest_whole_demand_respects_one_missing_supplier(market_case):
    policy, snap, inventory = market_case
    policy.update(
        merchant_cap=0.5,
        forecast_attempts_per_hour=8,
        channel_capacity_per_hour={str(row["channel_id"]): 1.25 for row in inventory},
    )
    inventory = inventory[:4]
    trace = {}
    plan, _ = adaptive_allocation.solve(snap, policy, inventory=inventory, trace=trace)
    # With a supplier down, the three remaining accounts supply 3.75 attempts per hour.
    assert plan["usable_forecast_per_hour"] == 3
    assert plan["requested_forecast_per_hour"] == 8
    assert {"demand": 4, "feasible": False} in trace["demand_trials"]
    assert all(case["metrics"]["max_supplier_share"] <= 0.5 for case in plan["failovers"].values())
    assert plan["publication_basis"] == "highest_feasible_whole_demand_all_constraints"


def test_feasible_counterfactual_costs_are_compared_at_same_service(market_case):
    policy, snap, inventory = market_case
    policy.update(
        continuity_first=True,
        compare_selector_scenarios=True,
        market_cache_reusable_fraction=0.5,
        request_latency_value_usd_per_second=0.02,
    )
    snap["items"][0]["p50_ttft_ms"] = 3000
    trace = {}
    plan, _ = adaptive_allocation.solve(snap, policy, inventory=inventory, trace=trace)
    cash = plan["sensitivity"]["cash_only"]
    assert plan["continuity_state"] == "protected" and plan["usable_forecast_per_hour"] == 60
    assert cash["status"] == "optimal" and plan["sensitivity"]["no_market_cache_prior"]["status"] == "optimal"
    assert [r["share"] for r in cash["accounts"] if r["supplier_id"] == 1] == pytest.approx([0.35])
    assert next(r["share"] for r in plan["accounts"] if r["supplier_id"] == 1) == 0
    assert plan["metrics"]["usd_per_expected_delivery"] > cash["metrics"]["usd_per_expected_delivery"]
    assert plan["metrics"]["planning_ttft_ms"] < cash["under_configured_model"]["planning_ttft_ms"]
    assert (
        plan["metrics"]["objective_per_expected_delivery"]
        < cash["under_configured_model"]["objective_per_expected_delivery"]
    )
    assert trace["workload"]["source"] == "configured_request_prior"
    assert any(step["stage"] == "n_minus_one" and step["status"] == "converged" for step in trace["steps"])


def test_only_unique_settled_completions_can_replace_thin_public_capacity(market_case):
    policy, snap, inventory = market_case
    policy.update(continuity_first=True, local_minimum_observations=3, hard_local_floor=0.4)
    candidate, bound = snap["items"][0], inventory[0]
    candidate.update(b24=[], last_success_at=0, p50_ttft_ms=None)
    at = datetime.fromtimestamp(snap["asof"] - 30, timezone.utc).isoformat()
    base = {
        **bound,
        "ts": at,
        "source": "sub2_native",
        "outcome": "success",
        "upstream_attempted": True,
        "stream": True,
        "ttft_ms": 900,
        "input_tokens": 128,
        "output_tokens": 32,
    }
    verified = {
        "status": "verified",
        "settlement": "incremental",
        "native_account_id": bound["account_id"],
        "token_id": bound["token_id"],
        "actual_channel_id": bound["channel_id"],
        "fallback_used": False,
    }
    complete = [
        {
            **base,
            "request_id": f"request-{idx}",
            "billing_join": {**verified, "upstream_request_id": f"charge-{idx}"},
        }
        for idx in range(8)
    ]
    mixed = complete + [
        complete[0],
        {**complete[-1], "request_id": "shares-old-receipt"},
        {**complete[0], "request_id": "upstream-timeout", "outcome": "transport_error"},
        {**complete[0], "request_id": "old-account", "account_id": 999},
    ]
    key = (bound["channel_id"], bound["listing_id"], bound["supplier_id"])
    _, rows = optimize.solve(snap, policy, {key: mixed}, inventory=inventory)
    row = rows[0]
    evidence = row["native_capacity_evidence"]
    assert (evidence["attempts"], evidence["settled_successes"], evidence["good"]) == (10, 8, 8)
    assert row["capacity_source"] == "settled_native_completions"
    assert row["capacity_per_hour"] == pytest.approx(2) and row["exclusions"] == []
    assert evidence["qualified"] and evidence["median_ttft_ms"] == 900
    assert set(row["quality_exceptions"]) == {
        "thin_market_history_native_evidence",
        "recent_success_from_native",
        "ttft_from_native",
    }

    summaries = [
        {**event, "billing_join": {**event["billing_join"], "settlement": "representative_only"}}
        for event in complete
    ]
    plan, rows = optimize.solve(snap, policy, {key: summaries}, inventory=inventory)
    assert rows[0]["native_capacity_evidence"]["good"] == 0
    assert "no_evidenced_capacity" in rows[0]["exclusions"]
    assert 1 not in [r["supplier_id"] for r in plan["accounts"]]


@pytest.mark.parametrize(("demand", "reason"), [(0, "zero_requested_demand"), (12, "no_tradeable_capacity")])
def test_zero_usable_service_preserves_the_reason_for_holding_orders(market_case, demand, reason):
    policy, snap, _ = market_case
    policy.update(continuity_first=True, forecast_attempts_per_hour=demand)
    plan, _ = optimize.solve(snap, policy, inventory=[])
    assert plan["publication_basis"] == plan["reason"] == reason
    assert not plan["feasible"] and plan["usable_forecast_per_hour"] == 0
    assert plan["requested_forecast_per_hour"] == demand and plan["accounts"] == []


def test_domain_shortfall_diagnostics_recompute_feasible_alternatives(market_case):
    policy, snap, _ = market_case
    snap["items"] = snap["items"][:4]
    policy["failure_domain_by_supplier"] = {"1": "common", "2": "common"}
    plan, rows = optimize.solve(snap, policy)
    assert not plan["feasible"]
    diagnostic = capacity_diagnostic(snap, policy, plan, rows)
    assert (
        diagnostic["eligible_domains"],
        diagnostic["minimum_domains"],
        diagnostic["domain_shortfall"],
    ) == (3, 4, 1)
    assert diagnostic["required_cap_if_one_lost"] == 0.5
    comparison = next(row for row in diagnostic["rows"] if row["label"] == "single_loss_cap_50")
    assert comparison["n_minus_one"] and comparison["feasible"]
    assert sum(r["share"] for r in comparison["weights"]) == pytest.approx(1)
    assert comparison["usd_per_expected_delivery"] > 0
    assert plan["accounts"] == []
