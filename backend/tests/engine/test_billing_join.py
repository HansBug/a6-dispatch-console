import json
from decimal import Decimal

import pytest

from dispatch import billing_join as billing


EDGE = {
    "request_id": "edge-a",
    "native_client_request_id": "client-a",
    "plan_version": "revision-a",
    "model": "example-usage",
    "supplier_id": 1,
    "channel_id": 101,
    "listing_id": 201,
    "account_id": 301,
    "token_id": 401,
    "outcome": "success",
}
USAGE = {"id": 1, "request_id": "client:client-a", "account_id": 301, "upstream_request_id": "upstream-a"}
CHARGE = {
    "id": 2,
    "type": 2,
    "request_id": "upstream-a",
    "created_at": 101,
    "model_name": "example-usage",
    "token_id": 401,
    "quota": 125,
    "prompt_tokens": 10,
    "completion_tokens": 4,
    "channel": 101,
    "route_type": "pin",
    "smart_route_subscription_id": 0,
}


def join(edges, usage, ledger, bindings=()):
    return [
        row["billing_join"]
        for row in billing.enrich(
            edges, billing.index_rows(usage), billing.index_rows(ledger), bindings, Decimal("500")
        )
    ]


@pytest.mark.parametrize(
    ("changes", "status", "mismatch"),
    [
        ({}, "verified", False),
        ({"channel": 102}, "channel_mismatch", True),
        ({"model_name": "different"}, "model_mismatch", True),
        ({"smart_route_subscription_id": 12}, "route_evidence_conflict", True),
        ({"route_type": "smart"}, "route_mode_mismatch", True),
        ({"smart_route_subscription_id": None}, "fallback_unknown", False),
        ({"other": {"smart_route_fallback_used": True}}, "fallback", True),
        ({"other": {"actual_channel_id": 102}}, "route_evidence_conflict", True),
        ({"channel": None}, "channel_unknown", False),
    ],
)
def test_distinguish_verified_pin_unknown_and_contradictory_routes(changes, status, mismatch):
    (info,) = join([EDGE], [USAGE], [{**CHARGE, **changes}])
    assert (info["status"], info["mismatch"]) == (status, mismatch)
    assert (info["quota_units"], info["cost_usd"]) == (125, "0.25")
    if status == "verified":
        assert info["route_evidence"] == "pin_no_pool" and info["fallback_used"] is False


@pytest.mark.parametrize(
    ("usage", "charges", "status"),
    [
        ([{**USAGE, "request_id": "client-a"}], [CHARGE], "native_usage_missing"),
        ([USAGE, {**USAGE, "id": 11}], [CHARGE], "native_usage_ambiguous"),
        ([{**USAGE, "account_id": 302}], [CHARGE], "native_account_mismatch"),
        ([USAGE], [], "a6_log_missing"),
        ([USAGE], [{**CHARGE, "token_id": 402}], "a6_token_unmatched"),
        ([USAGE], [{**CHARGE, "type": 5}], "a6_error_only"),
        ([USAGE], [{**CHARGE, "_a6_ledger_source": "request_summary"}], "a6_settlement_unconfirmed"),
        ([USAGE], [CHARGE, {**CHARGE, "id": 3}], "a6_ambiguous"),
        ([USAGE], [CHARGE, {**CHARGE, "quota": 255}], "a6_ambiguous"),
    ],
)
def test_ambiguous_or_unsettled_record_cannot_supply_a_charge(usage, charges, status):
    (info,) = join([EDGE], usage, charges)
    assert info["status"] == status and info["count_attempt"] is True
    assert "quota_units" not in info and "cost_usd" not in info


def test_attempt_denominator_and_receipt_ownership_remain_independent():
    duplicate = join([EDGE, EDGE], [USAGE, USAGE], [CHARGE, CHARGE])
    assert [info["count_attempt"] for info in duplicate] == [True, False]
    assert sum(info.get("quota_units", 0) for info in duplicate) == 125

    second = {**EDGE, "request_id": "edge-b", "native_client_request_id": "client-b"}
    usage = [USAGE, {**USAGE, "id": 2, "request_id": "client:client-b"}]
    shared = join([EDGE, second], usage, [CHARGE])
    assert [row["status"] for row in shared] == ["a6_request_reused"] * 2
    assert all(row["count_attempt"] and "cost_usd" not in row for row in shared)

    separate = join(
        [EDGE, {**second, "token_id": 402}],
        usage,
        [CHARGE, {**CHARGE, "token_id": 402, "id": 3, "quota": 75}],
    )
    assert [row["cost_usd"] for row in separate] == ["0.25", "0.15"]


def test_only_an_exact_historical_revision_supplies_a_missing_token():
    binding = {key: EDGE[key] for key in (*billing.BINDING, "token_id")}
    missing = {key: value for key, value in EDGE.items() if key != "token_id"}
    assert join([missing], [USAGE], [CHARGE], [binding])[0]["status"] == "verified"
    for field in billing.BINDING:
        other = {**binding, field: binding[field] + 1 if isinstance(binding[field], int) else "other"}
        assert join([missing], [USAGE], [CHARGE], [other])[0]["status"] == "token_binding_missing"
    assert (
        join([EDGE], [USAGE], [CHARGE], [{**binding, "token_id": 402}])[0]["status"]
        == "token_binding_conflict"
    )


def test_billing_cli_reads_both_envelopes_and_preserves_failed_attempts(tmp_path, capsys):
    edges, native, summary, detail = [tmp_path / name for name in ("attempts", "usage", "summary", "charges")]
    failed = {**EDGE, "outcome": "transport_error", "request_id": "edge-b", "native_client_request_id": None}
    edges.write_text("\n".join(json.dumps(row) for row in (EDGE, failed)))
    native.write_text(json.dumps({"code": 0, "data": {"items": [USAGE]}}))
    summary.write_text(json.dumps({"success": True, "data": {"total": 1, "items": [CHARGE]}}))
    detail.write_text(
        json.dumps(
            {
                "success": True,
                "data": {
                    "items": [{**CHARGE, "content": "sample body"}],
                    "has_more": False,
                    "next_cursor": "page-end",
                },
            }
        )
    )
    args = [
        "--edge",
        str(edges),
        "--sub2-usage",
        str(native),
        "--a6-log",
        str(summary),
        "--quota-per-usd",
        "500",
    ]
    billing.main(args)
    head = json.loads(capsys.readouterr().out.splitlines()[0])["billing_join"]
    assert head["status"] == "a6_settlement_unconfirmed" and "cost_usd" not in head
    billing.main(args + ["--a6-charges", str(detail)])
    out = capsys.readouterr().out
    good, bad = [json.loads(line) for line in out.splitlines()]
    assert good["billing_join"]["cost_usd"] == "0.25"
    assert good["billing_join"]["settlement"] == "incremental"
    assert bad["outcome"] == "transport_error" and bad["billing_join"]["status"] == "native_client_id_missing"
    assert "sample body" not in out


@pytest.mark.parametrize("fault", ["ok", "conflicting_id", "cursor_cycle", "wrong_token", "rate_limit"])
def test_live_join_obeys_token_cursor_and_native_exact_total(serve_json, monkeypatch, fault):
    paths = []

    def respond(method, path, query, body, headers):
        assert method == "GET" and body is None
        paths.append(path)
        if path == "/api/v1/admin/usage":
            assert query["request_id"] == "client:client-a" and query["exact_total"] == "true"
            assert headers["X-Api-Key"] == "synthetic-read-key"
            return 200, {"code": 0, "data": {"total": 1, "items": [USAGE]}}
        assert path == "/api/log/self/incremental"
        assert headers["Authorization"] == "synthetic-market-key" and headers["New-Api-User"] == "1"
        if fault == "rate_limit":
            return 429, {"success": False, "code": "rate_limited"}
        first = "cursor" not in query
        if first:
            assert query == {"start_timestamp": "100", "token_id": "401", "limit": "1000"}
        else:
            assert query == {"cursor": "opaque-a", "limit": "1000"}
        row = dict(CHARGE)
        if not first and fault == "conflicting_id":
            row["quota"] += 1
        if fault == "wrong_token":
            row["token_id"] = 402
        data = {
            "data_through": 120,
            "settlement_delay_seconds": 60,
            "pending": False,
            "has_more": first or fault == "cursor_cycle",
            "next_cursor": "opaque-a",
            "items": [row],
        }
        return 200, {"success": True, "data": data}

    with serve_json(respond) as base:
        monkeypatch.setattr(billing, "API_ORIGIN", base)
        monkeypatch.setenv("A6_USER_ID", "1")
        monkeypatch.setenv("A6_SYSTEM_ACCESS_TOKEN", "synthetic-market-key")
        monkeypatch.setenv("SUB2API_ADMIN_KEY", "synthetic-read-key")
        monkeypatch.delenv("SUB2API_ADMIN_TOKEN", raising=False)
        native = billing.online("native", base + "/api/v1")
        ledger = billing.online("a6", None, windows={401: (100, 110)})
        (event,) = billing.enrich([EDGE], native, ledger, per_usd=Decimal(500))
        info = event["billing_join"]
        if fault == "ok":
            assert (info["status"], info["settlement"], info["cost_usd"]) == (
                "verified",
                "incremental",
                "0.25",
            )
            assert paths.count("/api/log/self/incremental") == 2
        else:
            assert info["status"] == "a6_read_unavailable" and "cost_usd" not in info
            count = len(paths)
            with pytest.raises(billing.SourceUnavailable):
                ledger("another-request")
            assert len(paths) == count
