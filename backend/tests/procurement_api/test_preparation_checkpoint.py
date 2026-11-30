import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dispatch import a6_bind, a6_provision
from dispatch.exposure import preparation
from dispatch.exposure.controller import Exposure
from dispatch.publisher.test_exposure import OWNER, Exchange, Gateway, plan_for


@pytest.mark.parametrize(("method", "path", "phase"), [
    ("POST", a6_provision.BATCH, "token_issue"),
    ("POST", a6_provision.REVEAL, "token_reveal"),
    ("GET", "/api/token/search", "token_search"),
    ("GET", "/api/token/15/routes", "pin"),
    ("POST", "/api/marketplace/pin", "pin"),
    ("GET", "/api/token/15", "token_lookup"),
    ("GET", "/api/marketplace/public/channels/search", "public_quote"),
    ("POST", "/api/unknown", "unknown"),
    ("GET", "unrecognized", "unknown"),
])
def test_failed_preparation_records_only_the_phase_status_and_known_provider_code(method, path, phase):
    worker = SimpleNamespace(record={}, save=Mock())
    tx = {"candidate": {"supplier_id": 1, "channel_id": 10, "listing_id": 100}}
    error = a6_bind.APIError(f"{method} {path} rejected private-text (token_limit_reached)", 403)
    preparation.remember(worker, tx, error=error)

    saved = worker.record["binding_checks"]["1:10:100"]
    assert saved["provider"] == {"http_status": 403, "code": "token_limit_reached", "phase": phase}
    assert saved["state"] == "registered"
    assert "private-text" not in json.dumps(saved)
    worker.save.assert_called_once_with()


def test_unacknowledged_database_checkpoint_stops_enrollment_after_native_commit(tmp_path):
    model = "Example.Model"
    buyer, native = Exchange(model, "responses"), Gateway()
    worker = Exposure(tmp_path / "private", tmp_path / "state", model, "responses",
                      admin=native, buyer=buyer, owner=OWNER)
    active = plan_for(buyer, model, "responses")
    assert worker.run(True, "first", active)["status"] == "open"
    previous_tokens = set(buyer.tokens)
    next_plan = plan_for(buyer, model, "responses", (.25, .75))
    candidate = plan_for(buyer, model, "responses", (.25, .25, .5))["accounts"][-1]
    next_plan["enrollment_targets"] = [
        {}, dict(candidate, model="Different.Model"), candidate, dict(candidate)
    ]

    worker.on_applied = Mock(side_effect=ConnectionError("checkpoint unavailable"))
    result = worker.run(True, "second", next_plan)
    assert result["applied_plan_id"] == "second" and result["effective"]
    assert [(row["supplier_id"], row["state"]) for row in result["enrollment"]] == [(3, "pending")]
    assert set(buyer.tokens) == previous_tokens
    worker.on_applied.assert_called_once()

    worker.on_applied = Mock()
    retried = worker.run(True, "second", next_plan)
    assert [(row["supplier_id"], row["state"]) for row in retried["enrollment"]] == [(3, "ready")]
    assert len(set(buyer.tokens) - previous_tokens) == 1
