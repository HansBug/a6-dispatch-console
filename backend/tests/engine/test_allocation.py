import csv
import json
import sys
from datetime import datetime, timezone

import pytest

from dispatch import market, optimize, pool


def weights_for(plan):
    return {row["supplier_id"]: row["share"] for row in plan["accounts"] if row["share"] > 0}


def test_offline_cli_solves_minimum_and_exports_each_prepared_outage(market_case, tmp_path, monkeypatch):
    policy, snap, _ = market_case
    snapshot, policy_path, out = tmp_path / "quotes.gz", tmp_path / "policy.json", tmp_path / "result"
    market.save_snapshot(snapshot, snap)
    policy_path.write_text(json.dumps(policy))
    monkeypatch.setattr(
        sys,
        "argv",
        ["pool", "solve", "--policy", str(policy_path), "--snapshot", str(snapshot), "--out", str(out)],
    )
    pool.main()

    plan = json.loads((out / "plan.json").read_text())
    # With identical reliability and strictly increasing prices, fill the cheapest offers to 35%.
    assert weights_for(plan) == pytest.approx({1: 0.35, 2: 0.35, 3: 0.30})
    expected_cash = 0.35 * 2 + 0.35 * 3 + 0.30 * 4
    assert plan["metrics"]["usd_per_expected_delivery"] == pytest.approx(expected_cash)
    assert plan["minimum_feasible_primary_usd"] == pytest.approx(expected_cash)
    assert set(plan["failovers"]) == {"1", "2", "3"}
    selected = {str(row["supplier_id"]) for row in plan["accounts"]}
    for lost, scenario in plan["failovers"].items():
        weights = scenario["weights"]
        assert lost not in weights
        assert set(weights) <= selected
        assert sum(weights.values()) == pytest.approx(1)
        assert max(weights.values()) <= policy["merchant_cap"] + 1e-7
        assert min(scenario["metrics"]["window_lowers"]) >= policy["target_success"]
    with (out / "candidates.csv").open(newline="") as f:
        audit = list(csv.DictReader(f))
    with (out / "suppliers.csv").open(newline="") as f:
        suppliers = list(csv.DictReader(f))
    assert len(audit) == len(suppliers) == snap["exact_listings"]
    assert sorted((row["supplier_id"], row["role"]) for row in audit if row["role"] == "primary") == [
        ("1", "primary"),
        ("2", "primary"),
        ("3", "primary"),
    ]
    assert {row["role"] for row in audit} == {"primary", "standby", "not_selected"}


def test_shared_owner_outage_revalidates_all_prepared_identities(market_case):
    policy, snap, inventory = market_case
    policy["failure_domain_by_supplier"] = {"1": "same-owner", "2": "same-owner"}
    policy["channel_capacity_per_hour"] = {"101": 6}
    plan, _ = optimize.solve(snap, policy, inventory=inventory)
    assert plan["feasible"]
    assert 0 < weights_for(plan)[1] <= 0.1 + 1e-7
    assert {"1", "2"}.isdisjoint(plan["failovers"]["1"]["weights"])
    assert plan["failovers"]["1"]["weights"] == plan["failovers"]["2"]["weights"]
    renewed, _ = optimize.solve(snap, policy, inventory=inventory, previous=plan)
    assert renewed["selection_mode"] == "previous_weights_revalidated"
    assert weights_for(renewed) == pytest.approx(weights_for(plan))

    inventory[0]["channel_id"] += 1000
    changed, rows = optimize.solve(snap, policy, inventory=inventory, previous=renewed)
    assert changed["feasible"] and 1 not in weights_for(changed)
    assert "not_provisioned" in rows[0]["exclusions"]


@pytest.mark.parametrize("condition", ["no_native_accounts", "insufficient_domains", "unqualified_streams"])
def test_impossible_policy_has_no_weights_or_spend(market_case, condition):
    policy, snap, inventory = market_case
    if condition == "no_native_accounts":
        inventory.clear()
    elif condition == "insufficient_domains":
        for row in inventory[2:]:
            row["schedulable"] = False
    else:
        policy["require_local_qualification"] = True
    plan, _ = optimize.solve(snap, policy, inventory=inventory)
    assert plan["feasible"] is False
    assert plan["accounts"] == [] and plan["failovers"] == {}


def test_metered_cost_matches_disjoint_token_buckets_and_cash_receipts(market_case):
    policy, snap, inventory = market_case
    raw = snap["items"][0]
    prices = {k: raw[k] for k in optimize.PRICE_KEYS}
    index = (raw["channel_id"], raw["listing_id"], raw["supplier_id"])
    # 600 ordinary inputs + 300 cache reads + 100 cache writes + 200 output tokens.
    quote_usd = (600 + 300 * 0.2 + 100 * 2 + 200 * 4) / 1_000_000
    receipt = {
        "outcome": "success",
        "stream": True,
        "ttft_ms": 700,
        "input_tokens": 1000,
        "output_tokens": 200,
        "cached_input_tokens": 300,
        "cache_creation_input_tokens": 100,
        "price_micros": prices,
        "billing_join": {"status": "verified", "cost_usd": 1.5 * quote_usd},
    }
    minimum = policy["local_minimum_observations"]
    events = {index: [receipt] * minimum}
    policy["cache_write_fraction"] = 0.1
    rows, _ = optimize.summarize(snap, policy, events, inventory)
    best = rows[0]
    assert best["exclusions"] == []
    assert best["cost_source"] == "verified_success_bill_ratio"
    assert best["verified_success_price_factor"] == pytest.approx(1.5)
    assert best["input_token_read_fraction"] == pytest.approx(0.3)
    assert best["cost_per_attempt"] == pytest.approx(1.5 * (0.6 + 0.3 * 0.2 + 0.1 * 2 + 0.25 * 4))

    for bad in (
        {"billing_join": {"status": "a6_settlement_unconfirmed"}},
        {"price_micros": {**prices, "input_price_micros": 5}},
        {"cached_input_tokens": 1001},
    ):
        events[index] = [receipt] * (minimum - 1) + [{**receipt, **bad}]
        rows, _ = optimize.summarize(snap, policy, events, inventory)
        assert rows[0]["verified_success_price_factor"] is None
        assert rows[0]["cost_source"] == "quote_and_workload"


def test_telemetry_retains_independent_attempts_and_excludes_conflicted_supplier(market_case, tmp_path):
    policy, snap, inventory = market_case
    row = inventory[0]
    stamp = datetime.fromtimestamp(snap["asof_end"], timezone.utc).isoformat()
    base = {**row, "outcome": "success", "stream": True, "ts": stamp, "request_id": "first", "ttft_ms": 99}
    event_rows = [
        {**base, "billing_join": {"status": "fallback", "mismatch": True}},
        base,
        {**base, "request_id": "cancelled", "outcome": "client_abort"},
        {**base, "request_id": "auth", "http_status": 401, "outcome": "upstream_error"},
        {**base, "request_id": "second", "outcome": "transport_error"},
        {**base, "request_id": "other", "model": "different"},
        {**base, "request_id": "future", "ts": "2150-01-01T00:00:00Z"},
    ]
    events_path = tmp_path / "attempts.jsonl"
    events_path.write_text("bad-json\n" + "".join(json.dumps(e) + "\n" for e in event_rows))
    events = optimize.local_stats(events_path, snap["model"], snap["asof_end"], policy)
    plan, rows = optimize.solve(snap, policy, events, inventory)
    assert rows[0]["local_outcomes"] == 2
    assert rows[0]["attribution_conflicts"] == 1
    assert "billing_attribution_conflict" in rows[0]["exclusions"]
    assert plan["feasible"] and 1 not in weights_for(plan)


@pytest.mark.parametrize("totals", [((400, 800), (400, 0)), ((-1, 0), (401, 400))])
def test_invalid_two_hour_counts_cannot_cancel_out_with_another_bucket(market_case, totals):
    policy, snap, inventory = market_case
    policy["continuity_first"] = True
    suspect = snap["items"][0]
    for bucket, (attempts, successes) in zip(suspect["b24"], totals):
        bucket.update(s=attempts, k=successes)
    plan, rows = optimize.solve(snap, policy, inventory=inventory)
    assert "invalid_market_counts" in rows[0]["exclusions"]
    assert plan["feasible"] and weights_for(plan)
    assert suspect["supplier_id"] not in {r["supplier_id"] for r in plan["accounts"]}
