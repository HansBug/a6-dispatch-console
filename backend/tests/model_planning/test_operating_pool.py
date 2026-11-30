import json
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from dispatch import model_planning as planning, reconcile
from dispatch.broker.scope import model_hash
from dispatch.portfolio import worker

from test_model_planning import MODEL, offer, snapshot


class OperatingPool(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.now = int(time.time())
        self.rows = [offer(i, "chat", self.now) for i in range(1, 8)]

    def write_scope(self, rows, *, effective=True, failed=(), registered=(), bootstrap_pending=False):
        folder = self.root / "procurement-scopes"
        folder.mkdir(exist_ok=True)
        path = folder / (model_hash(MODEL) + ".json")
        members = [
            dict(
                model=MODEL,
                account_id=r["supplier_id"] + 500,
                token_id=r["supplier_id"] + 700,
                **{k: r[k] for k in ("supplier_id", "channel_id", "listing_id")},
            )
            for r in rows
        ]
        states = dict.fromkeys(registered, "registered") | dict.fromkeys(failed, "unavailable")
        doc = dict(
            version=1,
            model=MODEL,
            protocol="chat",
            native_protocol="chat_completions",
            group_id=8,
            channel_id=12,
            effective=effective,
            verified_at=reconcile.stamp(reconcile.now_utc()),
            applied_revision="a" * 16,
            accounts=members,
            preparation=dict(
                version=1,
                bootstrap_pending=bootstrap_pending,
                bindings=[dict(r, state=states.get(r["supplier_id"], "verified")) for r in members],
            ),
        )
        path.write_text(json.dumps(doc))
        path.chmod(0o600)
        return path

    def compute(self, desired=True, effective=True):
        with (
            patch.object(planning.Collector, "collect", return_value=snapshot(self.rows, self.now)) as fetch,
            patch.object(planning.Collector, "catalog", return_value={}),
        ):
            result = planning.compute_model_plan(
                MODEL, "chat", state_root=self.root, exposure_desired=desired, exposure_effective=effective
            )
        fetch.assert_called_once_with(MODEL)
        return result

    def test_live_intersection_is_resolved_again_with_its_own_standby_and_failovers(self):
        self.write_scope(self.rows[3:])
        result = self.compute()
        self.assertEqual(result["status"], "ready", result["reason"])
        plan = result["plan"]
        actual = {r["supplier_id"]: r for r in plan["accounts"]}
        self.assertEqual(set(actual), {4, 5, 6, 7})
        self.assertAlmostEqual(actual[4]["share"], 0.35)
        self.assertEqual(actual[7]["role"], "standby")
        self.assertTrue(any("7" in s["weights"] for s in plan["failovers"].values()))
        reconcile.validate_plan(
            plan,
            {(MODEL, i): dict(r, account_id=500 + i) for i, r in actual.items()},
            expected_protocol="chat",
        )
        detail = result["evidence"]["analysis"]
        self.assertEqual(detail["executable"]["scope"], "bound_pool")
        for allocation in (detail["market_target"], detail["executable"]):
            self.assertEqual(
                (allocation["asof"], allocation["expires_at"]), (plan["asof"], plan["expires_at"])
            )
        self.assertEqual(detail["executable"]["eligible_domains"], 4)
        self.assertEqual(detail["market_target"]["eligible_domains"], 7)
        self.assertEqual({r["supplier_id"] for r in detail["market_target"]["accounts"]}, {1, 2, 3, 4})
        self.assertEqual({r["supplier_id"] for r in plan["enrollment_targets"]}, {1, 2, 3})
        self.assertNotIn("token_id", json.dumps(result))
        self.write_scope([self.rows[0], *self.rows[3:]])
        updated = self.compute()["plan"]
        self.assertGreater(next(r["share"] for r in updated["accounts"] if r["supplier_id"] == 1), 0)
        self.assertNotIn(1, [r["supplier_id"] for r in updated["enrollment_targets"]])

    def test_same_seller_alternative_never_creates_an_order(self):
        self.write_scope(self.rows)
        self.rows.append(dict(offer(1, "chat", self.now, price=1), listing_id=9999, channel_id=999))
        result = self.compute()
        plan = result["plan"]
        self.assertNotIn(9999, [r["listing_id"] for r in plan["accounts"] + plan["enrollment_targets"]])
        self.assertIn(201, [r["listing_id"] for r in plan["accounts"]])
        (alt,) = result["evidence"]["analysis"]["market_target"]["blocked_alternatives"]
        self.assertEqual((alt["listing_id"], alt["reason"]), (9999, "existing_merchant_binding"))

    def test_closed_unbound_and_corrupt_registry_have_distinct_results(self):
        self.assertEqual(self.compute()["evidence"]["analysis"]["executable"]["scope"], "full_public_search")
        path = self.write_scope(self.rows[-1:], effective=False)
        self.assertEqual(self.compute()["evidence"]["analysis"]["executable"]["scope"], "full_public_search")
        self.write_scope(self.rows[-1:])
        self.assertEqual(
            self.compute(False)["evidence"]["analysis"]["executable"]["scope"], "full_public_search"
        )
        path.write_text("broken")
        self.assertEqual(self.compute()["reason"], "binding_scope_unavailable")

    def test_partially_verified_initial_open_can_use_its_first_proven_merchant(self):
        self.write_scope(self.rows[-2:], effective=False, registered={6}, bootstrap_pending=True)
        result = self.compute(effective=False)
        plan = result["plan"]
        self.assertEqual(plan["allocation_scope"], "bound_pool")
        self.assertEqual([(r["supplier_id"], r["share"]) for r in plan["accounts"]], [(7, 1)])
        self.assertEqual({r["supplier_id"] for r in plan["binding_rechecks"]}, {6})
        self.assertEqual({r["supplier_id"] for r in plan["enrollment_targets"]}, {1, 2, 3, 4})
        self.assertEqual(self.compute(False)["plan"]["allocation_scope"], "full_public_search")
        self.assertEqual(self.compute(None)["plan"]["allocation_scope"], "full_public_search")
        self.write_scope(self.rows[-1:], effective=False, registered={7}, bootstrap_pending=True)
        self.assertEqual(self.compute()["plan"]["allocation_scope"], "full_public_search")

    def test_verified_preparation_must_have_an_exact_registered_token(self):
        path = self.write_scope(self.rows[-1:], effective=False, bootstrap_pending=True)
        doc = json.loads(path.read_bytes())
        del doc["accounts"][0]["token_id"]
        del doc["preparation"]["bindings"][0]["token_id"]
        path.write_text(json.dumps(doc))
        self.assertEqual(self.compute()["reason"], "binding_scope_unavailable")

    def test_no_tradeable_bound_capacity_does_not_offer_an_unprepared_lane_as_live(self):
        self.write_scope(self.rows[3:], failed={4, 5, 6, 7})
        result = self.compute()
        self.assertEqual((result["plan"], result["reason"]), (None, "no_tradeable_bound_capacity"))
        self.assertTrue(result["evidence"]["analysis"]["market_target"]["feasible"])
        self.assertEqual(result["evidence"]["analysis"]["executable"]["accounts"], [])

    def test_recovery_can_prepare_new_sellers_even_when_every_ideal_account_is_unavailable(self):
        self.write_scope(self.rows[:4], failed={1, 2, 3, 4})
        result = self.compute()
        self.assertIsNone(result["plan"])
        data = result["evidence"]["analysis"]
        self.assertEqual({r["supplier_id"] for r in data["market_target"]["accounts"]}, {1, 2, 3, 4})
        move = data["recovery"]
        self.assertEqual(move["asof"], self.now)
        self.assertEqual(move["expires_at"], result["evidence"]["expires_at"])
        self.assertEqual({r["supplier_id"] for r in move["enrollment_targets"]}, {5, 6, 7})
        self.assertEqual({r["supplier_id"] for r in move["binding_rechecks"]}, {1, 2, 3, 4})
        self.assertTrue(all("price_micros" in r for r in move["binding_rechecks"]))
        self.assertEqual(move["scope"], "bound_pool")
        # A fresh receipt for the original tuple returns it to the executable pool.
        self.write_scope(self.rows[:4], failed={2, 3, 4})
        recovered = self.compute()["plan"]
        self.assertEqual([(r["supplier_id"], r["share"]) for r in recovered["accounts"]], [(1, 1)])
        self.assertEqual({r["supplier_id"] for r in recovered["binding_rechecks"]}, {2, 3, 4})

    def test_retired_original_listings_can_recover_using_truly_new_merchants(self):
        self.write_scope(self.rows[:3])
        self.rows = self.rows[3:]
        result = self.compute()
        self.assertIsNone(result["plan"])
        recovery = result["evidence"]["analysis"]["recovery"]
        self.assertEqual({r["supplier_id"] for r in recovery["enrollment_targets"]}, {4, 5, 6, 7})
        self.assertEqual(recovery["binding_rechecks"], [])

    def test_recovery_receipt_can_feed_the_next_plan_while_gate_is_open(self):
        path = self.write_scope(self.rows[:5], failed={1, 2, 3, 4})
        receipt = json.loads(path.read_bytes())
        receipt.update(effective=None, gate_enabled=True, preparation_plan_id="39")
        path.write_text(json.dumps(receipt))
        result = self.compute(effective=None)
        self.assertEqual([(r["supplier_id"], r["share"]) for r in result["plan"]["accounts"]], [(5, 1)])
        receipt["gate_enabled"] = False
        path.write_text(json.dumps(receipt))
        self.assertEqual(self.compute(effective=None)["plan"]["allocation_scope"], "full_public_search")

    def test_chart_worker_tracks_open_intent_changes_without_a_catalog_revision(self):
        self.write_scope(self.rows[-1:])
        book = worker.Portfolio(worker.BOOK, self.root / "portfolio")
        entry = dict(model=MODEL, protocol="chat", display_name=MODEL, enabled=True, revision=1)
        for desired, scope in ((True, "bound_pool"), (False, "full_public_search")):
            entry["exposure"] = dict(desired=desired, effective=True, group_id=8, channel_id=12)
            self.assertTrue(book.apply_registry(dict(version=1, revision=1, models=[entry])))
            spec = book.models[0]
            with (
                patch.object(book.public, "collect", return_value=snapshot(self.rows, self.now)),
                patch.object(book.public, "catalog", return_value={}),
            ):
                self.assertEqual(book.cycle(spec)["market_status"], "fresh")
            path = book.root / "models" / spec["key"] / "solver.json"
            self.assertEqual(json.loads(path.read_bytes())["executable"]["scope"], scope)
