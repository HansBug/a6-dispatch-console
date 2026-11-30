import json
from datetime import datetime, timedelta, timezone

import pytest

from dispatch import native_ops
from dispatch import optimize
from dispatch import reconcile as rc


@pytest.fixture
def deployment(market_case, tmp_path):
    policy, snap, inventory = market_case
    now = datetime.fromtimestamp(snap["asof"], timezone.utc)
    model = policy["model"]
    cfg = {
        "models": {model: {"group_id": 1, "inventory": "native.json"}},
        "policy_file": "out/policy.json",
        "pin_attestations": "pins.json",
        "health_file": "out/health.json",
        "telemetry": "attempts.jsonl",
        "producer": ["fixture-producer"],
        "ttl_seconds": 120,
        "inventory_ttl_seconds": 100,
        "pin_ttl_seconds": 90,
        "health_ttl_seconds": 45,
    }
    pins = [
        {**row, "group_id": 1, "evidence_ref": "test-readback", "verified_at": rc.stamp(now)}
        for row in inventory
    ]
    native = {
        "version": 1,
        "protocol": "responses",
        "model": model,
        "group_id": 1,
        "verified_at": rc.stamp(now),
        "accounts": inventory,
    }
    for filename, content in [
        ("config.json", cfg),
        ("native.json", native),
        ("pins.json", {"version": 1, "bindings": pins}),
    ]:
        (tmp_path / filename).write_text(json.dumps(content))
    (tmp_path / "attempts.jsonl").touch()
    return rc.Config(tmp_path / "config.json"), now, policy, snap


def run_solver(cfg, now, policy, snap, *, publish=True):
    def produce(job):
        plan, _ = optimize.solve(
            snap, policy, inventory=job["inventory"], previous=job["previous_models"].get(snap["model"])
        )
        return {"observed_at": rc.stamp(now), "policies": [plan]}

    return rc.reconcile(cfg, publish=publish, producer=produce, clock=lambda: now)


def test_dry_run_renewal_and_lease_intersection(deployment):
    cfg, now, policy, snap = deployment
    dry = run_solver(cfg, now, policy, snap, publish=False)
    assert dry["status"] == "dry-run" and not cfg.output.exists()
    fresh = run_solver(cfg, now, policy, snap)
    assert fresh["status"] == "published" and fresh["eligible_count"] == 6
    plan = rc.read_json(cfg.output)
    assert plan["expires_at"] == rc.stamp(now + timedelta(seconds=90))
    assert [r["account_id"] for r in plan["models"][policy["model"]]["accounts"]] == [301, 302, 303, 304]
    assert rc.read_json(cfg.health)["policy_revision"] == plan["revision"]
    assert run_solver(cfg, now, policy, snap)["status"] == "unchanged"
    assert rc.last_good(cfg, now)["state"] == "serving"
    assert rc.last_good(cfg, now + timedelta(seconds=90))["state"] == "expired"


@pytest.mark.parametrize(
    ("break_evidence", "message"),
    [
        ("outage_contains_failed_supplier", "failed supplier"),
        ("standby_gets_share", "share and role"),
        ("concentration", "concentration"),
        ("rebinding", "eligible"),
        ("stale_public_snapshot", "expired"),
        ("stale_pin", "eligible"),
        ("changed_group", "group/model mismatch"),
        ("stale_inventory", "expired"),
    ],
)
def test_invalid_evidence_leaves_last_committed_revision(deployment, break_evidence, message):
    cfg, now, policy, snap = deployment
    run_solver(cfg, now, policy, snap)
    prior = cfg.output.read_bytes()
    observation = now
    raw = rc.read_json(cfg.output)["models"][snap["model"]]
    if break_evidence == "outage_contains_failed_supplier":
        raw["failovers"]["1"]["weights"] = {"1": 1.0}
    elif break_evidence == "standby_gets_share":
        next(r for r in raw["accounts"] if r["role"] == "standby")["share"] = 0.05
    elif break_evidence == "concentration":
        raw["merchant_cap"] = 0.1
    elif break_evidence == "stale_public_snapshot":
        observation -= timedelta(seconds=121)
    elif break_evidence in ("rebinding", "stale_pin"):
        doc = rc.read_json(cfg.pins)
        row = doc["bindings"][0]
        if break_evidence == "rebinding":
            row["channel_id"] += 100
        else:
            row["verified_at"] = rc.stamp(now - timedelta(seconds=90))
        rc.atomic_json(cfg.pins, doc)
    else:
        path = cfg.base / "native.json"
        doc = rc.read_json(path)
        if break_evidence == "changed_group":
            doc["group_id"] += 1
        else:
            doc["verified_at"] = rc.stamp(now - timedelta(seconds=100))
        rc.atomic_json(path, doc)

    def invalid(job):
        return {"observed_at": rc.stamp(observation), "policies": [raw]}

    with pytest.raises(ValueError, match=message):
        rc.reconcile(cfg, True, invalid, lambda: now)
    assert cfg.output.read_bytes() == prior


def test_capacity_reduction_survives_one_owner_and_invalid_replacement_is_atomic(deployment):
    cfg, now, policy, snap = deployment
    policy.update(
        continuity_first=True,
        forecast_attempts_per_hour=18,
        channel_capacity_per_hour={str(100 + k): 1.25 for k in range(1, 7)},
    )
    run_solver(cfg, now, policy, snap)
    before = cfg.output.read_bytes()
    selected = rc.read_json(cfg.output)["models"][snap["model"]]
    assert selected["usable_forecast_per_hour"] == 7.5
    assert selected["requested_forecast_per_hour"] == 18
    for case in selected["failovers"].values():
        assert case["usable_forecast_per_hour"] == pytest.approx(6.25)
    selected["accounts"][0]["capacity_per_hour"] = 0.5
    with pytest.raises(ValueError, match="exceeds binding capacity"):
        rc.reconcile(cfg, True, lambda _: {"observed_at": rc.stamp(now), "policies": [selected]}, lambda: now)
    assert cfg.output.read_bytes() == before


def test_expired_pin_triggers_health_without_replacing_prior_policy(deployment):
    cfg, now, policy, snap = deployment
    run_solver(cfg, now, policy, snap)
    original = cfg.output.read_bytes()
    evidence = rc.read_json(cfg.pins)
    evidence["bindings"].pop(1)
    rc.atomic_json(cfg.pins, evidence)
    state = rc.observe_health(cfg, True, lambda: now)
    assert state["models"][policy["model"]] == {"down": [2], "reasons": {"2": ["native_or_pin_unavailable"]}}
    assert state["expires_at"] == rc.stamp(now + timedelta(seconds=45))
    assert cfg.output.read_bytes() == original
    health = cfg.health.read_bytes()
    with pytest.raises(ValueError, match="fresh native audit"):
        rc.observe_health(cfg, True, lambda: now + timedelta(seconds=46))
    assert cfg.health.read_bytes() == health


def test_only_attributed_edge_failures_hold_a_supplier_until_observed_recovery(deployment):
    cfg, now, policy, snap = deployment
    run_solver(cfg, now, policy, snap)

    def event(rid, sec, **fields):
        return {
            "request_id": rid,
            "ts": rc.stamp(now + timedelta(seconds=sec)),
            "duration_ms": 50,
            "model": policy["model"],
            "supplier_id": 1,
            "channel_id": 101,
            "listing_id": 201,
            "token_id": 401,
            "account_id": 301,
            "http_status": 429,
            "outcome": "upstream_error",
            **fields,
        }

    failures = [event(f"failed-{i}", i - 10) for i in range(3)]
    excluded = [
        failures[0],
        event("other-account", -7, account_id=999),
        event("other-token", -6, token_id=999),
        event("aborted", -5, outcome="client_abort"),
    ]
    cfg.telemetry.write_text("".join(json.dumps(row) + "\n" for row in failures + excluded) + '{"unclosed"')
    result = rc.observe_health(cfg, False, lambda: now)
    assert result["models"][policy["model"]]["down"] == [1]
    assert result["edge_coverage"]["duplicates"] == 1
    assert result["edge_coverage"]["attributed"] == 3
    successes = [
        event("ok-1", -2, outcome="success", http_status=200),
        event("ok-2", -1, outcome="success", http_status=200),
    ]
    cfg.telemetry.write_text("".join(json.dumps(row) + "\n" for row in failures + successes))
    assert rc.observe_health(cfg, False, lambda: now)["models"][policy["model"]]["down"] == []


def test_later_commit_wins_when_two_plans_finish_for_same_market_observation(deployment):
    cfg, now, policy, snap = deployment
    policy.update(continuity_first=True, forecast_attempts_per_hour=60)
    run_solver(cfg, now, policy, snap)
    initial_revision = rc.read_json(cfg.output)["revision"]

    def old_job(message):
        saved, _ = optimize.solve(
            snap, {**policy, "channel_capacity_per_hour": {"101": 3}}, inventory=message["inventory"]
        )
        changed = {**policy, "channel_capacity_per_hour": {"102": 4}}
        run_solver(cfg, now, changed, snap)
        return {"observed_at": rc.stamp(now), "policies": [saved]}

    with pytest.raises(ValueError, match="predecessor"):
        rc.reconcile(cfg, True, old_job, lambda: now)
    winning = rc.read_json(cfg.output)
    assert winning["previous_revision"] == initial_revision
    assert winning["revision"] != initial_revision
    assert (
        next(r for r in winning["models"][snap["model"]]["accounts"] if r["supplier_id"] == 2)[
            "capacity_per_hour"
        ]
        == 4
    )


def test_staged_health_keeps_previous_revision_after_policy_rename_failure(deployment, monkeypatch):
    cfg, now, policy, snap = deployment
    run_solver(cfg, now, policy, snap)
    old_policy = cfg.output.read_bytes()
    saved_revision = rc.read_json(cfg.output)["revision"]
    next_time = now + timedelta(seconds=1)
    updated = {**policy, "channel_capacity_per_hour": {"101": 3}}
    real_write = rc.atomic_json

    def fail_on_policy(path, value):
        if path == cfg.output:
            raise OSError("fixture write interrupted")
        real_write(path, value)

    with monkeypatch.context() as patch:
        patch.setattr(rc, "atomic_json", fail_on_policy)
        with pytest.raises(OSError, match="write interrupted"):
            run_solver(cfg, next_time, updated, snap)
    assert cfg.output.read_bytes() == old_policy
    staged = rc.read_json(cfg.health)
    assert staged["previous"]["policy_revision"] == saved_revision
    assert "previous" not in staged["previous"]
    assert staged["policy_revision"] != saved_revision
    assert run_solver(cfg, next_time, updated, snap)["revision"] == staged["policy_revision"]


def test_ops_switch_reads_actual_native_flag_after_commit_timeout(deployment, serve_json):
    from dispatch import native_pool

    cfg, now, policy, snap = deployment
    model = policy["model"]
    plan = {"model": model, "protocol": "responses", "accounts": [snap["items"][0]]}
    (account,) = native_pool.render(plan, {"1": "fixture-inference"}, 4, rc.stamp(now))["accounts"]
    account["credentials"].pop("api_key")
    account.update(
        id=301, status="active", schedulable=True, group_ids=[1], credentials_status={"has_api_key": True}
    )
    writes = []

    def respond(method, path, query, body, headers):
        if method == "GET":
            assert path == "/api/v1/admin/accounts/301"
            return 200, {"code": 0, "data": account}
        assert (method, path) == ("POST", "/api/v1/admin/accounts/301/schedulable")
        writes.append(body)
        account["schedulable"] = body["schedulable"]
        return 503, {"code": 1, "message": "fixture receipt lost"}

    with serve_json(respond) as base:
        admin = native_pool.Admin(base, credentials={"SUB2API_ADMIN_KEY": "fixture-native-key"})

        def switch(desired, apply):
            return native_ops.managed_toggle(cfg, admin, model, 1, desired, apply, clock=lambda: now)

        assert switch(False, False)["status"] == "dry-run" and not writes
        assert switch(False, True)["status"] == "applied" and switch(False, True)["status"] == "unchanged"
        account["extra"]["a6_pool"]["listing_id"] += 1
        with pytest.raises(ValueError, match="identity"):
            switch(True, True)
        account["extra"]["a6_pool"]["listing_id"] -= 1
        pins = rc.read_json(cfg.pins)
        rc.atomic_json(cfg.pins, {**pins, "bindings": pins["bindings"][1:]})
        with pytest.raises(ValueError, match="fresh A6 pin"):
            switch(True, True)
    assert writes == [{"schedulable": False}]


def test_native_error_and_usage_accounting_preserves_unassigned_and_duplicate_rows(deployment, serve_json):
    from dispatch import native_pool

    cfg, now, policy, _ = deployment
    model = policy["model"]
    allocation = {"model": model, "supplier_id": 1, "channel_id": 101, "listing_id": 201, "account_id": 301}
    at = rc.stamp(now - timedelta(seconds=4))
    edge = {
        **allocation,
        "request_id": "edge-a",
        "native_client_request_id": "client-a",
        "ts": at,
        "duration_ms": 100,
        "outcome": "success",
    }
    error = {**edge, "request_id": "edge-b", "native_client_request_id": None, "outcome": "upstream_error"}
    cfg.telemetry.write_text("".join(json.dumps(row) + "\n" for row in (edge, error, error)))
    native = {"model": model, "group_id": 1, "account_id": 301, "api_key_id": 7, "created_at": at}
    ok = {**native, "kind": "success", "request_id": "client:client-a", "first_token_ms": 650}
    failed = {**native, "kind": "error", "request_id": "edge-b", "status_code": 429, "error_id": 2}
    requests = [
        ok,
        ok,
        failed,
        {**failed, "account_id": None, "error_id": 9},
        {**failed, "error_id": 10, "status_code": 403},
    ]
    provider = [{**native, "id": 2, "status_code": 429}, {**native, "id": 6, "status_code": 200}]

    def respond(method, path, query, body, headers):
        assert method == "GET" and query["group_id"] == "1"
        assert query["end_time"] == rc.stamp(now)
        data = {"/api/v1/admin/ops/requests": requests, "/api/v1/admin/ops/upstream-errors": provider}[path]
        return 200, {"code": 0, "data": {"page": 1, "page_size": 100, "items": data, "total": len(data)}}

    with serve_json(respond) as base:
        admin = native_pool.Admin(base, credentials={"SUB2API_ADMIN_KEY": "fixture-native-key"})
        result = native_ops.inspect_requests(
            cfg,
            admin,
            model,
            now - timedelta(seconds=60),
            now,
            clock=lambda: now,
            exclude_auth_rejections=True,
        )
    first = result["suppliers"]["1"]
    assert first["billed_usage_rows"] == first["final_error_rows"] == first["provider_final_error_rows"] == 1
    assert first["native_ttft_samples"] == first["recovered_provider_log_rows"] == 1
    assert (
        first["edge_attempts"] == first["edge_attempts_with_native_row"] == 2
        and first["edge_join_fraction"] == 1
    )
    assert result["coverage"] == {
        "auth_rejections_excluded": 1,
        "unmapped_error_rows": 1,
        "edge_duplicate_rows": 1,
        "native_duplicate_rows": 1,
    }


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [("page", 2, "pagination"), ("items", [], "incomplete"), ("total", True, "pagination")],
)
def test_ops_observation_rejects_partial_windows(field, value, message):
    class Api:
        def call(self, method, path):
            assert method == "GET" and "page_size=100" in path
            return {"items": [{}], "total": 1, "page": 1, "page_size": 100, field: value}

    with pytest.raises(ValueError, match=message):
        native_ops.paged(Api(), "/admin/ops/requests", {"kind": "all"}, 1)
