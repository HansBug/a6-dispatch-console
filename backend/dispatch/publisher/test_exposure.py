"""Exercise the real publication sequence against independent A6 and Sub2API doubles."""

import copy
import fcntl
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from dispatch import a6_bind, native_pool
from dispatch.procurement.test_continuous import OWNER, SpotExchange, SpotNative, quote


class Exchange(SpotExchange):
    def __init__(self, model, protocol):
        super().__init__(
            {
                sid: dict(quote(sid, time.time()), model_name=model, test_endpoint=protocol)
                for sid in range(1, 7)
            }
        )
        self.fail_batch = self.fail_pin = False
        self.tokens.clear()
        self.pins.clear()
        self.add(40, {"name": "unrelated", "model_limits": "unrelated", "remain_quota": 90})

    def add_pin(self, tid, sid):
        super().add_pin(tid, sid)
        self.pins[tid]["model_name"] = self.offers[sid]["model_name"]

    def call(self, method, path, query=None, body=None, extra_headers=None):
        result = super().call(method, path, query, body, extra_headers)
        if path.endswith("/routes") and result:
            result[0]["model_name"] = query["model"]
        return result


class Gateway(SpotNative):
    def __init__(self):
        super().__init__()
        self.fail_stage = self.fail_join = False
        self.trace = []
        self.capability = 1

    def pages(self, path, **query):
        if path == "/admin/groups":
            return [{"id": 999, "name": "ordinary default"}] + (
                [copy.deepcopy(self.group)] if self.group else []
            )
        return super().pages(path, **query)

    def call(self, method, path, body=None):
        if method != "GET":
            self.trace.append((method, path, copy.deepcopy(body)))
        if method == "PUT" and path.startswith("/admin/groups/"):
            self.group.update(copy.deepcopy(body))
            return copy.deepcopy(self.group)
        if method == "GET" and path.startswith("/admin/groups/"):
            row = {"id": 999} if path == "/admin/groups/999" else super().call(method, path, body)
            return {
                **row,
                **({"a6_procurement_gate_version": self.capability} if self.capability is not None else {}),
            }
        return super().call(method, path, body)


def plan_for(api, model, protocol, weights=(0.75, 0.25)):
    rows = []
    for sid, share in enumerate(weights, 1):
        row = api.offers[sid]
        rows.append(
            {k: row[k] for k in (*native_pool.IDENTITY, *a6_bind.TERMS)}
            | {
                "model": model,
                "price_micros": {k: row[k] for k in a6_bind.PRICE_FIELDS},
                "share": share,
                "role": "primary" if share else "standby",
                "domain": str(sid),
            }
        )
    return {
        "model": model,
        "protocol": protocol,
        "accounts": rows,
        "feasible": True,
        "asof": int(time.time()),
        "expires_at": int(time.time()) + 900,
        "merchant_cap": 1.0,
        "failovers": {"1": {"weights": {"2": 1.0}}, "2": {"weights": {"1": 1.0}}},
    }


class ExposureTests(unittest.TestCase):
    def test_buyer_rejection_inside_successful_http_retains_the_sanitized_status_and_stage(self):
        import io
        from dispatch.exposure import preparation

        client = a6_bind.API("1", "test")
        response = io.BytesIO(b'{"success":false,"code":"token_batch_unconfirmed","message":"private text"}')
        response.status = 200
        with (
            patch.object(client.opener, "open", return_value=response),
            self.assertRaises(a6_bind.APIError) as caught,
        ):
            client.call("POST", "/api/token/batch-create", body={"tokens": []})
        self.assertEqual(caught.exception.http_status, 200)
        self.assertEqual(preparation.phase(caught.exception), "token_issue")
        self.assertNotIn("private text", str(caught.exception))

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.model = "Exact.Model"

    def make(self, protocol):
        from dispatch.exposure.controller import Exposure

        self.native = Gateway()
        self.api = Exchange(self.model, protocol)
        self.plan = plan_for(self.api, self.model, protocol)
        return Exposure(
            self.root / "private",
            self.root / "state",
            self.model,
            protocol,
            admin=self.native,
            buyer=self.api,
            owner=OWNER,
        )

    def test_factory_dark_by_default(self):
        from dispatch.publisher.exposure import reconcile_exposure

        with patch.dict("os.environ", {}, clear=True):
            result = reconcile_exposure(self.model, "responses", False, None, None)
            self.assertIs(result["effective"], False)
            self.assertEqual(result["status"], "closed")
            wanted = reconcile_exposure(self.model, "responses", True, "p1", {})
            self.assertIsNone(wanted["effective"])
            self.assertEqual(wanted["reason"], "worker_not_configured")
            self.assertIs(wanted.get("no_mutation_attempted"), True)

    def test_native_gate_weights_and_reopening_on_all_protocols(self):
        for protocol, native, platform in [
            ("chat", "chat_completions", "openai"),
            ("messages", "messages", "anthropic"),
            ("responses", "responses", "openai"),
        ]:
            with self.subTest(protocol=protocol):
                self.model = "Case." + protocol
                worker = self.make(protocol)
                result = worker.run(True, "plan-one", self.plan)
                self.assertEqual(result["status"], "open", result)
                self.assertEqual(result["applied_plan_id"], "plan-one")
                self.assertEqual(self.native.group["description"], "a6-procurement:v1")
                self.assertEqual(self.native.group["model_allowlist"]["models"], [self.model])
                head = self.native.channels[0]["features_config"]["a6_dispatch"]["models"][self.model]
                self.assertIs(head["enabled"], True)
                self.assertEqual(head["protocol"], native)
                self.assertEqual([m["share"] for m in head["members"].values()], [0.75, 0.25])
                self.assertEqual([a["supplier_id"] for a in result["accounts"]], [1, 2])
                for row in self.native.accounts.values():
                    self.assertEqual(row["platform"], platform)
                    self.assertEqual(row["credentials"]["model_mapping"], {self.model: self.model})
                    self.assertEqual(row["extra"]["a6_pool"]["protocol"], native)
                    self.assertEqual(
                        row["credentials"]["base_url"],
                        native_pool.A6_BASE_URL.removesuffix("/v1")
                        if protocol == "messages"
                        else native_pool.A6_BASE_URL,
                    )
                first_channel = next(body for _, path, body in self.native.trace if path == "/admin/channels")
                self.assertIs(
                    first_channel["features_config"]["a6_dispatch"]["models"][self.model]["enabled"], False
                )
                first_import = next(
                    body for _, path, body in self.native.trace if path == "/admin/accounts/data"
                )
                self.assertNotIn("concurrency", first_import["data"]["accounts"][0])
                version = head["revision"]
                writes = len(self.native.trace)
                again = worker.run(True, "plan-one", self.plan)
                self.assertEqual(again["applied_revision"], version)
                self.assertEqual(len(self.native.trace), writes)
                old_keys = copy.deepcopy(self.api.tokens)
                close = worker.run(False, None, None)
                self.assertIs(close["effective"], False)
                self.assertEqual(close["reason"], "closed_inflight_possible")
                self.assertIs(
                    self.native.channels[0]["features_config"]["a6_dispatch"]["models"][self.model][
                        "enabled"
                    ],
                    False,
                )
                again = worker.run(True, "plan-two", plan_for(self.api, self.model, protocol, (0.3, 0.7)))
                self.assertEqual(again["applied_plan_id"], "plan-two")
                self.assertEqual([a["share"] for a in again["accounts"]], [0.3, 0.7])
                self.assertEqual(self.api.tokens, old_keys)
                state = next(
                    p
                    for p in (self.root / "state").glob("*.json")
                    if json.loads(p.read_text())["model"] == self.model
                )
                self.assertNotIn("sk-", state.read_text())
                self.assertNotIn("api_key", state.read_text())

    def test_lost_batch_receipt_and_price_change_never_expose_partial_generation(self):
        worker = self.make("chat")
        self.api.fail_batch = True
        stopped = worker.run(True, "plan-one", self.plan)
        self.assertIs(stopped["effective"], False)
        self.assertEqual(stopped["status"], "pending")
        self.assertEqual(len(self.api.receipts), 1)
        self.assertIs(worker.run(True, "plan-one", self.plan)["effective"], True)
        self.assertEqual(len(self.api.receipts), 2)
        self.api.offers[1]["output_price_micros"] += 100
        result = worker.run(True, "different", self.plan)
        self.assertEqual(result["reason"], "price_changed")
        self.assertNotEqual(result["applied_plan_id"], "different")

    def test_incumbent_commit_precedes_isolated_candidate_orders_and_retries_the_same_transaction(self):
        from dispatch import a6_provision

        worker = self.make("responses")
        opened = worker.run(True, "original", self.plan)
        initial = {r["supplier_id"]: r["account_id"] for r in opened["accounts"]}
        targets = plan_for(self.api, self.model, "responses", (0.35, 0.35, 0.2, 0.1))["accounts"][2:]
        plan = {**plan_for(self.api, self.model, "responses", (0.4, 0.6)), "enrollment_targets": targets}
        checkpoints, attempts = [], []

        def acknowledge(report):
            scope = json.loads((worker.state / (worker.slug + ".json")).read_text())
            self.assertEqual(scope["applied_plan_id"], "executable")
            self.assertEqual(report["applied_revision"], scope["applied_revision"])
            self.assertEqual(
                set(
                    self.native.channels[0]["features_config"]["a6_dispatch"]["models"][self.model][
                        "account_ids"
                    ]
                ),
                set(initial.values()),
            )
            checkpoints.append(report["applied_plan_id"])

        worker.on_applied = acknowledge
        real = self.api.call

        def reject_one(method, path, query=None, body=None, extra_headers=None):
            if path == a6_provision.BATCH and body["tokens"][0]["name"].endswith("-s3"):
                self.assertEqual(checkpoints, ["executable"] * (len(attempts) + 1))
                attempts.append(extra_headers["Idempotency-Key"])
                raise a6_bind.APIError(
                    "POST /api/token/batch-create HTTP 429 (access_token_rate_limit_reached)", 429
                )
            return real(method, path, query, body, extra_headers)

        with (
            patch.object(self.api, "call", reject_one),
            patch("dispatch.exposure.preparation.RETRY_SECONDS", 0),
        ):
            for _ in range(2):
                report = worker.run(True, "executable", plan)
                self.assertEqual(
                    (report["status"], report["effective"], report["reason"]),
                    ("open", True, "enrollment_pending"),
                )
                self.assertEqual(report["applied_plan_id"], "executable")
                self.assertEqual(
                    [(r["supplier_id"], r["state"]) for r in report["enrollment"]],
                    [(3, "pending"), (4, "ready")],
                )
        self.assertEqual(len(attempts), 2)
        self.assertEqual(len(set(attempts)), 1)
        scope = json.loads((worker.state / (worker.slug + ".json")).read_text())
        self.assertEqual(
            [(r["supplier_id"], r["share"], r["account_id"]) for r in scope["accounts"][:2]],
            [(1, 0.4, initial[1]), (2, 0.6, initial[2])],
        )
        self.assertEqual(
            (
                scope["accounts"][-1]["supplier_id"],
                scope["accounts"][-1]["state"],
                scope["accounts"][-1]["applied_revision"],
            ),
            (4, "excluded", None),
        )
        self.assertTrue(scope["accounts"][-1]["pin_verified_at"])
        self.assertEqual(
            [b["supplier_id"] for b in scope["preparation"]["bindings"] if b["state"] == "verified"],
            [1, 2, 4],
        )
        private = json.loads(worker.path.read_text())
        self.assertEqual(private["binding_checks"]["3:30:300"]["provider"]["http_status"], 429)
        self.assertEqual(private["binding_checks"]["3:30:300"]["provider"]["phase"], "token_issue")
        self.assertEqual(
            private["binding_checks"]["3:30:300"]["provider"]["code"], "access_token_rate_limit_reached"
        )
        self.assertNotIn("access_token_rate_limit_reached", json.dumps(scope))
        repaired = worker.run(True, "executable", plan)
        self.assertIsNone(repaired["reason"])
        self.assertEqual([r["state"] for r in repaired["enrollment"]], ["ready", "ready"])
        self.assertEqual(len(self.api.receipts), 4)

    def test_bounded_preparation_yields_the_next_publication_even_if_a_provider_stalls(self):
        from dispatch import a6_provision
        from dispatch.exposure import preparation

        worker = self.make("responses")
        worker.run(True, "old", self.plan)
        plan = {
            **self.plan,
            "enrollment_targets": plan_for(self.api, self.model, "responses", (0.3, 0.3, 0.4))["accounts"][
                2:
            ],
        }
        real = self.api.call
        calls = []

        def stalled(method, path, query=None, body=None, extra_headers=None):
            if path == a6_provision.BATCH:
                calls.append(extra_headers["Idempotency-Key"])
                time.sleep(3)
            return real(method, path, query, body, extra_headers)

        with patch.object(self.api, "call", stalled), patch.object(preparation, "SECONDS_PER_RUN", 0.08):
            started = time.monotonic()
            report = worker.run(True, "renewal", plan)
            self.assertLess(time.monotonic() - started, 2.0)
            self.assertEqual(report["applied_plan_id"], "renewal")
            self.assertEqual(report["enrollment"][0]["reason"], "preparation_timeout")
            newer = worker.run(True, "next", plan)
            self.assertEqual(newer["applied_plan_id"], "next")
        self.assertEqual(len(calls), 1)

    def test_readoption_retains_unconfirmed_alternative_and_keeps_using_the_incumbent(self):
        from dispatch.exposure import buyer

        worker, _ = self.legacy()
        worker.private.mkdir(mode=0o700)
        worker.read()
        candidate = {"supplier_id": 1, "channel_id": 989, "listing_id": 987}
        reserved = {**buyer.new_record(self.model, candidate), "attempted_at": int(time.time()) - 10}
        worker.record["bindings"][buyer.identity(candidate)] = reserved
        worker.save()
        before = copy.deepcopy(self.api.tokens)
        report = worker.run(True, "reacquired", self.plan)
        self.assertEqual(report["applied_plan_id"], "reacquired", report)
        self.assertEqual(worker.record["bindings"]["1:989:987"], reserved)
        self.assertEqual(self.api.tokens, before)

    def test_healthy_supplier_keeps_its_exact_native_credential_during_market_replacement(self):
        worker = self.make("chat")
        old = worker.run(True, "incumbent", self.plan)
        before = copy.deepcopy(self.api.tokens)
        changed = {**self.plan["accounts"][0], "channel_id": 989, "listing_id": 987}
        report = worker.run(True, "renewed", {**self.plan, "enrollment_targets": [changed]})
        self.assertEqual((report["status"], report["applied_plan_id"]), ("open", "renewed"))
        self.assertEqual(report["enrollment"][0]["reason"], "incumbent_binding")
        self.assertEqual(
            [r["account_id"] for r in report["accounts"]], [r["account_id"] for r in old["accounts"]]
        )
        bad_plan = {**self.plan, "accounts": [changed, self.plan["accounts"][1]]}
        refused = worker.run(True, "replacement", bad_plan)
        self.assertEqual(refused["reason"], "incumbent_binding")
        self.assertEqual(refused["applied_plan_id"], "renewed")
        self.assertEqual(self.api.tokens, before)
        self.assertNotIn("1:989:987", worker.record["bindings"])

    def test_partial_first_registration_exports_only_the_confirmed_native_binding(self):
        from dispatch import a6_provision

        worker = self.make("messages")
        real = self.api.call

        def refuse_second(method, path, query=None, body=None, extra_headers=None):
            if path == a6_provision.BATCH and body["tokens"][0]["name"].endswith("-s2"):
                raise a6_bind.APIError("POST /api/token/batch-create rejected (temporarily_unavailable)")
            return real(method, path, query, body, extra_headers)

        with patch.object(self.api, "call", refuse_second):
            report = worker.run(True, "first", self.plan)
        self.assertIs(report["effective"], False)
        self.assertIsNone(report["applied_plan_id"])
        scope = json.loads((worker.state / (worker.slug + ".json")).read_text())
        self.assertIs(scope["effective"], False)
        self.assertIs(scope["preparation"]["bootstrap_pending"], True)
        self.assertEqual(
            [(r["supplier_id"], r["state"]) for r in scope["preparation"]["bindings"]], [(1, "verified")]
        )
        self.assertEqual(scope["accounts"][0]["share"], 0)
        self.assertIsNone(scope["accounts"][0]["applied_revision"])

    def test_zero_executable_recovery_verifies_existing_or_new_bindings_without_replacing_native_allocation(
        self,
    ):
        worker = self.make("responses")
        old = worker.run(True, "incumbent", self.plan)
        head = copy.deepcopy(self.native.channels[0])
        before = copy.deepcopy(self.api.pins)
        old_tokens = [r["token_id"] for r in old["accounts"]]
        for tid in old_tokens:
            del self.api.pins[tid]
        invalidated = worker.run(True, "unready", self.plan)
        self.assertEqual(invalidated["reason"], "binding_unverified")
        self.assertTrue(invalidated["replan_required"])
        alternative = plan_for(self.api, self.model, "responses", (0.3, 0.3, 0.4))["accounts"][2]
        recovery = {
            "attempt_id": 95,
            "model": self.model,
            "protocol": "responses",
            "asof": self.plan["asof"],
            "expires_at": self.plan["expires_at"],
            "enrollment_targets": [alternative],
            "binding_rechecks": self.plan["accounts"][:1],
        }
        checkpoints = []
        worker.on_applied = lambda report: checkpoints.append(
            (report["applied_plan_id"], report["preparation_plan_id"])
        )
        report = worker.run(True, None, None, recovery=recovery)
        self.assertEqual(checkpoints, [("incumbent", "95")])
        self.assertEqual(report["preparation_plan_id"], "95")
        self.assertNotEqual(report["status"], "open")
        self.assertEqual(report["applied_plan_id"], "incumbent")
        self.assertIsNot(report["effective"], True)
        self.assertEqual(self.native.channels[0], head)
        self.assertTrue(all(tid not in self.api.pins for tid in old_tokens))
        results = {r["supplier_id"]: r["state"] for r in report["enrollment"]}
        self.assertEqual(results, {1: "pending", 3: "ready"})
        self.assertEqual(len(self.api.tokens), 4)  # includes the unrelated pre-existing token
        self.api.pins[old_tokens[0]] = before[old_tokens[0]]
        worker.record["preparation_orders"]["1:10:100"]["retry_at"] = 0
        worker.save()
        restored = worker.run(True, None, None, recovery=recovery)
        self.assertEqual(
            {r["supplier_id"]: r["state"] for r in restored["enrollment"]}, {1: "ready", 3: "ready"}
        )
        self.assertEqual(self.native.channels[0], head)
        self.assertEqual(len(self.api.tokens), 4)
        invalid = {
            **recovery,
            "expires_at": int(time.time()) - 1,
            "enrollment_targets": [self.plan["accounts"][1]],
        }
        stopped = worker.run(True, None, None, recovery=invalid)
        self.assertEqual(stopped["reason"], "stale_plan")

    def test_interrupted_staging_preserves_committed_slots_and_retry_finishes(self):
        worker = self.make("responses")
        original = worker.run(True, "old", self.plan)
        newer = plan_for(self.api, self.model, "responses", (0.1, 0.9))
        real_call = self.native.call

        def interrupt(method, path, body=None):
            if method == "PUT" and path.startswith("/admin/channels/"):
                raise native_pool.PoolError("timeout before commit")
            return real_call(method, path, body)

        with patch.object(self.native, "call", interrupt):
            report = worker.run(True, "new", newer)
        self.assertEqual(report["applied_revision"], original["applied_revision"])
        self.assertTrue(
            all(
                r["extra"]["a6_dispatch_previous"]["revision"] == original["applied_revision"]
                for r in self.native.accounts.values()
            )
        )
        self.assertEqual(worker.run(True, "new", newer)["applied_plan_id"], "new")

    def test_untracked_native_credential_and_operator_down_cannot_be_published(self):
        worker = self.make("responses")
        initial = worker.run(True, "old", self.plan)
        self.assertTrue(initial["effective"], initial)
        self.native.accounts[1]["credentials"]["api_key"] = "sk-not-the-verified-token"
        result = worker.run(True, "new", self.plan)
        self.assertEqual(result["reason"], "binding_unverified")
        self.assertNotEqual(result["applied_plan_id"], "new")
        self.native.accounts[1]["credentials"]["api_key"] = "sk-local-control-fixture-41"
        self.native.accounts[1]["schedulable"] = False
        result = worker.run(True, "new", self.plan)
        self.assertEqual(result["reason"], "native_member_unavailable")
        self.assertFalse(self.native.accounts[1]["schedulable"])

    def test_foreign_native_group_and_cancelled_intent_cannot_acquire_keys(self):
        worker = self.make("messages")
        worker.guard = lambda: False
        self.assertEqual(worker.run(True, "new", self.plan)["reason"], "superseded")
        self.assertFalse(self.native.trace)
        self.assertFalse(self.api.receipts)
        worker.guard = lambda: True
        self.plan["expires_at"] = int(time.time()) - 1
        self.assertEqual(worker.run(True, "new", self.plan)["reason"], "stale_plan")
        self.assertFalse(self.api.receipts)

    def legacy(self):
        from dispatch.exposure.controller import Exposure
        from dispatch.procurement import store

        old = self.make("responses")
        receipt = old.run(True, "legacy", self.plan)
        self.assertTrue(receipt["effective"], receipt)
        model = self.model
        native = self.native
        old_group, old_channel = native.group["id"], native.channels[0]["id"]
        native.group["description"] = "operator's original group"
        cfg = native.channels[0]["features_config"]["a6_dispatch"]
        del cfg["protocol"]
        head = cfg["models"][model]
        for field in ("enabled", "protocol", "plan_id"):
            del head[field]
        root = self.root / "legacy"
        private = root / "private" / "procurement"
        private.mkdir(parents=True, mode=0o700)
        state = root / "state"
        state.mkdir(mode=0o700)
        accounts, tokens, keys, records = [], {}, {}, {}
        for row in receipt["accounts"]:
            sid, aid, tid = str(row["supplier_id"]), row["account_id"], row["token_id"]
            del native.accounts[aid]["extra"]["a6_pool"]["protocol"]
            native.accounts[aid]["concurrency"] = 13
            native.accounts[aid]["extra"]["quota_limit"] = 99.25
            accounts.append(
                {
                    k: row[k]
                    for k in (*native_pool.IDENTITY, "model", "account_id", *a6_bind.TERMS, "price_micros")
                }
            )
            tokens[sid], keys[sid] = tid, native.accounts[aid]["credentials"]["api_key"]
            records[sid] = {"token_id": tid, "name": self.api.tokens[tid]["name"]}
        docs = {
            "plan": {"version": 1, "model": model, "protocol": "responses", "accounts": accounts},
            "keys": keys,
            "tokens": tokens,
            "ledger": {"version": 1, "owner": OWNER, "accounts": records},
            "import": {"accounts": []},
        }
        store.commit(private, docs)
        store.write_scope(state, store.scope_document(accounts, model, old_group, old_channel))
        return Exposure(
            self.root / "new-owner",
            self.root / "new-scopes",
            model,
            "responses",
            admin=native,
            buyer=self.api,
            owner=OWNER,
            primary=True,
            legacy_root=root,
            group_id=old_group,
            channel_id=old_channel,
        ), docs

    def test_takeover_uses_existing_tokens_and_preserves_operator_settings(self):
        import datetime
        from dispatch import reconcile

        worker, docs = self.legacy()
        before = copy.deepcopy(self.api.tokens)
        # Old continuous observation can be newer than this market snapshot.
        legacy_head = self.native.channels[0]["features_config"]["a6_dispatch"]["models"][self.model]
        legacy_head["observed_at"] = reconcile.stamp(reconcile.now_utc() - datetime.timedelta(microseconds=5))
        self.native.trace.clear()
        report = worker.run(True, "official-plan", self.plan)
        self.assertEqual(report["applied_plan_id"], "official-plan", report)
        self.assertEqual(self.api.tokens, before)
        self.assertFalse(any(p == "/admin/accounts/data" for _, p, _ in self.native.trace))
        for ac in self.native.accounts.values():
            self.assertEqual(ac["concurrency"], 13)
            self.assertEqual(ac["extra"]["quota_limit"], 99.25)
        self.assertTrue((worker.legacy_root / "state/exposure-owner.json").is_file())
        self.assertFalse(worker.run(False, None, None)["effective"])
        self.assertTrue(worker.run(True, "reopened", self.plan)["effective"])

    def test_live_legacy_lock_and_foreign_credential_prevent_transfer(self):
        worker, docs = self.legacy()
        self.native.trace.clear()
        state = worker.legacy_root / "state"
        with (state / ".watch.lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(worker.run(False, None, None)["reason"], "legacy_writer")
        self.assertFalse((state / "exposure-owner.json").exists())
        self.native.accounts[1]["credentials"]["api_key"] = "sk-other-credential"
        self.assertEqual(worker.run(False, None, None)["reason"], "binding_unverified")
        self.assertFalse(self.native.trace)
        self.assertFalse((state / "exposure-owner.json").exists())

    def test_initial_legacy_observation_and_resume_after_marker_write_failure(self):
        worker, docs = self.legacy()
        legacy = worker.legacy_root
        worker.legacy_root = None
        self.native.trace.clear()
        report = worker.run(True, "new", self.plan)
        self.assertEqual(report["status"], "legacy")
        self.assertIsNone(report["applied_plan_id"])
        self.assertFalse(self.native.trace)
        worker.legacy_root = legacy
        real = self.native.call

        def fail_once(method, path, body=None):
            result = real(method, path, body)
            if method == "PUT" and path.startswith("/admin/groups/"):
                raise native_pool.PoolError("lost group marker acknowledgement")
            return result

        with patch.object(self.native, "call", fail_once):
            report = worker.run(False, None, None)
        self.assertEqual(report["reason"], "native_unavailable")
        self.assertTrue((legacy / "state/exposure-owner.json").exists())
        report = worker.run(False, None, None)
        self.assertIs(report["effective"], False, report)
        self.assertTrue(worker.run(True, "new", self.plan)["effective"])

    def test_off_after_failed_group_write_creates_nothing(self):
        worker = self.make("messages")
        real = self.native.call

        def reject(method, path, body=None):
            if path == "/admin/groups" and method == "POST":
                raise native_pool.PoolError("timeout before creation")
            return real(method, path, body)

        with patch.object(self.native, "call", reject):
            worker.run(True, "first", self.plan)
        report = worker.run(False, None, None)
        self.assertIs(report["effective"], False)
        self.assertFalse(self.native.group)
        self.assertFalse(self.native.channels)
        self.assertFalse(self.api.receipts)

    def test_revised_price_restores_held_route(self):
        worker = self.make("chat")
        initial = worker.run(True, "first", self.plan)
        self.assertTrue(initial["effective"])
        self.api.offers[1]["input_price_micros"] *= 2
        tid = initial["accounts"][0]["token_id"]
        self.api.pins[tid]["current_input_price_micros"] = self.api.offers[1]["input_price_micros"]
        self.assertEqual(worker.run(True, "old-price", self.plan)["reason"], "price_changed")
        self.assertTrue(self.native.accounts[1]["extra"]["a6_dispatch_health"])
        updated = worker.run(True, "new-price", plan_for(self.api, self.model, "chat", (0.4, 0.6)))
        self.assertEqual(updated["applied_plan_id"], "new-price", updated)
        self.assertIsNone(self.native.accounts[1]["extra"].get("a6_dispatch_health"))

    def test_absence_after_a_lost_registration_requires_native_listing(self):
        from dispatch.publisher.exposure import reconcile_exposure

        made = self.make("responses")
        made.run(True, "first", self.plan)
        with patch.dict("os.environ", {}, clear=True):
            unknown = reconcile_exposure(self.model, "responses", False, None, None, verify_absence=True)
            self.assertIsNone(unknown["effective"])
            self.assertEqual(unknown["reason"], "worker_not_configured")
        settings = {
            "SUB2API_ADMIN_KEY": "local-fixture",
            "A6_EXPOSURE_PRIVATE_DIR": str(self.root / "elsewhere"),
            "A6_EXPOSURE_STATE_DIR": str(self.root / "state"),
        }
        with (
            patch.dict("os.environ", settings, clear=True),
            patch("dispatch.native_pool.Admin", return_value=self.native),
        ):
            blocked = reconcile_exposure(self.model, "responses", False, None, None, verify_absence=True)
            self.assertIsNone(blocked["effective"])
            self.assertEqual(blocked["reason"], "ownership_conflict")
            missing = reconcile_exposure("Another-Model", "responses", False, None, None, verify_absence=True)
            self.assertIs(missing["effective"], False)
            closed = reconcile_exposure(
                self.model,
                "responses",
                False,
                None,
                None,
                verify_absence=True,
                group_id=made.record["group_id"],
                channel_id=made.record["channel_id"],
            )
            self.assertIsNone(closed["effective"])

    def test_native_credential_alone_can_close_an_established_group(self):
        from dispatch.publisher.exposure import reconcile_exposure

        worker = self.make("chat")
        report = worker.run(True, "actual", self.plan)
        with (
            patch.dict(
                "os.environ",
                {
                    "A6_EXPOSURE_PRIVATE_DIR": str(worker.private),
                    "A6_EXPOSURE_STATE_DIR": str(worker.state),
                    "SUB2API_ADMIN_KEY": "fixture",
                },
                clear=True,
            ),
            patch("dispatch.native_pool.Admin", return_value=self.native),
        ):
            closed = reconcile_exposure(
                self.model,
                "chat",
                False,
                None,
                None,
                group_id=report["group_id"],
                channel_id=report["channel_id"],
                verify_absence=True,
            )
        self.assertIs(closed["effective"], False, closed)

    def test_quote_only_model_reaches_native_through_real_optimizer_and_stops_on_live_circuit(self):
        from dispatch import model_planning

        now = int(time.time())
        worker = self.make("messages")
        offer = self.api.offers[1]
        offer.update(
            authenticity_guaranteed=False,
            authenticity_guarantee_badge_key="none",
            p50_ttft_ms=None,
            b24=[],
            last_success_at=None,
        )
        meta = {
            "count": 1,
            "total": 1,
            "asof": now,
            "effective_query": {
                "model": self.model,
                "page": 1,
                "page_size": 100,
                "route_status": "all",
                "exclude_unavailable": False,
                "include_seed": True,
                "supplier_id": 0,
                "channel_id": 0,
            },
        }
        snap = {
            "schema": 1,
            "scope": "full_public_search",
            "model": self.model,
            "asof": now,
            "asof_end": now,
            "exact_listings": 1,
            "public_search_total": 1,
            "items": [offer],
            "pages": [meta],
            "bulk": {**meta, "effective_query": {**meta["effective_query"], "page_size": 500}},
        }
        with (
            patch.object(model_planning.Collector, "collect", return_value=snap),
            patch.object(model_planning.Collector, "catalog", return_value={}),
        ):
            generation = model_planning.compute_model_plan(self.model, "messages", state_root=self.root)
        self.assertEqual(generation["status"], "ready", generation)
        plan = generation["plan"]
        self.assertEqual(plan["continuity_state"], "degraded")
        self.assertIn("market_badge_below_preference", plan["continuity_reasons"])
        report = worker.run(True, "unmeasured", plan)
        self.assertEqual(report["status"], "open", report)
        self.assertEqual(report["accounts"][0]["share"], 1)
        offer["circuit_status"] = {"state": "open"}
        inaccessible = worker.run(True, "superseding", plan)
        self.assertEqual(inaccessible["reason"], "binding_unverified")
        self.assertNotEqual(inaccessible["applied_plan_id"], "superseding")

    def test_legacy_unfinished_orders_are_reserved_and_resume_with_the_original_receipt(self):
        from dispatch.procurement import spot_a6, store

        worker, docs = self.legacy()
        temp = worker.legacy_root / "private" / "procurement"
        pending = {}
        for sid in (3, 4):
            candidate = {k: self.api.offers[sid][k] for k in native_pool.IDENTITY}
            item = spot_a6.new_item(self.model, candidate)
            started = int(time.time()) - (100 if sid == 3 else 100000)
            tx = {
                "id": (str(sid) * 48),
                "model": self.model,
                "item": item,
                "candidate": candidate,
                "token_id": None,
                "attempted_at": started,
            }
            pending[str(sid)] = tx
            if sid == 3:
                self.api.add(77, {**item, "created_time": started})
        store.write(
            temp / "continuous-enrollments.json",
            {
                "version": 1,
                "model": self.model,
                "profile": "continuous",
                "group_id": worker.gid,
                "channel_id": worker.cid,
                "owner": OWNER,
                "pending": pending,
            },
        )
        before = len(self.api.receipts)
        report = worker.run(True, "takeover", self.plan)
        self.assertEqual(report["applied_plan_id"], "takeover", report)
        self.assertEqual(len(self.api.receipts), before)
        inherited = worker.record["bindings"]
        self.assertEqual(inherited["3:30:300"]["token_id"], 77)
        self.assertEqual(inherited["4:40:400"]["id"], "4" * 48)

        def substitute(sid):
            plan = copy.deepcopy(self.plan)
            old = plan["accounts"][1]
            off = self.api.offers[sid]
            old.update(
                {k: off[k] for k in native_pool.IDENTITY},
                domain=str(sid),
                price_micros={k: off[k] for k in a6_bind.PRICE_FIELDS},
            )
            plan["failovers"] = {"1": {"weights": {str(sid): 1}}, str(sid): {"weights": {"1": 1}}}
            return plan

        resumed = worker.run(True, "include-old-order", substitute(3))
        self.assertEqual(resumed["applied_plan_id"], "include-old-order", resumed)
        self.assertEqual(len(self.api.receipts), before)
        self.assertEqual(self.api.pins[77]["supplier_id"], 3)
        expired = worker.run(True, "expired-uncertain-order", substitute(4))
        self.assertNotEqual(expired["applied_plan_id"], "expired-uncertain-order")
        self.assertEqual(len(self.api.receipts), before)

    def test_channel_timeout_after_commit_is_resolved_from_native_readback(self):
        worker = self.make("responses")
        original = self.native.call

        def lose_result(method, path, body=None):
            value = original(method, path, body)
            if method == "PUT" and path.startswith("/admin/channels/"):
                raise native_pool.PoolError("lost response after committed native write")
            return value

        with patch.object(self.native, "call", lose_result):
            done = worker.run(True, "one", self.plan)
        self.assertEqual(done["status"], "open", done)
        self.assertEqual(done["applied_plan_id"], "one")

    def test_foreign_health_hold_and_changed_instance_cannot_be_published(self):
        worker = self.make("chat")
        self.native.base = "https://gateway-one.invalid/api/v1"
        initial = worker.run(True, "valid", self.plan)
        self.assertTrue(initial["effective"])
        row = self.native.accounts[1]
        hold = {
            "version": 1,
            "model": self.model,
            "supplier_id": 1,
            "channel_id": 10,
            "listing_id": 100,
            "until": "9999-01-01T00:00:00Z",
        }
        row["extra"]["a6_dispatch_health"] = hold
        result = worker.run(True, "unavailable", self.plan)
        self.assertEqual(result["reason"], "native_member_unavailable")
        self.assertEqual(row["extra"]["a6_dispatch_health"], hold)
        self.native.base = "https://gateway-two.invalid/api/v1"
        before = len(self.native.trace)
        mismatch = worker.run(False, None, None)
        self.assertEqual(mismatch["reason"], "ownership_conflict")
        self.assertEqual(len(self.native.trace), before)

    def test_binary_gate_capability_precedes_registration_and_protects_after_downgrade(self):
        worker = self.make("messages")
        for invalid in (None, 0, True, "1", 2):
            with self.subTest(capability=invalid):
                self.native.capability = invalid
                report = worker.run(True, "one", self.plan)
                self.assertEqual(report["reason"], "incompatible_gateway", report)
                self.assertIsNone(report["effective"])
                self.assertFalse(self.native.trace)
                self.assertFalse(self.api.receipts)
        self.native.capability = 1
        self.assertTrue(worker.run(True, "one", self.plan)["effective"])
        before = len(self.native.trace)
        self.native.capability = None
        closed = worker.run(False, None, None)
        self.assertIsNone(closed["effective"])
        self.assertEqual(closed["reason"], "incompatible_gateway")
        self.assertEqual(before, len(self.native.trace))

    def test_legacy_binary_can_be_observed_but_cannot_be_claimed(self):
        worker, _ = self.legacy()
        root = worker.legacy_root
        self.native.trace.clear()
        self.native.capability = None
        worker.legacy_root = None
        observed = worker.run(True, "new", self.plan)
        self.assertTrue(observed["effective"])
        self.assertEqual(observed["status"], "legacy")
        worker.legacy_root = root
        denied = worker.run(False, None, None)
        self.assertEqual(denied["reason"], "incompatible_gateway")
        self.assertFalse((root / "state/exposure-owner.json").exists())
        self.assertFalse(self.native.trace)
