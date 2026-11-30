import hashlib
import json
import tempfile
import unittest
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
        self.scope, first = other, self.scope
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
