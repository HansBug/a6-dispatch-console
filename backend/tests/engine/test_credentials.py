import json
from datetime import datetime, timezone

import pytest

from dispatch import a6_bind as bind
from dispatch import a6_provision as provision


BATCH_TOKEN_FIELDS = {
    "name", "remain_quota", "unlimited_quota", "expired_time", "model_limits_enabled",
    "model_limits", "allow_ips", "group", "cross_group_retry",
}


class BuyerMarket:
    """A buyer account with its own restricted tokens, public quotes and current pins."""

    def __init__(self, rows):
        self.quotes = {row["supplier_id"]: row for row in rows}
        self.tokens = {}
        self.keys = {}
        self.quota_readbacks = {}
        self.pins = {}
        self.batches = []
        self.pin_writes = []
        self.lose_receipt = False
        self.calls = []

    def respond(self, method, path, query, body, headers):
        self.calls.append((method, path))
        assert headers["New-Api-User"] == "1"
        assert headers["Authorization"] == "synthetic-buyer-session"
        if (method, path) == ("GET", "/api/token/search"):
            matches = [row for row in self.tokens.values() if row["name"] == query["keyword"]]
            data = {"total": len(matches), "items": matches}
        elif (method, path) == ("POST", "/api/token/batch-create"):
            self.batches.append((headers["Idempotency-Key"], body))
            if any(not spec.keys() <= BATCH_TOKEN_FIELDS for spec in body["tokens"]):
                return 400, {"success": False, "code": "token_batch_invalid"}
            data = []
            for spec in body["tokens"]:
                token_id = 401 + len(self.tokens)
                self.tokens[token_id] = {
                    **spec, "id": token_id, "status": 1, "used_quota": 0, "routing_allow_fallback": True,
                }
                self.keys[token_id] = f"fixture-inference-{token_id}"
                data.append({"id": token_id, "key": self.keys[token_id]})
            if self.lose_receipt:
                return 503, {"success": False, "code": "receipt_unavailable"}
        elif (method, path) == ("POST", "/api/token/batch/keys"):
            data = {"keys": {str(tid): self.keys[tid] for tid in body["ids"]}}
        elif method == "GET" and path.startswith("/api/token/"):
            token_id = int(path.rsplit("/", 1)[1])
            data = {**self.tokens[token_id], **self.quota_readbacks.get(token_id, {})}
        elif (method, path) == ("GET", "/api/subscriptions"):
            data = {"total": 0, "items": []}
        elif (method, path) == ("GET", "/api/marketplace/channels/search"):
            quote = self.quotes[int(query["supplier_id"])]
            assert query["model"] == quote["model_name"]
            data = {"total": 1, "items": [quote]}
        elif (method, path) == ("GET", "/api/marketplace/pins"):
            pin = self.pins.get(int(query["token_id"]))
            data = [pin] if pin else []
        elif (method, path) == ("POST", "/api/marketplace/pin"):
            token_id = body["token_id"]
            quote = next(q for q in self.quotes.values() if q["channel_id"] == body["channel_id"])
            assert token_id not in self.pins
            self.pin_writes.append((path, token_id))
            self.pins[token_id] = {
                **body,
                "id": 1000 + token_id,
                "created_at": 100,
                "status": "active",
                "route_effective": True,
                "fallback_effective": False,
                "auto_accept_enabled": False,
                "current_charge_type": quote["charge_type"],
                **{"current_" + k: quote[k] for k in bind.PRICE_FIELDS},
            }
            data = None
        elif (method, path) == ("POST", "/api/marketplace/unpin"):
            del self.pins[body["token_id"]]
            self.pin_writes.append((path, body["token_id"]))
            data = None
        else:
            raise AssertionError((method, path))
        return 200, {"success": True, "data": data}


@pytest.fixture
def buyer(market_case, tmp_path, serve_json, monkeypatch):
    policy, snap, inventory = market_case
    public = snap["items"][:2]
    plan = {
        "model": policy["model"],
        "protocol": "responses",
        "accounts": [
            {
                **{k: row[k] for k in ("supplier_id", "channel_id", "listing_id", *bind.TERMS)},
                "price_micros": {k: row[k] for k in bind.PRICE_FIELDS},
            }
            for row in public
        ],
    }
    (tmp_path / "plan.json").write_text(json.dumps(plan))
    market = BuyerMarket(public)
    with serve_json(market.respond) as origin:
        monkeypatch.setattr(bind, "BASE", origin)
        monkeypatch.setenv("A6_USER_ID", "1")
        monkeypatch.setenv("A6_SYSTEM_ACCESS_TOKEN", "synthetic-buyer-session")
        yield market, inventory[:2]


def prepare(root, *flags):
    return provision.main([str(root / "plan.json"), "--out", str(root / "private"), *map(str, flags)])


def pin(root, *flags):
    return bind.main(
        [str(root / "plan.json"), "--token-map", str(root / "private/token-map.json"), *map(str, flags)]
    )


@pytest.mark.parametrize("payment", ["finite", "shared_wallet"])
def test_token_creation_reads_back_model_limits_and_replays_existing_receipt(
    buyer, tmp_path, capsys, payment
):
    market, _ = buyer
    limits = ["--quota-units", "1250"] if payment == "finite" else ["--pay-as-used"]
    assert prepare(tmp_path, *limits) == 0
    assert not (tmp_path / "private").exists() and not market.calls
    assert prepare(tmp_path, *limits, "--apply") == 0
    assert prepare(tmp_path, *limits, "--apply") == 0
    assert len(market.batches) == 1 and market.batches[0][0]
    for token in market.batches[0][1]["tokens"]:
        assert set(token) <= BATCH_TOKEN_FIELDS
        assert token["model_limits"] == "example-engine-model" and token["model_limits_enabled"]
        assert token["cross_group_retry"] is False
        assert token["unlimited_quota"] is (payment == "shared_wallet")
        assert token["remain_quota"] == (1250 if payment == "finite" else 0)
    assert all(row["routing_allow_fallback"] is True for row in market.tokens.values())
    folder = tmp_path / "private"
    assert folder.stat().st_mode & 0o777 == 0o700
    for path in folder.iterdir():
        assert path.stat().st_mode & 0o777 == 0o600
    assert json.loads((folder / "token-map.json").read_text()) == {"1": 401, "2": 402}
    assert json.loads((folder / "inference-keys.json").read_text()) == {
        str(i): "sk-" + market.keys[400 + i] for i in (1, 2)
    }
    assert "fixture-inference-" not in capsys.readouterr().out


def test_uncertain_submission_recovers_only_verified_names_and_ids(buyer, tmp_path):
    market, _ = buyer
    market.lose_receipt = True
    flags = ["--apply", "--quota-units", "50"]
    assert prepare(tmp_path, *flags) == 1
    assert prepare(tmp_path, *flags, "--retry-same-batch") == 1
    recovery = tmp_path / "reviewed.json"
    recovery.write_text(json.dumps({"1": 402, "2": 401}))
    assert prepare(tmp_path, *flags, "--recover-map", recovery) == 1
    assert not (tmp_path / "private/inference-keys.json").exists()
    recovery.write_text(json.dumps({"1": 401, "2": 402}))
    assert prepare(tmp_path, *flags, "--recover-map", recovery) == 0
    assert len(market.batches) == 1


def test_first_run_refuses_existing_names_and_private_receipts_detect_key_rotation(buyer, tmp_path):
    market, _ = buyer
    flags = ["--apply", "--quota-units", "60"]
    plan = json.loads((tmp_path / "plan.json").read_text())
    name = provision.items_for(plan, "sub2", 60, -1)[0]["name"]
    market.tokens[900] = {"id": 900, "name": name}
    assert prepare(tmp_path, *flags) == 1 and market.batches == []
    del market.tokens[900]
    assert prepare(tmp_path, *flags) == 0
    key_path = tmp_path / "private/inference-keys.json"
    saved = key_path.read_bytes()
    market.keys[401] = "rotated-test-inference-401"
    assert prepare(tmp_path, *flags) == 1
    assert len(market.batches) == 1 and key_path.read_bytes() == saved


def test_preflight_quote_and_journal_protect_the_entire_batch(buyer, tmp_path, capsys):
    market, _ = buyer
    assert prepare(tmp_path, "--quota-units", "250", "--apply") == 0
    capsys.readouterr()
    assert pin(tmp_path, "--inspect") == 0
    quotes = tmp_path / "quotes.json"
    quotes.write_text(capsys.readouterr().out)
    assert pin(tmp_path, "--check") == 2
    journal = tmp_path / "pins.jsonl"
    flags = ["--apply", "--approved-quotes", quotes, "--journal", journal]
    market.quotes[2]["output_price_micros"] += 1
    assert pin(tmp_path, *flags) == 1
    assert not journal.exists() and market.pins == {}
    market.quotes[2]["output_price_micros"] -= 1
    assert pin(tmp_path, *flags) == 0
    assert pin(tmp_path, "--apply") == 0
    assert pin(tmp_path, "--check") == 0
    assert len(market.pin_writes) == 2
    assert [json.loads(line)["event"] for line in journal.read_text().splitlines()] == [
        "header",
        "intent",
        "created",
        "intent",
        "created",
    ]
    for tid, record in market.pins.items():
        assert record["channel_id"] == tid - 300
        assert record["fallback_to_smart_routing"] is False and not record["auto_accept"]["enabled"]
    previous_id = market.pins[402]["id"]
    market.pins[402]["id"] += 1
    assert pin(tmp_path, "--apply", "--undo", journal) == 1
    assert len(market.pins) == 2
    market.pins[402]["id"] = previous_id
    assert pin(tmp_path, "--undo", journal) == 0 and len(market.pins) == 2
    assert pin(tmp_path, "--apply", "--undo", journal) == 0 and market.pins == {}
    assert pin(tmp_path, "--apply", "--undo", journal) == 0
    assert len(market.pin_writes) == 4


def test_native_attestation_withdraws_this_model_on_mismatched_key(buyer, tmp_path, capsys):
    market, inventory = buyer
    assert prepare(tmp_path, "--quota-units", "250", "--apply") == 0
    assert pin(tmp_path, "--apply", "--journal", tmp_path / "journal") == 0
    proof, native = tmp_path / "proof.json", tmp_path / "native.json"
    another = {"model": "another-example", "evidence_ref": "independent-evidence"}
    proof.write_text(json.dumps({"version": 1, "bindings": [another]}))
    native.write_text(
        json.dumps(
            {
                "version": 1,
                "model": "example-engine-model",
                "protocol": "responses",
                "group_id": 1,
                "accounts": inventory,
                "verified_at": datetime.now(timezone.utc).isoformat(),
            }
        )
    )
    flags = [
        "--check",
        "--native-inventory",
        native,
        "--inference-keys",
        tmp_path / "private/inference-keys.json",
        "--attest-out",
        proof,
    ]
    assert pin(tmp_path, *flags) == 0
    before = json.loads(proof.read_text())["bindings"]
    assert before[0] == another
    assert [(row["account_id"], row["token_id"]) for row in before[1:]] == [(301, 401), (302, 402)]
    market.keys[401] = "test-rotated-key"
    assert pin(tmp_path, *flags) == 1
    assert json.loads(proof.read_text())["bindings"] == [another]
    output = capsys.readouterr()
    assert "fixture-inference-" not in output.out + output.err + proof.read_text()


def test_guarded_pin_reads_active_rates_on_all_billable_dimensions(buyer, tmp_path):
    market, _ = buyer
    assert prepare(tmp_path, "--quota-units", "120", "--apply") == 0
    assert pin(tmp_path, "--apply", "--journal", tmp_path / "journal") == 0
    current = market.pins[401]
    # This per-token response also echoes the output rate in the inactive request-rate slot.
    current["confirmed_per_request_price_micros"] = 0
    current["current_per_request_price_micros"] = current["current_output_price_micros"]
    assert pin(tmp_path, "--check") == 0
    for patch in (
        {"confirmed_per_request_price_micros": 10},
        {"current_per_request_price_micros": 5},
        {"current_charge_type": "per_request"},
        {"fallback_effective": True},
        {"status": "paused_price_changed"},
        {"current_input_price_micros": 1_000_001},
    ):
        original = {key: current[key] for key in patch}
        current.update(patch)
        assert pin(tmp_path, "--check") == 1
        current.update(original)
    assert len(market.pin_writes) == 2


def test_offline_binding_cannot_modify_private_inputs_with_duplicate_supplier_mapping(buyer, tmp_path):
    market, _ = buyer
    assert prepare(tmp_path, "--quota-units", "80", "--apply") == 0
    before = len(market.calls)
    assert pin(tmp_path) == 0 and len(market.calls) == before
    mapping = tmp_path / "private/token-map.json"
    ambiguous = '{"1":401,"1":402,"2":402}'
    mapping.write_text(ambiguous)
    assert pin(tmp_path, "--apply", "--journal", tmp_path / "pins.jsonl") == 1
    assert len(market.calls) == before and not (tmp_path / "pins.jsonl").exists()
    assert mapping.read_text() == ambiguous


def test_owner_only_private_material_refuses_permissive_directory_or_key_file(buyer, tmp_path):
    market, _ = buyer
    folder = tmp_path / "private"
    folder.mkdir(mode=0o755)
    folder.chmod(0o755)
    assert prepare(tmp_path, "--quota-units", "200", "--apply") == 1
    assert market.calls == []
    folder.chmod(0o700)
    assert prepare(tmp_path, "--quota-units", "200", "--apply") == 0
    key_path = folder / "inference-keys.json"
    original = key_path.read_bytes()
    key_path.chmod(0o644)
    assert prepare(tmp_path, "--quota-units", "200", "--apply") == 1
    assert key_path.read_bytes() == original and len(market.batches) == 1


@pytest.mark.parametrize(
    ("used", "remaining"),
    [
        (0, 5000),
        (10, 39),
        (5, 50),
        (None, 50),
        (0, None),
        (True, 49),
        (0, 50.0),
        (-1, 51),
        (51, -1),
    ],
)
def test_finite_budget_is_read_back_before_releasing_any_key(buyer, tmp_path, capsys, used, remaining):
    market, _ = buyer
    flags = ["--quota-units", "50", "--apply"]
    market.quota_readbacks[402] = {"used_quota": used, "remain_quota": remaining}
    assert prepare(tmp_path, *flags) == 1
    assert "finite quota" in capsys.readouterr().err
    folder = tmp_path / "private"
    assert not (folder / "inference-keys.json").exists() and not (folder / "token-map.json").exists()
    assert ("POST", "/api/token/batch/keys") not in market.calls

    market.quota_readbacks[402] = {"used_quota": 15, "remain_quota": 35}
    assert prepare(tmp_path, *flags) == 0
    market.quota_readbacks[402] = {"used_quota": 50, "remain_quota": 0}
    assert prepare(tmp_path, *flags) == 0
    assert len(market.batches) == 1


def test_shared_wallet_has_no_finite_token_budget(buyer, tmp_path):
    market, _ = buyer
    market.quota_readbacks[402] = {"used_quota": 300, "remain_quota": -300}
    assert prepare(tmp_path, "--pay-as-used", "--apply") == 0
    assert prepare(tmp_path, "--pay-as-used", "--apply") == 0
    assert len(market.batches) == 1
