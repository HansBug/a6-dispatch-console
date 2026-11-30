import json
import time
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from dispatch import model_planning as planning, reconcile


MODEL = "LongCat-2.0"


def offer(sid, protocol, now, *, price=None, model=MODEL):
    rate = price if price is not None else 1_000_000 + sid * 50_000
    return dict(
        model_name=model,
        supplier_id=sid,
        channel_id=sid + 100,
        listing_id=sid + 200,
        test_endpoint=protocol,
        listing_availability=1,
        authenticity_guaranteed=True,
        authenticity_guarantee_badge_key="silver",
        charge_type="per_token",
        pricing_currency="USD",
        pricing_unit="per_1m_tokens",
        input_price_micros=rate,
        output_price_micros=rate,
        cache_read_price_micros=1000,
        cache_write_price_micros=rate,
        per_request_price_micros=0,
        p50_ttft_ms=100,
        last_success_at=now - 60,
        cache_hit_state="rate",
        cache_hit_rate_24h=5000,
        b24=[{"t": now - i * 7200, "s": 1000, "k": 1000} for i in range(6, 0, -1)],
    )


def snapshot(rows, now):
    def meta(size):
        return dict(
            count=len(rows),
            total=len(rows),
            asof=now,
            effective_query=dict(
                model=MODEL,
                page=1,
                page_size=size,
                route_status="all",
                exclude_unavailable=False,
                include_seed=True,
                supplier_id=0,
                channel_id=0,
            ),
        )

    return dict(
        schema=1,
        scope="full_public_search",
        model=MODEL,
        asof=now,
        asof_end=now,
        exact_listings=len(rows),
        public_search_total=len(rows),
        pages=[meta(100)],
        bulk=meta(500),
        items=rows,
    )


class ModelPlanning(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.folder = self.root / "models" / sha256(MODEL.encode()).hexdigest()[:24]
        self.folder.mkdir(parents=True)
        self.now = int(time.time())

    def compute(self, rows, protocol="responses"):
        with (
            patch.object(planning.Collector, "collect", return_value=snapshot(rows, self.now)),
            patch.object(planning.Collector, "catalog", return_value={}),
        ):
            result = planning.compute_model_plan(MODEL, protocol, state_root=self.root)
        encoded = json.dumps(result, allow_nan=False)
        self.assertNotIn("private-attempt", encoded)
        return result

    def assert_executable(self, plan):
        self.assertAlmostEqual(sum(row["share"] for row in plan["accounts"]), 1)
        members = {
            (MODEL, r["supplier_id"]): dict(r, account_id=r["supplier_id"] + 500) for r in plan["accounts"]
        }
        reconcile.validate_plan(plan, members, expected_protocol=plan["protocol"])

    def event(self, row, i, *, outcome="success", **extra):
        return (
            dict(
                model=MODEL,
                protocol=row["test_endpoint"],
                ts=reconcile.stamp(
                    reconcile.now_utc().fromtimestamp(self.now - 100 - i % 100, tz=reconcile.now_utc().tzinfo)
                ),
                request_id=f"private-attempt-{i}",
                source="sub2_native",
                account_id=row["supplier_id"] + 500,
                token_id=row["supplier_id"] + 600,
                **{k: row[k] for k in ("supplier_id", "channel_id", "listing_id")},
                upstream_attempted=True,
                stream=True,
                ttft_ms=100,
                outcome=outcome,
                input_tokens=1600,
                cached_input_tokens=0,
                output_tokens=400,
            )
            | extra
        )

    def write(self, name, samples):
        (self.folder / name).write_text("".join(json.dumps(s) + "\n" for s in samples))

    def test_public_allocations_are_executable_under_all_three_protocols(self):
        for protocol in ("responses", "messages", "chat"):
            with self.subTest(protocol=protocol):
                rows = [offer(i, protocol, self.now) for i in range(1, 6)]
                rows.append(offer(99, "wrong", self.now, price=1))
                result = self.compute(rows, protocol)
                self.assertEqual(result["status"], "ready", result["reason"])
                self.assert_executable(result["plan"])
                self.assertEqual(result["plan"]["continuity_state"], "protected")
                self.assertEqual(result["evidence"]["market"]["exact_listings"], 5)
                self.assertEqual(result["evidence"]["analysis"]["telemetry"]["sample_requests"], 0)
                for r in result["plan"]["accounts"]:
                    self.assertLessEqual(r["share"], 0.35000001)
                    self.assertNotEqual(r["supplier_id"], 99)

    def test_scarce_quotes_have_explicit_concentration_and_outage_coverage(self):
        for count in (1, 2, 3):
            with self.subTest(count=count):
                result = self.compute([offer(i, "chat", self.now) for i in range(1, count + 1)], "chat")
                self.assertEqual(result["status"], "ready", result["reason"])
                plan = result["plan"]
                self.assert_executable(plan)
                self.assertEqual(plan["continuity_state"], "degraded")
                self.assertIn("full_normal_outage_coverage_unavailable", plan["continuity_reasons"])
                self.assertEqual(len(plan["failovers"]), count if count > 1 else 0)

    def test_no_executable_price_or_closed_routes_have_no_percentages(self):
        invalid = offer(1, "messages", self.now)
        invalid.pop("cache_read_price_micros")
        closed = dict(offer(2, "messages", self.now), circuit_status="open")
        result = self.compute([invalid, closed, offer(5, "chat", self.now)], "messages")
        self.assertEqual(result["status"], "infeasible")
        self.assertIsNone(result["plan"])
        self.assertEqual(result["evidence"]["procurement"]["candidates"], [])
        self.assertIn("unsupported_price", result["evidence"]["analysis"]["exclusion_counts"])

    def test_verified_expensive_bills_shift_traffic_and_scope_samples(self):
        rows = [offer(i, "responses", self.now) for i in range(1, 6)]
        base = self.compute(rows)["plan"]
        self.assertGreater(next(r["share"] for r in base["accounts"] if r["supplier_id"] == 1), 0.3)
        quote = {k: v for k, v in rows[0].items() if k.endswith("_price_micros")}
        events = [
            self.event(
                rows[0],
                i,
                price_micros=quote,
                billing_join=dict(
                    status="verified",
                    settlement="incremental",
                    token_id=601,
                    native_account_id=501,
                    actual_channel_id=101,
                    fallback_used=False,
                    a6_request_sha256=f"bill-{i}",
                    cost_usd="0.025",
                ),
            )
            for i in range(90)
        ]
        self.write(
            "enriched.jsonl",
            [
                *events,
                events[0],
                self.event(rows[0], 200, protocol="chat"),
                self.event(rows[0], 201, model="other"),
            ],
        )
        self.write(
            "health-attempts.jsonl",
            [
                events[0],
                self.event(
                    rows[0],
                    203,
                    source="sub2api_ops",
                    outcome="upstream_error",
                    fault_scope="provider",
                    native_ref_sha256=sha256(events[0]["request_id"].encode()).hexdigest(),
                ),
            ],
        )
        result = self.compute(rows)
        self.assertEqual(result["status"], "ready", result["reason"])
        detail = result["evidence"]["analysis"]
        self.assertEqual(detail["telemetry"]["sample_requests"], 90)
        self.assertEqual(detail["telemetry"]["verified_receipts"], 90)
        self.assertEqual(detail["workload"]["sample_requests"], 90)
        self.assertAlmostEqual(
            sum(r["share"] for r in result["plan"]["accounts"] if r["supplier_id"] == 1), 0
        )
        row = next(r for r in result["evidence"]["market"]["listings"] if r["supplier_id"] == 1)
        self.assertGreater(row["verified_success_price_factor"], 5)
        self.assertTrue(0 < row["price_local_weight"] < 1)
        self.assertGreater(detail["workload"]["input_tokens_per_request"], 1024)

    def test_bad_channel_drains_and_foreign_failed_requests_do_not_count(self):
        rows = [offer(i, "messages", self.now) for i in range(1, 6)]
        events = [self.event(rows[0], i, outcome="upstream_error", ttft_ms=None) for i in range(50)]
        self.write("enriched.jsonl", events + [self.event(rows[1], 110, protocol="chat")])
        self.write(
            "health-attempts.jsonl",
            [
                self.event(
                    rows[0],
                    111,
                    outcome="upstream_error",
                    source="sub2api_ops",
                    fault_scope="provider",
                    native_ref_sha256="independent",
                )
            ],
        )
        result = self.compute(rows, "messages")
        self.assertEqual(result["status"], "ready", result["reason"])
        detail = result["evidence"]["analysis"]
        self.assertEqual(detail["telemetry"]["failed_requests"], 51)
        row = next(r for r in result["evidence"]["market"]["listings"] if r["supplier_id"] == 1)
        self.assertIn("local_deadline_or_completion_below_floor", row["exclusions"])
        self.assertEqual(row["share"], 0)
        self.assertGreater(row["planning_ttft_ms"], row["p50_ttft_ms"])

    def test_registry_permits_empty_active_set_and_preserves_exact_case(self):
        from dispatch.portfolio.registry import rows

        self.assertEqual(rows(dict(version=1, revision=3, models=[]), published=True), (3, []))
        document = dict(
            version=1,
            revision=3,
            models=[dict(model=MODEL, display_name=MODEL, protocol="messages", enabled=True, revision=2)],
        )
        self.assertEqual(rows(document, published=True)[1][0]["model"], MODEL)

    def test_sparse_market_uses_labeled_priors_but_hard_outage_is_excluded(self):
        row = offer(8, "messages", self.now)
        for key in ("b24", "last_success_at", "p50_ttft_ms", "cache_hit_state", "cache_hit_rate_24h"):
            row.pop(key)
        row["authenticity_guaranteed"] = False
        closed = dict(row, supplier_id=9, listing_id=209, channel_id=109, sr_24h_state="zero")
        result = self.compute([row, closed], "messages")
        self.assertEqual(result["status"], "ready", result["reason"])
        self.assert_executable(result["plan"])
        (picked,) = result["plan"]["accounts"]
        self.assertEqual(picked["supplier_id"], 8)
        self.assertEqual(picked["share"], 1)
        self.assertEqual(picked["capacity_source"], "unmeasured_demand_prior")
        self.assertEqual(result["plan"]["continuity_state"], "degraded")
        self.assertIn("unmeasured_capacity", result["plan"]["continuity_reasons"])

    def test_settled_usage_without_a_native_terminal_has_no_outcome(self):
        rows = [offer(i, "chat", self.now) for i in range(1, 6)]
        events = [
            self.event(rows[0], i, source="sub2api_usage", outcome="unknown", cached_input_tokens=1600)
            for i in range(50)
        ]
        events += [
            self.event(rows[0], 100),
            self.event(rows[0], 100, source="sub2api_usage", outcome="unknown"),
        ]
        self.write("enriched.jsonl", events)
        result = self.compute(rows, "chat")
        self.assertEqual(result["status"], "ready")
        data = result["evidence"]["analysis"]
        self.assertEqual(data["telemetry"]["sample_requests"], 1)
        self.assertEqual(data["telemetry"]["failed_requests"], 0)
        self.assertEqual(data["telemetry"]["meter_only_requests"], 50)
        self.assertEqual(data["workload"]["sample_requests"], 51)

    def test_cache_latency_and_measured_hourly_load_shift_nominal_shares(self):
        def share(result, sid):
            return sum(r["share"] for r in result["plan"]["accounts"] if r["supplier_id"] == sid)

        rows = [offer(i, "chat", self.now, price=(10 + i) * 10000) for i in range(1, 6)]
        cold = self.compute(rows, "chat")
        self.write("enriched.jsonl", [self.event(rows[0], i, ttft_ms=9000) for i in range(90)])
        slow = self.compute(rows, "chat")
        self.assertLess(share(slow, 1), share(cold, 1))
        self.write("enriched.jsonl", [self.event(rows[4], i, cached_input_tokens=1600) for i in range(90)])
        cached = self.compute(rows, "chat")
        self.assertGreater(share(cached, 5), share(cold, 5))
        self.write("enriched.jsonl", [])
        for bucket in rows[0]["b24"]:
            bucket.update(s=220, k=220)
        initial = self.compute(rows, "chat")
        self.write("enriched.jsonl", [self.event(rows[4], i) for i in range(180)])
        busy = self.compute(rows, "chat")
        self.assertGreater(busy["plan"]["requested_forecast_per_hour"], 150)
        self.assertLess(share(busy, 1), share(initial, 1))
        self.assertLessEqual(share(busy, 1) * busy["plan"]["usable_forecast_per_hour"], 22.00001)

    def test_collector_proves_quote_only_and_no_exact_matches(self):
        from dispatch.portfolio.source import Collector

        collector = Collector(0, 1)
        for name, expected in ((MODEL, 1), ("case-differs", 0)):
            row = offer(1, "chat", self.now, model=name)
            row.pop("b24")
            raw = {"items": [row], "total": 1}

            def page(model, n, size):
                return raw, {"count": 1, "total": 1, "asof": self.now}

            with patch.object(collector, "page", side_effect=page):
                data = collector.collect(MODEL)
            self.assertEqual(data["public_search_total"], 1)
            self.assertEqual(data["exact_listings"], expected)

    def test_source_errors_never_expose_upstream_messages(self):
        with patch.object(planning.Collector, "collect", side_effect=ValueError("private-attempt upstream")):
            result = planning.compute_model_plan(MODEL, "responses", state_root=self.root)
        self.assertEqual(result, dict(status="error", plan=None, evidence={}, reason="market_unavailable"))

    def test_operator_files_change_both_solvers_and_invalid_cap_is_explicit(self):
        import os

        from dispatch.portfolio.worker import Portfolio

        rows = [offer(i, "chat", self.now) for i in range(1, 5)]
        settings = self.root / "portfolio.json"
        policy = self.root / "policy.json"
        prefs = self.root / "prefs.json"
        settings.write_text(
            json.dumps(
                dict(
                    version=1,
                    allocation_policy=policy.name,
                    selector_preferences=prefs.name,
                    analysis_overrides={"merchant_cap": 0.42},
                    models=[
                        dict(
                            model=MODEL,
                            display_name=MODEL,
                            protocol="chat",
                            analysis_overrides={"merchant_cap": 0.5},
                        )
                    ],
                )
            )
        )
        policy.write_text(json.dumps({"merchant_cap": 0.4}))
        prefs.write_text(json.dumps({"merchant_cap": 0.45}))
        with patch.dict(os.environ, {"A6_MODEL_PLANNING_CONFIG": str(settings)}):
            result = self.compute(rows, "chat")
            worker = Portfolio(settings, self.root / "portfolio")
            self.assertEqual(worker.policy(worker.models[0]), result["evidence"]["analysis"]["policy"])
            self.assertEqual(result["plan"]["merchant_cap"], 0.5)
            self.assertEqual(result["plan"]["continuity_state"], "protected")
            self.assertGreater(max(r["share"] for r in result["plan"]["accounts"]), 0.45)
            requested = json.loads(settings.read_text())
            requested["models"][0].pop("analysis_overrides")
            settings.write_text(json.dumps(requested))
            self.assertEqual(self.compute(rows, "chat")["plan"]["merchant_cap"], 0.45)
            prefs.write_text(json.dumps({"merchant_cap": 1.5}))
            self.assertEqual(self.compute(rows, "chat")["reason"], "invalid_planning_policy")

    def test_public_entry_rejects_the_reserved_historical_account_alias(self):
        with patch.object(
            planning.Collector, "collect", side_effect=AssertionError("should not reach market")
        ):
            self.assertEqual(planning.compute_model_plan("A6-s12-LongCat", "chat")["reason"], "invalid_model")

    def test_measured_only_wait_and_current_tariff_receipt_can_affect_cost_without_claiming_success(self):
        rows = [
            dict(offer(i, "responses", self.now), last_price_change_at=self.now - 3600) for i in range(1, 6)
        ]
        events = [
            self.event(
                rows[0],
                i,
                source="sub2api_usage",
                outcome="unknown",
                ttft_ms=9000,
                billing_join=dict(
                    status="verified",
                    native_account_id=501,
                    token_id=601,
                    actual_channel_id=101,
                    fallback_used=False,
                    settlement="incremental",
                    a6_request_sha256=f"expense-{i}",
                    cost_usd="0.025",
                ),
            )
            for i in range(60)
        ]
        self.write("enriched.jsonl", events)
        result = self.compute(rows)
        row = next(r for r in result["evidence"]["market"]["listings"] if r["supplier_id"] == 1)
        self.assertEqual(row["local_outcomes"], 0)
        self.assertEqual(row["verified_receipts"], 60)
        self.assertEqual(row["calibrated_receipts"], 60)
        self.assertEqual(row["local_latency_samples"], 60)
        self.assertGreater(row["planning_ttft_ms"], 1000)
        self.assertGreater(row["verified_success_price_factor"], 5)
        self.assertEqual(row["share"], 0)

    def test_archived_primary_and_legacy_shortlist_are_migrated_without_model_leakage(self):
        from dispatch.dispatch_config import ACTIVE_MODEL, GROUP_ID, CHANNEL_ID
        from dispatch.portfolio.registry import key_for
        from dispatch.portfolio.worker import BOOK, Portfolio

        worker = Portfolio(BOOK, self.root / "portfolio")
        primary = dict(
            model=ACTIVE_MODEL,
            display_name=ACTIVE_MODEL,
            protocol="responses",
            group_id=GROUP_ID,
            channel_id=CHANNEL_ID,
            mode="active",
            enabled=False,
            revision=2,
        )
        next_model = dict(
            model=MODEL, display_name=MODEL, protocol="chat", mode="watch_only", enabled=True, revision=1
        )
        doc = dict(version=1, revision=2, models=[next_model], archived_models=[primary])
        target = worker.root / "models" / key_for(MODEL) / "current.json"
        target.parent.mkdir(parents=True)
        target.write_text(
            json.dumps(
                dict(
                    model=MODEL,
                    protocol="messages",
                    mode="watch_only",
                    procurement={
                        "kind": "analysis_only",
                        "authorized_usd": 0,
                        "candidates": [{"supplier_id": 99}],
                    },
                    analysis={"feasible": True},
                    market={"listings": [{"model": MODEL, "protocol": "messages"}]},
                )
            )
        )
        self.assertTrue(worker.apply_registry(doc))
        actual = json.loads(target.read_text())
        self.assertEqual(actual["protocol"], "chat")
        self.assertNotIn("mode", actual)
        self.assertIsNone(actual["market"])
        self.assertIsNone(actual["procurement"])
        old = json.loads((worker.root / "models" / key_for(ACTIVE_MODEL) / "current.json").read_text())
        self.assertEqual(old["schedule_status"], "archived")

    def test_operator_domain_labels_are_private_and_coverage_preserves_shared_outages(self):
        import os

        path = self.root / "policy.json"
        path.write_text(
            json.dumps({"failure_domain_by_supplier": {"1": "internal-host", "2": "internal-host"}})
        )
        rows = [offer(i, "responses", self.now) for i in range(1, 7)]
        with patch.dict(os.environ, {"A6_MODEL_PLANNING_POLICY": str(path)}):
            result = self.compute(rows)
        self.assertEqual(result["status"], "ready")
        self.assertNotIn("internal-host", json.dumps(result))
        plan = result["plan"]
        self.assert_executable(plan)
        for sid, case in plan["failovers"].items():
            if sid in ("1", "2"):
                self.assertFalse({"1", "2"} & case["weights"].keys())

    def test_recent_exact_settled_traffic_proves_capacity_when_market_depth_is_missing(self):
        row = offer(1, "chat", self.now)
        row["b24"] = []
        self.write(
            "enriched.jsonl",
            [
                self.event(
                    row,
                    i,
                    billing_join=dict(
                        status="verified",
                        native_account_id=501,
                        token_id=601,
                        actual_channel_id=101,
                        fallback_used=False,
                        settlement="incremental",
                        a6_request_sha256=f"settled-{i}",
                        cost_usd="0.001",
                    ),
                )
                for i in range(40)
            ],
        )
        result = self.compute([row], "chat")
        self.assertEqual(result["status"], "ready")
        (selected,) = result["plan"]["accounts"]
        self.assertEqual(selected["capacity_source"], "settled_native_completions")
        self.assertAlmostEqual(selected["capacity_per_hour"], 10)
        self.assertNotIn("token_id", json.dumps(result))

    def test_reused_debit_and_a_mismatching_price_never_calibrate_a_new_contract(self):
        row = offer(1, "messages", self.now)
        quote = {k: v for k, v in row.items() if k.endswith("_price_micros")}
        bill = dict(
            status="verified",
            settlement="incremental",
            native_account_id=501,
            token_id=601,
            actual_channel_id=101,
            fallback_used=False,
            a6_request_sha256="shared-debit",
            cost_usd="200",
        )
        events = [self.event(row, i, price_micros=quote, billing_join=bill) for i in range(2)]
        events.append(
            self.event(
                row,
                4,
                price_micros=dict(quote, input_price_micros=1),
                billing_join=dict(bill, a6_request_sha256="different-tariff"),
            )
        )
        self.write("enriched.jsonl", events)
        result = self.compute([row], "messages")
        (selected,) = result["evidence"]["analysis"]["accounts"]
        self.assertEqual(selected["local_outcomes"], 3)
        self.assertEqual(selected["verified_receipts"], 1)
        self.assertEqual(selected["calibrated_receipts"], 0)
        self.assertEqual(selected["price_local_weight"], 0)
        self.assertIsNone(selected["verified_success_price_factor"])
