import copy
import gzip
import hashlib
import http.client
import json
import os
import secrets
import socket
import subprocess
import sys
import time
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from dispatch import native_pool
from dispatch import reconcile
from dispatch.observer import common, server
from dispatch.observer.native import Broker, surviving_target
from dispatch.observer.overview import Overview


class DashboardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)
        config = patch.dict(os.environ, {
            "WORKSPACE_CONFIG_PATH": str(self.state / "workspace-config/models.json"),
            "A6_EXPOSURE_STATE_DIR": str(self.state / "procurement-scopes"),
        })
        config.start()
        self.addCleanup(config.stop)
        self.now = reconcile.now_utc().replace(microsecond=0)
        self.end = self.now - timedelta(seconds=20)
        self.model = common.MODEL
        self.group_id = common.GROUP
        self.channel_id = common.CHANNEL
        self.scope = [
            {"supplier_id": 100 + i, "channel_id": 200 + i, "listing_id": 300 + i} for i in range(1, 8)
        ]
        pool = {"model": self.model, "protocol": "responses", "accounts": self.scope}
        self.members = native_pool.render(pool, {str(100 + i): f"fixture-{i}" for i in range(1, 8)}, 4, "")[
            "accounts"
        ]
        for i, member in enumerate(self.members, 1):
            member.update(
                id=i,
                status="active",
                group_ids=[self.group_id],
                schedulable=True,
                priority=50,
                credentials_status={"has_api_key": True},
                current_concurrency=int(i == 1),
            )
            member["credentials"].pop("api_key")
            member["notes"] = "secret-in-native-notes"
        self.group = dict(native_pool.group_payload(pool), id=self.group_id, status="active")
        self.inventory = native_pool.inspect_pool(pool, self.group, self.members, [])
        self.save("inventory.json", self.inventory)
        self.save("pilot-policy.json", {"model": self.model, "merchant_cap": 0.5})
        self.install(True)
        self.app = Overview(self.state, lambda: (self.channel, self.group, self.members))

    def stamp(self, seconds=0):
        return reconcile.stamp(self.now + timedelta(seconds=seconds))

    def save(self, name, obj):
        path = self.state / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(obj))

    def lines(self, name, rows):
        path = self.state / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))

    def install(self, feasible):
        rows = [
            dict(
                row,
                share=0.5 if i < 2 else 0,
                role="primary" if i < 2 else "standby",
                domain=str(row["supplier_id"]),
            )
            for i, row in enumerate(self.inventory["accounts"])
        ]
        failovers = {
            "101": {"domain": "101", "weights": {"102": 0.5, "103": 0.5}},
            "102": {"domain": "102", "weights": {"101": 0.5, "103": 0.5}},
        }
        plan = {
            "model": self.model,
            "protocol": "responses",
            "feasible": feasible,
            "accounts": rows if feasible else [],
            "failovers": failovers if feasible else {},
        }
        if feasible:
            plan["merchant_cap"] = 0.5
        else:
            plan["reason"] = "no_feasible_allocation"
        models = {self.model: plan}
        self.rev = reconcile.revision(models)
        self.policy = {
            "version": 1,
            "observed_at": self.stamp(-60),
            "expires_at": self.stamp(240),
            "revision": self.rev,
            "models": models,
        }
        self.save("policy.json", self.policy)
        self.health = {
            "version": 1,
            "policy_revision": self.rev,
            "models": {self.model: {"down": []}},
            "observed_at": self.stamp(-3),
            "expires_at": self.stamp(20),
        }
        self.save("health.json", self.health)
        marker = {k: self.policy[k] for k in ("revision", "observed_at", "expires_at")}
        marker.update(group_id=self.group_id, account_ids=list(range(1, len(rows) + 1)), feasible=feasible, members={})
        if feasible:
            marker.update(merchant_cap=0.5, failovers=failovers)
        self.channel = {
            "id": self.channel_id,
            "status": "active",
            "group_ids": [self.group_id],
            "billing_model_source": "upstream",
            "restrict_models": False,
            "features_config": {"a6_dispatch": {"version": 1, "models": {self.model: marker}}},
        }
        for i, member in enumerate(self.members):
            member["extra"]["a6_dispatch"] = {
                "model": self.model,
                "revision": self.rev,
                "share": rows[i]["share"] if feasible else 0,
                "role": rows[i]["role"] if feasible else "standby",
                "state": "selected" if feasible else "halted",
                "domain": rows[i]["domain"],
            }
            marker["members"][str(member["id"])] = {
                **self.scope[i],
                **{f: member["extra"]["a6_dispatch"][f] for f in ("share", "role", "state", "domain")},
            }

    def suppress(self, aid, seconds=50):
        self.members[aid - 1]["extra"]["a6_dispatch_health"] = {
            **self.scope[aid - 1], "model": self.model, "version": 1, "until": self.stamp(seconds),
        }

    def edge(self, i, seconds, kind="new"):
        return {
            **self.scope[i - 1],
            "account_id": i,
            "request_id": "secret-edge-" + str(i),
            "model": self.model,
            "ts": self.stamp(seconds),
            "route_kind": kind,
            "duration_ms": 100,
            "outcome": "success",
            "ttft_ms": i * 100,
            "stream": True,
            "prompt": "secret-in-prompt",
            "billing_join": {
                "count_attempt": True,
                "status": "verified",
                "actual_channel_id": 200 + i,
                "fallback_used": False,
                "settlement": "incremental",
                "quota_units": i * 100,
                "cost_usd": str(i / 5000),
                "route_evidence": "pin_no_pool",
                "native_account_id": i,
                "token_id": "secret-token",
            },
        }

    def receipt(self, edge):
        return {
            **{k: edge[k] for k in ("supplier_id", "channel_id", "listing_id", "account_id")},
            **edge["billing_join"],
            "created_at": edge["ts"],
            "native_id": edge["account_id"],
            "a6_request_sha256": "secret-a6-" + str(edge["account_id"]),
        }

    def traffic(self, edges, receipts):
        from collections import Counter

        self.lines("enriched.jsonl", edges)
        self.lines("native-receipts.jsonl", receipts)
        self.save(
            "telemetry.json",
            {
                "start": reconcile.stamp(self.end - timedelta(days=1)),
                "end": reconcile.stamp(self.end),
                "a6_data_through": int(self.end.timestamp()) - 60,
                "a6_settlement_delay_seconds": 60,
                "a6_settlement_pending": False,
                "edge_attempts": len(edges),
                "native_usage_rows": len(receipts),
                "provider_consumption_rows": len(receipts),
                "native_receipt_status": dict(Counter(r["status"] for r in receipts)),
                "native_customer_actual_cost_by_supplier": {"101": "0.9", "102": "0.5"},
                "provider_consumption_without_native": 0,
            },
        )

    def test_frozen_windows_billing_dedup_and_projection(self):
        edges = [self.edge(1, -30), self.edge(2, -120, "affinity"), self.edge(3, -7200)]
        # A request that began before the cutoff and finished inside the window is retained by the monitor.
        edges[0]["ts"] = self.stamp(-3622)
        edges[0]["duration_ms"] = 5000
        receipt = self.receipt(edges[0])
        receipt["created_at"] = self.stamp(-3617)
        duplicate = copy.deepcopy(edges[1])
        duplicate["billing_join"].update(count_attempt=False, status="duplicate_edge")
        receipts = [receipt, self.receipt(edges[1]), self.receipt(edges[2])]
        self.traffic(edges + [duplicate], receipts + [receipts[1]])
        result = self.app.overview(1)
        s = result["stats"]
        self.assertEqual((s["attempts"], s["completed"], s["new_attempts"], s["verified"]), (2, 2, 1, 2))
        self.assertEqual((s["receipts"], s["quota_units"], s["spend_usd"]), (2, 300, 0.0006))
        self.assertEqual((s["slots"], s["busy"], s["window_end"]), (28, 1, reconcile.stamp(self.end)))
        self.assertIsNone(s["native_customer_amount_usd"])
        self.assertEqual(self.app.overview(24)["stats"]["native_customer_amount_usd"], 1.4)
        self.assertEqual([r["supplier_id"] for r in result["requests"]], [102, 101])
        self.assertNotIn("secret-", json.dumps(result))

    def test_verified_completed_cost_and_token_denominator_use_same_attempts(self):
        complete = dict(self.edge(1, -40), output_tokens=11, input_tokens=22)
        absent_usage = self.edge(2, -42)
        failed = dict(self.edge(3, -44), outcome='upstream_error', output_tokens=999, input_tokens=999)
        unverified = self.edge(4,-46)
        unverified['billing_join']['status'] = 'a6_log_missing'
        edges = [complete, absent_usage, failed, unverified]
        self.traffic(edges, [self.receipt(e) for e in edges])
        data = self.app.overview(1)
        stats = data['stats']
        self.assertEqual((stats['verified_completed_count'],stats['verified_completed_spend_usd']), (2,0.0006))
        self.assertEqual((stats['verified_completed_metered_count'], stats['verified_completed_input_tokens'],
                          stats['verified_completed_output_tokens']), (1,22,11))
        self.assertAlmostEqual(stats['usd_per_verified_completed_request'], 0.0003)
        self.assertIsNone(next(r for r in data['merchants'] if r['supplier_id']==103)['usd_per_verified_completed_request'])

    def test_market_latency_and_cache_keep_disclosed_samples_only(self):
        from dispatch.observer.portfolio import listing, sample_signals
        row = {'model':'one', 'supplier_id':1, 'channel_id':2, 'listing_id':3, 'available':True}
        zero = listing(dict(row,p50_ttft_ms=0,cache_hit_state='zero',cache_index=None),'one')
        no_calls = listing(dict(row,p50_ttft_ms=80,cache_hit_state='no_calls',cache_index=1),'one')
        live = listing(dict(row,p50_ttft_ms=120,cache_hit_state='rate',cache_index=.8),'one')
        summary = sample_signals([zero,no_calls,live])
        self.assertEqual((summary['ttft_listings'],summary['median_p50_ttft_ms']), (2,100))
        self.assertEqual((summary['cache_listings'],summary['median_cache_index']), (2,.4))

    def test_market_policy_preserves_documented_tiers_and_private_domain_names(self):
        from dispatch.observer.portfolio import policy_view
        raw = json.loads((Path(native_pool.__file__).with_name('policy.json')).read_text())
        raw.update(model='market-test',protocol='chat',minimum_badge='bronze',tier_share_floors={'silver':0.25},
                   failure_domain_by_supplier={'101':'private-host','104':'private-host'})
        projected = policy_view(raw,{'model':'market-test','protocol':'chat'})
        self.assertEqual((projected['minimum_badge'],projected['tier_share_floors']), ('bronze',{'silver':.25}))
        self.assertNotIn('private-host',json.dumps(projected))

    def test_current_effective_allocation_obeys_verified_native_health(self):
        self.suppress(1)
        result = self.app.overview(6)
        r = result["routing"]
        self.assertEqual((r["state"], r["serving"], r["cap"], r["down"]), ("failover", True, 50, [101]))
        self.assertEqual(r["weights"]["101"], 50)
        self.assertEqual(r["effective_weights"]["101"], 0)
        self.assertEqual(r["effective_weights"]["103"], 50)
        self.assertEqual(r["failovers"]["101"], {"102": 50, "103": 50})
        self.assertEqual(result["merchants"][0]["priority"], 50)

    def test_only_native_commit_can_expire_or_stop_an_active_native_plan(self):
        self.channel["features_config"]["a6_dispatch"]["models"][self.model]["revision"] = "bad"
        r = self.app.overview(24)["routing"]
        self.assertEqual(r["state"], "native_mismatch")
        self.assertIsNone(r["effective_weights"])
        self.install(True)
        self.health["policy_revision"] = "other"
        self.save("health.json", self.health)
        r = self.app.overview(24)["routing"]
        self.assertEqual(r["state"], "serving")
        self.assertEqual(r["effective_weights"]["101"], 50)
        self.policy["expires_at"] = self.stamp(-10)
        self.save("policy.json", self.policy)
        self.assertEqual(self.app.overview(24)["routing"]["state"], "serving")
        (self.state / "policy.json").unlink()
        (self.state / "health.json").unlink()
        self.assertEqual(self.app.overview(24)["routing"]["state"], "serving")
        self.channel["features_config"]["a6_dispatch"]["models"][self.model]["expires_at"] = self.stamp(-10)
        self.assertEqual(self.app.overview(24)["routing"]["state"], "expired")

    def test_atomic_native_account_staging_uses_matching_previous_member(self):
        row = self.members[0]["extra"]
        row["a6_dispatch_previous"] = row["a6_dispatch"]
        row["a6_dispatch"] = dict(row["a6_dispatch"], revision="aaaaaaaaaaaaaaaa", share=0.4)
        route = self.app.overview(1)["routing"]
        self.assertEqual((route["revision"], route["effective_weights"]["101"]), (self.rev, 50))
        row["a6_dispatch_previous"] = dict(row["a6_dispatch_previous"], share=0.4)
        self.assertEqual(self.app.overview(1)["routing"]["state"], "native_mismatch")

    def test_corrupt_current_row_cannot_fall_back_to_previous_at_the_same_revision(self):
        extra = self.members[0]["extra"]
        extra["a6_dispatch_previous"] = dict(extra["a6_dispatch"])
        extra["a6_dispatch"] = dict(extra["a6_dispatch"], share=0.4)
        self.assertFalse(self.app.overview(1)["routing"]["serving"])

    def test_native_channel_down_domain_is_applied_without_a_local_health_file(self):
        (self.state / "health.json").unlink()
        self.channel["features_config"]["a6_dispatch"]["models"][self.model]["down"] = [101]
        route = self.app.overview(1)["routing"]
        self.assertEqual((route["state"], route["effective_weights"]["103"]), ("failover", 50))
        self.assertEqual(route["committed_plan"]["accounts"][0]["share"], 0.5)
        self.assertEqual(route["committed_plan"]["failovers"]["101"]["weights"], {"102": 0.5, "103": 0.5})
        self.assertNotIn("token", json.dumps(route["committed_plan"]))

    def test_planning_demand_and_quota_provenance_are_scoped_independently(self):
        allocation = {
            "revision": self.rev, "observed_at": self.policy["observed_at"], "expires_at": self.policy["expires_at"],
            "continuity_mode": "reduced_demand", "publication_basis": "highest_feasible_whole_demand_all_constraints",
            "requested_forecast_per_hour": 30, "usable_forecast_per_hour": 14,
            "demand_trials": [{"demand": 30, "feasible": False}, {"demand": 14, "feasible": True}],
        }
        proc = {"model": self.model, "owned_accounts": 7, "action": "selection_already_owned", "secret": "secret-root",
                "a6_budget": {"hard_units": 7000, "used_units": 1300, "remaining_units": 5700, "key": "secret-a6"},
                "native_quotas": {"state": "verified", "native_account_quota_usd": "2", "changes": 0,
                                  "accounts": {"101": {"account_id": 1, "concurrency": 4, "limit_usd": ".75",
                                                       "used_usd": ".01", "private": "secret-native"}}}}
        status = {"model": self.model, "group_id": self.group_id, "finished_at": self.stamp(-10), "allocation": allocation,
                  "stages": {"native_publication": {"ok": True}, "procurement": {"ok": True}}, "procurement": proc}
        self.save("status.json", status)
        result = self.app.overview(1)
        self.assertEqual((result["routing"]["requested_forecast_per_hour"], result["routing"]["usable_forecast_per_hour"]),
                         (30, 14))
        self.assertEqual(result["procurement"]["native_quotas"]["accounts"]["101"]["limit_usd"], 0.75)
        self.assertEqual(result["procurement"]["a6_budget"]["used_units"], 1300)
        self.assertNotIn("secret-", json.dumps(result))
        allocation["observed_at"] = self.stamp(-400)
        self.save("status.json", status)
        self.assertIsNone(self.app.overview(1)["routing"]["usable_forecast_per_hour"])

    def test_pending_native_member_becomes_visible_only_at_channel_commit(self):
        eighth = {"supplier_id": 108, "channel_id": 208, "listing_id": 308}
        member = copy.deepcopy(self.members[-1])
        member["id"] = 8
        member["name"] = "A6 S108"
        member["extra"]["a6_pool"].update(eighth)
        member["extra"]["a6_dispatch_pending"] = True
        self.members.append(member)
        self.assertEqual(len(self.app.overview(1)["merchants"]), 7)
        self.assertTrue(self.app.overview(1)["routing"]["serving"])
        self.scope.append(eighth)
        pool = {"model": self.model, "protocol": "responses", "accounts": self.scope}
        self.inventory = native_pool.inspect_pool(pool, self.group, self.members, [])
        self.install(True)
        result = self.app.overview(1)
        self.assertTrue(result["routing"]["serving"])
        self.assertEqual(result["stats"]["slots"], 32)
        self.assertEqual(len(result["merchants"]), 8)

    def test_route_decision_source_and_revision_do_not_expose_identity_secrets(self):
        old, new = self.edge(1, -120), self.edge(2, -90)
        new.update(source="sub2_native", plan_version=self.rev, upstream_attempted=True,
                   duration_ms=1200, input_tokens=100, cached_input_tokens=25, output_tokens=11,
                   cache_creation_input_tokens=5)
        self.traffic([old, new], [self.receipt(old), self.receipt(new)])
        result = self.app.overview(1)
        self.assertEqual(result["stats"]["native_attempts"], 1)
        self.assertEqual(result["stats"]["legacy_attempts"], 1)
        self.assertEqual((result["stats"]["cache_read_fraction"], result["stats"]["generated_tps"],
                          result["stats"]["cache_token_sample_count"], result["stats"]["upstream_attempts"]),
                         (0.25, 10, 1, 1))
        self.assertEqual([(r["source"], r["plan_version"]) for r in result["requests"]],
                         [("sub2_native", self.rev), ("legacy_edge", None)])
        self.assertNotIn("secret-", json.dumps(result))

    def test_explicit_stop_keeps_last_feasible_separate_and_checks_scope(self):
        before = self.rev
        old = {
            "model": self.model,
            "group_id": self.group_id,
            "stages": {"native_publication": {"ok": True}},
            "allocation": {
                "revision": before,
                "feasible": True,
                "weights": {"101": 0.5, "102": 0.5},
                "failovers": {"101": {"102": 0.5, "103": 0.5}, "102": {"101": 0.5, "103": 0.5}},
            },
        }
        self.install(False)
        stopped = dict(
            old, allocation={"revision": self.rev, "weights": {}, "failovers": {}, "feasible": False}
        )
        rows = [
            dict(old, finished_at=self.stamp(-120)),
            dict(old, finished_at=self.stamp(-90)),
            dict(stopped, finished_at=self.stamp(-40)),
        ]
        self.lines("logs/" + self.now.date().isoformat() + "/history.jsonl", rows)
        r = self.app.overview(24)
        self.assertEqual(
            (r["routing"]["state"], r["routing"]["serving"], r["routing"]["reason"]),
            ("halted", False, "no_feasible_allocation"),
        )
        self.assertEqual(set(r["routing"]["effective_weights"].values()), {0})
        self.assertEqual([h["feasible"] for h in r["history"]], [False, True])
        self.assertEqual(r["routing"]["last_feasible"]["weights"]["101"], 50)
        self.members[0]["group_ids"] = [self.group_id, 13]
        scoped = self.app.overview(24)
        self.assertIsNone(scoped["stats"]["slots"])
        self.assertIsNone(scoped["routing"]["effective_weights"])

    def test_missing_files_are_unknown_and_empty_successful_window_is_zero(self):
        r = self.app.overview(1)
        self.assertIsNone(r["stats"]["attempts"])
        self.assertIsNone(r["stats"]["spend_usd"])
        self.assertFalse(r["availability"]["edge"]["ok"])
        self.traffic([], [])
        r = self.app.overview(1)
        self.assertEqual((r["stats"]["attempts"], r["stats"]["spend_usd"]), (0, 0))
        self.assertIsNone(r["stats"]["p50_ttft_ms"])
        t = json.loads((self.state / "telemetry.json").read_text())
        t["native_usage_rows"] = None
        self.save("telemetry.json", t)
        self.assertIsNone(self.app.overview(1)["stats"]["spend_usd"])

    def test_pressure_projection_scopes_accounts_and_isolates_trial(self):
        report = {
            "channel_id": 1,
            "group_id": self.group_id,
            "native_verified_at": self.stamp(-30),
            "native": [{"account_id": i, "supplier_id": 100 + i, "concurrency": 4} for i in range(1, 8)],
            "native_configured_slots": 28,
            "downstream_user_concurrency": 2,
            "secret": "secret-raw",
            "pressure": {
                "kind": "isolated_native_synthetic",
                "asof": self.stamp(-30),
                "requests": 30,
                "clients": 30,
                "successes": 30,
                "elapsed_ms": 1250,
                "peak_inflight": 23,
                "peak_per_account": {"1": 4},
                "external_provider_calls": 0,
                "errors": 0,
                "queued_at_sample": 2,
                "account_cap": 4,
                "token": "secret-extra",
            },
        }
        self.save("capacity-report.json", report)
        r = self.app.overview(1)
        self.assertEqual(r["pressure"]["peak_inflight"], 23)
        self.assertEqual(r["stats"]["busy"], 1)
        self.assertNotIn("secret-", json.dumps(r))
        runtime = {"image": "local/test-native:fixture", "image_id": "sha256:" + "a" * 64}
        report["native_runtime"] = runtime
        report["pressure"].update(native_image=runtime["image"], native_image_id=runtime["image_id"],
                                  routing="signed_native_account_id")
        self.save("capacity-report.json", report)
        self.assertEqual(self.app.overview(1)["pressure"]["evidence_status"], "archived_v2_signed")
        report["pressure"].update(kind="isolated_native_direct", routing="native_weighted_direct")
        self.save("capacity-report.json", report)
        self.assertFalse(self.app.overview(1)["pressure"]["archival"])
        report["native_runtime"]["image_id"] = "sha256:" + "b" * 64
        self.save("capacity-report.json", report)
        self.assertEqual(self.app.overview(1)["pressure"]["evidence_status"], "image_mismatch")
        report["group_id"] = 13
        self.save("capacity-report.json", report)
        self.assertIsNone(self.app.overview(1)["pressure"])

    def test_partial_settlement_and_filtered_input_never_become_free_traffic(self):
        one, two = self.edge(1, -180), self.edge(2, -120)
        r1, r2 = self.receipt(one), self.receipt(two)
        r2.update(status="a6_settlement_unconfirmed", settlement="representative_only", cost_usd="58")
        self.traffic([one, two], [r1, r2])
        s = self.app.overview(1)["stats"]
        self.assertEqual((s["settled_receipts"], s["spend_usd"], s["spend_complete"]), (1, 0.0002, False))
        self.assertFalse(s["window_fully_settled"])
        two["account_id"] = 23
        self.traffic([one, two], [r2])
        view = self.app.overview(1)
        self.assertIsNone(view["stats"]["attempts"])
        self.assertIsNone(view["stats"]["spend_usd"])
        self.assertEqual([r["account_id"] for r in view["requests"]], [1])
        with (self.state / "enriched.jsonl").open("ab") as f:
            f.write(b'{"incomplete"')
        self.assertFalse(self.app.overview(1)["availability"]["edge"]["ok"])

    def test_budget_only_reports_scoped_hard_ceiling(self):
        self.save(
            "experiment-budget.json",
            {
                "total_hard_key_quotas_units": 7000,
                "per_key_units": 1000,
                "quota_per_usd": 10000,
                "max_allowed_new_key_quota_usd": 1.0,
                "automatic_paid_probe": False,
                "private": "secret-budget",
            },
        )
        v = self.app.overview(1)
        self.assertEqual(
            (v["budget"]["hard_total_usd"], v["budget"]["automatic_paid_probe"]), (0.7, False)
        )
        self.assertNotIn("secret-", json.dumps(v))

    def test_continuous_wallet_and_token_observations_have_distinct_scopes_and_freshness(self):
        self.save("experiment-budget.json", {"quota_per_usd": 10000, "total_hard_key_quotas_units": 120})
        key = dict(self.scope[0], account_id=1, token_id="secret-provider-token", unlimited_quota=True,
                   used_units=100, remaining_units=0, status=1, enabled=True, pinned=True, route_effective=True,
                   auto_accept=True, reason="ready", read_unavailable=False, verified_at=self.stamp(-7))
        ledger = dict(accounts={"101": key}, used_units=100, quota_per_usd=10000, wallet_units=25000,
                      global_balance_usd=2.5, wallet_read_unavailable=False, wallet_verified_at=self.stamp(-7),
                      observed_at=self.stamp(-7))
        proc = dict(profile="continuous", model=self.model, action="selection_already_owned", owned_accounts=1,
                    a6_budget=ledger, depleted_suppliers=[101])
        status = dict(model=self.model, group_id=self.group_id, finished_at=self.stamp(-5), interval_seconds=120,
                      stages={"procurement": {"ok": True}}, procurement=proc)
        self.save("status.json", status)
        self.save("price-watch.json", dict(profile="continuous",model=self.model, observed_at=self.stamp(-3),
                                          changed_at=self.stamp(-25), observed_pins=1, interval_seconds=15))
        data = self.app.overview(1)
        self.assertNotIn("hard_total_usd", data["budget"])
        self.assertEqual(data["budget"]["quota_per_usd"], 10000)
        meter = data["procurement"]["a6_budget"]
        self.assertEqual((meter["global_balance_usd"], meter["used_units"]), (2.5, 100))
        token = data["merchants"][0]["a6_quota"]
        self.assertEqual((token["remaining_units"], token["unlimited_quota"], token["auto_accept"]), (None, True, True))
        self.assertEqual(data["procurement"]["depleted_suppliers"], [])
        self.assertEqual(data["procurement"]["price_watch"]["status"], "ok")
        self.assertEqual(data["procurement"]["price_watch"]["interval_seconds"], 15)
        self.assertNotIn("secret-", json.dumps(data))
        key.update(read_unavailable=True, usage_read_unavailable=False, usage_verified_at=self.stamp(-5))
        self.save("status.json", status)
        split = self.app.overview(1)
        self.assertEqual(split["procurement"]["read_status"], "partial")
        self.assertEqual(split["merchants"][0]["a6_quota"]["used_units"], 100)
        self.assertIsNone(split["merchants"][0]["a6_quota"]["auto_accept"])
        key.pop("usage_verified_at")
        key.update(read_unavailable=False, usage_read_unavailable=False)
        ledger["wallet_verified_at"] = self.stamp(-1500)
        key["verified_at"] = self.stamp(-1500)
        self.save("status.json", status)
        older = self.app.overview(1)
        self.assertIsNone(older["procurement"]["a6_budget"]["global_balance_usd"])
        self.assertIsNone(older["merchants"][0]["a6_quota"]["used_units"])
        self.assertIsNone(older["merchants"][0]["a6_quota"]["auto_accept"])
        key["verified_at"] = self.stamp(-4)
        key["channel_id"] += 1
        self.save("status.json", status)
        self.assertIsNone(self.app.overview(1)["merchants"][0]["a6_quota"])
        status.update(profile="continuous", procurement=None)
        self.save("status.json", status)
        missing = self.app.overview(1)
        self.assertEqual(missing["budget"], {"profile":"continuous", "quota_per_usd":None})
        self.assertIsNone(missing["procurement"]["a6_budget"]["global_balance_usd"])

    def test_continuous_target_survives_two_failed_domains_and_reports_live_source(self):
        head = self.channel["features_config"]["a6_dispatch"]["models"][self.model]
        head.update(continuity_first=True, continuity_state="protected", normal_merchant_cap=.5,
                    requested_forecast_per_hour=30, usable_forecast_per_hour=30)
        for case in head["failovers"].values():
            case.update(merchant_cap=.5, usable_forecast_per_hour=30)
        for member in self.members:
            slot = head["members"][str(member["id"])]
            for row in (slot, member["extra"]["a6_dispatch"]):
                row["capacity_per_hour"] = 20 * member["id"]
                if member["id"] > 4:
                    row.update(state="draining", capacity_per_hour=0)
        self.members[2]["concurrency"] = 0
        head["expires_at"] = self.stamp(-10)
        self.suppress(1)
        self.suppress(2)
        out = self.app.overview(1)
        route = out["routing"]
        self.assertEqual((route["serving"], route["state"], route["target_basis"]), (True, "degraded", "standby_capacity"))
        self.assertAlmostEqual(route["effective_weights"]["103"], 100 * 3 / 7)
        self.assertEqual((route["effective_weights"]["107"], route["control_stale"]), (0, True))
        self.assertEqual(out["merchants"][2]["concurrency"], 0)
        self.assertTrue(out["stats"]["slots_unlimited"])
        self.assertIsNone(out["stats"]["slots"])
        self.members[1]["extra"].pop("a6_dispatch_health")
        self.members[0]["group_ids"] = []
        self.members[1]["credentials_status"] = {}
        self.assertEqual(self.app.overview(1)["routing"]["target_basis"], "standby_capacity")
        self.members.pop(0)
        self.assertEqual(self.app.overview(1)["routing"]["down"], [101, 102])
        self.members[0]["credentials_status"] = {"has_api_key": True}
        head["failovers"]["101"]["weights"] = {"999":1}
        self.assertEqual(self.app.overview(1)["routing"]["target_basis"], "surviving_primary")
        self.members[0]["schedulable"] = False
        self.members[1]["schedulable"] = False
        self.members[2]["schedulable"] = False
        self.assertEqual(self.app.overview(1)["routing"]["state"], "halted")

    def test_surviving_capacity_limits_redistribute_primary_overflow_to_standbys(self):
        selected = [
            dict(supplier_id=1,share=.8,capacity_per_hour=80),
            dict(supplier_id=2,share=.2,capacity_per_hour=20),
            dict(supplier_id=3,share=0,capacity_per_hour=30),
            dict(supplier_id=4,share=0,capacity_per_hour=70),
        ]
        vector, basis = surviving_target(selected, {"1"}, 100)
        self.assertEqual(basis, "capacity_redistribution")
        self.assertEqual(vector, {"2":20, "3":24, "4":56})

    def test_down_standby_does_not_claim_an_active_failover(self):
        self.suppress(7)
        r = self.app.overview(1)["routing"]
        self.assertEqual(r["state"], "serving")
        self.assertEqual((r["down"], r["weights"]), ([107], r["effective_weights"]))

    def test_known_multiple_failure_domains_report_no_dispatch(self):
        self.suppress(1)
        self.suppress(2)
        route = self.app.overview(1)["routing"]
        self.assertFalse(route["serving"])
        self.assertEqual(route["reason"], "multiple_failure_domains")
        self.assertIsNone(route["effective_weights"])

    def test_scope_mismatch_within_a_verified_edge_cannot_claim_a_paid_join(self):
        edge = self.edge(1, -80)
        edge["billing_join"]["native_account_id"] = 2
        self.traffic([edge], [])
        v = self.app.overview(1)
        self.assertEqual(v["stats"]["verified"], 0)
        self.assertEqual(v["requests"][0]["billing_status"], "native_account_mismatch")
        self.assertIsNone(v["requests"][0]["cost_usd"])

    def observer_client(self):
        token = secrets.token_urlsafe(32)
        token_file = self.state / "observer.token"
        token_file.write_text(token)
        with patch.dict(os.environ, {"WORKSPACE_OBSERVER_TOKEN_FILE": str(token_file)}):
            api = server.create_app(self.app)
        client = TestClient(api, base_url="http://127.0.0.1")
        self.addCleanup(client.close)
        return client, {"Authorization": "Bearer " + token}

    def test_read_only_routes_and_loopback_authorization(self):
        client, auth = self.observer_client()
        self.assertEqual(client.get("/healthz").json(), {"status": "ok"})
        for path in ("/", "/api/overview", "/api/model?model=x", "/api/models", "/api/insights",
                     "/api/colors", "/api/color-selections"):
            with self.subTest(anonymous=path):
                response = client.get(path)
                self.assertEqual((response.status_code, response.content), (401, b""))
                self.assertEqual(response.headers["cache-control"], "no-store")
        for headers, status in [
            ({"Authorization": "Bearer invalid"}, 401),
            ([("Authorization", auth["Authorization"])] * 2, 401),
            ({**auth, "Host": "untrusted.example"}, 403),
            ({**auth, "Content-Length": "1"}, 400),
        ]:
            with self.subTest(expected=status):
                self.assertEqual(client.get("/api/models", headers=headers).status_code, status)
        for method, route, code in [
            ("GET", "/", 404), ("GET", "/assets/test.css", 404), ("GET", "/openapi.json", 404),
            ("GET", "/api/overview?hours=6", 200), ("GET", "/api/insights?hours=6", 200),
            ("GET", "/api/models?hours=6", 200), ("GET", f"/api/model?model={self.model}&hours=6", 200),
            ("GET", "/api/colors", 200), ("GET", "/api/color-selections", 200),
            ("GET", "/api/model?model=unregistered", 404), ("GET", "/api/model?model=../private/keys", 400),
            ("GET", "/api/model?model=x&model=y", 400), ("GET", "/api/model", 400),
            ("GET", "/api/overview?hours=0", 400), ("GET", "/api/overview?hours=1&hours=6", 400),
            ("GET", "/api/insights?hours=25", 400), ("GET", "/api/colors?hours=1", 400),
            ("GET", "/api/color-selections?extra=1", 400), ("GET", "/server.py", 404),
            ("POST", "/api/overview", 405), ("HEAD", "/api/overview", 405), ("DELETE", "/", 405),
        ]:
            with self.subTest(method=method, route=route):
                res = client.request(method, route, headers=auth)
                self.assertEqual(res.status_code, code)
                self.assertNotIn(b"secret-", res.content)
                if route == "/api/insights?hours=6":
                    self.assertIn("market", res.json())
                if route.endswith("unregistered"):
                    self.assertEqual(res.json(), {"error": "unknown_model"})
        with patch.object(self.app, "model", side_effect=ValueError("secret-read-error")):
            failed = client.get(f"/api/model?model={self.model}", headers=auth)
        self.assertEqual((failed.status_code, failed.json()), (503, {"error": "observation_unavailable"}))
        for origin in ("https://example.com", "http://remote.example.test:9000", "http://user@127.0.0.1:9000"):
            with self.assertRaises(ValueError):
                Broker(origin, self.state / "reader.env")

    def test_uvicorn_module_serves_authenticated_catalog_on_loopback(self):
        from dispatch.observer.portfolio import model_key

        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        token = secrets.token_urlsafe(32)
        credential = self.state / "observer.key"
        credential.write_text(token)
        second = "CLI-Chat"
        self.save("pools.json", {"version": 1, "pools": [
            {"model": second, "protocol": "chat", "group_id": self.group_id + 2, "channel_id": self.channel_id + 2},
        ]})
        (self.state / "native-pools" / model_key(second)).mkdir(parents=True)
        logs = self.state / "uvicorn.log"
        with logs.open("wb") as log:
            process = subprocess.Popen(
                [sys.executable, "-m", "dispatch.observer.server", "--state", str(self.state), "--port", str(port),
                 "--workspace-config", str(self.state / "workspace-config" / "models.json"),
                 "--native-pools", str(self.state / "pools.json")],
                cwd=Path(native_pool.__file__).resolve().parents[1],
                env={**os.environ, "WORKSPACE_OBSERVER_TOKEN_FILE": str(credential)}, stdout=log, stderr=log,
            )
            try:
                deadline = time.monotonic() + 10
                while True:
                    with socket.socket() as probe:
                        if probe.connect_ex(("127.0.0.1", port)) == 0:
                            break
                    if process.poll() is not None or time.monotonic() >= deadline:
                        self.fail("observer did not start on loopback")
                    time.sleep(.05)
                for path, headers, expected in [
                    ("/healthz", {}, 200),
                    ("/api/models", {}, 401),
                    ("/api/models", {"Authorization": "Bearer " + token}, 200),
                ]:
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                    try:
                        conn.request("GET", path, headers=headers)
                        response = conn.getresponse()
                        self.assertEqual(response.status, expected)
                        body = response.read()
                        if path == "/api/models" and expected == 200:
                            self.assertEqual({m["model"] for m in json.loads(body)["models"]}, {self.model, second})
                    finally:
                        conn.close()
            finally:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        self.assertNotIn(token, logs.read_text())

    def test_cached_continuous_route_remains_valid_until_verified_native_target_expires(self):
        marker = self.channel["features_config"]["a6_dispatch"]["models"][self.model]
        marker.update(continuity_first=True, continuity_state="protected", merchant_cap=1.0,
                      normal_merchant_cap=0.5, usable_forecast_per_hour=10, requested_forecast_per_hour=10,
                      expires_at=self.stamp(-15))
        for case in marker["failovers"].values():
            case.update(merchant_cap=.5, usable_forecast_per_hour=10)
        for member in self.members:
            marker["members"][str(member["id"])]["capacity_per_hour"] = 10
            member["extra"]["a6_dispatch"]["capacity_per_hour"] = 10
        client, auth = self.observer_client()
        view = client.get("/api/overview", headers=auth).json()
        self.assertTrue(view["routing"]["serving"])
        self.assertTrue(view["routing"]["control_stale"])
        self.assertEqual(view["routing"]["effective_weights"]["101"], 50)
        self.assertTrue(client.get("/api/overview", headers=auth).json()["routing"]["serving"])

    def test_model_portfolio_exact_scope_stale_market_and_distinct_actuals(self):
        watch = "market-test"
        def entry(model, mode):
            return {"model": model, "display_name": model, "aliases": [], "protocol": "responses",
                    "mode": mode, "group_id": self.group_id if mode == "active" else None,
                    "channel_id": self.channel_id if mode == "active" else None, "interval_seconds": 300,
                    "key": hashlib.sha256(model.encode()).hexdigest()[:24]}
        active, other = entry(self.model, "active"), entry(watch, "watch_only")
        self.save('workspace-config/models.json', {'version':1,'revision':2,'models':[
            {**x,'revision':2,'vendor':'other','enabled':True} for x in (active,other)]})
        self.save("portfolio/index.json", {"version": 1, "updated_at": self.stamp(), "models": [active, other]})
        base = f"portfolio/models/{other['key']}"
        row = {"model": watch, "supplier_id": 101, "channel_id": 201, "listing_id": 301, "available": True,
               "pricing_currency": "USD", "pricing_unit": "per_1m_tokens", "charge_type": "per_token",
               "price_micros": {"input_price_micros": 250000, "output_price_micros": 900000},
               "p50_ttft_ms": 350, "success_rate_24h": 0.99, "cache_index": 0.25, "token": "secret-x"}
        doc = {"version": 1, **other, "market_status": "fresh", "observed_at": self.stamp(-910),
               "expires_at": self.stamp(-10), "last_attempt_at": self.stamp(-10),
               "market": {"scope": "full_public_search", "asof": int(self.now.timestamp())-910,
                          "exact_listings": 1, "suppliers": 1, "listings": [row]},
               "analysis": {"feasible": False, "eligible": 0}, "procurement": {"state": "watch_only"}}
        self.save(f"{base}/current.json", doc)
        actual = self.edge(1, -60)
        self.traffic([actual], [self.receipt(actual)])
        portfolio = self.app.models(6)
        by_model = {m['model']:m for m in portfolio['models']}
        self.assertEqual(by_model[self.model]['dispatched'], 1)
        market = by_model[watch]
        self.assertEqual((market['market_status'], market['native_status'], market['usage_status']),
                         ('stale', 'not_onboarded', 'not_onboarded'))
        self.assertIsNone(market['settled_amount_usd'])
        self.assertEqual((market['market_signals']['lowest_input_usd_per_million'],
                          market['market_signals']['ttft_listings']), (0.25, 1))
        detail = self.app.model(watch, 6)
        self.assertIsNone(detail['overview'])
        self.assertIsNone(detail['insights'])
        self.assertEqual(detail['market']['market']['listings'][0]['model'], watch)
        self.assertNotIn('secret-', json.dumps(detail))
        self.assertEqual(portfolio['global']['native_pools'], 1)
        self.assertNotIn('budget', market)
        doc.update(market_status='stale',observed_at=self.stamp(-180),expires_at=self.stamp(180),last_attempt_at=self.stamp(-2))
        self.save(f"{base}/current.json",doc)
        retained = next(r for r in self.app.models(6)['models'] if r['model']==watch)
        self.assertEqual((retained['market_status'],retained['data_freshness'],retained['latest_collection']),('fresh','fresh','failed'))
        self.assertEqual((retained['market_expires_at'],retained['market_last_attempt_at']),(doc['expires_at'],doc['last_attempt_at']))
        doc['analysis']['accounts'] = 'bad-diagnostic'
        self.save(f"{base}/current.json", doc)
        damaged = self.app.model(watch,6)
        self.assertEqual(damaged['market']['market']['exact_listings'],1)
        self.assertIsNone(damaged['market']['analysis'])
        self.assertEqual(damaged['sources']['analysis']['status'],'invalid')
        doc['market']['listings'][0]['model'] = self.model
        self.save(f"{base}/current.json", doc)
        self.assertIsNone(self.app.model(watch, 6)['market'])
        self.assertEqual(self.app.model(self.model, 6)['overview']['stats']['attempts'], 1)
        other['key'] = '../private'
        self.save('portfolio/index.json', {'version':1, 'models':[active,other]})
        self.assertIn(watch, [m['model'] for m in self.app.models(6)['models']])
        self.assertIsNone(self.app.model(watch,6)['market'])

    def test_model_scoped_measurements_across_protocols_and_catalog_revisions(self):
        names = {"DeepSeek-V4-Flash-0731": ("chat", 12, 17), "Claude-X": ("messages", 13, 18)}
        registry = []
        for model, (protocol, gid, cid) in names.items():
            digest = hashlib.sha256(model.encode()).hexdigest()
            directory = f"models/{digest[:24]}"
            row = dict(model=model, display_name=model, protocol=protocol, revision=1,
                       vendor="other", enabled=True, interval_seconds=30, ttl_seconds=120)
            registry.append(row)
            binding = dict(model=model, protocol=protocol, group_id=gid, policy_channel_id=cid)
            inv = [{**self.scope[0], "account_id": gid, "model": model}]
            self.save(f"procurement-scopes/{digest}.json", dict(version=1, **binding,
                      native_protocol=native_pool.NATIVE_PROTOCOL[protocol], accounts=inv,
                      channel_id=cid, effective=True, applied_plan_id=7, verified_at=self.stamp(-5)))
            (self.state / "procurement-scopes" / f"{digest}.json").chmod(0o600)
            self.save(f"{directory}/inventory.json", dict(version=1, **binding, accounts=inv))
            edge = {**self.edge(1, -60), **binding, "account_id": gid, "source": "sub2_native"}
            edge["billing_join"]["native_account_id"] = gid
            receipt = {**self.receipt(edge), **binding, "cost_usd": str(gid)}
            self.lines(f"{directory}/enriched.jsonl", [edge])
            self.lines(f"{directory}/native-receipts.jsonl", [receipt])
            self.save(f"{directory}/telemetry.json", dict(**binding, start=self.stamp(-3600), end=self.stamp(-5),
                      native_dispatch_available=True, edge_attempts=1, native_usage_rows=1,
                      provider_consumption_rows=1, native_receipt_status={"verified": 1}))
        self.save("workspace-config/models.json", {"version": 1, "revision": 1, "models": registry})
        docs = self.app.models(1)
        self.assertEqual({r["model"] for r in docs["models"]}, set(names))
        self.assertEqual(docs["global"]["native_pools"], 2)
        for model, (proto, gid, cid) in names.items():
            observed = self.app.model(model, 1)
            self.assertEqual((observed["protocol"], observed["group_id"], observed["channel_id"]), (proto, gid, cid))
            self.assertEqual((observed["dispatched"], observed["settled_amount_usd"]), (1, float(gid)))
            self.assertIsNone(observed["overview"]["routing"]["weights"])
            self.assertNotIn("mode", observed)
        model = "DeepSeek-V4-Flash-0731"
        directory = "models/" + hashlib.sha256(model.encode()).hexdigest()[:24]
        report = json.loads((self.state / directory / "telemetry.json").read_text())
        self.save(f"{directory}/telemetry.json", {**report, "end": self.stamp(-180)})
        stale = self.app.model(model, 1)
        self.assertEqual(stale["usage_status"], "stale")
        self.assertIsNone(stale["settled_amount_usd"])
        self.save(f"{directory}/telemetry.json", {**report, "protocol": "messages"})
        wrong = self.app.model(model, 1)
        self.assertIsNone(wrong["dispatched"])
        self.assertIsNone(wrong["settled_amount_usd"])
        self.assertEqual(self.app.model("Claude-X", 1)["settled_amount_usd"], 13)

    def test_replaced_listing_receipts_remain_in_their_model_window_and_original_account(self):
        current = self.edge(1, -60)
        retired = {**self.edge(1, -120), "account_id": 81, "listing_id": 42, "channel_id": 77,
                   "request_id": "past-account"}
        retired["billing_join"].update(native_account_id=81, actual_channel_id=77, cost_usd=".12")
        inventory = {**self.inventory, "accounts": [*self.inventory["accounts"],
                     {"account_id": 81, "supplier_id": 101, "channel_id": 77, "listing_id": 42}]}
        self.save("inventory.json", inventory)
        self.traffic([current, retired], [self.receipt(current), self.receipt(retired)])
        view = self.app.overview(1)
        self.assertTrue(view["routing"]["serving"])
        self.assertEqual((view["stats"]["attempts"], view["stats"]["spend_usd"]), (2, .1202))
        merchant = next(r for r in view["merchants"] if r["account_id"] == 1)
        self.assertEqual((merchant["attempts"], merchant["spend_usd"]), (1, .0002))
        self.assertEqual({r["listing_id"] for r in view["requests"]}, {42, 301})

    def test_same_catalog_revision_tracks_checked_binding_and_rejects_older_readback(self):
        model = "Checked.Chat"
        row = dict(model=model, protocol="chat", enabled=True, vendor="other", revision=1)
        name = "workspace-config/models.json"
        def publish(exposure):
            self.save(name, {"version": 1, "revision": 1, "models": [{**row, "exposure": exposure}]})
        off = dict(version=1, desired=False, effective=False, checked_at=self.stamp(-90), status="off")
        publish(off)
        self.assertIsNone(self.app.model(model, 1)["group_id"])
        opened = dict(version=2, desired=True, effective=True, group_id=3, channel_id=4,
                      checked_at=self.stamp(-20), status="effective", credentials="secret-exposure")
        publish(opened)
        result = self.app.model(model, 1)
        self.assertEqual((result["group_id"], result["channel_id"]), (3, 4))
        self.assertTrue(result["exposure"]["effective"])
        self.assertNotIn("secret-", json.dumps(result))
        publish(off)
        result = self.app.model(model, 1)
        self.assertEqual(result["group_id"], 3)
        self.assertEqual(result["sources"]["registry"]["status"], "cached_conflict")

    def test_typed_native_readback_for_chat_and_messages_and_closed_groups(self):
        for proto in ("chat", "messages"):
            with self.subTest(protocol=proto):
                model, gid, cid = "Native." + proto, 8, 9
                pool = common.NativePool(model, proto, gid, cid)
                def renamed(doc):
                    return json.loads(json.dumps(doc).replace(self.model, model))
                group, channel, members = map(renamed, (self.group, self.channel, self.members))
                platform, base, profile = native_pool.protocol_profile(proto)
                group.update(id=gid, platform=platform, description=native_pool.MANAGED_GROUP)
                channel.update(id=cid, group_ids=[gid])
                config = channel["features_config"]["a6_dispatch"]
                marker = config["models"][model]
                tag = native_pool.NATIVE_PROTOCOL[proto]
                config["protocol"] = tag
                marker.update(protocol=tag, enabled=True, group_id=gid)
                for member in members:
                    member.update(group_ids=[gid], platform=platform)
                    member["credentials"]["base_url"] = base
                    member["extra"].update(profile)
                    member["extra"]["a6_pool"]["protocol"] = tag
                from dispatch.broker.read_broker import projection
                from dispatch.broker.scope import Pool

                authorized = Pool(model, proto, gid, cid, {i: {**b, "model": model, "account_id": i}
                                  for i, b in enumerate(self.scope, 1)}, self.stamp(-5), self.rev, True)
                def read_from_broker():
                    page = dict(total=len(members), items=members, page=1, page_size=100)
                    return (
                        projection(f"channels/{cid}", channel, authorized, None, ""),
                        projection(f"groups/{gid}", group, authorized, None, ""),
                        projection("accounts", page, authorized, (1, 100), "")["items"],
                    )
                app = Overview(self.state / proto, read_from_broker, pool)
                active = app.overview(1)
                self.assertEqual(active["routing"]["weights"]["101"], 50)
                self.assertTrue(active["routing"]["serving"])
                marker["protocol"] = "bogus"
                self.assertIsNone(app.overview(1)["routing"]["weights"])
                marker.update(protocol=tag, enabled=False, feasible=False, members={}, account_ids=[], failovers={},
                              observed_at=self.stamp(-5), expires_at=self.stamp(-5))
                closed = app.overview(1)
                self.assertEqual((closed["routing"]["state"], closed["routing"]["reason"]), ("halted", "exposure_closed"))
                self.assertFalse(closed["routing"]["serving"])

    def test_insights_reads_scoped_compressed_quotes_with_market_windows_and_native_bindings(self):
        asof = int(self.now.timestamp()) - 60
        cells = [{"t": asof - (6 - index) * 7200, "k": 9, "s": 10} for index in range(6)]
        offer = {**self.scope[0], "model_name": self.model, "test_endpoint": "responses",
                 "pricing_currency": "USD", "pricing_unit": "per_1m_tokens", "charge_type": "per_token",
                 "listing_availability": 1, "input_price_micros": 875000, "cache_hit_state": "rate",
                 "cache_hit_rate_24h": 2500, "b24": cells, "private_note": "secret-snapshot"}
        unbound = {**offer, "supplier_id": 28, "channel_id": 32, "listing_id": 45}
        path = self.state / "market.json.gz"
        snapshot = dict(schema=1, model=self.model, scope="full_public_search", asof=asof, asof_end=asof + 1,
                        public_search_total=2, exact_listings=2, items=[offer, unbound])
        path.write_bytes(gzip.compress(json.dumps(snapshot).encode()))
        client, auth = self.observer_client()
        response = client.get("/api/insights?hours=1", headers=auth)
        self.assertEqual(response.status_code, 200)
        market = response.json()["market"]
        self.assertTrue(market["is_decision_source"])
        self.assertEqual((market["exact_listings"], market["supplier_count"]), (2, 2))
        bound, quote = market["listings"]
        self.assertEqual((bound["account_id"], quote["account_id"]), (1, None))
        self.assertEqual((bound["prices"]["input"], bound["cache_constraint_index"]), (.875, .25))
        self.assertEqual([(w["k"], w["n"]) for w in bound["windows"]], [(18, 20)] * 3)
        self.assertNotIn("secret-", response.text)
        path.write_bytes(gzip.compress(json.dumps({**snapshot, "items": [offer, {**unbound, "model_name": "other"}]}).encode()))
        invalid = self.app.insights(1)["market"]
        self.assertEqual((invalid["status"], invalid["listings"]), ("invalid", []))

    def test_market_allocation_sources_and_expiry_follow_worker_snapshot(self):
        model = "Market.Only"
        name = "workspace-config/models.json"
        entry = dict(model=model, protocol="messages", interval_seconds=30, ttl_seconds=120,
                     enabled=True, vendor="other", revision=1)
        self.save(name, {"version": 1, "revision": 1, "models": [entry]})
        key = hashlib.sha256(model.encode()).hexdigest()[:24]
        path = f"portfolio/models/{key}/current.json"
        listing = {**self.scope[0], "model": model, "protocol": "messages", "share": 1, "role": "primary"}
        plan = dict(model=model, protocol="messages", scope="full_public_search", feasible=True,
                    accounts=[listing], failovers={}, continuity_state="degraded",
                    continuity_reasons=["unmeasured_capacity"], workload={"model": model, "source": "configured_request_prior",
                    "forecast_attempts_per_hour": 30}, telemetry={"source": "public_market",
                    "sample_requests": 0, "meter_only_requests": 0, "secret": "secret-unused"})
        snapshot = dict(version=1, **entry, observed_at=self.stamp(-90), expires_at=self.stamp(30),
                        watch_enabled=True, schedule_status="scheduled", registry_revision=1, market_status="fresh",
                        market={"listings": [listing], "asof": self.stamp(-90), "scope": "full_public_search", "exact_listings": 1},
                        analysis=plan, procurement={"kind": "allocation", "state": "ready", "candidate_basis": "portfolio_allocation",
                        "candidates": [listing]})
        self.save(path, snapshot)
        record = self.app.model(model, 1)["market"]
        self.assertEqual(record["analysis"]["scope"], "full_public_search")
        self.assertEqual(record["analysis"]["continuity_state"], "degraded")
        self.assertEqual(record["analysis"]["workload"]["forecast_attempts_per_hour"], 30)
        self.assertEqual(record["analysis"]["telemetry"]["sample_requests"], 0)
        self.assertEqual(record["procurement"]["candidates"][0]["share"], 1)
        self.assertNotIn("secret-", json.dumps(record))
        from dispatch.observer.portfolio import color_selections
        self.assertEqual(color_selections(self.app)["models"][0]["primary_supplier_ids"], [101])
        self.save(path, {**snapshot, "expires_at": self.stamp(-1)})
        aged = self.app.model(model, 1)
        self.assertEqual(aged["sources"]["analysis"]["status"], "stale")
        self.assertIsNone(aged["market"]["procurement"])

    def test_native_meter_only_rows_count_traffic_without_implying_failed_completions(self):
        event = self.edge(1, -100)
        meter = self.edge(2, -75)
        meter.update(source="sub2api_usage", outcome="unknown", duration_ms=None, route_kind=None, input_tokens=30)
        self.traffic([event, meter], [self.receipt(event), self.receipt(meter)])
        result = self.app.model(self.model, 1)
        self.assertEqual(result["dispatched"], 2)
        self.assertEqual(result["success_rate"], 1.0)
        stats = result["overview"]["stats"]
        self.assertEqual((stats["meter_only_requests"], stats["outcome_samples"]), (1, 1))
        self.assertEqual(result["verified_receipts"], 2)
        self.traffic([meter], [self.receipt(meter)])
        without_outcomes = self.app.model(self.model, 1)
        self.assertIsNone(without_outcomes["completed"])
        self.assertIsNone(without_outcomes["success_rate"])
        self.assertEqual(without_outcomes["settled_amount_usd"], .0004)

    def test_empty_failed_dispatch_read_is_unknown_and_fresh_install_has_no_default_model(self):
        self.traffic([], [])
        report = json.loads((self.state / "telemetry.json").read_text())
        source = dict(native_dispatch=False, native_usage=False, a6_billing=False)
        self.save("telemetry.json", dict(report, sources=source, native_dispatch_available=False,
                  native_usage_rows=None, provider_consumption_rows=None))
        observed = self.app.model(self.model, 1)
        self.assertIsNone(observed["dispatched"])
        self.assertIsNone(observed["settled_amount_usd"])
        (self.state / "inventory.json").unlink()
        with patch.dict(os.environ, {"A6_ACTIVE_MODEL": ""}):
            self.assertEqual(self.app.models(1)["models"], [])

    def test_new_primary_ledger_preserves_legacy_controller_measurements(self):
        self.save("experiment-budget.json", {"quota_per_usd": 10, "total_hard_key_quotas_units": 345})
        directory = self.state / "models" / hashlib.sha256(self.model.encode()).hexdigest()[:24]
        directory.mkdir(parents=True)
        (directory / "inventory.json").write_text(json.dumps(self.inventory))
        item = self.app.model(self.model, 1)
        self.assertEqual(item["overview"]["budget"]["hard_total_usd"], 34.5)

    def test_old_analysis_budget_is_absent_and_new_allocations_use_exact_candidate_shares(self):
        from dispatch.observer.portfolio import buying_plan, listing
        row = listing(dict(model="m", supplier_id=2, channel_id=3, listing_id=4, share=0.6, role="primary"), "m")
        legacy = dict(kind="analysis_only", state="awaiting_model_budget", authorized_usd=0,
                      candidate_basis="qualified_quotes_only", candidates=[row])
        self.assertIsNone(buying_plan(legacy, [row]))
        candidate = dict(supplier_id=2, channel_id=3, listing_id=4, share=.4, role="primary")
        second = {**row, "supplier_id": 8, "channel_id": 9, "listing_id": 10}
        solved = dict(kind="allocation", state="ready", candidate_basis="portfolio_allocation",
                      candidates=[candidate, {**second, "share": .6}])
        actual = buying_plan(solved, [row, second])
        self.assertEqual(actual["state"], "ready")
        self.assertEqual(actual["candidates"][0]["share"], .4)
        self.assertNotIn("authorized_usd", actual)
        self.assertIsNone(buying_plan({**solved, "candidates": [{**candidate, "listing_id": 99}]}, [row]))

    def test_independently_bound_native_model_uses_only_its_group_policy_and_ledger(self):
        name = 'example-second-model'
        root = self.state / 'second'
        root.mkdir()
        pool = common.NativePool(name, 'responses', 8, 9)
        # Recreate the same fixture for an independent canonical group, channel and revision.
        def rename(doc):
            return json.loads(json.dumps(doc).replace(self.model, name))
        group, channel, members = map(rename, (self.group,self.channel,self.members))
        group['id'], channel['id'], channel['group_ids'] = 8,9,[8]
        model_plan = rename(self.policy['models'])
        rev = reconcile.revision(model_plan)
        marker = channel['features_config']['a6_dispatch']['models'][name]
        marker['group_id'], marker['revision'] = 8,rev
        for item in members:
            item['group_ids'], item['extra']['a6_dispatch']['revision'] = [8],rev
        inv = rename(self.inventory)
        inv['group_id'], inv['policy_channel_id'] = 8,9
        (root/'inventory.json').write_text(json.dumps(inv))
        secondary = Overview(root, lambda:(channel,group,members),pool)
        self.save('workspace-config/colors.json',{'version':1,'revision':4,'neutral':'#6b7280','vendors':[],
                  'merchants':[{'supplier_id':101,'color':'#456789','selected':True}]})
        app = Overview(self.state,self.app.read_native,additional_pools=[secondary])
        data = app.model(name,1)
        self.assertEqual((data['native_status'],data['group_id'],data['channel_id']), ('serving',8,9))
        self.assertEqual(data['overview']['routing']['committed_plan']['model'], name)
        self.assertEqual(data['overview']['merchants'][0]['color'],'#456789')
        self.assertIsNone(data['settled_amount_usd'])
        (root/'telemetry.json').write_text(json.dumps({'model':self.model,'group_id':self.group_id,'start':self.stamp(-3600),'end':self.stamp(-10)}))
        self.assertEqual(app.model(name,1)['overview']['availability']['telemetry']['status'], 'unavailable')

    def test_projected_workspace_hot_reload_pause_ack_colors_and_rejected_downgrade(self):
        watch = 'registered-watch'
        main = {'model':self.model,'display_name':'Fixture pool','protocol':'responses','mode':'active','group_id':self.group_id,'channel_id':1,
                'enabled': True,'revision':1,'vendor':'openai','aliases':[]}
        row = dict(main,model=watch,display_name='Watch label',protocol='chat',mode='watch_only',group_id=None,
                   channel_id=None,enabled=True,vendor='anthropic',aliases=['watch-alias'])
        file = 'workspace-config/models.json'
        folder = self.state/'workspace-config'
        app = Overview(self.state,self.app.read_native,workspace=folder)
        def publish(revision, rows, archived=None):
            reconcile.atomic_json(self.state/file, {'version':1,'revision':revision,'models':rows,'archived_models':archived or []})
        folder.mkdir()
        publish(4,[main,row])
        self.save('workspace-config/colors.json',{'version':1,'revision':7,'neutral':'#6b7280',
                  'vendors':[{'key':'openai','color':'#137a69','label':'OpenAI'},{'key':'anthropic','color':'#ab5f32','label':'Anthropic'}],
                  'merchants':[{'supplier_id':101,'color':'#1b6c73','selected':True},{'supplier_id':102,'color':'#7c5292','selected':False}]})
        docs = app.models(1)
        self.assertEqual(docs['sources']['registry']['revision'],4)
        self.assertEqual(next(r for r in docs['models'] if r['model']==watch)['vendor'],'anthropic')
        self.assertEqual([r['supplier_id'] for r in docs['global']['colors']['merchants']],[101])
        self.assertNotIn('#7c5292',json.dumps(docs))
        self.assertEqual(app.catalog.colors()['merchants'][1]['color'],'#7c5292')
        self.assertEqual(app.overview(1)['merchants'][0]['selection_state'],'selected')
        self.assertEqual(app.overview(1)['merchants'][0]['color'],'#1b6c73')
        self.assertEqual(app.overview(1)['merchants'][1]['color'],'#6b7280')
        publish(5,[main,dict(row,revision=2,enabled=False)])
        pending = app.model(watch,1)
        self.assertFalse(pending['desired_enabled'])
        self.assertEqual(pending['configuration_status'],'disable_pending')
        key = hashlib.sha256(watch.encode()).hexdigest()[:24]
        current = dict(row,version=1,key=key,market_status='pending',market=None,analysis=None,
                       registry_revision=5,watch_enabled=False,schedule_status='paused')
        self.save(f'portfolio/models/{key}/current.json',current)
        self.assertEqual(app.model(watch,1)['configuration_status'],'applied')
        publish(6,[main], [dict(row,enabled=False,revision=3,archived_at=self.stamp())])
        self.assertTrue(app.model(watch,1)['archived'])
        self.assertEqual([r['model'] for r in app.models(1)['archived_models']],[watch])
        publish(4,[main,row])
        self.assertTrue(app.model(watch,1)['archived'])
        self.assertEqual(app.models(1)['sources']['registry']['status'],'cached_conflict')
        (self.state/file).unlink()
        self.assertTrue(app.model(watch,1)['archived'])
        self.assertEqual(app.models(1)['sources']['registry']['status'],'cached_missing')

    def test_color_selections_use_bound_positive_primary_and_approved_reserve(self):
        from dispatch.observer.portfolio import color_selections
        doc = color_selections(self.app)
        row = next(r for r in doc['models'] if r['model']==self.model)
        self.assertEqual((row['status'],row['primary_supplier_ids'],row['reserve_supplier_ids']),('verified',[101,102],[103]))
        self.assertEqual(row['supplier_ids'],[101,102,103])
        self.install(False)
        row = color_selections(self.app)['models'][0]
        self.assertEqual((row['status'],row['supplier_ids']), ('verified',[]))

    def test_market_color_selection_requires_bound_feasible_fresh_rows_and_honors_pause(self):
        from dispatch.observer.portfolio import color_selections, model_key
        name='sample-watch'
        main={'model':self.model,'protocol':'responses','mode':'active','group_id':self.group_id,'channel_id':self.channel_id,'revision':1,'enabled':True,'vendor':'openai'}
        watch=dict(main,model=name,mode='watch_only',group_id=None,channel_id=None)
        registry={'version':1,'revision':2,'models':[main,watch]}
        self.save('workspace-config/models.json',registry)
        folder='portfolio/models/'+model_key(name)
        listings=[{'model':name,'supplier_id':n,'channel_id':n+10,'listing_id':n+20,'role':'primary' if n==501 else 'standby',
                   'share':1 if n==501 else 0,'available':True} for n in (501,502)]
        market={'version':1,**watch,'market_status':'fresh','watch_enabled':True,'schedule_status':'scheduled','registry_revision':2,
                'observed_at':self.stamp(-120),'expires_at':self.stamp(150),
                'market':{'scope':'full_public_search','listings':listings,'asof':int(self.now.timestamp())-120,'exact_listings':2},
                'analysis':{'model':name,'scope':'public_market_hypothesis','feasible':True,'accounts':list(listings),
                            'failovers':{'501':{'domain':'501','weights':{'502':1}}}}}
        f=folder+'/current.json'
        def selection():
            return next(r for r in color_selections(self.app)['models'] if r['model']==name)
        self.save(f,market)
        self.assertEqual(selection()['supplier_ids'],[501,502])
        self.save(f,{**market,'watch_enabled':False,'schedule_status':'paused','registry_revision':0})
        self.assertEqual(selection()['status'],'unavailable')
        market['analysis']['accounts'][1]=dict(listings[1],listing_id=999)
        self.save(f,market)
        self.assertEqual((selection()['status'],selection()['supplier_ids']),('unavailable',[]))
        market['analysis']['feasible']=False
        self.save(f,market)
        self.assertEqual((selection()['status'],selection()['supplier_ids']),('verified',[]))
        market['expires_at']=self.stamp(-15)
        self.save(f,market)
        self.assertEqual(selection()['status'],'unavailable')
        self.save('workspace-config/models.json',{**registry,'revision':3,'models':[main,{**watch,'revision':3,'enabled':False}]})
        self.assertEqual((selection()['status'],selection()['selection_basis']),('verified','catalog_disabled'))


if __name__ == "__main__":
    unittest.main()
