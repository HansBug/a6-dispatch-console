import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from dispatch import native_pool as native


@pytest.fixture
def native_case(market_case):
    _, snap, inventory = market_case
    plan = {
        "model": snap["model"],
        "protocol": "responses",
        "asof": snap["asof"],
        "accounts": [
            {k: row[k] for k in ("supplier_id", "channel_id", "listing_id")} for row in inventory[:2]
        ],
    }
    keys = {"1": "test-key-first", "2": "test-key-second"}
    bundle = native.render(plan, keys, 4, "2000-01-01T00:00:00Z")
    group = {**native.group_payload(plan), "id": 1, "status": "active"}
    members = deepcopy(bundle["accounts"])
    for idx, row in enumerate(members, 301):
        row["credentials"].pop("api_key")
        row.update(
            id=idx, status="active", schedulable=True, group_ids=[1], credentials_status={"has_api_key": True}
        )
    return plan, keys, group, members


def test_native_import_bind_readback_and_repeat_use_one_account_per_exact_offer(
    native_case, serve_json, tmp_path, monkeypatch
):
    plan, keys, group, _ = native_case
    plan_path, key_path, out = [tmp_path / label for label in ("plan.json", "keys.json", "result.json")]
    native.atomic_json(plan_path, plan)
    native.atomic_json(key_path, keys)
    imported = {}
    writes = []

    def respond(method, path, query, body, headers):
        assert headers["X-Api-Key"] == "fixture-native-admin"
        if method == "POST":
            assert headers["Idempotency-Key"].startswith("a6-pool-")
            writes.append(path)
        if (method, path) == ("GET", "/api/v1/admin/groups/1"):
            data = group
        elif (method, path) == ("GET", "/api/v1/admin/channels"):
            data = {"total": 0, "items": []}
        elif (method, path) == ("GET", "/api/v1/admin/accounts"):
            members = list(imported.values())
            if "group" in query:
                members = [m for m in members if m["group_ids"] == [int(query["group"])]]
            data = {"total": len(members), "items": members}
        elif method == "GET" and path.startswith("/api/v1/admin/accounts/"):
            data = imported[int(path.rsplit("/", 1)[1])]
        elif (method, path) == ("POST", "/api/v1/admin/accounts/data"):
            assert body["skip_default_group_bind"] is True
            (row,) = body["data"]["accounts"]
            ident = row["extra"]["a6_pool"]
            sid = ident["supplier_id"]
            assert row["credentials"].pop("api_key") == keys[str(sid)]
            assert row["credentials"]["model_mapping"] == {plan["model"]: plan["model"]}
            assert row["extra"]["a6_dispatch"]["state"] == "managed_pending"
            assert "group_ids" not in row and "share" not in row
            row.update(
                id=300 + sid,
                group_ids=[],
                schedulable=True,
                status="active",
                credentials_status={"has_api_key": True},
                concurrency=4,
            )
            imported[row["id"]] = row
            data = {"account_created": 1, "account_failed": 0}
        elif (method, path) == ("POST", "/api/v1/admin/accounts/bulk-update"):
            assert body == {"account_ids": [301, 302], "group_ids": [1]}
            for row in imported.values():
                row["group_ids"] = [1]
            data = {"failed": 0, "success_ids": [301, 302]}
        else:
            raise AssertionError((method, path))
        return 200, {"code": 0, "data": data}

    with serve_json(respond) as base:
        monkeypatch.setenv("SUB2API_ADMIN_KEY", "fixture-native-admin")
        monkeypatch.delenv("SUB2API_ADMIN_TOKEN", raising=False)
        flags = ["--plan", str(plan_path), "--out", str(out), "--admin-url", base, "--group-id", "1"]
        assert native.main(["install", "--keys", str(key_path), *flags]) == 0
        assert native.main(["install", "--keys", str(key_path), *flags]) == 0
        assert native.main(["audit", "--provisioned-only", *flags]) == 0
    assert writes == ["/api/v1/admin/accounts/data"] * 2 + ["/api/v1/admin/accounts/bulk-update"]
    assert out.stat().st_mode & 0o777 == 0o600
    report = json.loads(out.read_text())
    assert report["model"] == plan["model"] and report["group_id"] == 1
    assert [row["account_id"] for row in report["accounts"]] == [301, 302]
    assert all(row["schedulable"] for row in report["accounts"])
    assert not any(key in out.read_text() for key in keys.values())


@pytest.mark.parametrize(
    "drift",
    [
        "credentials_missing",
        "alias_mapping",
        "unexpected_group",
        "active_channel_bills_requested",
        "allowlist",
        "unowned_extra",
        "duplicate_supplier",
    ],
)
def test_strict_inventory_rejects_native_drift(native_case, drift):
    plan, _, group, members = native_case
    channels = []
    if drift == "credentials_missing":
        members[0]["credentials_status"]["has_api_key"] = False
    elif drift == "alias_mapping":
        members[0]["credentials"]["model_mapping"] = {"example-alias": plan["model"]}
    elif drift == "unexpected_group":
        members[0]["group_ids"].append(2)
    elif drift == "active_channel_bills_requested":
        channels = [{"status": "active", "group_ids": [1], "billing_model_source": "requested"}]
    elif drift == "allowlist":
        group["model_allowlist"]["models"].append("other")
    elif drift == "unowned_extra":
        plan["accounts"].pop()
        del members[1]["extra"]["a6_dispatch_pending"]
    else:
        members.append({**members[0], "id": 499})
    with pytest.raises(native.PoolError):
        native.inspect_pool(plan, group, members, channels, provisioned_only=True)


def test_partial_audit_recovers_only_unique_authorized_accounts(native_case):
    plan, _, group, members = native_case
    for sid, request in enumerate(plan["accounts"], 1):
        request["account_id"] = 300 + sid
    wrong_copy = {**members[0], "id": 999}
    members[1]["credentials_status"]["has_api_key"] = False
    report = native.inspect_pool(
        plan, group, members + [wrong_copy], [], provisioned_only=True, allow_missing=True
    )
    assert [r["account_id"] for r in report["accounts"]] == [301]
    plan["accounts"][0].pop("account_id")
    report = native.inspect_pool(
        plan, group, members + [wrong_copy], [], provisioned_only=True, allow_missing=True
    )
    assert not report["accounts"]


@pytest.mark.parametrize("limit", ["quota", "quota_daily", "quota_weekly", "model_cooldown", "expiration"])
def test_budget_or_live_cooldown_retains_identity_while_pausing_new_work(native_case, limit):
    plan, _, group, members = native_case
    now = datetime.now(timezone.utc)
    if limit == "model_cooldown":
        members[0]["extra"]["model_rate_limits"] = {
            plan["model"]: {"rate_limit_reset_at": (now + timedelta(days=1)).isoformat()}
        }
    elif limit == "expiration":
        members[0].update(auto_pause_on_expired=True, expires_at=(now - timedelta(hours=1)).timestamp())
    else:
        members[0].update({limit + "_limit": 2, limit + "_used": 2})
    report = native.inspect_pool(plan, group, members, [])
    assert [(row["account_id"], row["schedulable"]) for row in report["accounts"]] == [
        (301, False),
        (302, True),
    ]


@pytest.mark.parametrize(
    "supplied", [{"1": "valid"}, {"1": "same", "2": "same"}, {"1": "valid", "2": "<key>"}]
)
def test_incomplete_or_reused_keys_cannot_build_an_export(native_case, supplied, tmp_path, monkeypatch):
    plan, _, _, _ = native_case
    plan_file, key_file, output = [tmp_path / name for name in ("plan", "keys", "output")]
    native.atomic_json(plan_file, plan)
    native.atomic_json(key_file, supplied)
    monkeypatch.setenv("A6_KEY_2", "test-other-source")
    with pytest.raises(native.PoolError):
        native.main(["render", "--plan", str(plan_file), "--keys", str(key_file), "--out", str(output)])
    assert not output.exists()


@pytest.mark.parametrize("staging_visible", [True, False])
def test_replacing_offer_stages_standby_before_attaching_to_committed_group(native_case, staging_visible):
    plan, _, group, members = native_case
    model = plan["model"]
    head = {
        "group_id": 1,
        "account_ids": [301, 302],
        "members": {str(row["id"]): deepcopy(row["extra"]["a6_pool"]) for row in members},
    }
    channels = [
        {
            "id": 1,
            "group_ids": [1],
            "status": "active",
            "billing_model_source": "upstream",
            "features_config": {"a6_dispatch": {"models": {model: head}}},
        }
    ]
    incumbent = members[0]
    successor = deepcopy(incumbent)
    successor.update(id=303, group_ids=[])
    successor["extra"]["a6_pool"].update(channel_id=111, listing_id=211)
    del successor["extra"]["a6_dispatch_pending"], successor["extra"]["a6_dispatch"]
    plan["accounts"][0].update(channel_id=111, listing_id=211, account_id=303)
    members.append(successor)
    writes = []

    class Gateway:
        def pages(self, path, **query):
            if path == "/admin/channels":
                return channels
            assert path == "/admin/accounts"
            return [row for row in members if "group" not in query or row["group_ids"] == [query["group"]]]

        def call(self, method, path, body=None):
            if method == "GET":
                if path == "/admin/groups/1":
                    return group
                return next(row for row in members if path == f"/admin/accounts/{row['id']}")
            assert path == "/admin/accounts/bulk-update" and body["account_ids"] == [303]
            writes.append(body)
            if "extra" in body and staging_visible:
                successor["extra"].update(body["extra"])
            if "group_ids" in body:
                assert successor["extra"]["a6_dispatch"]["state"] == "managed_pending"
                assert successor["extra"]["a6_dispatch"]["share"] == 0
                successor["group_ids"] = body["group_ids"]
            return {"failed": 0, "success_ids": [303]}

    gateway = Gateway()
    if staging_visible:
        result = native.bind(gateway, plan, 1)
        assert [row["account_id"] for row in result["accounts"]] == [303, 302]
        assert successor["group_ids"] == [1] and len(writes) == 2
        native.bind(gateway, plan, 1)
        assert len(writes) == 2
    else:
        with pytest.raises(native.PoolError, match="staging did not read back"):
            native.bind(gateway, plan, 1)
        assert len(writes) == 1 and successor["group_ids"] == []
    assert incumbent["group_ids"] == [1] and head["account_ids"] == [301, 302]


@pytest.mark.parametrize("problem", ["changing_total", "duplicate_on_page", "empty_last_page"])
def test_paged_native_inventory_never_proves_an_incomplete_group(serve_json, problem):
    def respond(method, path, query, body, headers):
        assert method == "GET" and path == "/api/v1/admin/accounts"
        if query["page"] == "1":
            data = {"total": 101, "items": [{"id": i} for i in range(1, 101)]}
        else:
            data = {
                "changing_total": {"total": 100, "items": []},
                "duplicate_on_page": {"total": 101, "items": [{"id": 100}]},
                "empty_last_page": {"total": 101, "items": []},
            }[problem]
        return 200, {"code": 0, "data": data}

    with serve_json(respond) as base:
        admin = native.Admin(base, credentials={"SUB2API_ADMIN_TOKEN": "fixture-admin-token"})
        with pytest.raises(native.PoolError, match="inventory"):
            admin.pages("/admin/accounts", group=1)
