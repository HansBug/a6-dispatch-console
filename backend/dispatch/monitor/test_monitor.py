import hashlib
import json
import tempfile
import unittest
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from dispatch.monitor import runner
from dispatch.monitor.configure import initialize
from dispatch.monitor import telemetry as tm
from dispatch.monitor.storage import Journal, save_lines


class MonitorTest(unittest.TestCase):
    def setUp(self):
        self.now = runner.rc.now_utc()
        self.model = "gpt-demo"
        self.row = {
            "account_id": 22,
            "supplier_id": 11,
            "channel_id": 33,
            "listing_id": 44,
            "model": self.model,
            "schedulable": True,
        }
        self.inventory = {"model": self.model, "group_id": 7, "accounts": [self.row]}
        self.mapping = {"11": 55}
        self.edge = {
            "ts": runner.rc.stamp(self.now),
            "request_id": "edge-1",
            "model": self.model,
            "plan_version": "version-1",
            "native_client_request_id": "c1",
            "token_id": 55,
            "account_id": 22,
            "supplier_id": 11,
            "channel_id": 33,
            "listing_id": 44,
            "duration_ms": 40,
            "stream": True,
            "http_status": 200,
            "outcome": "success",
            "ttft_ms": 10,
            "input_tokens": 5,
            "output_tokens": 3,
        }
        self.usage = {
            "id": 8,
            "created_at": runner.rc.stamp(self.now),
            "api_key_id": 99,
            "group_id": 7,
            "account_id": 22,
            "request_id": "client:c1",
            "upstream_request_id": "receipt-1",
            "model": self.model,
            "upstream_model": self.model,
            "input_tokens": 5,
            "output_tokens": 3,
            "actual_cost": 0.02,
            "ip_address": "PRIVATE-NATIVE-IP",
        }
        self.bill = {
            "id": 9,
            "request_id": "receipt-1",
            "type": 2,
            "token_id": 55,
            "model_name": self.model,
            "quota": 100,
            "prompt_tokens": 5,
            "completion_tokens": 3,
            "content": "PRIVATE-MESSAGE",
            "other": json.dumps(
                {"actual_channel_id": 33, "smart_route_fallback_used": False}
            ),
        }

    def test_exact_three_way_join_and_native_only_receipt(self):
        duplicate = dict(
            self.usage, id=11, model="a6-s11-gpt-demo", request_id="client:c2", upstream_request_id="receipt-2"
        )
        wrong = dict(
            self.bill,
            id=12,
            request_id="receipt-2",
            other={"actual_channel_id": 99, "smart_route_fallback_used": False},
        )
        data = tm.join_window(
            [
                self.edge,
                dict(
                    self.edge,
                    request_id="auth",
                    http_status=401,
                    outcome="upstream_error",
                ),
            ],
            [self.usage, duplicate],
            [self.bill, wrong],
            self.inventory,
            self.mapping,
            Decimal(500000),
        )
        self.assertEqual(len(data["events"]), 1)
        self.assertEqual(data["events"][0]["billing_join"]["status"], "verified")
        self.assertEqual(data["events"][0]["billing_join"]["cost_usd"], "0.0002")
        self.assertEqual(data["report"]["native_usage_rows"], 2)
        self.assertEqual(data["report"]["auth_rejections_excluded"], 1)
        self.assertEqual(data["report"]["native_without_edge"], 1)
        self.assertEqual(data["report"]["billing_conflict_suppliers"], [11])
        self.assertEqual(
            data["ledger"][0]["native_request_sha256"],
            hashlib.sha256(b"client:c1").hexdigest(),
        )
        stored = json.dumps(data)
        self.assertNotIn("PRIVATE-", stored)

    def test_native_and_legacy_attempts_use_one_receipt_each_across_rotation(self):
        start = self.now.replace(hour=0, minute=0, second=0, microsecond=0)
        day = start.date().isoformat()
        native = dict(self.edge, ts=runner.rc.stamp(start - timedelta(seconds=1)),
                      duration_ms=1500, request_id="c2", native_client_request_id="c2",
                      source="sub2_native", group_id=7, route_kind="affinity", cached_input_tokens=2)
        del native["token_id"]
        old = dict(self.edge, ts=runner.rc.stamp(start + timedelta(seconds=2)), route_kind="new")
        usage2 = dict(self.usage, id=18, request_id="client:c2", upstream_request_id="receipt-2")
        bill2 = dict(self.bill, id=19, request_id="receipt-2")
        with tempfile.TemporaryDirectory() as name:
            state = Path(name)
            folder = state / "native-dispatch"
            folder.mkdir()
            archive = state / "edge-archive"
            archive.mkdir()
            save_lines(archive / (start + timedelta(minutes=1)).strftime("%Y%m%dT%H%M%S.%fZ.jsonl"), [old])
            # The edge saw the same native client ID during cutover. Native attempt timing is authoritative.
            save_lines(state / "edge.jsonl", [dict(old, request_id="mirror", native_client_request_id="c2")])
            save_lines(folder / (day + ".jsonl"), [native])
            save_lines(folder / (day + ".0001.jsonl"), [native])
            with (folder / (day + ".0001.jsonl")).open("ab") as out:
                out.write(b'{"source":')
            rows = runner.dispatch_window(state, start, start + timedelta(minutes=5), self.model, 100000)
            result = tm.join_window(rows, [self.usage, usage2], [self.bill, bill2], self.inventory, self.mapping)
            self.assertEqual(result["report"]["edge_join_status"], {"verified": 2})
            self.assertEqual(result["report"]["attempt_sources"], {"legacy_edge": 1, "sub2_native": 1})
            self.assertEqual(result["report"]["native_without_edge"], 0)
            self.assertEqual(len({r["native_id"] for r in result["ledger"]}), 2)
            observed = next(e for e in result["events"] if e["source"] == "sub2_native")
            self.assertEqual((observed["token_id"], observed["route_kind"], observed["cached_input_tokens"]),
                             (55, "affinity", 2))
            save_lines(state / "enriched.jsonl", result["events"])
            stats = runner.optimize.local_stats(state / "enriched.jsonl", self.model,
                                                (start + timedelta(minutes=5)).timestamp(), {"local_window_hours": 24})
            self.assertEqual(len(stats[33, 44, 11]), 2)

    def test_native_binding_or_source_conflict_cannot_receive_another_merchants_token(self):
        row = dict(self.edge, source="sub2_native", group_id=7)
        del row["token_id"]
        for fields in ({"account_id": 23}, {"listing_id": 45}, {"group_id": 8}, {"token_id": 58}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                tm.join_window([dict(row, **fields)], [self.usage], [self.bill], self.inventory, self.mapping)

    def test_native_price_calibration_requires_the_observed_revision_and_binding(self):
        prices = {k: i for i, k in enumerate(runner.optimize.PRICE_KEYS)}
        models = {self.model: {"accounts": [dict(self.row, price_micros=prices)]}}
        revision = runner.rc.revision(models)
        envelope = {"version": 1, "revision": revision, "models": models}
        native = dict(self.edge, source="sub2_native", plan_version=revision)
        next_binding = dict(native, account_id=62)
        old_revision = dict(native, plan_version="aaaaaaaaaaaaaaaa")
        previous = dict(old_revision, price_micros=prices)
        tm.apply_native_quotes([native, next_binding, old_revision], envelope, {old_revision["request_id"]: previous})
        self.assertEqual(native.get("price_micros"), prices)
        self.assertIsNone(next_binding.get("price_micros"))
        self.assertEqual(old_revision.get("price_micros"), prices)

    def test_admitted_pre_post_failure_is_visible_but_not_a_supplier_performance_sample(self):
        row = dict(self.edge, request_id="c1", source="sub2_native", group_id=7,
                   upstream_attempted=False, outcome="upstream_error", http_status=503)
        result = tm.join_window([row], [], [], self.inventory, self.mapping)
        self.assertEqual(len(result["events"]), 1)
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / "enriched.jsonl"
            save_lines(path, result["events"])
            stats = runner.optimize.local_stats(path, self.model, self.now.timestamp()+1, {"local_window_hours": 24})
            self.assertFalse(stats)

    def test_monitor_reads_each_active_owned_registry_generation(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            cfg = initialize(root) / "private/monitor.json"
            owned = root / "private/procurement"
            for generation, tokens in (("first", {"11": 55}), ("next", {"11": 55, "12": 88})):
                directory = owned / generation
                directory.mkdir(parents=True)
                runner.rc.atomic_json(directory / "token-map.json", tokens)
            (owned / "current").symlink_to("first")
            settings = runner.Settings(cfg)
            self.assertEqual(runner.rc.read_json(settings.token_map), {"11": 55})
            (owned / "staged").symlink_to("next")
            (owned / "staged").replace(owned / "current")
            self.assertEqual(runner.rc.read_json(settings.token_map), {"11": 55, "12": 88})

    def test_price_watch_triggers_only_for_an_owned_model_and_changed_charge(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            cfg = root / 'config.json'
            cfg.write_text(json.dumps({'app_root': name, 'group_id': 7, 'model': self.model}))
            app = runner.Monitor(runner.Settings(cfg))
            app.s.token_map.parent.mkdir(parents=True, exist_ok=True)
            runner.rc.atomic_json(app.s.token_map, self.mapping)
            managed = dict(token_id=55, model_name=app.s.model, channel_id=33, status='active',
                           current_charge_type='token', current_input_price_micros=2)
            foreign = dict(managed, token_id=88)
            other_model = dict(managed, model_name='other')
            with patch.object(app, 'a6') as api:
                api.return_value.call.return_value = [managed, foreign, other_model]
                self.assertFalse(app.price_watch())
                foreign['current_input_price_micros'] = 76
                self.assertFalse(app.price_watch())
                managed['current_input_price_micros'] = 3
                self.assertTrue(app.price_watch())
                self.assertFalse(app.price_watch())
                state = runner.rc.read_json(app.state / 'price-watch.json')
                self.assertEqual(state['observed_pins'], 1)
                self.assertTrue(state['changed_at'])

    def test_enrollment_can_use_the_other_collectors_complete_recent_snapshot(self):
        from dispatch.portfolio.registry import key_for

        with tempfile.TemporaryDirectory() as name:
            cfg = initialize(Path(name)) / "private/monitor.json"
            app = runner.Monitor(runner.Settings(cfg))
            scoped = {'scope': 'provisioned_only', 'asof': int(self.now.timestamp())}
            self.assertIs(app.enrollment_market(scoped), scoped)
            path = app.state / 'portfolio' / 'models' / key_for(app.s.model) / 'market.json.gz'
            path.parent.mkdir(parents=True)
            full = {'model': app.s.model, 'scope': 'full_public_search', 'asof': scoped['asof'] - 40,
                    'asof_end': scoped['asof'] - 32, 'exact_listings': 1, 'public_search_total': 1,
                    'items': [{'model_name': app.s.model, 'listing_id': 44}]}
            runner.market.save_snapshot(path, full)
            self.assertEqual(app.enrollment_market(scoped)['scope'], 'full_public_search')
            for changed in ({'asof': scoped['asof'] - 700}, {'exact_listings': 2}, {'model': 'another-model'}):
                runner.market.save_snapshot(path, {**full, **changed})
                self.assertIs(app.enrollment_market(scoped), scoped)

    def test_procurement_recovery_runs_when_audit_is_unavailable_without_publishing(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            cfg = initialize(Path(name)) / "private/monitor.json"
            app = runner.Monitor(runner.Settings(cfg))
            def recover(snap, report):
                self.assertIsNone(snap)
                self.assertIsNone(report)
                return {"action": "recovery", "inventory_changed": False}
            with (patch.object(app, "audit", side_effect=TimeoutError),
                  patch.object(app, "market", side_effect=TimeoutError),
                  patch.object(app, "procure", recover, create=True)):
                result = app.cycle()
            self.assertEqual(result.get("procurement"), {"action": "recovery", "inventory_changed": False})
            self.assertIsNone(result["allocation"])
            self.assertFalse((root / "state/native-applied.json").exists())

    def test_native_failures_and_recovery_update_only_the_enrolled_accounts_hold(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            (root / "config.json").write_text(json.dumps({"app_root": name, "group_id": 7}))
            settings = runner.Settings(root / "config.json")
            app, model = runner.Monitor(settings), settings.model
            now = runner.rc.now_utc()
            then = lambda seconds: runner.rc.stamp(now + timedelta(seconds=seconds))
            pool = {"model": model, "protocol": "responses", "accounts": [dict(self.row, model=model)]}
            runner.rc.atomic_json(settings.plan, pool)
            settings.token_map.parent.mkdir(parents=True)
            runner.rc.atomic_json(settings.token_map, self.mapping)
            group = dict(runner.native_pool.group_payload(pool), id=7, status="active")
            member = runner.native_pool.render(pool, {"11": "fixture"}, 4, then(-10))["accounts"][0]
            member["credentials"].pop("api_key")
            member.update(id=22, group_ids=[7], credentials_status={"has_api_key": True},
                          status="active", schedulable=True)
            member["extra"]["other_field"] = "preserved"
            selected = dict(self.row, model=model, token_id=55, domain="11", share=1, role="primary")
            models = {model: {"protocol": "responses", "model": model, "accounts": [selected]}}
            rev = runner.rc.revision(models)
            policy = {"version": 1, "revision": rev, "observed_at": then(-60), "expires_at": then(300), "models": models}
            runner.rc.atomic_json(settings.runtime.output, policy)
            runner.rc.atomic_json(settings.runtime.pins, {"version": 1, "bindings": [
                dict(selected, group_id=7, evidence_ref="fixture", verified_at=then(-8))]})
            head = {"group_id": 7, "feasible": True, "account_ids": [22], "revision": rev, "observed_at": then(-60), "expires_at": then(300),
                        "members": {"22": dict(self.row, state="selected")}}
            channel = {"id": 1, "status": "active", "group_ids": [7], "billing_model_source": "upstream",
                           "features_config": {"a6_dispatch": {"version": 1, "models": {model: head}}}}
            class Admin:
                def pages(self, path, **query):
                    if path == "/admin/channels":
                        return [channel]
                    if path == "/admin/accounts" and query.get("group") == 7:
                        return [member]
                    raise AssertionError(path)

                def call(self, method, path, body=None):
                    if path == "/admin/groups/7":
                        return group
                    if path == "/admin/accounts/22":
                        return member
                    if method == "GET" and path.startswith("/admin/ops/"):
                        return {"page": 1, "page_size": 100, "total": 0, "items": []}
                    if (method, path) == ("POST", "/admin/accounts/bulk-update") and body["account_ids"] == [22]:
                        self_test.assertEqual(set(body), {"account_ids", "extra"})
                        self_test.assertEqual(set(body["extra"]), {"a6_dispatch_health"})
                        member["extra"].update(body["extra"])
                        return {"failed": 0, "success_ids": [22]}
                    raise AssertionError(path)
            self_test = self
            folder = settings.state / "native-dispatch"
            folder.mkdir()
            attempts = []
            for i in (22, 21, 20):
                event = dict(self.edge, ts=then(-i), model=model, source="sub2_native", group_id=7,
                             request_id=str(i), native_client_request_id=str(i), outcome="upstream_error", http_status=503)
                del event["token_id"]
                attempts.append(event)
            log = folder / (now.date().isoformat() + ".jsonl")
            save_lines(log, attempts)
            with patch.object(app, "native", return_value=Admin()):
                self.assertTrue(app.health().get("native_health_publication", {}).get("ok"))
                hold = member["extra"].get("a6_dispatch_health")
                self.assertIsNotNone(hold)
                self.assertEqual((hold["version"], hold["model"], hold["supplier_id"], hold["channel_id"], hold["listing_id"]),
                                 (1, model, 11, 33, 44))
                self.assertGreater(runner.rc.instant(hold["until"]), now)
                self.assertEqual(member["extra"]["other_field"], "preserved")
                for i in (8, 7):
                    attempts.append(dict(attempts[-1], outcome="success", http_status=200,
                                         ts=then(-i), request_id=str(i), native_client_request_id=str(i)))
                save_lines(log, attempts)
                self.assertTrue(app.health()["native_health_publication"]["ok"])
                self.assertLessEqual(runner.rc.instant(member["extra"]["a6_dispatch_health"]["until"]),
                                     runner.rc.now_utc())
                member["extra"]["a6_dispatch_health"]["until"] = "invalid"
                self.assertTrue(app.health()["native_health_publication"]["ok"])
                self.assertLessEqual(runner.rc.instant(member["extra"]["a6_dispatch_health"]["until"]),
                                     runner.rc.now_utc())
                with patch.object(app, "funding_holds", return_value={11}, create=True):
                    self.assertTrue(app.health()["native_health_publication"]["ok"])
                    self.assertEqual(member["extra"]["a6_dispatch_health"]["until"], policy["expires_at"])
                self.assertTrue(app.health()["native_health_publication"]["ok"])
                self.assertLessEqual(runner.rc.instant(member["extra"]["a6_dispatch_health"]["until"]),
                                     runner.rc.now_utc())

    def test_provider_window_scopes_incremental_to_each_token_and_preserves_visible_errors(self):
        start = self.now - timedelta(minutes=3)
        when = int((start + timedelta(seconds=10)).timestamp())
        calls = []

        class API:
            def call(self, method, path, query):
                calls.append((method, path, query))
                if path.endswith("/incremental"):
                    return {
                        "items": [
                            dict(
                                row,
                                id=query["token_id"] + 100,
                                created_at=when,
                                token_id=query["token_id"],
                            )
                        ],
                        "data_through": when + 20,
                        "has_more": False,
                        "pending": True,
                        "settlement_delay_seconds": 60,
                    }
                return {"total": 1, "items": [dict(row, id=1, type=5, created_at=when)]}

        row = self.bill
        collection = tm.provider_ledger(API(), self.model, start, self.now, 3, [55, 78])
        self.assertEqual([r["type"] for r in collection["rows"]], [2, 2, 5])
        self.assertEqual(collection["data_through"], when + 20)
        self.assertTrue(collection["pending"])
        self.assertEqual(
            [q.get("token_id") for _, p, q in calls if p.endswith("/incremental")],
            [55, 78],
        )
        self.assertTrue(all(method == "GET" for method, _, _ in calls))
        self.assertTrue(
            all("model" not in q for _, p, q in calls if p.endswith("/incremental"))
        )
        self.assertTrue(
            all(q["type"] == 5 for _, p, q in calls if not p.endswith("/incremental"))
        )

    def test_an_unavailable_ledger_is_distinguishable_from_idle(self):
        empty = tm.join_window([], [], [], self.inventory, self.mapping)
        self.assertTrue(empty["report"]["idle"])
        partial = tm.join_window([], [], None, self.inventory, self.mapping)
        self.assertFalse(partial["report"]["idle"])
        self.assertIsNone(partial["report"]["provider_consumption_rows"])
        partial = tm.join_window([self.edge], None, [], self.inventory, self.mapping)
        self.assertEqual(
            partial["events"][0]["billing_join"]["status"], "native_read_unavailable"
        )

    def test_ops_error_adds_one_provider_observation_and_excludes_auth(self):
        row = {
            "model": "a6-s11-gpt-demo",
            "group_id": 7,
            "account_id": 22,
            "status_code": 503,
            "kind": "error",
            "request_id": "native-only",
            "error_id": 1,
            "created_at": runner.rc.stamp(self.now),
        }
        raw = [
            row,
            dict(row, error_id=2, request_id="edge-1"),
            dict(row, error_id=3, status_code=403),
        ]
        provider = [dict(row, id=i) for i in (1, 2, 3)]
        out = tm.provider_failures(
            raw, provider, [self.edge], self.inventory, self.mapping
        )
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["request_id"], "ops-final-1")
        self.assertEqual(out[0]["fault_scope"], "provider")

    def test_journal_size_and_day_retention(self):
        with tempfile.TemporaryDirectory() as name:
            state = Path(name)
            journal = Journal(state, days=2, max_bytes=350)
            for i in range(20):
                journal.emit("history", {"n": i, "sample": "A" * 30}, self.now)
            file = state / "logs" / self.now.date().isoformat() / "history.jsonl"
            self.assertLessEqual(file.stat().st_size, 350)
            self.assertEqual(json.loads(file.read_text().splitlines()[-1])["n"], 19)
            journal.prune(self.now + timedelta(days=3))
            self.assertFalse(file.exists())

    def test_wrong_or_missing_native_commit_receipt_cannot_mark_revision_applied(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            cfg = root / "config.json"
            cfg.write_text(
                json.dumps(
                    {
                        "app_root": d,
                        "group_id": 7,
                        "sync_command": ["/bin/true", "{receipt}"],
                    }
                )
            )
            app = runner.Monitor(runner.Settings(cfg))
            allocation = {
                "revision": "abc",
                "observed_at": runner.rc.stamp(self.now),
                "expires_at": runner.rc.stamp(self.now + timedelta(minutes=5)),
                "feasible": False,
                "weights": {},
            }
            with self.assertRaises((ValueError, FileNotFoundError)):
                app.sync_native(allocation)
            self.assertFalse((root / "state/native-applied.json").exists())
