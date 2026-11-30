#!/usr/bin/env python3
"""Run a single isolated A6/Sub2API model pool using authenticated control-plane observations."""

import argparse
import concurrent.futures
import copy
import contextlib
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from decimal import Decimal
from functools import cache
from pathlib import Path
from types import SimpleNamespace

CODE = Path(__file__).resolve().parents[1]
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(CODE.parent))

from dispatch.monitor import telemetry as tm
from dispatch.monitor.storage import Journal, dispatch_window, lock, rotate_edge, save_lines

from dispatch import a6_bind
from dispatch.dispatch_config import ACTIVE_MODEL, CHANNEL_ID, GROUP_ID, native_origin, origin
from dispatch import adaptive_allocation
from dispatch import billing_join
from dispatch import market
from dispatch import native_ops
from dispatch import native_pool
from dispatch import optimize
from dispatch import reconcile as rc


def error_info(exc):
    """Only typed operational conditions may leave the process, never raw endpoint messages."""
    data = {"error_type": type(exc).__name__}
    http = re.search(r"\bHTTP (\d{3})\b", str(exc))
    if http:
        data["http_status"] = int(http[1])
    if isinstance(exc, subprocess.CalledProcessError):
        data["exit_code"] = exc.returncode
    return data


class ControlUnavailable(Exception):
    pass


class OwnershipTransferred(ValueError):
    pass


@contextlib.contextmanager
def legacy_owner(settings):
    """Legacy stages can overlap. Transfer takes the exclusive side of this same lock."""
    with (settings.state / ".monitor-owner.lock").open("a+b") as guard:
        fcntl.flock(guard, fcntl.LOCK_SH)
        try:
            claim = rc.read_json(settings.state / "exposure-owner.json")
        except FileNotFoundError:
            if (settings.state / "exposure-owner.json").is_symlink():
                raise OwnershipTransferred("invalid procurement ownership claim") from None
        else:
            if (not isinstance(claim, dict) or type(claim.get("version")) is not int or claim["version"] != 1
                    or claim.get("owner") != "procurement-worker" or not isinstance(claim.get("model"), str)
                    or claim.get("protocol") not in ("responses", "chat", "messages")
                    or type(claim.get("group_id")) is not int or type(claim.get("channel_id")) is not int):
                raise OwnershipTransferred("invalid procurement ownership claim")
            rc.instant(claim.get("claimed_at"))
            if (claim["model"] == settings.model or claim["group_id"] == settings.group
                    or claim["channel_id"] == settings.data.get("channel_id")):
                raise OwnershipTransferred("native scope owned by procurement worker")
        yield


class A6Reader(a6_bind.API):
    def call(self, method, path, query=None, body=None, extra_headers=None):
        allowed_get = (
            a6_bind.PINS,
            a6_bind.POOLS,
            a6_bind.SEARCH,
            "/api/log/self",
            "/api/log/self/incremental",
        )
        if not (
            (
                method == "GET"
                and (path in allowed_get or re.fullmatch(r"/api/token/[1-9]\d*(?:/routes)?", path))
            )
            or (method == "POST" and path == "/api/token/batch/keys")
        ):
            raise ValueError("unexpected A6 monitoring operation")
        try:
            return super().call(method, path, query, body, extra_headers)
        except a6_bind.Blocked as exc:
            if "HTTP 404 " in str(exc) and path.startswith("/api/token/"):
                raise
            raise ControlUnavailable(str(exc)) from None


class Settings:
    def __init__(self, path, *, readonly=False):
        path = Path(path).resolve()
        self.data = rc.as_object(rc.read_json(path), "monitor configuration")
        self.root = (path.parent / self.data.get("app_root", "..")).resolve()
        self.state = self.root / "state"
        if self.data.get("procurement") not in (None, False, "continuous"):
            raise ValueError("set procurement to continuous or omit it to manage a fixed pool")
        self.continuous = self.data.get("procurement") == "continuous"
        if (self.data.get("profile") == "continuous") != self.continuous:
            raise ValueError("continuous profile and procurement mode must agree")
        if not readonly:
            self.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.private = self.root / "private"
        if self.data.get("procurement"):
            # Opening through the live symlink observes each atomically committed generation.
            active = self.private / "procurement" / "current"
            self.plan = active / "provisioned-plan.json"
            self.token_map = active / "token-map.json"
            self.inference_keys = active / "inference-keys.json"
        else:
            self.plan = self.file("provisioned_plan", "state/provisioned-plan.json")
            self.token_map = self.file("token_map", "private/a6-keys/token-map.json")
            self.inference_keys = self.file("inference_keys", "private/a6-keys/inference-keys.json")
        self.native_url = origin(self.data.get("native_admin_url", native_origin()))
        if self.continuous and self.native_url != native_origin():
            raise ValueError("configured native origin differs from SUB2API_ADMIN_URL")
        self.group = rc.positive_id(self.data["group_id"], "group_id")
        if self.continuous:
            rc.positive_id(self.data["channel_id"], "channel_id")
        self.allocation_path = self.file("allocation_policy", str(CODE / "policy.json"))
        self.base_policy = rc.read_json(self.allocation_path)
        if self.data.get("selector_preferences"):
            economic = rc.as_object(rc.read_json(self.file("selector_preferences", "")), "selector preferences")
            allowed_preferences = {
                "market_cache_reusable_fraction", "market_cache_prior_weight", "cache_prior_input_tokens",
                "latency_prior_streams", "latency_value_usd_per_second", "compare_selector_scenarios",
            }
            if self.continuous:
                allowed_preferences.update({
                    "continuity_first", "minimum_market_cache_index", "workload_prior_input_tokens",
                    "workload_prior_output_tokens", "workload_prior_requests", "request_latency_value_usd_per_second",
                })
            if not economic.keys() <= allowed_preferences:
                raise ValueError("unknown selector preference")
            self.base_policy = {**self.base_policy, **economic}
        self.overrides = rc.as_object(
            self.data.get("policy_overrides", {}), "policy overrides"
        )
        self.profile = self.data.get("profile", "baseline")
        if (
            not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", self.profile)
            or not self.overrides.keys() <= self.base_policy.keys()
            or self.overrides
            and self.profile == "baseline"
        ):
            raise ValueError(
                "policy overrides require a named pilot profile and existing policy fields"
            )
        self.policy = dict(self.base_policy, **self.overrides)
        optimize.validate(self.policy)
        self.model = native_pool.model_name(self.policy["model"])
        if self.continuous:
            rc.need((self.model, self.group, self.data["channel_id"]) == (ACTIVE_MODEL, GROUP_ID, CHANNEL_ID),
                    "native model, group or channel differs from the configured deployment scope")
        rc.need(bool(self.policy.get("continuity_first")) == self.continuous,
                "dispatch and procurement profiles must agree")
        rc.need(
            self.policy["protocol"] == "responses"
            and self.policy["require_n_minus_one"] is True,
            "Responses publication requires N-1 coverage",
        )
        self.interval = self.number("interval_seconds", 300)
        self.health_interval = self.number("health_interval_seconds", 15)
        self.max_pages = self.number("max_pages", 40)
        self.max_scan = self.number("edge_scan_bytes", 128 << 20)
        self.days = self.number("log_retention_days", 7)
        self.quota_rate = (
            Decimal(str(self.data["quota_units_per_usd"]))
            if self.data.get("quota_units_per_usd") is not None
            else None
        )
        if self.quota_rate is not None and (
            not self.quota_rate.is_finite() or self.quota_rate <= 0
        ):
            raise ValueError("invalid confirmed quota conversion rate")
        self.sync = rc.argv(
            self.data.get(
                "sync_command",
                [
                    sys.executable,
                    "-m", "dispatch.publisher.publish",
                    "sync",
                    "--admin-url",
                    "{admin_url}",
                    "--inventory",
                    "{inventory}",
                    "--policy",
                    "{policy}",
                    "--health",
                    "{health}",
                    "--out",
                    "{receipt}",
                ],
            )
        )
        if readonly:
            self.runtime = SimpleNamespace(
                output=self.state / "policy.json", health=self.state / "health.json"
            )
        else:
            with legacy_owner(self):
                self.journal = Journal(
                    self.state, self.days, self.number("daily_log_max_bytes", 16 << 20)
                )
                self.runtime = self.make_reconciler()

    def file(self, key, default):
        return (self.root / self.data.get(key, default)).resolve()

    def number(self, key, default):
        return rc.positive_id(self.data.get(key, default), key)

    def make_reconciler(self):
        model = {self.model: {"group_id": self.group, "inventory": "inventory.json"}}
        data = {
            "models": model,
            "pin_attestations": "pins.json",
            "policy_file": "policy.json",
            "health_file": "health.json",
            "telemetry": "health-attempts.jsonl",
            "producer": [
                sys.executable,
                "-m", "dispatch.pool",
                "produce",
                "--policy",
                str(self.allocation_path),
            ],
            "interval_seconds": self.interval,
            "health_interval_seconds": self.health_interval,
            "ttl_seconds": self.number("ttl_seconds", 900),
            "inventory_ttl_seconds": self.number("inventory_ttl_seconds", 600),
            "pin_ttl_seconds": self.number("pin_ttl_seconds", 900),
            "health_ttl_seconds": self.number("health_ttl_seconds", 60),
            "health_failure_window_seconds": self.number(
                "health_failure_window_seconds", 120
            ),
            "health_hold_seconds": self.number("health_hold_seconds", 120),
            "health_failure_count": self.number("health_failure_count", 3),
            "health_recovery_successes": self.number("health_recovery_successes", 2),
        }
        path = self.state / "reconciler.json"
        rc.atomic_json(path, data)
        (self.state / "health-attempts.jsonl").touch(mode=0o600, exist_ok=True)
        return rc.Config(path)


class Monitor:
    def __init__(self, settings):
        self.s = settings
        self.cfg = settings.runtime
        self.state = settings.state
        self.journal = settings.journal
        self.price_signature = None
        self.price_changed_at = None

    def price_watch(self):
        with legacy_owner(self.s):
            return self._price_watch()

    def _price_watch(self):
        """Only the identity, price and availability of this registry can trigger a replan."""
        ids = rc.as_object(rc.read_json(self.s.token_map), "dedicated token map")
        owned = {rc.positive_id(v, "A6 token") for v in ids.values()}
        rows = self.a6().call("GET", a6_bind.PINS, {"model": self.s.model})
        rc.need(isinstance(rows, list), "invalid price watch response")
        signature = {}
        fields = ("channel_id", "status", "route_effective", "current_charge_type",
                  *("current_" + key for key in a6_bind.PRICE_FIELDS))
        for row in rows:
            if row.get("model_name") != self.s.model or row.get("token_id") not in owned:
                continue
            tid = row["token_id"]
            rc.need(tid not in signature, "ambiguous managed A6 pin")
            signature[tid] = tuple(row.get(field) for field in fields)
        now = rc.stamp(rc.now_utc())
        changed = self.price_signature is not None and signature != self.price_signature
        if changed:
            previous = self.price_signature
            self.price_changed_at = now
            count = sum(previous.get(tid) != signature.get(tid) for tid in previous.keys() | signature.keys())
            self.journal.emit("incidents", {"source": "a6_price_watch", "action": "replan",
                                           "changed_pins": count}, rc.now_utc())
        self.price_signature = signature
        rc.atomic_json(self.state / "price-watch.json", {
            "profile": "continuous", "model": self.s.model, "observed_at": now, "changed_at": self.price_changed_at,
            "observed_pins": len(signature), "interval_seconds": self.s.health_interval,
        })
        return changed

    def a6(self):
        uid, secret = (
            os.getenv("A6_USER_ID", ""),
            os.getenv("A6_SYSTEM_ACCESS_TOKEN", ""),
        )
        rc.need(
            re.fullmatch(r"[1-9][0-9]*", uid) and secret and secret == secret.strip(),
            "A6 account auth missing",
        )
        return A6Reader(uid, secret)

    def native(self):
        return native_pool.Admin(self.s.native_url)

    def step(self, states, name, action):
        try:
            result = action()
        except Exception as exc:  # noqa: BLE001 -- isolate independent remote sources and redact their errors.
            states[name] = {"ok": False, **error_info(exc)}
            self.journal.emit(
                "incidents", {"source": name, **states[name]}, rc.now_utc()
            )
            return None
        states[name] = {"ok": True}
        return result

    def audit(self):
        with lock(self.state / ".audit.lock"):
            plan = rc.read_json(self.s.plan)
            rc.need(
                plan["model"] == self.s.model, "provisioned and policy model differ"
            )
            audit_options = {"slots": None, "allow_missing": True} if self.s.continuous else {}
            inventory = native_pool.audit_provisioned(self.native(), plan, self.s.group, **audit_options)
            if "channel_id" in self.s.data:
                inventory["policy_channel_id"] = rc.positive_id(self.s.data["channel_id"], "native policy Channel")
            expected = {rc.ids(row) for row in native_pool.plan_rows(plan)}
            identified = {rc.ids(row) for row in inventory["accounts"]}
            rc.need(identified <= expected if self.s.continuous else identified == expected,
                    "native group differs from the provisioned account allowlist")
            tokens = rc.as_object(rc.read_json(self.s.token_map), "dedicated token map")
            rc.need(
                set(tokens) == {str(sid) for sid, _, _ in expected}
                and len(
                    {rc.positive_id(t, "dedicated token id") for t in tokens.values()}
                )
                == len(expected),
                "dedicated token allowlist differs from provisioned accounts",
            )
            rc.atomic_json(self.state / "inventory.json", inventory)
            return inventory

    def pins(self, inventory):
        plan = rc.read_json(self.s.plan)
        token_map = rc.as_object(rc.read_json(self.s.token_map), "dedicated token map")
        targets = a6_bind.load_targets(plan, token_map)
        args = SimpleNamespace(
            native_inventory=self.state / "inventory.json",
            inference_keys=self.s.inference_keys,
            max_native_age=self.cfg.inventory_ttl,
        )
        existing = (
            rc.read_json(self.cfg.pins)["bindings"] if self.cfg.pins.exists() else []
        )
        old = {r["supplier_id"]: r for r in existing}
        members = {r["supplier_id"]: r for r in inventory["accounts"]}
        expires = timedelta(seconds=self.cfg.pin_ttl)

        def verify(target):
            sid = target["supplier_id"]
            if self.s.continuous and sid not in members:
                return sid, "native_account_unavailable", None
            try:
                api = self.a6()
                if self.s.continuous:
                    proof = a6_bind.inspected_row(api, target, [], pay_as_used=True)
                else:
                    quote = target.get("approved_quote")
                    rc.need(quote, "provisioned account must include approved quote caps")
                    proof = a6_bind.inspected_row(api, target, [quote])
                if proof["state"] != "ready":
                    return sid, "pin_missing", None
                verified = a6_bind.attest(api, plan, {"bindings": [proof]}, args)[0]
                return sid, "verified", verified
            except ControlUnavailable as exc:
                prev = old.get(sid)
                native = members.get(sid, {})
                if (
                    prev
                    and prev["token_id"] == target["token_id"]
                    and prev["model"] == self.s.model
                    and prev["group_id"] == self.s.group
                    and prev["account_id"] == native.get("account_id")
                    and rc.ids(prev) == rc.ids(target) == rc.ids(native)
                    and rc.instant(prev["verified_at"]) + expires > rc.now_utc()
                ):
                    return sid, "read_unavailable_existing_lease", prev
                reason = "read_unavailable"
                code = error_info(exc).get("http_status")
                return sid, reason + ("_http_" + str(code) if code else ""), None
            except (OSError, ValueError, KeyError, TypeError, a6_bind.Blocked):
                return sid, "proof_rejected", None

        with concurrent.futures.ThreadPoolExecutor(
            max_workers=self.s.number("pin_workers", 3)
        ) as workers:
            results = list(workers.map(verify, targets))
        rc.atomic_json(
            self.cfg.pins,
            {"version": 1, "bindings": [v for _, _, v in results if v is not None]},
        )
        summary = {str(sid): outcome for sid, outcome, _ in results}
        if any(value != "verified" for value in summary.values()):
            self.journal.emit(
                "incidents", {"source": "a6_pins", "suppliers": summary}, rc.now_utc()
            )
        return summary

    def market(self):
        env = {k: v for k, v in os.environ.items() if k in rc.PUBLIC_ENV}
        env["NETRC"] = os.devnull
        budget = self.s.number("market_timeout_seconds", 120)
        deadline = time.monotonic() + budget
        max_age = self.s.number("max_market_age_seconds", 600)
        full_failure = None
        with tempfile.TemporaryDirectory(dir=self.state, prefix=".market-") as d:
            out = Path(d) / "snapshot.gz"
            for scope in ("full_public_search", "provisioned_only"):
                full = scope == "full_public_search"
                timeout = min(budget * 0.6, 45) if full else deadline - time.monotonic()
                rc.need(timeout > 0, "public observation deadline expired")
                payload = b""
                if not full:
                    plan = rc.read_json(self.s.plan)
                    rc.need(
                        plan["model"] == self.s.model,
                        "enrolled and public models differ",
                    )
                    payload = json.dumps(
                        [{k: r[k] for k in rc.ID_FIELDS} for r in plan["accounts"]]
                    ).encode()
                cmd = [
                    sys.executable,
                    "-m", "dispatch.market",
                    "--model",
                    self.s.model,
                    "--out",
                    str(out),
                    "--scope",
                    scope,
                    "--max-age",
                    str(max_age),
                ]
                try:
                    subprocess.run(
                        cmd,
                        input=payload,
                        env=env,
                        cwd=CODE.parent,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=timeout,
                        check=True,
                    )
                    data = market.load_snapshot(out)
                    now = time.time()
                    rc.need(
                        data.get("scope") == scope
                        and now - max_age
                        <= data["asof"]
                        <= data["asof_end"]
                        <= now + 5,
                        "public observation scope or freshness does not match",
                    )
                except (
                    OSError,
                    ValueError,
                    KeyError,
                    subprocess.SubprocessError,
                ) as exc:
                    if not full:
                        raise
                    full_failure = error_info(exc)
                    self.journal.emit(
                        "incidents",
                        {
                            "source": "a6_full_public_search",
                            **full_failure,
                            "fallback_scope": "provisioned_only",
                        },
                        rc.now_utc(),
                    )
                    continue
                filename = "market.json.gz" if full else "market-provisioned.json.gz"
                os.replace(out, self.state / filename)
                data["snapshot_file"] = filename
                if full_failure:
                    data["full_search_failure"] = full_failure
                return data
        raise ValueError("unable to collect current public quotes")

    def publish_bids(self, snap):
        fields = (
            "supplier_id",
            "channel_id",
            "listing_id",
            "listing_availability",
            "test_endpoint",
            "authenticity_guarantee_badge_key",
            "p50_ttft_ms",
            "cache_hit_state",
            "cache_hit_rate_24h",
            "last_success_at",
            *optimize.PRICE_KEYS,
        )
        self.journal.emit(
            "bids",
            {
                "model": self.s.model,
                "market_asof": snap["asof"],
                "market_scope": snap.get("scope", "full_public_search"),
                "public_search_total": snap.get("public_search_total"),
                "full_search_failure": snap.get("full_search_failure"),
                "exact_listings": snap["exact_listings"],
                "bids": [{k: r.get(k) for k in fields} for r in snap["items"]],
            },
            rc.now_utc(),
        )

    def prior_billing_conflicts(self, inventory, token_map, start, end):
        ledger = self.state / "native-receipts.jsonl"
        if not ledger.is_file():
            return set()
        by_id = {row['account_id']: row for row in inventory['accounts']}
        held = set()
        with ledger.open('rb') as handle:
            for raw in handle:
                item = rc.decode_json(raw)
                binding = by_id.get(item['account_id'])
                if (binding and item['status'] in billing_join.KNOWN_MISMATCH
                        and rc.ids(item) == rc.ids(binding)
                        and item['token_id'] == token_map.get(str(item['supplier_id']))
                        and start <= rc.instant(item['created_at']) < end):
                    held.add(item['supplier_id'])
        return held

    def telemetry(self, inventory, stages):
        end = rc.now_utc().replace(microsecond=0) - timedelta(
            seconds=self.s.number("ledger_lag_seconds", 15)
        )
        start = end - timedelta(hours=self.s.policy["local_window_hours"])
        edges = dispatch_window(self.state, start, end, self.s.model, self.s.max_scan)
        usage = self.step(
            stages,
            "native_usage",
            lambda: tm.usage_rows(
                self.native(), self.s.group, start, end, self.s.max_pages
            ),
        )
        token_map = rc.read_json(self.s.token_map)
        ledger = self.step(
            stages,
            "a6_billing",
            lambda: tm.provider_ledger(
                self.a6(),
                self.s.model,
                start,
                end,
                self.s.max_pages,
                token_map.values(),
            ),
        )
        bills = ledger["rows"] if ledger is not None else None
        # Before the per-charge settlement watermark, the exact summary can still diagnose routing.
        limit = self.s.number("max_exact_bill_lookups", 25)
        remaining = [limit]

        @cache
        def missing(rid):
            if remaining[0] <= 0:
                raise billing_join.SourceUnavailable()
            remaining[0] -= 1
            try:
                return tm.provider_exact(self.a6(), rid, self.s.max_pages)
            except (
                ControlUnavailable,
                a6_bind.Blocked,
                OSError,
                ValueError,
                KeyError,
                TypeError,
            ):
                # On a failed endpoint stop repeating the same request for the entire group.
                remaining[0] = 0
                raise billing_join.SourceUnavailable() from None

        result = tm.join_window(
            edges, usage, bills, inventory, token_map, self.s.quota_rate, missing
        )
        report = result["report"]
        report.update(
            start=rc.stamp(start),
            end=rc.stamp(end),
            native_dispatch_available=(self.state / "native-dispatch").is_dir(),
            exact_fallback_lookups=limit - remaining[0],
            a6_data_through=ledger["data_through"] if ledger is not None else None,
            a6_settlement_delay_seconds=ledger["settlement_delay_seconds"]
            if ledger is not None
            else None,
            a6_settlement_pending=ledger["pending"] if ledger is not None else None,
        )
        # Preserve a previously witnessed bill for the identical binding on transient source failure.
        enriched = self.state / "enriched.jsonl"
        if enriched.exists():
            with enriched.open("rb") as previous_file:
                previous = {
                    r["request_id"]: r
                    for line in previous_file
                    if line.strip()
                    for r in [rc.decode_json(line)]
                }
        else:
            previous = {}
        for event in result["events"]:
            event["request_id"] = tm.reference(event.get("request_id"))
            for key in ("native_client_request_id", "upstream_request_id"):
                event.pop(key, None)
            join = event["billing_join"]
            if join.get("upstream_request_id"):
                join["a6_request_sha256"] = tm.reference(
                    join.pop("upstream_request_id")
                )
            before = previous.get(event["request_id"])
            if (
                before
                and join["status"].endswith("read_unavailable")
                and all(
                    event.get(k) == before.get(k)
                    for k in (*billing_join.BINDING, "token_id")
                )
                and before["billing_join"]["status"]
                in ({"verified"} | billing_join.KNOWN_MISMATCH)
            ):
                event["billing_join"] = dict(
                    before["billing_join"], last_read_status=join["status"]
                )
        policy = rc.read_json(self.cfg.output) if self.cfg.output.is_file() else {}
        tm.apply_native_quotes(result["events"], policy, previous)
        save_lines(enriched, result["events"])
        ledger = self.state / "native-receipts.jsonl"
        if usage is not None and bills is not None:
            save_lines(ledger, result["ledger"])
        elif ledger.exists():
            held = self.prior_billing_conflicts(inventory, token_map, start, end)
            report["held_prior_billing_conflict_suppliers"] = sorted(held)
            report["billing_conflict_suppliers"] = sorted(
                held | set(report["billing_conflict_suppliers"])
            )
        ops_cfg = copy.copy(self.cfg)
        ops_cfg.telemetry = self.state / "ops-attempts.jsonl"
        save_lines(ops_cfg.telemetry, tm.clean_edge(edges, inventory, token_map))
        ops_start = max(
            start, end - timedelta(minutes=self.s.number("ops_window_minutes", 30))
        )
        ops = self.step(
            stages,
            "native_ops",
            lambda: native_ops.inspect_requests(
                ops_cfg,
                self.native(),
                self.s.model,
                ops_start,
                end,
                self.s.max_pages,
                exclude_auth_rejections=True,
            ),
        )
        report["ops"] = ops
        if (
            ops is None
            or ops["native_request_rows"]
            or ops["native_provider_summary_rows"]
            or not report["native_dispatch_available"]
        ):
            report["idle"] = False
        rc.atomic_json(self.state / "telemetry.json", report)
        return report

    def health_inputs(self, inventory, stages):
        with lock(self.state / ".health-input.lock"):
            rc.need((self.state / "native-dispatch").is_dir(), "native dispatch journal is unavailable")
            end = rc.now_utc()
            start = end - timedelta(
                seconds=self.cfg.seconds("health_failure_window_seconds", 120)
                + self.cfg.seconds("health_hold_seconds", 120)
            )
            edges = dispatch_window(self.state, start, end, self.s.model, self.s.max_scan)
            token_map = rc.read_json(self.s.token_map)
            attempts = tm.clean_edge(edges, inventory, token_map)
            inputs = self.step(
                stages,
                "native_health_errors",
                lambda: tm.native_error_window(
                    self.native(), inventory, start, end, self.s.max_pages
                ),
            )
            previous = self.state / "native-health-errors.json"
            if inputs is not None:
                failures = tm.provider_failures(
                    *inputs, edges, inventory, token_map
                )
                rc.atomic_json(previous, failures)
            else:
                cached = rc.read_json(previous) if previous.exists() else []
                observed = {
                    (e.get("account_id"), tm.reference(ref))
                    for e in edges
                    for ref in tm.edge_refs(e)
                }
                failures = [
                    r
                    for r in cached
                    if start <= rc.instant(r["ts"]) < end
                    and (r["account_id"], r.get("native_ref_sha256")) not in observed
                ]
            supplier_attempts = [e for e in attempts if e.get("upstream_attempted") is not False]
            save_lines(self.cfg.telemetry, [*supplier_attempts, *failures])
            return len(failures)

    def sync_health(self, inventory):
        """Publish per-account holds without editing operator scheduling flags or the Channel lease."""
        admin = self.native()
        model = self.s.model
        field = "a6_dispatch_health"
        approved = {r["account_id"]: r for r in inventory["accounts"]}

        def changes():
            now = rc.now_utc()
            health = rc.read_json(self.cfg.health)
            policy = rc.current_policy(self.cfg, now)
            rc.need(health.get("policy_revision") == policy["revision"]
                    and rc.instant(health["observed_at"]) <= now < rc.instant(health["expires_at"]),
                    "native health requires a current observation")
            group, members, channels = native_pool.group_state(admin, self.s.group)
            native_pool.check_group(group, channels, model)
            head = native_pool.group_commit(channels, self.s.group, model)
            rc.need(head.get("revision") == policy["revision"] and rc.instant(head["observed_at"]) <= now
                    < rc.instant(head["expires_at"]), "native commit changed during health observation")
            depleted = self.funding_holds(inventory)
            result = []
            for item in members:
                row = approved.get(item["id"])
                entry = (head["members"].get(str(item["id"])) or {})
                if not row or entry.get("state") not in (
                    ("selected", "draining") if self.s.continuous else ("selected",)
                ):
                    continue
                bound = native_pool.inspect_account(item, model, now)
                rc.need(item.get("group_ids") == [self.s.group] and rc.ids(bound) == rc.ids(row)
                        and all(entry.get(k) == row[k] for k in rc.ID_FIELDS),
                        "native health binding changed")
                base = {"version": 1, "model": model, **{k: row[k] for k in rc.ID_FIELDS}}
                reasons = health["models"][model]["reasons"].get(str(row["supplier_id"]), [])
                deadlines = [rc.instant(head["expires_at"])] if row["supplier_id"] in depleted else []
                for reason in reasons:
                    if reason == "native_or_pin_unavailable":
                        deadlines.append(rc.instant(policy["expires_at"]))
                    elif reason.startswith("edge_hold_until "):
                        deadlines.append(rc.instant(reason.split(" ", 1)[1]))
                    else:
                        raise ValueError("unknown supplier health reason")
                old = item["extra"].get(field)
                if not deadlines:
                    if old is None:
                        continue
                    if isinstance(old, dict) and all(old.get(k) == v for k, v in base.items()):
                        try:
                            if rc.instant(old.get("until")) <= now:
                                continue
                        except ValueError:
                            # A malformed hold fails closed in native. Replace it with this verified observation.
                            pass
                until = max(deadlines, default=rc.instant(health["observed_at"]))
                marker = dict(base, until=rc.stamp(until))
                if marker != old:
                    result.append((item["id"], marker))
            return result

        if not changes():
            return 0
        # The console publisher stages shares with JSONB merges, then writes account notes
        # via full DTO updates. Its existing lock also protects this independent sibling field.
        with rc.writer_lock((self.state / "inventory.json").with_suffix(".native-console")):
            pending = changes()
            for aid, marker in pending:
                result = admin.call("POST", "/admin/accounts/bulk-update",
                                    {"account_ids": [aid], "extra": {field: marker}})
                rc.need(result.get("failed") == 0 and result.get("success_ids") == [aid],
                        "native health update was incomplete")
                item = admin.call("GET", f"/admin/accounts/{aid}")
                bound = native_pool.inspect_account(item, model, rc.now_utc())
                rc.need(bound["account_id"] == aid and rc.ids(bound) == rc.ids(approved[aid])
                        and item.get("group_ids") == [self.s.group] and item["extra"].get(field) == marker,
                        "native health readback mismatch")
            return len(pending)

    def health(self):
        with legacy_owner(self.s):
            return self._health()

    def _health(self):
        stages = {}
        inventory = self.step(stages, "native_inventory", self.audit)
        if inventory is not None:
            ready = self.step(
                stages, "health_inputs", lambda: self.health_inputs(inventory, stages)
            )
            if ready is not None and self.cfg.output.exists():
                result = self.step(
                    stages,
                    "publish_health",
                    lambda: rc.observe_health(self.cfg, publish=True),
                )
                if result is not None:
                    writes = self.step(stages, "native_health_publication", lambda: self.sync_health(inventory))
                    hc = {
                        "observed_at": rc.stamp(rc.now_utc()),
                        "coverage": result["edge_coverage"],
                        "down": result["models"][self.s.model]["down"],
                        "revision": result["revision"],
                        "native_health_writes": writes,
                    }
                    prior = self.state / "health-status.json"
                    before = rc.read_json(prior) if prior.exists() else {}
                    if before.get("down", []) != hc["down"]:
                        self.journal.emit(
                            "incidents",
                            {"source": "supplier_health", **hc},
                            rc.now_utc(),
                        )
                    rc.atomic_json(prior, dict(hc, stages=stages))
        return stages

    def procure(self, snap, report):
        from dispatch.procurement.continuous import cycle

        return cycle(self.s, snap, report)

    def enrollment_market(self, snap):
        """A fresh portfolio-wide scan can price prospective merchants alongside newer incumbent quotes."""
        if not self.s.continuous or snap is None or snap.get('scope') != 'provisioned_only':
            return snap
        from dispatch.portfolio.registry import key_for

        path = self.state / 'portfolio' / 'models' / key_for(self.s.model) / 'market.json.gz'
        if not path.exists():
            return snap
        full = market.load_snapshot(path)
        now = time.time()
        rows = full['items']
        if (full.get('model') == self.s.model and full.get('scope') == 'full_public_search'
                and now - self.s.number('max_market_age_seconds', 600) <= full['asof'] <= full['asof_end'] <= now + 5
                and 0 < len(rows) == full['exact_listings'] <= full['public_search_total']
                and len({r['listing_id'] for r in rows if r.get('model_name') == self.s.model}) == len(rows)):
            return dict(full, snapshot_file=str(path.relative_to(self.state)))
        return snap

    def funding_holds(self, inventory):
        if not self.s.data.get("procurement"):
            return set()
        from dispatch.procurement.continuous import funding_holds

        return funding_holds(self.s, inventory)

    def solve(self, snap, report, inventory, quiesce=()):
        previous = {}
        trace = {}

        def produce(job):
            events_path = self.state / "enriched.jsonl"
            events = optimize.local_stats(
                events_path if events_path.exists() else None,
                self.s.model,
                snap["asof_end"],
                self.s.policy,
            )
            blocked = set(report.get("billing_conflict_suppliers") or [])
            if self.s.continuous and 'billing_conflict_suppliers' not in report:
                end = rc.now_utc()
                blocked |= self.prior_billing_conflicts(inventory, rc.read_json(self.s.token_map),
                    end - timedelta(hours=self.s.policy['local_window_hours']), end)
            depleted = self.funding_holds(inventory)
            unavailable = blocked | depleted
            eligible = [r for r in job["inventory"] if r["supplier_id"] not in unavailable]
            def allocate(candidates, observations):
                return adaptive_allocation.solve(snap, self.s.policy, events, candidates,
                                                 previous=job["previous_models"].get(self.s.model), trace=observations)
            policy, rows = allocate(eligible, trace)
            held = set()
            donor_ids = set(quiesce) & {r["supplier_id"] for r in eligible}
            if donor_ids and policy["feasible"]:
                subset = [r for r in eligible if r["supplier_id"] not in donor_ids]
                restricted_trace = {}
                candidate, candidate_rows = allocate(subset, restricted_trace)
                if candidate["feasible"] and candidate["usable_forecast_per_hour"] >= policy["usable_forecast_per_hour"]:
                    policy, rows, held = candidate, candidate_rows, donor_ids
                    trace.clear()
                    trace.update(restricted_trace)
            hold_reason = "a6_route_unavailable" if self.s.continuous else "a6_funding_depleted"
            for row in rows:
                sid = row["supplier_id"]
                reasons = [name for name, suppliers in (("billing_attribution_conflict", blocked),
                           (hold_reason, depleted), ("procurement_quiesce", held)) if sid in suppliers]
                if reasons:
                    row["exclusions"] = [v for v in row["exclusions"] if v != "not_provisioned"] + reasons
            previous.update(plan=policy, rows=rows, quiesced=sorted(held), depleted=sorted(depleted))
            return {
                "observed_at": rc.stamp(datetime.fromtimestamp(snap["asof"], rc.UTC)),
                "policies": [policy],
            }

        result = rc.reconcile(self.cfg, publish=True, producer=produce)
        plan = previous["plan"]
        prepared = {r["listing_id"] for r in inventory["accounts"]}
        rows = [r for r in previous["rows"] if r["listing_id"] in prepared]
        workload = plan.get("workload") or {}
        policy_inputs = dict(self.s.policy, forecast_attempts_per_hour=(
            plan["usable_forecast_per_hour"] if plan["feasible"] else plan["requested_forecast_per_hour"]
        ))
        if workload:
            policy_inputs.update({k: workload[k] for k in (
                "input_million", "output_million", "latency_value_usd_per_second"
            ) if k in workload})
        self.journal.emit(
            "scores",
            {
                "model": self.s.model,
                "market_asof": snap["asof"],
                "market_scope": snap.get("scope", "full_public_search"),
                "revision": result["revision"],
                "solver_trace": trace,
                "policy_inputs": policy_inputs,
                "workload": workload,
                "grid": plan["grid"],
                "scores": rows,
                "provisioned_missing_from_market": sorted(
                    prepared - {r["listing_id"] for r in rows}
                ),
            },
            rc.now_utc(),
        )
        return {
            **result,
            "feasible": plan["feasible"],
            "solver_revision": plan.get("revision"),
            "solver_reason": plan.get("reason"),
            **{k: plan[k] for k in ("continuity_first", "continuity_state", "normal_merchant_cap", "merchant_cap",
                                    "workload") if k in plan},
            "market_scope": snap.get("scope", "full_public_search"),
            **{k: plan[k] for k in ("continuity_mode", "requested_forecast_per_hour", "usable_forecast_per_hour",
                                     "publication_basis", "demand_trials")},
            "quiesced_suppliers": previous["quiesced"],
            "depleted_suppliers": previous["depleted"],
            "metrics": plan.get("metrics"),
            "eligible_suppliers": plan["eligible_suppliers"],
            "weights": {str(r["supplier_id"]): r["share"] for r in plan["accounts"]},
            "failovers": {k: v["weights"] for k, v in plan["failovers"].items()},
            "local_qualified_listings": sum(bool(r["local_qualified"]) for r in rows),
        }

    def sync_native(self, allocation):
        env = {
            k: v
            for k, v in os.environ.items()
            if k in rc.PUBLIC_ENV | {"SUB2API_ADMIN_KEY", "SUB2API_ADMIN_TOKEN"}
        }
        with tempfile.TemporaryDirectory(
            dir=self.state, prefix=".native-sync-"
        ) as temporary:
            receipt_path = Path(temporary) / "verified.json"
            substitutions = {
                "{inventory}": str(self.state / "inventory.json"),
                "{policy}": str(self.cfg.output),
                "{health}": str(self.cfg.health),
                "{admin_url}": self.s.native_url,
                "{receipt}": str(receipt_path),
            }
            cmd = [substitutions.get(arg, arg) for arg in self.s.sync]
            subprocess.run(
                cmd,
                cwd=CODE.parent,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=self.s.number("sync_timeout_seconds", 90),
                check=True,
            )
            proof = rc.as_object(rc.read_json(receipt_path), "native readback")
            rc.need(
                proof.get("status") == "verified"
                and proof.get("model") == self.s.model
                and proof.get("group_id") == self.s.group
                and proof.get("feasible") is allocation["feasible"]
                and all(
                    proof.get(k) == allocation[k]
                    for k in ("revision", "observed_at", "expires_at")
                )
                and rc.instant(proof["expires_at"]) > rc.now_utc(),
                "native readback lease does not match",
            )
            rc.positive_id(proof.get("channel_id"), "native Channel id")
            rc.need(proof["channel_id"] == self.s.data.get("channel_id", proof["channel_id"]),
                    "native readback used a different Channel")
            managed = {
                r["account_id"]: r["supplier_id"]
                for r in rc.read_json(self.state / "inventory.json")["accounts"]
            }
            rows = proof["accounts"]
            rc.need(
                isinstance(rows, list)
                and len(rows) == len(managed)
                and {r["account_id"]: r["supplier_id"] for r in rows} == managed,
                "native readback account mismatch",
            )
            rc.need(
                all(
                    abs(
                        rc.weight(r["share"])
                        - allocation["weights"].get(str(r["supplier_id"]), 0)
                    )
                    <= 1e-8
                    for r in rows
                ),
                "native readback shares differ",
            )
            rc.atomic_json(self.state / "native-sync.json", proof)
        rc.atomic_json(
            self.state / "native-applied.json",
            {
                "revision": allocation["revision"],
                "observed_at": allocation["observed_at"],
                "expires_at": allocation["expires_at"],
                "feasible": allocation["feasible"],
                **{k: allocation[k] for k in ("continuity_mode", "requested_forecast_per_hour", "usable_forecast_per_hour",
                                              "publication_basis", "demand_trials", "market_scope", "continuity_first",
                                              "continuity_state", "normal_merchant_cap", "merchant_cap") if k in allocation},
                "read_back_at": rc.stamp(rc.now_utc()),
                "channel_id": proof["channel_id"],
                "writes": proof.get("writes"),
            },
        )
        return allocation["revision"]

    def cycle(self):
        with rc.writer_lock(self.state / ".slow-cycle"), legacy_owner(self.s):
            return self._cycle()

    def _cycle(self):
        stages, start = {}, rc.now_utc()
        self.journal.prune(start)
        if (self.state / "edge.jsonl").is_file():
            rotate_edge(self.state, start, self.s.number("edge_chunk_bytes", 8 << 20),
                        self.s.number("edge_keep_chunks", 16), self.s.days)
        inv = self.step(stages, "native_inventory", self.audit)
        pins = (
            self.step(stages, "a6_pins", lambda: self.pins(inv))
            if inv is not None
            else None
        )
        report = (
            self.step(stages, "telemetry", lambda: self.telemetry(inv, stages))
            if inv is not None
            else None
        )
        snap = self.step(stages, "a6_public_market", self.market)
        if snap is not None:
            self.step(stages, "market_bid_journal", lambda: self.publish_bids(snap))
        def observed():
            return (isinstance(report, dict) and report.get("native_dispatch_available") is True
                    and report.get("native_usage_rows") is not None and report.get("provider_scoped_rows") is not None
                    and report.get("ops") is not None)
        procurement = None
        procurement_market = snap
        if self.s.data.get("procurement"):
            if self.s.continuous and observed():
                procurement_market = self.step(stages, 'enrollment_market', lambda: self.enrollment_market(snap)) or snap
            can_enroll = (inv is not None and pins is not None and observed() and procurement_market is not None
                          and procurement_market.get("scope", "full_public_search") == "full_public_search")
            procurement = self.step(stages, "procurement", lambda: self.procure(procurement_market, report if can_enroll else None))
            if procurement and procurement.get("inventory_changed"):
                inv = self.step(stages, "native_inventory", self.audit)
                pins = self.step(stages, "a6_pins", lambda: self.pins(inv)) if inv is not None else None
                report = self.step(stages, "telemetry", lambda: self.telemetry(inv, stages)) if inv is not None else None
            elif self.s.continuous and procurement and pins and any(v != "verified" for v in pins.values()):
                # An exact notice accepted during procurement can make a previously paused pin usable.
                pins = self.step(stages, "a6_pins", lambda: self.pins(inv))
        allocation = None
        pricing_snapshot = snap
        if self.s.continuous and snap is not None and procurement and procurement.get("a6_budget"):
            from dispatch.procurement import continuous, store
            pricing_snapshot = self.step(stages, "buyer_prices", lambda: continuous.executable_snapshot(
                snap, store.current(self.s.private / "procurement"), procurement["a6_budget"]
            ))
        if inv is not None and pins is not None and pricing_snapshot is not None and (
            observed() or self.s.continuous
        ):
            fresh = self.step(stages, "native_prepublication_audit", self.audit)
            if fresh is not None:
                ready = self.step(
                    stages, "health_inputs", lambda: self.health_inputs(fresh, stages)
                )
                if ready is not None:
                    allocation = self.step(
                        stages,
                        "publish_policy",
                        lambda: self.solve(pricing_snapshot, report or {}, fresh,
                                           (procurement or {}).get("quiesce_suppliers", [])),
                    )
        if allocation is not None:
            applied = self.step(
                stages, "native_publication", lambda: self.sync_native(allocation)
            )
            if applied == allocation["revision"]:
                self.step(stages, "native_health_publication", lambda: self.sync_health(fresh))
                if self.s.continuous:
                    from dispatch.procurement.continuous import after_publication

                    self.step(stages, "native_restore_export", lambda: after_publication(self.s))
        state = rc.last_good(self.cfg, rc.now_utc())
        status = {
            "started_at": rc.stamp(start),
            "finished_at": rc.stamp(rc.now_utc()),
            "model": self.s.model,
            "group_id": self.s.group,
            "profile": self.s.profile,
            "procurement_mode": "continuous" if self.s.continuous else "fixed_budget",
            "policy_overrides": self.s.overrides,
            "forecast_attempts_per_hour": self.s.policy["forecast_attempts_per_hour"],
            "interval_seconds": self.s.interval,
            "health_interval_seconds": self.s.health_interval,
            "stages": stages,
            "pin_outcomes": pins,
            "allocation": allocation,
            "procurement": procurement,
            "policy_lease": state,
            "sources_complete": all(v["ok"] for v in stages.values()) and observed()
            and pins is not None
            and snap is not None
            and snap.get("scope", "full_public_search") == "full_public_search"
            and all(v == "verified" for v in pins.values()),
            "traffic": report,
            "market_asof": snap["asof"] if snap is not None else None,
            "market_scope": snap.get("scope", "full_public_search") if snap else None,
            "enrollment_market_scope": procurement_market.get("scope") if procurement_market else None,
            "enrollment_market_asof": procurement_market.get("asof") if procurement_market else None,
            "enrollment_market_listings": procurement_market.get("exact_listings") if procurement_market else None,
            "market_snapshot_file": snap.get("snapshot_file") if snap else None,
            "market_full_search_failure": snap.get("full_search_failure")
            if snap
            else None,
        }
        rc.atomic_json(self.state / "status.json", status)
        self.journal.emit("history", status, rc.now_utc())
        return status


def current_status(s):
    doc = (
        rc.read_json(s.state / "status.json")
        if (s.state / "status.json").exists()
        else {}
    )
    now = rc.now_utc()
    doc["policy_lease"] = rc.last_good(s.runtime, now)
    for filename, key in (
        ("health.json", "health_lease"),
        ("native-applied.json", "native_readback"),
    ):
        p = s.state / filename
        data = rc.read_json(p) if p.exists() else {}
        revision = data.get("policy_revision", data.get("revision"))
        valid = bool(revision) and rc.instant(data["expires_at"]) > now and (
            key == "native_readback" or revision == doc["policy_lease"].get("revision")
        )
        doc[key] = {
            "revision": revision,
            "expires_at": data.get("expires_at"),
            "current": valid,
        }
        if key == "health_lease" and data.get("models"):
            doc[key]["down"] = data["models"].get(s.model, {}).get("down")
        if key == "native_readback" and data:
            doc[key].update(
                channel_id=data.get("channel_id"),
                read_back_at=data.get("read_back_at"),
                writes=data.get("writes"),
            )
    doc["current_feasible"] = None
    receipt = s.state / "native-sync.json"
    if doc.get("native_readback", {}).get("current") and receipt.exists():
        proof = rc.read_json(receipt)
        if (proof.get("revision"), proof.get("expires_at"), proof.get("status")) == (
                doc["native_readback"]["revision"], doc["native_readback"]["expires_at"], "verified"):
            doc["current_feasible"] = proof["feasible"]
    return doc


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("action", choices=("watch", "once", "health", "status"))
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        if args.action == "status":
            print(
                json.dumps(
                    current_status(Settings(args.config, readonly=True)), sort_keys=True
                )
            )
            return 0
        settings = Settings(args.config)
        app = Monitor(settings)
        if args.action == "once":
            report = app.cycle()
            print(json.dumps(report, sort_keys=True))
            return 0 if report["stages"].get("native_publication", {}).get("ok") else 1
        elif args.action == "health":
            stages = app.health()
            print(json.dumps(stages, sort_keys=True))
            return 0 if stages.get("native_health_publication", {}).get("ok") else 1
        else:
            stop = threading.Event()
            replan = threading.Event()
            def shutdown(*_):
                stop.set()
                replan.set()
            for sig in (signal.SIGINT, signal.SIGTERM):
                signal.signal(sig, shutdown)

            def poll(stage, action, period, wake=None):
                while not stop.is_set():
                    started = time.monotonic()
                    if wake is not None:
                        wake.clear()
                    try:
                        action()
                    except OwnershipTransferred:
                        shutdown()
                        return
                    except Exception as exc:  # noqa: BLE001 -- keep both polling schedules alive after a failed cycle.
                        print(
                            json.dumps({"stage": stage, **error_info(exc)}),
                            file=sys.stderr,
                            flush=True,
                        )
                    (wake or stop).wait(max(1, period - (time.monotonic() - started)))

            with rc.writer_lock(settings.state / ".watch"):
                with legacy_owner(settings):
                    pass
                fast = threading.Thread(
                    target=poll,
                    args=("health", app.health, settings.health_interval),
                    daemon=True,
                )
                fast.start()
                if settings.continuous:
                    def prices():
                        if app.price_watch():
                            replan.set()
                    threading.Thread(target=poll, args=("prices", prices, settings.health_interval),
                                     daemon=True).start()
                poll("cycle", app.cycle, settings.interval, replan)
        return 0
    except Exception as exc:  # noqa: BLE001 -- a private remote exception must never print its payload.
        print(json.dumps({"status": "error", **error_info(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
