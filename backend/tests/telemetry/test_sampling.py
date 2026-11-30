import hashlib
import json
import os
import tempfile
import unittest
from unittest.mock import patch
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from dispatch import sampling
from dispatch.broker import read_broker
from dispatch.monitor import runner
from dispatch.monitor.storage import save_lines
from dispatch.reconcile import stamp


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


class Native:
    def __init__(self):
        self.usage, self.requests, self.errors = [], [], []

    def call(self, method, target):
        assert method == "GET"
        q = parse_qs(urlsplit(target).query)
        assert q["group_id"] == ["9"]
        route = urlsplit(target).path
        rows = {
            "/admin/usage": self.usage,
            "/admin/ops/requests": self.requests,
            "/admin/ops/upstream-errors": self.errors,
        }[route]
        return dict(total=len(rows), page=1, page_size=100, items=rows)


class Buyer:
    def __init__(self):
        self.items = {}
        self.failed = set()

    def call(self, method, path, query=None):
        assert method == "GET" and path == "/api/log/self/incremental"
        token = query["token_id"]
        if token in self.failed:
            raise OSError("secret remote message")
        return dict(
            items=self.items.get(token, []),
            data_through=1900000000,
            settlement_delay_seconds=30,
            has_more=False,
            pending=False,
        )


class ModelSampling(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.model = "Test-Model-9"
        self.now = datetime(2026, 11, 30, 12, 5, tzinfo=timezone.utc)
        self.at = self.now - timedelta(minutes=1)
        self.member = dict(
            account_id=31,
            supplier_id=41,
            listing_id=51,
            channel_id=61,
            model=self.model,
            token_id=71,
            pin_verified_at=stamp(self.at),
        )
        self.scope = dict(
            version=1,
            model=self.model,
            group_id=9,
            channel_id=19,
            protocol="chat",
            native_protocol="chat_completions",
            effective=True,
            applied_revision="b" * 16,
            verified_at=stamp(self.at),
            accounts=[self.member],
        )
        self.scopes = self.state / "procurement-scopes"
        self.scopes.mkdir()
        env = patch.dict(os.environ, {"A6_EXPOSURE_STATE_DIR": str(self.scopes)})
        env.start()
        self.addCleanup(env.stop)
        self.audit = self.state / "native-dispatch"
        self.audit.mkdir()
        self.native, self.buyer = Native(), Buyer()
        self.out = self.state / "models" / digest(self.model)[:24]
        self.write_scope()
        self.usage = dict(
            id=101,
            created_at=stamp(self.at),
            group_id=9,
            channel_id=19,
            account_id=31,
            api_key_id=27,
            user_id=987,
            request_id="client:req-a",
            upstream_request_id="provider-req",
            model=self.model,
            inbound_endpoint="/v1/chat/completions",
            upstream_endpoint="/v1/chat/completions",
            stream=True,
            duration_ms=400,
            first_token_ms=135,
            input_tokens=7,
            cache_read_tokens=4,
            cache_creation_tokens=1,
            output_tokens=3,
            actual_cost=0.01,
            user_agent="secret-browser",
            api_key={"key": "secret-key"},
        )
        self.event = dict(
            source="sub2_native",
            ts=stamp(self.at - timedelta(milliseconds=400)),
            request_id="req-a",
            native_client_request_id="req-a",
            model=self.model,
            protocol="chat_completions",
            plan_version="b" * 16,
            group_id=9,
            policy_channel_id=19,
            supplier_id=41,
            channel_id=61,
            listing_id=51,
            account_id=31,
            duration_ms=400,
            stream=True,
            http_status=200,
            upstream_attempted=True,
            outcome="success",
            ttft_ms=120,
            input_tokens=12,
            output_tokens=3,
            cached_input_tokens=4,
        )
        self.bill = dict(
            id=301,
            created_at=int(self.at.timestamp()),
            type=2,
            model_name=self.model,
            quota=125,
            prompt_tokens=12,
            completion_tokens=3,
            token_id=71,
            request_id="provider-req",
            route_type="pin",
            channel=61,
            smart_route_subscription_id=0,
            content="secret-message",
        )

    def write_scope(self):
        path = self.scopes / (digest(self.scope["model"]) + ".json")
        path.touch(mode=0o600)
        path.write_text(json.dumps(self.scope))

    def sample(self):
        return sampling.sample_model(
            self.state,
            self.scope,
            native=self.native,
            buyer=self.buyer,
            now=self.now,
            quota_per_usd=Decimal(500000),
        )

    def rows(self, name):
        return [json.loads(line) for line in (self.out / name).read_text().splitlines()]

    def test_meter_only_then_audited_with_settlement_and_retry_one_transaction(self):
        self.native.usage = [self.usage]
        self.sample()
        (row,) = self.rows("enriched.jsonl")
        self.assertEqual(
            (row["source"], row["outcome"], row["ttft_ms"], row["input_tokens"]),
            ("sub2api_usage", "unknown", 135, 12),
        )
        self.assertNotEqual(row["billing_join"]["status"], "verified")
        self.buyer.items[71] = [self.bill]
        self.now += timedelta(minutes=1)
        save_lines(self.audit / (self.at.date().isoformat() + ".jsonl"), [self.event, self.event])
        self.sample()
        self.sample()
        (row,) = self.rows("enriched.jsonl")
        self.assertEqual(
            (row["request_id"], row["source"], row["protocol"], row["group_id"], row["ttft_ms"]),
            (digest("req-a"), "sub2_native", "chat", 9, 120),
        )
        info = row["billing_join"]
        self.assertEqual((info["status"], info["cost_usd"], info["charge_id"]), ("verified", "0.00025", 301))
        (receipt,) = self.rows("native-receipts.jsonl")
        self.assertEqual((receipt["native_id"], receipt["charge_id"]), (101, 301))
        self.buyer.failed.add(71)
        report = self.sample()
        self.assertEqual(self.rows("enriched.jsonl")[0]["billing_join"]["status"], "verified")
        self.assertEqual(report["status"], "partial")
        saved = "".join(path.read_text() for path in self.out.glob("*.json*"))
        for raw in ("secret-", "provider-req", "client:req-a", '"user_id"', '"api_key_id"'):
            self.assertNotIn(raw, saved)

    def test_wrong_binding_protocol_merchant_and_independent_ops(self):
        self.scope["accounts"].append(
            dict(self.member, account_id=32, supplier_id=42, listing_id=52, channel_id=62, token_id=72)
        )
        self.write_scope()
        self.buyer.failed.add(72)
        self.buyer.items[71] = [dict(self.bill, model_name="other-model")]
        self.native.usage = [self.usage] + [
            dict(self.usage, id=i, request_id="client:bad" + str(i), **change)
            for i, change in enumerate(
                (
                    {"group_id": 10},
                    {"account_id": 82},
                    {"channel_id": 20},
                    {"model": "other"},
                    {"upstream_model": "Other"},
                    {"inbound_endpoint": "/v1/messages"},
                    {"upstream_endpoint": "/v1/responses"},
                ),
                start=400,
            )
        ]
        bad = [
            dict(self.event, request_id="bad" + str(i), native_client_request_id="bad" + str(i), **change)
            for i, change in enumerate(
                (
                    {"supplier_id": 42},
                    {"policy_channel_id": 20},
                    {"group_id": 10},
                    {"protocol": "responses"},
                    {"account_id": 32},
                )
            )
        ]
        save_lines(self.audit / (self.at.date().isoformat() + ".jsonl"), [self.event, *bad])
        self.native.requests = [
            dict(
                kind="error",
                created_at=stamp(self.at),
                request_id="err-1",
                error_id=501,
                status_code=503,
                model=self.model,
                account_id=31,
                group_id=9,
            )
        ]
        self.native.errors = [
            dict(
                id=501,
                request_id="err-1",
                created_at=stamp(self.at),
                model=self.model,
                inbound_endpoint="/v1/chat/completions",
                account_id=31,
                group_id=9,
                error_owner="provider",
                phase="upstream",
                status_code=503,
            )
        ]
        self.sample()
        (row,) = self.rows("enriched.jsonl")
        self.assertEqual(row["billing_join"]["status"], "model_mismatch")
        self.assertNotIn("cost_usd", row["billing_join"])
        self.assertEqual(len(self.rows("native-receipts.jsonl")), 1)
        (failure,) = self.rows("health-attempts.jsonl")
        self.assertEqual(
            (failure["source"], failure["protocol"], failure["group_id"], failure["supplier_id"]),
            ("sub2api_ops", "chat", 9, 41),
        )

    def test_settlement_after_overlap_and_reused_charge_never_counts_twice(self):
        self.native.usage = [self.usage]
        self.sample()
        for _ in range(4):
            self.now += timedelta(minutes=10)
            self.sample()
        self.buyer.items[71] = [self.bill]
        self.sample()
        (receipt,) = self.rows("native-receipts.jsonl")
        self.assertEqual(receipt["status"], "verified")

        self.now += timedelta(minutes=1)
        newer = self.now - timedelta(seconds=30)
        self.native.usage = [
            dict(
                self.usage,
                id=102,
                request_id="client:second",
                upstream_request_id="second-bill",
                created_at=stamp(newer),
            ),
            self.usage,
        ]
        self.buyer.items[71] = [dict(self.bill, request_id="second-bill", created_at=int(newer.timestamp()))]
        self.sample()
        self.assertEqual([r["status"] for r in self.rows("native-receipts.jsonl")], ["a6_request_reused"] * 2)
        self.assertFalse(any("cost_usd" in r for r in self.rows("native-receipts.jsonl")))

    def test_all_three_wire_protocols_preserve_unknown_and_zero_measurements(self):
        for mode, endpoint in (("messages", "/v1/messages"), ("responses", "/v1/responses")):
            with self.subTest(protocol=mode):
                self.scope.update(protocol=mode, native_protocol=mode)
                self.write_scope()
                self.native.usage = [
                    dict(
                        self.usage,
                        inbound_endpoint=endpoint,
                        upstream_endpoint=endpoint,
                        first_token_ms=None,
                        cache_read_tokens=0,
                        cache_creation_tokens=None,
                    )
                ]
                save_lines(
                    self.audit / (self.at.date().isoformat() + ".jsonl"),
                    [dict(self.event, protocol=mode, cached_input_tokens=0, ttft_ms=None)],
                )
                self.buyer.items[71] = [self.bill]
                self.sample()
                (row,) = self.rows("enriched.jsonl")
                self.assertEqual(row["protocol"], mode)
                self.assertEqual(row["cached_input_tokens"], 0)
                self.assertIsNone(row.get("ttft_ms"))
                self.assertEqual(row["billing_join"]["status"], "verified")

    def test_anthropic_wire_meter_tracks_cache_separately_from_openai_input(self):
        self.scope.update(protocol="messages", native_protocol="messages")
        self.write_scope()
        self.native.usage = [
            dict(
                self.usage,
                inbound_endpoint="/v1/messages",
                upstream_endpoint="/v1/messages",
                input_tokens=16,
                cache_read_tokens=4,
                cache_creation_tokens=2,
            )
        ]
        save_lines(
            self.audit / (self.at.date().isoformat() + ".jsonl"),
            [
                dict(
                    self.event,
                    protocol="messages",
                    input_tokens=16,
                    cached_input_tokens=4,
                    cache_creation_input_tokens=2,
                )
            ],
        )
        self.sample()
        (event,) = self.rows("enriched.jsonl")
        self.assertEqual(event["input_tokens"], 22)
        self.assertEqual((event["cached_input_tokens"], event["cache_creation_input_tokens"]), (4, 2))

    def test_retired_and_current_listings_of_one_supplier_keep_separate_tokens(self):
        self.scope["accounts"].append(
            dict(self.member, account_id=32, token_id=72, listing_id=52, channel_id=62)
        )
        self.write_scope()
        second = dict(
            self.usage, id=102, account_id=32, request_id="client:b", upstream_request_id="provider-b"
        )
        self.native.usage = [self.usage, second]
        self.buyer.items[71] = [self.bill]
        self.buyer.items[72] = [dict(self.bill, id=302, token_id=72, channel=62, request_id="provider-b")]
        self.sample()
        self.assertEqual(
            {(r["account_id"], r["token_id"], r["charge_id"]) for r in self.rows("native-receipts.jsonl")},
            {(31, 71, 301), (32, 72, 302)},
        )

    def test_once_entrypoint_uses_only_ledger_gets_and_separates_the_credentials(self):
        import httpx

        client_class = httpx.Client
        calls = []

        def handle(request):
            self.assertEqual(request.method, "GET")
            parts = request.url
            calls.append(parts.path)
            if parts.path.startswith("/api/v1/admin/"):
                self.assertEqual(request.headers.get("x-api-key"), "test-native-read")
                self.assertNotIn("authorization", request.headers)
                self.assertEqual(parts.params["group_id"], "9")
                data = dict(
                    total=1 if parts.path.endswith("/usage") else 0,
                    page=1,
                    page_size=100,
                    items=[self.usage] if parts.path.endswith("/usage") else [],
                )
                return httpx.Response(200, json={"code": 0, "data": data})
            self.assertNotIn("x-api-key", request.headers)
            if parts.path == "/api/status":
                self.assertNotIn("authorization", request.headers)
                return httpx.Response(200, json={"success": True, "data": {"quota_per_unit": 500000}})
            self.assertEqual(parts.path, "/api/log/self/incremental")
            self.assertEqual(
                (request.headers["authorization"], request.headers["New-Api-User"]), ("test-buyer-read", "11")
            )
            self.assertEqual(parts.params["token_id"], "71")
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "items": [self.bill],
                        "data_through": 1900000000,
                        "settlement_delay_seconds": 15,
                        "pending": False,
                        "has_more": False,
                    },
                },
            )

        config = self.state / "sampler.env"
        config.touch(mode=0o600)
        config.write_text(
            "SUB2API_ADMIN_KEY=test-native-read\nA6_USER_ID=11\nA6_SYSTEM_ACCESS_TOKEN=test-buyer-read\n"
        )
        with (
            patch.dict(os.environ, {"A6_SAMPLING_CREDENTIALS_FILE": str(config)}),
            patch.object(sampling.rc, "now_utc", return_value=self.now),
            patch.object(
                sampling.httpx,
                "Client",
                side_effect=lambda **kw: client_class(transport=httpx.MockTransport(handle), **kw),
            ),
        ):
            self.assertEqual(sampling.main(["once", "--state", str(self.state)]), 0)
        self.assertEqual(
            set(calls),
            {
                "/api/v1/admin/usage",
                "/api/v1/admin/ops/requests",
                "/api/v1/admin/ops/upstream-errors",
                "/api/status",
                "/api/log/self/incremental",
            },
        )
        (row,) = self.rows("enriched.jsonl")
        self.assertEqual(row["billing_join"]["cost_usd"], "0.00025")

    def test_recovery_scope_retains_verified_accounts_without_claiming_effective_routing(self):
        from dispatch.broker.scope import read_scopes
        from dispatch.portfolio.incumbents import operating_bindings

        report = dict(
            self.scope,
            effective=None,
            gate_enabled=True,
            preparation_plan_id="95",
            preparation={"version": 1, "bindings": [dict(self.member, state="verified")]},
        )
        self.scope = report
        self.write_scope()
        pool = read_scopes(self.state)[self.model]
        self.assertIsNone(pool.effective)
        self.assertEqual(pool.revision, report["applied_revision"])
        self.assertEqual(pool.accounts[31]["token_id"], 71)
        prepared = operating_bindings(self.state, self.model, self.scope["protocol"], desired=True)
        self.assertEqual(prepared.available, {(41, 61, 51)})
        self.assertEqual(prepared.verified, prepared.available)

        for invalid in (
            {"effective": "unknown"},
            {"gate_enabled": 1},
            {"gate_enabled": None},
            {"preparation": {"version": True}},
            {"preparation": {}},
            {"preparation": None},
            {"preparation_plan_id": 95},
            {"preparation_plan_id": "0"},
            {"preparation_plan_id": "３"},
            {"preparation_plan_id": ""},
            {"applied_revision": "BAD-REVISION"},
            {"applied_revision": None},
        ):
            with self.subTest(invalid=invalid):
                self.scope = dict(report, **invalid)
                self.write_scope()
                self.assertNotIn(self.model, read_scopes(self.state))
        self.scope = {k: v for k, v in report.items() if k != "effective"}
        self.write_scope()
        self.assertNotIn(self.model, read_scopes(self.state))

    def test_colliding_native_groups_do_not_authorize_either_model(self):
        from dispatch.broker.scope import read_scopes

        self.scope = dict(
            self.scope,
            model="second-model",
            channel_id=29,
            accounts=[dict(self.member, model="second-model", account_id=91, token_id=92)],
        )
        self.write_scope()
        self.assertFalse(read_scopes(self.state))
        self.assertEqual(self.sample()["status"], "unregistered")
        self.assertFalse(self.out.exists())

    def test_primary_alias_history_backfills_only_original_accounts_with_actual_upstream(self):
        from dispatch.broker import scope as ownership

        self.scope.update(protocol="responses", native_protocol="responses")
        added = dict(self.member, account_id=32, supplier_id=42, listing_id=52, channel_id=62, token_id=72)
        self.scope["accounts"].append(added)
        self.write_scope()
        original = self.now - timedelta(hours=2)
        alias = "a6-s41-" + self.model
        lost = dict(
            self.usage,
            model=alias,
            upstream_model=self.model,
            created_at=stamp(original),
            inbound_endpoint="/v1/responses",
            upstream_endpoint="/v1/responses",
        )
        canonical = dict(
            lost, id=102, model=self.model, request_id="client:current", upstream_request_id="new"
        )

        def rejected(i, **fields):
            return dict(lost, id=i, request_id=f"client:bad{i}", upstream_request_id=f"bad{i}") | fields

        self.native.usage = [
            canonical,
            lost,
            rejected(201, model="a6-s42-" + self.model),
            rejected(202, account_id=32, model="a6-s42-" + self.model),
            rejected(203, upstream_model=None),
            rejected(204, upstream_response_model="other"),
            rejected(205, group_id=88),
            rejected(206, channel_id=99),
            rejected(207, requested_model="other"),
            rejected(208, inbound_endpoint="/v1/messages"),
            rejected(209, upstream_endpoint="/v1/messages"),
        ]
        self.buyer.items[71] = [
            dict(self.bill, created_at=int(original.timestamp())),
            dict(self.bill, id=302, created_at=int(original.timestamp()), request_id="new"),
        ]
        history = dict(
            self.event,
            source="legacy_edge",
            request_id=digest("old-edge-id"),
            token_id=71,
            ts=stamp(original),
            ttft_ms=77,
            outcome="success",
        )
        for k in ("group_id", "protocol", "policy_channel_id", "native_client_request_id"):
            history.pop(k)
        history["billing_join"] = dict(
            status="verified",
            count_attempt=True,
            settlement="incremental",
            token_id=71,
            native_account_id=31,
            actual_channel_id=61,
            fallback_used=False,
            a6_request_sha256=digest("provider-req"),
        )
        save_lines(self.state / "enriched.jsonl", [history])
        with patch.multiple(ownership, ACTIVE_MODEL=self.model, GROUP_ID=9, CHANNEL_ID=19):
            self.sample()
            self.assertEqual([r["native_id"] for r in self.rows("native-receipts.jsonl")], [102])
            registry = self.state / "procurement-scope" / "owned.json"
            registry.parent.mkdir()
            registry.touch(mode=0o600)
            registry.write_text(
                json.dumps(
                    dict(version=1, model=self.model, group_id=9, channel_id=19, accounts=[self.member])
                )
            )
            # The first poll has passed these timestamps. Adding the legacy proof must backfill automatically.
            self.now += timedelta(minutes=20)
            for _ in range(2):
                self.sample()
                rows = self.rows("enriched.jsonl")
                self.assertEqual(len(rows), 2)
                (recovered,) = [r for r in rows if r["source"] == "legacy_edge"]
                self.assertEqual(
                    (recovered["request_id"], recovered["ttft_ms"], recovered["outcome"]),
                    (digest("req-a"), 77, "success"),
                )
                self.assertEqual(recovered["billing_join"]["cost_usd"], "0.00025")
                receipts = self.rows("native-receipts.jsonl")
                self.assertEqual({r["native_id"] for r in receipts}, {101, 102})
                self.assertTrue(all(r["status"] == "verified" and r["model"] == self.model for r in receipts))

    def test_broker_multiple_registries_hide_cross_group_and_credentials(self):
        from fastapi.testclient import TestClient
        from unittest.mock import Mock
        import httpx

        other = dict(
            self.scope,
            model="second-model",
            protocol="messages",
            native_protocol="messages",
            group_id=10,
            channel_id=20,
            accounts=[dict(self.member, model="second-model", account_id=32, token_id=72)],
        )
        self.scope = other
        self.write_scope()
        mock = Mock(
            return_value=httpx.Response(
                200, json={"code": 0, "data": {"items": [self.usage], "page": 1, "page_size": 10, "total": 1}}
            )
        )
        with httpx.Client(transport=httpx.MockTransport(mock)) as upstream:
            app = read_broker.create_app(self.state, "up-native", "view-local", client=upstream)
            with TestClient(app) as client:
                endpoint = "/api/v1/admin/usage?group_id=9&account_id=31&page=1&page_size=10"
                self.assertEqual(client.get(endpoint).status_code, 401)
                auth = {"x-api-key": "view-local"}
                data = client.get(endpoint, headers=auth)
                self.assertEqual(data.status_code, 200)
                self.assertEqual(data.json()["data"]["items"][0]["first_token_ms"], 135)
                self.assertNotIn("secret", data.text)
                self.assertNotIn("req-a", data.text)
                self.assertEqual(
                    client.get(endpoint.replace("account_id=31", "account_id=32"), headers=auth).status_code,
                    403,
                )
                self.assertEqual(client.post(endpoint, headers=auth).status_code, 405)
                self.assertEqual(mock.call_count, 1)

    def test_monitor_fence_blocks_once_health_and_startup_after_claim(self):
        from dispatch.monitor.configure import initialize
        from unittest.mock import patch

        root = initialize(self.state / "legacy")
        config = root / "private/monitor.json"
        settings = runner.Settings(config)
        app = runner.Monitor(settings)
        runner.rc.atomic_json(
            settings.state / "exposure-owner.json",
            {
                "version": 1,
                "model": settings.model,
                "group_id": settings.group,
                "channel_id": settings.data["channel_id"],
                "protocol": "responses",
                "owner": "procurement-worker",
                "claimed_at": stamp(self.now),
            },
        )
        with patch.object(app, "_cycle") as remote:
            with self.assertRaises(ValueError):
                app.cycle()
            remote.assert_not_called()
        with patch.object(app, "audit") as audit:
            with self.assertRaises(ValueError):
                app.health()
            audit.assert_not_called()
        p = settings.state / "reconciler.json"
        old = p.stat().st_mtime_ns
        self.assertEqual(runner.main(["--config", str(config), "once"]), 1)
        self.assertEqual(p.stat().st_mtime_ns, old)
        self.assertEqual(runner.main(["--config", str(config), "status"]), 0)
