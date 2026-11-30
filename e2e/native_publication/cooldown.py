"""Check an incumbent-only revision while A6 refuses the next supplier's token."""

import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from threading import Event

from buyer_http import PRICES
from catalog import RESPONSES, credential
from gateway import check
from probe import request_body


def exercise_cooldown(probe, fixture):
    from dispatch.publisher.exposure import reconcile_exposure

    product = RESPONSES
    scope = probe.scopes[product]
    first, second = product.supplier_ids
    new_sid = max(product.supplier_ids) + 1
    check(new_sid not in fixture.products, "new supplier for the issuance cooldown")
    fixture.products[new_sid] = product
    submitted, release = Event(), Event()
    fixture.issuance_barriers[new_sid] = submitted, release

    # The preceding reopen sends all fresh sessions to the first incumbent.
    session = {"X-Session-Id": "publication-cooldown-incumbent"}
    opener = probe.post(
        product, headers=session, body=request_body(product, "Start an incumbent conversation")
    )
    check(opener["sid"] == first, "original session on first incumbent")
    previous_revision = scope.revision
    plan_id = "incumbents-during-cooldown"
    plan = fixture.plan(product, 0.0)
    offer = fixture.allocation_row(new_sid, 0.60)
    plan["enrollment_targets"] = [offer]
    issued = deepcopy(fixture.tokens)
    pins = deepcopy(fixture.pins)
    receipts = deepcopy(fixture.receipts)
    account_path = f"/accounts?group={scope.group}&page=1&page_size=100"
    before_ids = {row["id"] for row in probe.admin.manage("GET", account_path)["items"]}

    def publish():
        return reconcile_exposure(
            product.model,
            "responses",
            True,
            plan_id,
            plan,
            group_id=scope.group,
            channel_id=scope.channel,
        )

    def pending_candidate(rows):
        candidates = [row for row in rows if row["supplier_id"] == new_sid]
        check(len(candidates) == 1, "public status lists the supplier awaiting issuance once")
        candidate = candidates[0]
        check(
            candidate.get("state") == "pending"
            and bool(candidate.get("reason"))
            and bool(candidate.get("checked_at")),
            "pending status has a dated reason",
        )
        check(
            (candidate["channel_id"], candidate["listing_id"])
            == (offer["channel_id"], offer["listing_id"]),
            "pending identity names the exact channel and listing",
        )
        return candidate

    def check_routes(phase, fresh_streams):
        continuing = probe.post(
            product,
            headers=session,
            body=request_body(product, f"Continue the conversation {phase}", stream=True),
        )
        check(
            continuing["account"] == opener["account"] and continuing["sid"] == first,
            f"the same conversation retains its native account {phase}",
        )
        fresh = [
            probe.post(
                product,
                headers={"X-Session-Id": f"publication-{phase}-{index}"},
                body=request_body(product, f"New conversation {phase} {index}", stream=stream),
            )
            for index, stream in enumerate(fresh_streams)
        ]
        check(
            all(
                row["sid"] == second and row["account"] == scope.accounts[second] for row in fresh
            ),
            f"all new conversations go to the other incumbent {phase}",
        )
        return continuing, fresh

    expected_weights = {first: 0, second: 1}
    slug = hashlib.sha256(product.model.encode()).hexdigest()
    scope_path = Path(os.environ["A6_EXPOSURE_STATE_DIR"]) / (slug + ".json")
    publication_returned = Event()

    def observe_while_waiting():
        try:
            check(submitted.wait(12), "publisher submitted the new supplier to the A6 issuer")
            channel = probe.admin.manage("GET", f"/channels/{scope.channel}")
            head = channel["features_config"]["a6_dispatch"]["models"][product.model]
            check(
                head["enabled"]
                and head["plan_id"] == plan_id
                and head["revision"] != previous_revision,
                "new Go generation is already effective while the issuance POST awaits a reply",
            )
            scope.revision = head["revision"]
            checkpoint = json.loads(scope_path.read_text())
            check(
                checkpoint["effective"]
                and checkpoint["applied_plan_id"] == plan_id
                and checkpoint["applied_revision"] == scope.revision,
                "public incumbent readback is durable before receiving a candidate receipt",
            )
            pending_candidate(checkpoint["preparation"]["candidates"])
            check(
                set(head["account_ids"]) == before_ids == set(scope.accounts.values()),
                "only the two original native account IDs appear in the effective generation",
            )
            check(
                {m["supplier_id"]: m["share"] for m in head["members"].values()}
                == expected_weights,
                "Go readback has both prepared shares",
            )
            check(
                probe.models(product) == [product.model],
                "downstream key still lists the public model",
            )
            continuing, fresh = check_routes("during-issuance", (False, True))
            check(
                not publication_returned.is_set() and not fixture.issuance_refusals.get(new_sid),
                "new and existing sessions completed while management still had no reply",
            )
            return head, continuing, fresh
        finally:
            release.set()

    # The publisher runs on the main thread, with the same signal deadline used by its worker.
    with ThreadPoolExecutor(max_workers=1) as clients:
        observer = clients.submit(observe_while_waiting)
        try:
            report = publish()
        finally:
            publication_returned.set()
        head, during_continuation, during_fresh = observer.result(timeout=30)
    check(
        report["status"] == "open"
        and report["effective"] is True
        and report["applied_plan_id"] == plan_id
        and report["applied_revision"] == scope.revision
        and report.get("reason") == "enrollment_pending",
        f"incumbent commit survives issuance refusal, got {report['status']}/{report['reason']}",
    )
    pending = pending_candidate(report["enrollment"])
    check(
        pending["reason"] == "issuance_unconfirmed", "the refusal is attributed to key issuance"
    )
    check(
        {m["supplier_id"]: m["share"] for m in report["accounts"]} == expected_weights,
        "publisher receipt agrees with the native weights",
    )
    check(
        all(m["pin_verified_at"] and m["price_micros"] == PRICES for m in report["accounts"]),
        "each incumbent has a priced, verified pin in this revision",
    )

    replay = publish()
    check(
        replay["effective"]
        and replay["applied_revision"] == scope.revision
        and replay["applied_plan_id"] == plan_id
        and replay["reason"] == "enrollment_pending",
        "same generation remains applied after retry",
    )
    pending_candidate(replay["enrollment"])
    after_continuation, after_fresh = check_routes("after-refusal", (False,))
    attempts = fixture.issuance_attempts.get(new_sid, [])
    refusals = fixture.issuance_refusals.get(new_sid, [])
    check(
        fixture.invalid_token_batches == 0 and len(attempts) == 1 and bool(attempts[0]),
        "replaying during issuer cooldown did not submit another token creation",
    )
    check(refusals == [429], "the A6 issuer explicitly refused the pending buyer transaction")
    check(
        fixture.tokens == issued and fixture.pins == pins and fixture.receipts == receipts,
        "rejection and retry produced zero extra A6 tokens, pins or successful issue receipts",
    )
    after_ids = {row["id"] for row in probe.admin.manage("GET", account_path)["items"]}
    check(after_ids == before_ids, "no additional native account appeared after retry")

    scope_text = scope_path.read_text()
    check(
        all(
            secret not in scope_text
            for secret in (fixture.access, credential(first), credential(second))
        ),
        "public scope excludes buyer credentials",
    )
    public = json.loads(scope_text)
    check(
        public["effective"]
        and public["applied_plan_id"] == plan_id
        and public["applied_revision"] == head["revision"],
        "credential-free public scope reports the effective Go revision",
    )
    public_candidate = pending_candidate(public["preparation"]["candidates"])
    check(
        public_candidate["reason"] == pending["reason"],
        "the persisted refusal reason matches the receipt",
    )
    verified_suppliers = {
        b["supplier_id"] for b in public["preparation"]["bindings"] if b["state"] == "verified"
    }
    check(verified_suppliers == {first, second}, "readback identifies both verified incumbents")
    check(
        {row["supplier_id"]: row["share"] for row in public["accounts"]} == expected_weights,
        "public exposure lists only the native executable shares",
    )

    return {
        "previous_revision": previous_revision,
        "applied_revision": scope.revision,
        "applied_plan_id": plan_id,
        "effective": True,
        "prepared_shares": expected_weights,
        "pending_supplier_id": new_sid,
        "pending_reason": pending["reason"],
        "issuer_http": refusals[0],
        "issuance_attempts": len(attempts),
        "distinct_issuance_transactions": len(set(attempts)),
        "new_inference_keys": len(fixture.tokens) - len(issued),
        "new_native_accounts": len(after_ids - before_ids),
        "deliveries_before_issuer_replied": 1 + len(during_fresh),
        "deliveries_after_refusal_and_replay": 1 + len(after_fresh),
        "existing_session_accounts": [
            opener["account"],
            during_continuation["account"],
            after_continuation["account"],
        ],
        "fresh_session_accounts": [row["account"] for row in (*during_fresh, *after_fresh)],
        "downstream_http": [
            opener["status"],
            during_continuation["status"],
            *(row["status"] for row in during_fresh),
            after_continuation["status"],
            *(row["status"] for row in after_fresh),
        ],
    }
