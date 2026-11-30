import copy
import unittest
from datetime import timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
from dispatch import native_pool as np
from dispatch import reconcile as rc

MODEL = "stock-test-model"
GROUP = 7


class StockAPI:
    def __init__(self):
        rows = [
            {"supplier_id": s, "channel_id": 10 + s, "listing_id": 20 + s}
            for s in (1, 2, 3)
        ]
        plan = {"model": MODEL, "protocol": "responses", "accounts": rows}
        self.group = dict(np.group_payload(plan), id=GROUP, status="active")
        bundle = np.render(plan, {str(s): f"fixture-{s}" for s in (1, 2, 3)}, 4, "")
        self.accounts = {}
        for aid, row in enumerate(bundle["accounts"], 51):
            row["credentials"].pop("api_key")
            row["extra"]["operator_setting"] = 3
            row.update(
                id=aid,
                notes="operator text",
                credentials_status={"has_api_key": True},
                group_ids=[GROUP],
                status="active",
                schedulable=True,
            )
            self.accounts[aid] = row
        self.inventory = np.inspect_pool(
            plan, self.group, list(self.accounts.values()), []
        )
        self.channels = {}
        self.writes = []
        self.skip_extra_id = None
        self.observe_write = lambda: None
        self.reject_channel = False
        self.reject_notes = None

    def pages(self, path, **query):
        if path == "/admin/channels":
            return copy.deepcopy(list(self.channels.values()))
        if path == "/admin/accounts" and query["group"] == GROUP:
            return copy.deepcopy(list(self.accounts.values()))
        raise AssertionError(path)

    def call(self, method, path, body=None):
        if method == "GET":
            prefix, raw = path.rsplit("/", 1)
            return copy.deepcopy(
                {
                    "/admin/groups": {GROUP: self.group},
                    "/admin/channels": self.channels,
                    "/admin/accounts": self.accounts,
                }[prefix][int(raw)]
            )
        self.writes.append((method, path, copy.deepcopy(body)))
        if method == "POST" and path == "/admin/channels":
            self.channels[31] = dict(body, id=31, status="active")
            return copy.deepcopy(self.channels[31])
        if method == "POST" and path == "/admin/accounts/bulk-update":
            assert set(body) == {"account_ids", "extra"}
            (aid,) = body["account_ids"]
            assert set(body["extra"]) <= {"a6_dispatch", "a6_dispatch_previous", "a6_dispatch_pending"}
            if aid != self.skip_extra_id:
                self.accounts[aid]["extra"].update(copy.deepcopy(body["extra"]))
            self.observe_write()
            return {"success": 1, "failed": 0, "success_ids": [aid], "failed_ids": []}
        if method == "PUT" and path.startswith("/admin/accounts/"):
            assert set(body) == {"notes"}
            row = self.accounts[int(path.rsplit("/", 1)[1])]
            if self.reject_notes == row["id"]:
                raise ValueError("fixture interrupted retired account notes")
            row.update(body)
            self.observe_write()
            return copy.deepcopy(row)
        if method == "PUT" and path == "/admin/channels/31":
            assert set(body) <= {"features_config", "description"}
            if self.reject_channel:
                raise ValueError("fixture interrupted channel switch")
            self.channels[31].update(copy.deepcopy(body))
            self.observe_write()
            return copy.deepcopy(self.channels[31])
        raise AssertionError((method, path))


def policy(inventory):
    rows = [
        dict(row, role=role, share=share, domain=str(row["supplier_id"]))
        for row, role, share in zip(
            inventory["accounts"], ("primary", "standby"), (1.0, 0.0)
        )
    ]
    docs = {
        MODEL: {
            "model": MODEL,
            "protocol": "responses",
            "merchant_cap": 1,
            "accounts": rows,
            "failovers": {"1": {"domain": "1", "weights": {"2": 1.0}}},
        }
    }
    now = rc.now_utc()
    return {
        "version": 1,
        "revision": rc.revision(docs),
        "models": docs,
        "observed_at": rc.stamp(now - timedelta(seconds=1)),
        "expires_at": rc.stamp(now + timedelta(minutes=5)),
    }


class PublishTest(unittest.TestCase):
    def setUp(self):
        self.assertTrue(
            (HERE / "publish.py").is_file(), "native console publisher is missing"
        )
        from dispatch.publisher import publish

        self.run_console = publish.run
        self.native = StockAPI()
        self.inv = self.native.inventory
        self.plan = policy(self.inv)

    def sync(self, mode="sync"):
        return self.run_console(mode, self.native, self.inv, self.plan)

    def test_continuity_commit_keeps_draining_distinct_from_available_standby(self):
        plan = self.plan["models"][MODEL]
        plan.update(continuity_first=True, continuity_state="degraded", normal_merchant_cap=.35,
                    usable_forecast_per_hour=100, draining_accounts=[self.inv["accounts"][2]])
        for row in plan["accounts"]:
            row["capacity_per_hour"] = 200
        plan["failovers"]["1"].update(merchant_cap=1, usable_forecast_per_hour=100)
        self.plan["revision"] = rc.revision(self.plan["models"])
        self.native.accounts[51]["concurrency"] = 0
        self.native.accounts[52]["concurrency"] = 7
        result = self.sync()
        marker = self.native.channels[31]["features_config"][np.DISPATCH]["models"][MODEL]
        self.assertTrue(marker["continuity_first"])
        self.assertEqual(marker["normal_merchant_cap"], .35)
        self.assertEqual(marker["members"]["52"]["capacity_per_hour"], 200)
        self.assertEqual(marker["members"]["52"]["state"], "selected")
        self.assertEqual(marker["members"]["53"]["state"], "draining")
        self.assertEqual(result["continuity_state"], "degraded")
        self.assertEqual(self.sync("verify")["writes"], 0)

    def test_updated_continuity_plan_at_same_market_time_requires_committed_predecessor(self):
        self.sync()
        active = self.plan["revision"]
        plan = self.plan["models"][MODEL]
        plan.update(continuity_first=True, continuity_state="degraded", normal_merchant_cap=.35,
                    usable_forecast_per_hour=100)
        for row in plan["accounts"]:
            row["capacity_per_hour"] = 120
        plan["failovers"]["1"].update(merchant_cap=1, usable_forecast_per_hour=100)
        self.plan["revision"] = rc.revision(self.plan["models"])
        self.plan["previous_revision"] = "bad-predecessor"
        with self.assertRaisesRegex(ValueError, "conflicting committed policy"):
            self.sync()
        self.plan["previous_revision"] = active
        self.assertEqual(self.sync()["revision"], self.plan["revision"])

    def test_full_commit_visible_and_repeat_write_free(self):
        self.sync("ensure")
        ch = self.native.channels[31]
        ch["features_config"]["operator_setting"] = {"x": True}
        ch["description"] += "\noperator description"
        result = self.sync()
        self.assertEqual(result["status"], "verified")
        self.assertEqual({r["model"] for r in result["accounts"]}, {MODEL})
        self.assertEqual({(r["account_id"],r["supplier_id"],r["channel_id"],r["listing_id"])
                          for r in result["accounts"]}, {(51,1,11,21), (52,2,12,22), (53,3,13,23)})
        self.assertEqual(ch["group_ids"], [GROUP])
        self.assertEqual(ch["billing_model_source"], "upstream")
        marker = ch["features_config"]["a6_dispatch"]["models"][MODEL]
        self.assertEqual(marker["revision"], self.plan["revision"])
        self.assertEqual(marker["account_ids"], [51, 52, 53])
        self.assertEqual(marker["members"], {
            "51": {"supplier_id":1, "channel_id":11, "listing_id":21, "share":1, "role":"primary",
                   "state":"selected", "domain":"1"},
            "52": {"supplier_id":2, "channel_id":12, "listing_id":22, "share":0, "role":"standby",
                   "state":"selected", "domain":"2"},
            "53": {"supplier_id":3, "channel_id":13, "listing_id":23, "share":0, "role":"standby",
                   "state":"excluded", "domain":"3"},
        })
        self.assertEqual(marker["failovers"]["1"]["weights"], {"2": 1.0})
        self.assertIn("S1 100%", ch["description"])
        self.assertIn("S2 0%", ch["description"])
        self.assertIn("operator description", ch["description"])
        self.assertEqual(ch["features_config"]["operator_setting"], {"x": True})
        for aid, share, state in (
            (51, 1.0, "selected"),
            (52, 0, "selected"),
            (53, 0, "excluded"),
        ):
            acct = self.native.accounts[aid]
            self.assertEqual(acct["extra"]["a6_dispatch"]["share"], share)
            self.assertEqual(acct["extra"]["a6_dispatch"]["state"], state)
            self.assertEqual(acct["extra"]["operator_setting"], 3)
            self.assertIn("operator text", acct["notes"])
            self.assertIn("%", acct["notes"])
        self.native.writes.clear()
        self.sync()
        self.sync("verify")
        self.assertEqual(self.native.writes, [])

    def test_incomplete_account_readback_keeps_previous_commit_and_can_retry(self):
        self.sync("ensure")
        ch = self.native.channels[31]
        previous = copy.deepcopy(ch["features_config"])
        self.native.skip_extra_id = 52
        with self.assertRaises(ValueError):
            self.sync()
        self.assertEqual(ch["features_config"], previous)
        self.native.skip_extra_id = None
        self.sync()
        self.assertEqual(
            ch["features_config"]["a6_dispatch"]["models"][MODEL]["revision"],
            self.plan["revision"],
        )

    def test_upgrade_original_channel_without_member_map_using_only_committed_native_slots(self):
        self.sync()
        head = self.native.channels[31]["features_config"][np.DISPATCH]["models"][MODEL]
        del head["members"]
        self.native.writes.clear()
        self.assertEqual(self.sync()["writes"], 1)
        self.assertEqual(len(self.native.writes), 1)
        self.assertEqual(self.native.writes[0][:2], ("PUT", "/admin/channels/31"))
        ch = self.native.channels[31]["features_config"][np.DISPATCH]["models"][MODEL]
        self.assertEqual(set(ch["members"]), {"51","52","53"})
        del ch["members"]
        self.native.accounts[52]["extra"][np.DISPATCH]["revision"] = "unexpected"
        self.native.writes.clear()
        with self.assertRaisesRegex(ValueError, "previous committed slot"):
            self.sync()
        self.assertEqual(self.native.writes, [])

    def test_wrong_account_binding_fails_before_first_write(self):
        self.plan["models"][MODEL]["accounts"][0]["account_id"] = 53
        self.plan["revision"] = rc.revision(self.plan["models"])
        with self.assertRaises(ValueError):
            self.sync()
        self.assertEqual(self.native.writes, [])

    def test_invalid_native_concurrency_blocks_publication_before_writing(self):
        self.native.accounts[52]["concurrency"] = -1
        with self.assertRaisesRegex(np.PoolError, "concurrency"):
            self.sync()
        self.assertEqual(self.native.writes, [])

    def test_unknown_member_and_different_channel_owner_are_preserved(self):
        self.native.accounts[53]["extra"].pop("a6_dispatch_pending", None)
        self.inv = dict(self.inv, accounts=self.inv["accounts"][:-1])
        with self.assertRaises(ValueError):
            self.sync("ensure")
        self.assertEqual(self.native.writes, [])
        self.inv = self.native.inventory
        self.native.channels[99] = {
            "id": 99,
            "status": "disabled",
            "name": "different",
            "group_ids": [GROUP],
        }
        with self.assertRaises(ValueError):
            self.sync("ensure")
        self.assertEqual(self.native.writes, [])

    def test_failed_reweight_keeps_last_commit_usable_and_retry_can_change_target(self):
        self.sync()
        serving = copy.deepcopy(self.plan)
        previous = copy.deepcopy(self.native.channels[31]["features_config"]["a6_dispatch"]["models"][MODEL])
        first = copy.deepcopy(self.native.accounts[51]["extra"]["a6_dispatch"])
        p = self.plan["models"][MODEL]
        p["accounts"][0]["share"] = 0.7
        p["accounts"][1].update(role="primary", share=0.3)
        p["failovers"]["2"] = {"domain":"2", "weights":{"1": 1}}
        self.plan.update(revision=rc.revision(self.plan["models"]), observed_at=rc.stamp(rc.now_utc()))
        self.native.skip_extra_id = 52
        with self.assertRaises(ValueError):
            self.sync()
        self.assertEqual(self.native.accounts[51]["extra"]["a6_dispatch_previous"], first)
        self.assertEqual(self.native.channels[31]["features_config"]["a6_dispatch"]["models"][MODEL], previous)
        self.assertEqual(self.run_console("verify", self.native, self.inv, serving)["revision"], previous["revision"])
        # A different retry must preserve the actual channel head, even if some current slots already contain a draft.
        p["accounts"][0]["share"], p["accounts"][1]["share"] = 0.6, 0.4
        self.plan.update(revision=rc.revision(self.plan["models"]), observed_at=rc.stamp(rc.now_utc()))
        self.native.skip_extra_id = None
        self.sync()
        self.assertEqual(self.native.accounts[51]["extra"]["a6_dispatch_previous"], first)
        self.assertEqual(self.native.accounts[51]["extra"]["a6_dispatch"]["share"], 0.6)

    def test_extra_pending_member_stays_outside_previous_policy_until_explicit_enrollment(self):
        self.sync()
        current = self.native.channels[31]["features_config"]["a6_dispatch"]["models"][MODEL]
        fresh = np.render(dict(model=MODEL, protocol="responses", accounts=[
            {"supplier_id":4,"channel_id":14,"listing_id":24}]), {"4":"fixture-4"}, 4, "")["accounts"][0]
        fresh.update(id=54, credentials_status={"has_api_key":True}, group_ids=[GROUP],
                     schedulable=True, status="active")
        self.native.accounts[54] = fresh
        self.assertEqual(self.sync("verify")["revision"],current["revision"])
        self.assertNotIn("54",current["members"])
        self.assertEqual(fresh["extra"]["a6_dispatch"]["state"], "managed_pending")
        self.assertEqual(fresh["extra"]["a6_dispatch"]["share"], 0)

    def test_continuity_when_replacing_incumbent_with_another_listing_of_same_supplier(self):
        self.sync()
        serving, old_inv = copy.deepcopy(self.plan), self.inv
        new_tuple = {"supplier_id":1, "channel_id":111, "listing_id":121}
        new = np.render(dict(model=MODEL, protocol="responses", accounts=[new_tuple]),
                        {"1":"replacement-fixture"}, 4, "")["accounts"][0]
        new.update(id=54, credentials_status={"has_api_key":True}, group_ids=[GROUP],
                   schedulable=True, status="active")
        self.native.accounts[54] = new
        binding = {**self.inv["accounts"][0], **new_tuple, "account_id":54}
        self.inv = {**self.inv, "accounts": [binding, *self.inv["accounts"][1:]]}
        self.plan["models"][MODEL]["accounts"][0].update(binding)
        self.plan.update(revision=rc.revision(self.plan["models"]), observed_at=rc.stamp(rc.now_utc()))
        observed = set()
        def capture():
            head = self.native.channels[31]["features_config"]["a6_dispatch"]["models"][MODEL]
            checked = []
            for aid in head["account_ids"]:
                member, account = head["members"][str(aid)], self.native.accounts[aid]
                self.assertTrue(all(member[field] == account["extra"]["a6_pool"][field] for field in np.IDENTITY))
                target = {"model":MODEL, "revision":head["revision"], **{k:member[k] for k in ("share","role","state","domain")}}
                self.assertTrue(any(target == account["extra"].get(k) for k in (np.DISPATCH,np.PREVIOUS)))
                if member["share"] > 0:
                    checked.append(aid)
            self.assertIn(checked, ([51], [54]))
            observed.add(tuple(checked))
        self.native.observe_write = capture
        self.native.reject_notes = 51
        with self.assertRaisesRegex(ValueError, "interrupted retired"):
            self.sync()
        self.assertEqual(observed,{(51,)})
        self.native.reject_notes = None
        self.native.reject_channel = True
        with self.assertRaisesRegex(ValueError, "interrupted channel"):
            self.sync()
        self.assertEqual(observed,{(51,)})
        self.assertTrue(self.native.accounts[54]["extra"][np.PENDING])
        receipt = self.run_console("verify", self.native, old_inv, serving)
        self.assertEqual(receipt["accounts"][0]["account_id"],51)
        self.native.reject_channel = False
        receipt = self.sync()
        self.assertEqual(observed,{(51,), (54,)})
        self.assertEqual({a["account_id"] for a in receipt["accounts"]},{52,53,54})
        self.assertTrue(self.native.accounts[51]["extra"][np.PENDING])
        self.assertEqual(self.native.accounts[51]["extra"][np.DISPATCH]["share"],0)
        self.assertIn("退出成员表后常态 0%", self.native.accounts[51]["notes"])
        self.assertEqual(self.sync()["writes"],0)

    def test_newer_stop_cannot_be_replaced_by_older_plan(self):
        self.sync()
        previous = self.plan
        docs = {
            MODEL: {
                "model": MODEL,
                "protocol": "responses",
                "feasible": False,
                "reason": "no_feasible_allocation",
                "accounts": [],
                "failovers": {},
            }
        }
        self.plan = dict(
            previous,
            models=docs,
            revision=rc.revision(docs),
            observed_at=rc.stamp(rc.now_utc()),
        )
        self.sync()
        self.assertTrue(
            all(
                a["extra"]["a6_dispatch"]["state"] == "halted"
                for a in self.native.accounts.values()
            )
        )
        self.assertFalse(
            self.native.channels[31]["features_config"]["a6_dispatch"]["models"][MODEL][
                "feasible"
            ]
        )
        self.native.writes.clear()
        self.plan = previous
        with self.assertRaises(ValueError):
            self.sync()
        self.assertEqual(self.native.writes, [])

    def test_verify_detects_tampered_account_weight_and_description(self):
        self.sync()
        self.native.accounts[51]["extra"]["a6_dispatch"]["share"] = 0.8
        with self.assertRaises(ValueError):
            self.sync("verify")
        self.sync()
        self.native.channels[31]["description"] = "stale"
        with self.assertRaises(ValueError):
            self.sync("verify")

    def test_receipt_uses_native_availability_when_lease_renews(self):
        self.sync()
        self.native.accounts[51]["schedulable"] = False
        self.native.writes.clear()
        self.plan["expires_at"] = rc.stamp(rc.now_utc() + timedelta(minutes=6))
        result = self.sync()
        self.assertEqual(result["writes"], 1)
        self.assertEqual(self.native.writes[0][1], "/admin/channels/31")
        self.assertEqual(result["accounts"][0]["native_status"], "active")
        self.assertIs(result["accounts"][0]["native_schedulable"], False)
        self.assertLessEqual(rc.instant(result["verified_at"]), rc.now_utc())

    def test_channel_and_notes_round_solver_floats_without_changing_weights(self):
        weights = [0.16999999999999993, 0.08000000000000002, 0.75]
        plan = self.plan["models"][MODEL]
        plan["accounts"] = [
            dict(row, share=weight, role="primary", domain=str(row["supplier_id"]))
            for row, weight in zip(self.inv["accounts"], weights)
        ]
        plan["failovers"] = {
            str(s): {"domain": str(s), "weights": {str(s % 3 + 1): 1.0}}
            for s in (1, 2, 3)
        }
        self.plan["revision"] = rc.revision(self.plan["models"])
        result = self.sync()
        self.assertIn(
            "S3 75% · S1 17% · S2 8%", self.native.channels[31]["description"]
        )
        self.assertEqual([r["share"] for r in result["accounts"]], weights)
        for aid, shown, weight in zip((51, 52, 53), ("17%", "8%", "75%"), weights):
            row = self.native.accounts[aid]
            self.assertIn(f"常态 {shown} · 主用", row["notes"])
            self.assertTrue(row["notes"].endswith("\noperator text"))
            self.assertEqual(row["extra"]["a6_dispatch"]["share"], weight)
        self.assertEqual(self.sync()["writes"], 0)

    def test_display_percentage_rounds_decimal_ties_and_distinguishes_tiny_shares(self):
        from dispatch.publisher.publish import percent

        self.assertEqual(percent(0.08005), "8.01%")
        self.assertEqual(percent(0.123456789), "12.35%")
        self.assertEqual(percent(0.000003), "<0.01%")
        self.assertEqual(percent(0), "0%")


if __name__ == "__main__":
    unittest.main()
