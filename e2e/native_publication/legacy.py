"""Seed the historical controller generation and prove its original merchants can transfer intact."""

import os
from pathlib import Path

from buyer_http import BATCH_TOKEN_FIELDS, PRICES, TERMS
from catalog import LEGACY, credential
from gateway import check


def migrate(probe, fixture, scope):
    from dispatch import a6_bind, a6_provision, native_pool
    from dispatch.procurement import spot_a6, store
    from dispatch.publisher.exposure import reconcile_exposure

    probe.admin.manage(
        "PUT", f"/channels/{scope.channel}", {"name": "A6 Dispatch " + LEGACY.model}
    )
    scope.policy(0.5)
    public = fixture.plan(LEGACY, 0.5)
    records, keys, ids, rows = {}, {}, {}, []
    client = a6_bind.API("77", fixture.access)
    for old in public["accounts"]:
        sid = old["supplier_id"]
        aid = scope.accounts[sid]
        item = spot_a6.new_item(LEGACY.model, old)
        tid = client.call(
            "POST",
            a6_provision.BATCH,
            body={"tokens": [{k: v for k, v in item.items() if k in BATCH_TOKEN_FIELDS}]},
            extra_headers={"Idempotency-Key": "legacy-fixture-" + str(sid)},
        )[0]["id"]
        client.call(
            "POST",
            a6_bind.PIN,
            body=a6_bind.pin_body(
                {
                    "model_name": LEGACY.model,
                    "token_id": tid,
                    "channel_id": old["channel_id"],
                },
                pay_as_used=True,
            ),
        )
        records[str(sid)] = {"name": item["name"], "token_id": tid}
        keys[str(sid)], ids[str(sid)] = credential(sid), tid
        rows.append(
            {
                "model": LEGACY.model,
                "account_id": aid,
                **TERMS,
                "price_micros": PRICES,
                **{k: old[k] for k in native_pool.IDENTITY},
            }
        )
        scope.extras[sid]["upstream_request_id_header"] = native_pool.REQUEST_ID_HEADER
        scope.account(sid, extra=scope.extras[sid])

    root = Path(os.environ["A6_EXPOSURE_PRIVATE_DIR"]).parent / "legacy"
    private, state = root / "private/procurement", root / "state"
    private.mkdir(mode=0o700, parents=True)
    state.mkdir(mode=0o700)
    docs = {
        "plan": {
            "version": 1,
            "protocol": "responses",
            "model": LEGACY.model,
            "accounts": rows,
        },
        "ledger": {"version": 1, "owner": "77", "accounts": records},
        "tokens": ids,
        "keys": keys,
        "import": probe.admin.manage(
            "GET",
            "/accounts/data?ids="
            + ",".join(map(str, scope.accounts.values()))
            + "&include_proxies=false",
        ),
    }
    store.commit(private, docs)
    store.write_scope(
        state, store.scope_document(rows, LEGACY.model, scope.group, scope.channel)
    )
    before = len(fixture.receipts)
    observed = reconcile_exposure(
        LEGACY.model,
        "responses",
        True,
        "candidate",
        public,
        primary=True,
        group_id=scope.group,
        channel_id=scope.channel,
    )
    check(
        observed["status"] == "legacy"
        and observed["effective"] is True
        and not observed["applied_plan_id"],
        "observing legacy does not claim a new plan",
    )
    os.environ["A6_EXPOSURE_LEGACY_ROOT"] = str(root)
    report = reconcile_exposure(
        LEGACY.model,
        "responses",
        True,
        "adopted",
        public,
        primary=True,
        group_id=scope.group,
        channel_id=scope.channel,
    )
    check(
        report["status"] == "open" and report["applied_plan_id"] == "adopted",
        f"adoption readback {report['status']} ({report['reason']})",
    )
    check(
        scope.accounts
        == {r["supplier_id"]: r["account_id"] for r in report["accounts"]}
        and {r["token_id"] for r in report["accounts"]} == set(ids.values())
        and len(fixture.receipts) == before,
        "adoption preserves original native accounts and A6 tokens",
    )
    check((state / "exposure-owner.json").is_file(), "legacy writer fencing readback")
    for sid, aid in scope.accounts.items():
        account = probe.admin.manage("GET", f"/accounts/{aid}")
        check(
            account["concurrency"] == 4
            and account["extra"]["a6_pool"]["protocol"] == "responses",
            "preserve native operator settings across adoption",
        )
    scope.revision = report["applied_revision"]
    return {
        "group_id": scope.group,
        "channel_id": scope.channel,
        "reused_accounts": len(scope.accounts),
        "reused_pins": len(ids),
        "new_keys": len(fixture.receipts) - before,
    }
