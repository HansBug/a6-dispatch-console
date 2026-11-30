import unittest
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal

from dispatch.publisher.procurement_page import CHANNEL_ID, GROUP_ID, MODEL, projected_spend, render

NOW = datetime(2026, 11, 30, 7, 0, tzinfo=timezone.utc)
AS_OF = "2026-11-30T07:00:00Z"
EXPIRY = "2026-11-30T07:10:00Z"


def snapshot():
    members = [
        {
            "account_id": i,
            "supplier_id": i,
            "channel_id": 7 + i,
            "listing_id": 19 + i,
            "effective_share": share,
            "concurrency": 4,
            "spend_complete": True,
            "spend_usd": 0.0015,
        }
        for i, share in enumerate((60, 40, 0), start=1)
    ]
    costs = [dict(m, cost_per_attempt=c) for m, c in zip(members, (1, 3, None))]
    keys = {
        str(m["supplier_id"]): {
            "allocated_lifetime_units": 70,
            "used_units": 80,
            "remaining_units": -10,
        }
        for m in members
    }
    return {
        "as_of": AS_OF,
        "model": MODEL,
        "group_id": GROUP_ID,
        "channel_id": CHANNEL_ID,
        "overview": {
            "routing": {
                "revision": "epoch",
                "serving": True,
                "expires_at": EXPIRY,
                "health_expires_at": EXPIRY,
            },
            "budget": {"quota_per_usd": 500000},
            "merchants": members,
            "procurement": {"as_of": AS_OF, "a6_budget": {"accounts": keys}},
        },
        "insights": {"decision": {"revision": "epoch", "accounts": costs}},
    }


class PurchasePage(unittest.TestCase):
    def test_continuous_forecast_explains_missing_current_score_or_priced_account(self):
        doc = snapshot()
        doc["overview"]["procurement"]["profile"] = "continuous"
        prior = doc.pop("insights")
        self.assertIn("尚未读取当前首派版本的决策评分", render(doc, NOW))
        doc["insights"] = prior
        prior["decision"]["accounts"][0]["cost_per_attempt"] = None
        self.assertIn("S1 的已绑定账号缺少已核验的预计单笔采购费", render(doc, NOW))

    def test_shared_wallet_unlimited_key_and_unverified_amount_are_distinct(self):
        d = snapshot()
        overview = d['overview']
        data = overview['procurement']['a6_budget']
        overview['procurement']['profile'] = 'continuous'
        overview['routing']['continuity_state'] = 'degraded'
        data.update(global_balance_usd=5.05, wallet_verified_at=AS_OF, quota_per_usd=500000)
        data['accounts']['1'].update(unlimited_quota=True, remaining_units=-109, auto_accept=True, auto_accept_bps=100000)
        view = render(d, NOW)
        self.assertIn('$5.050000', view)
        self.assertIn('不限额 | 已开启 · +1000%', view)
        self.assertIn('实际首派', view)
        self.assertNotIn('额度耗尽', view)
        data['global_balance_usd'] = None
        self.assertNotIn('$0.000000', render(d, NOW))

    def test_forecast_uses_routing_and_per_attempt_cost_separately_from_money_and_slots(
        self,
    ):
        d = snapshot()
        o = d["overview"]
        mix, benchmark = projected_spend(
            o["merchants"], d["insights"]["decision"], o["routing"]
        )
        self.assertAlmostEqual(float(mix[1]), 100 / 3)
        self.assertAlmostEqual(float(mix[2]), 200 / 3)
        self.assertEqual(mix[3], Decimal(0))
        self.assertEqual(benchmark, Decimal("1.8"))
        d["insights"]["decision"]["policy"] = {
            "input_million": 1,
            "output_million": 0.25,
        }
        text = render(d, NOW)
        self.assertIn("60% | 33.33%", text)
        self.assertIn("-$0.000020", text)
        self.assertIn("250,000 个输出 token，按当前派单组合预计 $1.800000", text)

    def test_incomplete_or_different_binding_does_not_make_up_a_share(self):
        d = snapshot()
        m = d["insights"]["decision"]["accounts"][0]
        m["listing_id"] += 10
        self.assertIn("60% | 待核验", render(d, NOW))
        old = deepcopy(d)
        old["overview"]["routing"]["revision"] = "new"
        self.assertIn("40% | 待核验", render(old, NOW))

    def test_expired_routing_and_unknown_balance(self):
        d = snapshot()
        d["overview"]["routing"]["health_expires_at"] = AS_OF
        del d["overview"]["procurement"]["a6_budget"]["accounts"]["1"]
        self.assertIn("S1 / #1 | 待核验 | 待核验 | 待核验", render(d, NOW))

    def test_partial_grants_are_distinct_from_the_pool_budget(self):
        d = snapshot()
        d["overview"]["procurement"]["a6_budget"].update(
            hard_units=200,
            allocated_lifetime_units=125,
            used_units=60,
            remaining_units=65,
            available_to_allocate_units=75,
        )
        self.assertIn(
            "| $0.000400 | $0.000250 | $0.000120 | $0.000130 | $0.000150 |",
            render(d, NOW),
        )

    def test_incomplete_weight_vector_or_ambiguous_quote(self):
        d = snapshot()
        decision = d["insights"]["decision"]
        decision["accounts"].append(deepcopy(decision["accounts"][0]))
        self.assertIn("60% | 待核验", render(d, NOW))
        decision["accounts"].pop()
        d["overview"]["merchants"][0]["effective_share"] = 10
        self.assertIn("10% | 待核验", render(d, NOW))
