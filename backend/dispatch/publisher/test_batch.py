"""The buyer fixture enforces the wire schema published by A6 for atomic token batches."""

import copy
import time
from unittest.mock import patch

import pytest

from dispatch import a6_bind, a6_provision
from dispatch.exposure import buyer
from dispatch.procurement import spot_a6
from dispatch.publisher.test_exposure import Exchange, OWNER


def exchange():
    model = "Astra"
    api = Exchange(model, "responses")
    return api, buyer.new_record(model, api.offers[1])


def test_new_batch_uses_only_documented_item_fields_and_retains_model_and_unlimited_settings():
    api, tx = exchange()
    original = api.call
    seen = []

    def strict(method, path, query=None, body=None, extra_headers=None):
        if path == a6_provision.BATCH:
            (item,) = body["tokens"]
            assert set(item) == {
                "name",
                "remain_quota",
                "unlimited_quota",
                "expired_time",
                "model_limits_enabled",
                "model_limits",
                "cross_group_retry",
            }
            assert item["model_limits"] == "Astra" and item["cross_group_retry"] is False
            assert item["unlimited_quota"] and item["remain_quota"] == 0 and item["expired_time"] == -1
            seen.append(extra_headers["Idempotency-Key"])
        return original(method, path, query, body, extra_headers)

    with patch.object(api, "call", strict):
        assert spot_a6.issue_token(api, OWNER, tx, lambda: None)
    assert seen == [tx["id"]]


def test_precise_server_rejection_and_a_second_empty_exact_lookup_are_required_to_correct_legacy_payload():
    api, tx = exchange()
    tx["attempted_at"] = int(time.time()) - 65
    old_id = tx["id"]
    saved, issued, searched = [], [], []

    def save():
        saved.append(copy.deepcopy(tx))

    original = api.call

    def strict(method, path, query=None, body=None, extra_headers=None):
        if path == "/api/token/search":
            searched.append(query["keyword"])
        if path == a6_provision.BATCH:
            item = body["tokens"][0]
            key = extra_headers["Idempotency-Key"]
            issued.append((key, copy.deepcopy(item)))
            if "routing_allow_fallback" in item:
                raise a6_bind.APIError("POST /api/token/batch-create HTTP 400 (token_batch_invalid)", 400)
            assert saved[-1]["corrected_batch"]["key"] == key
            assert saved[-1]["batch_rejection"]["key"] == old_id
            assert len(searched) >= 2
        return original(method, path, query, body, extra_headers)

    with patch.object(api, "call", strict):
        with pytest.raises(a6_bind.APIError):
            spot_a6.issue_token(api, OWNER, tx, save)
        rejection = saved[-1].get("batch_rejection")
        assert rejection and rejection["code"] == "token_batch_invalid" and rejection["http_status"] == 400
        assert spot_a6.issue_token(api, OWNER, tx, save)
        assert spot_a6.issue_token(api, OWNER, tx, save)
    assert len(issued) == 2 and issued[0][0] == old_id and issued[1][0] != old_id
    old, new = issued[0][1], issued[1][1]
    assert old.pop("routing_allow_fallback") is False and old == new
    assert tx["id"] == old_id and len(api.receipts) == 1


@pytest.mark.parametrize(
    "status,code",
    [
        (409, "token_batch_unconfirmed"),
        (409, "token_management_key_conflict"),
        (400, "unlisted_secret_text"),
        (503, "token_batch_write_failed"),
        (None, None),
    ],
)
def test_ambiguous_legacy_submission_never_changes_its_key_or_wire_request(status, code):
    api, tx = exchange()
    tx["attempted_at"] = int(time.time()) - 30
    original = api.call
    posted = []

    def unavailable(method, path, query=None, body=None, extra_headers=None):
        if path == a6_provision.BATCH:
            posted.append((extra_headers["Idempotency-Key"], copy.deepcopy(body)))
            raise a6_bind.APIError("POST /api/token/batch-create rejected (" + str(code) + ")", status)
        return original(method, path, query, body, extra_headers)

    with patch.object(api, "call", unavailable):
        for _ in range(2):
            with pytest.raises(a6_bind.APIError):
                spot_a6.issue_token(api, OWNER, tx, lambda: None)
        tx["attempted_at"] = int(time.time()) - 90000
        with pytest.raises(a6_bind.Blocked):
            spot_a6.issue_token(api, OWNER, tx, lambda: None)
    assert len(posted) == 2 and posted[0] == posted[1]
    assert posted[0][0] == tx["id"] and posted[0][1]["tokens"][0]["routing_allow_fallback"] is False
    assert "corrected_batch" not in tx and "batch_rejection" not in tx


def test_definitive_rejection_does_not_permit_adopting_an_unrelated_newly_appeared_name():
    api, tx = exchange()
    tx["attempted_at"] = int(time.time()) - 60
    original = api.call

    def invalid(method, path, query=None, body=None, extra_headers=None):
        if path == a6_provision.BATCH:
            raise a6_bind.APIError("POST /api/token/batch-create HTTP 400 (token_batch_invalid)", 400)
        return original(method, path, query, body, extra_headers)

    with patch.object(api, "call", invalid), pytest.raises(a6_bind.APIError):
        spot_a6.issue_token(api, OWNER, tx, lambda: None)
    api.add(93, {**tx["item"], "created_time": int(time.time())})
    with pytest.raises(spot_a6.Condition):
        spot_a6.issue_token(api, OWNER, tx, lambda: None)
    assert not api.receipts and not tx.get("corrected_batch") and not tx.get("token_id")
