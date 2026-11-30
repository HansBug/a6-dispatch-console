import json
import unittest
from pathlib import Path

from dispatch import optimize

ROOT = Path(__file__).resolve().parents[1]


class SelectorPreferencesTest(unittest.TestCase):
    def setUp(self):
        self.legacy = json.loads((ROOT / "policy.json").read_text())
        self.preferences = json.loads((ROOT / "monitor/selector-preferences.json").read_text())
        self.legacy.update(
            merchant_cap=1,
            target_success=0.5,
            max_accounts=1,
            tier_share_floors={},
            minimum_market_cache_index=0,
            require_n_minus_one=False,
            forecast_attempts_per_hour=1,
            output_million=0,
            replan_minimum_saving=0,
        )
        self.now = 200 * 7200

    def quote(self, sid, price, ms, cache=0, success=100, protocol="responses"):
        return dict(
            supplier_id=sid,
            channel_id=sid + 100,
            listing_id=sid + 200,
            model_name=self.legacy["model"],
            listing_availability=1,
            authenticity_guaranteed=True,
            authenticity_guarantee_badge_key="silver",
            test_endpoint=protocol,
            charge_type="per_token",
            pricing_currency="USD",
            pricing_unit="per_1m_tokens",
            input_price_micros=round(price * 1e6),
            output_price_micros=1000000,
            cache_read_price_micros=10000,
            cache_write_price_micros=1000000,
            per_request_price_micros=0,
            p50_ttft_ms=ms,
            last_success_at=self.now - 1,
            cache_hit_state="rate",
            cache_hit_rate_24h=round(cache * 10000),
            b24=[{"t": self.now - i * 7200, "k": success, "s": 100} for i in range(6, 0, -1)],
        )

    def snapshot(self, quotes):
        return {"model": self.legacy["model"], "asof": self.now, "asof_end": self.now, "items": quotes}

    def test_faster_more_expensive_route_wins_by_explicit_factor_and_zero_weight_reoptimizes(self):
        snap = self.snapshot([self.quote(1, 0.40, 8000), self.quote(2, 0.45, 1000)])
        old = optimize.solve(snap, self.legacy)[0]
        self.assertEqual(old["accounts"][0]["supplier_id"], 1)
        trace = {}
        plan, _ = optimize.solve(snap, {**self.legacy, **self.preferences}, trace=trace)
        self.assertEqual(plan["accounts"][0]["supplier_id"], 2)
        self.assertAlmostEqual(plan["metrics"]["usd_per_expected_delivery"], 0.45)
        self.assertAlmostEqual(plan["metrics"]["objective_per_expected_delivery"], 0.46)
        self.assertAlmostEqual(plan["minimum_feasible_primary_usd"], 0.40)
        case = trace["sensitivity"]["cash_only"]
        self.assertEqual(case["accounts"][0]["supplier_id"], 1)
        self.assertAlmostEqual(case["under_configured_model"]["objective_per_expected_delivery"], 0.48)
        for step in trace["steps"]:
            self.assertAlmostEqual(
                step["cash_numerator_usd"] + step["latency_numerator_usd_equivalent"], step["numerator_usd"]
            )

    def test_cache_prior_can_change_choice_and_is_replaced_by_metered_workload(self):
        first, rich = self.quote(1, 0.5, 1000, 0), self.quote(2, 0.52, 1000, 1)
        snap = self.snapshot([first, rich])
        p = {**self.legacy, **self.preferences}
        plan, rows = optimize.solve(snap, p)
        self.assertEqual(plan["accounts"][0]["supplier_id"], 2)
        self.assertEqual(plan["sensitivity"]["no_market_cache_prior"]["accounts"][0]["supplier_id"], 1)
        self.assertEqual(rows[1]["input_token_read_fraction"], 0.35)
        key = (rich["channel_id"], rich["listing_id"], rich["supplier_id"])
        event = dict(
            outcome="success", stream=True, ttft_ms=1250, input_tokens=65536, cached_input_tokens=0
        )
        rr = optimize.summarize(snap, p, {key: [event]}, audit=True)[0][1]
        self.assertAlmostEqual(rr["input_token_read_fraction"], 0.175)
        self.assertEqual(rr["cache_local_weight"], 0.5)
        self.assertAlmostEqual(rr["cost_without_market_cache_prior_usd"], 0.52)
        rr = optimize.summarize(snap, p, {key: [{**event, "cached_input_tokens": 32768}] * 50})[0][1]
        self.assertGreater(rr["input_token_read_fraction"], 0.49)
        self.assertLess(rr["input_token_read_fraction"], 0.5)
        rich["cache_read_price_micros"] = None
        rr = optimize.summarize(snap, p)[0][1]
        self.assertAlmostEqual(rr["cost_per_attempt"], 0.52)

    def test_failed_or_missing_first_token_lowers_delivery_and_consumes_deadline(self):
        r = self.quote(2, 0.5, 1000, success=98)
        snap = self.snapshot([r])
        p = {**self.legacy, **self.preferences}
        key = (r["channel_id"], r["listing_id"], r["supplier_id"])
        rows, _ = optimize.summarize(
            snap, p, {key: [dict(outcome="upstream_error", stream=True, ttft_ms=None)]}
        )
        item = rows[0]
        self.assertLess(item["p_success"], 0.98)
        self.assertAlmostEqual(item["planning_ttft_ms"], (20 * 1000 + 15000) / 21)
        self.assertAlmostEqual(
            item["objective_per_attempt"] - item["cost_per_attempt"], item["planning_ttft_ms"] * 0.01 / 1000
        )

    def test_mismatched_protocol_and_old_cost_policy_stay_separate(self):
        self.legacy.update(model="claude-haiku-5-5", protocol="chat")
        chat = self.quote(1, 0.5, 1300, protocol="chat")
        other = self.quote(2, 0.1, 1000, protocol="messages")
        plan, rows = optimize.solve(self.snapshot([chat, other]), self.legacy)
        self.assertEqual(plan["accounts"][0]["supplier_id"], 1)
        self.assertIn("protocol_unverified", rows[1]["exclusions"])
        self.assertNotIn("objective_per_expected_delivery", plan["metrics"])

    def test_hysteresis_compares_composite_objective_and_receipts_override_only_cash(self):
        fast = self.quote(1, 0.42, 500)
        slow = self.quote(2, 0.4, 2100)
        snap = self.snapshot([fast, slow])
        p = {**self.legacy, **self.preferences, "replan_minimum_saving": 0.1}
        prior = optimize.solve(self.snapshot([fast]), p)[0]
        trace = {}
        plan, _ = optimize.solve(snap, p, previous=prior, trace=trace)
        self.assertEqual(plan["selection_mode"], "previous_weights_revalidated")
        self.assertAlmostEqual(trace["previous_usd"], 0.42)
        self.assertAlmostEqual(trace["previous_objective"], 0.425)
        self.assertAlmostEqual(trace["saving_fraction"], (0.425 - 0.421) / 0.425)
        key = (fast["channel_id"], fast["listing_id"], fast["supplier_id"])
        evt = {
            "outcome": "success",
            "stream": True,
            "ttft_ms": 500,
            "billing_reconciled": True,
            "standardized_attempt_usd": 0.01,
        }
        rr = optimize.summarize(snap, p, {key: [evt] * 20})[0][0]
        self.assertEqual(rr["cost_per_attempt"], 0.01)
        self.assertEqual(rr["cost_without_market_cache_prior_usd"], 0.01)
        self.assertAlmostEqual(rr["objective_per_attempt"], 0.015)


if __name__ == "__main__":
    unittest.main()
