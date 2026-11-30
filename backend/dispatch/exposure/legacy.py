"""Handoff of an existing single-writer Responses installation on its original lock inodes."""

import hmac
import re
import secrets
import time

from dispatch import a6_bind as bind
from dispatch import a6_provision as provision
from dispatch import native_pool as np
from dispatch import reconcile as rc
from dispatch.procurement import spot_a6, store
from . import buyer, native
from .controller import result
from .native import Pending, require


def legacy_locks(stack, worker):
    state = worker.legacy_root / "state"
    require(
        state.is_dir() and worker.protocol == "responses" and worker.gid and worker.cid, "ownership_conflict"
    )
    try:
        for name in (".watch", ".slow-cycle", "inventory.native-console", ".monitor-owner"):
            stack.enter_context(rc.writer_lock(state / name))
    except ValueError:
        raise Pending("legacy_writer") from None


def legacy_status(worker):
    gid, cid = worker.gid, worker.cid
    require(gid and cid and worker.protocol == "responses", "ownership_conflict")
    group = worker.admin.call("GET", f"/admin/groups/{gid}")
    require(group.get("id") == gid and group.get("description") != np.MANAGED_GROUP, "ownership_conflict")
    np.check_group(group, [], worker.model)
    _, head = native.checked_channel(worker.admin, worker.model, "responses", gid, cid, legacy=True)
    require(
        isinstance(head.get("revision"), str) and type(head.get("feasible")) is bool, "ownership_conflict"
    )
    if head["feasible"]:
        for aid in head["account_ids"]:
            row = worker.admin.call("GET", f"/admin/accounts/{aid}")
            member = head["members"][str(aid)]
            binding = np.inspect_account(row, worker.model, rc.now_utc())
            slot = native.allocation(worker.model, head, aid)
            require(
                row.get("group_ids") == [gid]
                and all(binding[k] == member[k] for k in np.IDENTITY)
                and any(native.same(row["extra"].get(k), slot) for k in (np.DISPATCH, np.PREVIOUS)),
                "binding_unverified",
            )
    return result(
        head["feasible"],
        "legacy",
        "legacy_writer",
        group_id=gid,
        channel_id=cid,
        applied_revision=head["revision"],
    )


def pending_orders(worker, private, incumbents):
    path = private / "continuous-enrollments.json"
    if not path.exists():
        return {}
    data = provision.private_read(path)
    scope = {
        "profile": "continuous",
        "version": 1,
        "owner": worker.owner,
        "model": worker.model,
        "group_id": worker.gid,
        "channel_id": worker.cid,
    }
    require(
        all(data.get(k) == v for k, v in scope.items()) and isinstance(data.get("pending"), dict),
        "ownership_conflict",
    )
    orders = {}
    for sid, source in data["pending"].items():
        candidate = {k: source["candidate"][k] for k in np.IDENTITY}
        require(
            str(candidate["supplier_id"]) == sid
            and source.get("model") == worker.model
            and re.fullmatch("[a-f0-9]{48}", source.get("id", ""))
            and source.get("item") == spot_a6.new_item(worker.model, candidate),
            "ownership_conflict",
        )
        tid = source.get("token_id")
        if sid in incumbents:
            # The legacy generation can commit before its pending entry is unlinked.
            owner_record = incumbents[sid]
            require(
                tid == owner_record["token_id"] and source["item"]["name"] == owner_record["name"],
                "ownership_conflict",
            )
            continue
        tx = {
            "id": source["id"],
            "model": worker.model,
            "item": source["item"],
            "candidate": candidate,
            "attempted_at": source.get("attempted_at"),
            "token_id": tid,
            "inherited": True,
            **{k: source[k] for k in ("batch_format", "batch_rejection", "corrected_batch") if k in source},
        }
        identity = buyer.identity(candidate)
        require(identity not in orders, "ownership_conflict")
        orders[identity] = tx
        try:
            found = provision.search_names(worker.buyer, [tx["item"]]).get(sid)
        except (OSError, bind.APIError):
            found = None
            tx["unconfirmed_lookup"] = True
        if found or tid:
            require(
                not (found and tid and found != tid) and type(tx["attempted_at"]) is int, "ownership_conflict"
            )
            token = spot_a6.token_row(
                worker.buyer,
                worker.owner,
                {"token_id": tid or found, "name": tx["item"]["name"], "model_name": worker.model},
            )
            require(
                token["unlimited_quota"] is True
                and tx["attempted_at"] - 3 <= token["created_time"] <= time.time() + 3
                and (tid or token["used_quota"] == 0),
                "ownership_conflict",
            )
            tx["token_id"] = token["id"]
        # Stage may have reached native before either the import acknowledgement or binding was journaled.
        native_rows = [
            a
            for a in worker.admin.pages("/admin/accounts", platform="openai")
            if (a.get("extra") or {}).get("a6_procurement_txid") == tx["id"]
        ]
        require(len(native_rows) <= 1 and (native_rows or not source.get("binding")), "ownership_conflict")
        if native_rows:
            row = native_rows[0]
            aid = np.positive_id(row["id"], "account ID")
            require(
                tx["token_id"] and (not source.get("binding") or source["binding"].get("account_id") == aid),
                "ownership_conflict",
            )
            key = buyer.reveal(worker.buyer, tx["token_id"])
            if source.get("key"):
                require(hmac.compare_digest(key, source["key"]), "binding_unverified")
            native.inspect(
                worker.admin,
                worker.model,
                "responses",
                aid,
                candidate,
                key,
                worker.gid,
                legacy=True,
                allow_unbound=True,
            )
            tx.update(account_id=aid, native_started=True, bound=row.get("group_ids") == [worker.gid])
    return orders


def adopt(worker):
    model, gid, cid = worker.model, worker.gid, worker.cid
    state, private = worker.legacy_root / "state", worker.legacy_root / "private" / "procurement"
    claim = state / "exposure-owner.json"
    guard = {
        "version": 1,
        "model": model,
        "protocol": "responses",
        "group_id": gid,
        "channel_id": cid,
        "owner": "procurement-worker",
    }
    if claim.exists():
        actual = provision.private_read(claim)
        require(
            all(actual.get(k) == v for k, v in guard.items())
            and worker.record.get("claim_id")
            and actual.get("claim_id") == worker.record["claim_id"],
            "ownership_conflict",
        )
    docs = store.current(private)
    plan = docs["plan"]
    require(
        plan.get("model") == model
        and plan.get("protocol") == "responses"
        and str(docs["ledger"]["owner"]) == worker.owner,
        "ownership_conflict",
    )
    require(not (private / "transaction.json").exists() and not docs["ledger"].get("held"), "legacy_writer")
    targets = spot_a6.owned(docs, worker.owner)
    np.checked_secrets(plan, docs["keys"])
    rows = np.plan_rows(plan)
    by_sid = {row["supplier_id"]: row for row in rows}
    orders = pending_orders(worker, private, docs["ledger"]["accounts"])
    staged = [
        {**tx["candidate"], "account_id": tx["account_id"], "model": model}
        for tx in orders.values()
        if tx.get("account_id")
    ]
    scope_readback = provision.private_read(state / "procurement-scope" / "owned.json")
    published_ids = {r["account_id"] for r in scope_readback["accounts"]}
    expected = store.scope_document(
        rows + [r for r in staged if r["account_id"] in published_ids], model, gid, cid
    )
    require(expected == scope_readback, "ownership_conflict")
    group = worker.admin.call("GET", f"/admin/groups/{gid}")
    require(group.get("id") == gid, "ownership_conflict")
    np.check_group(group, [], model)
    require(group.get("description") != np.MANAGED_GROUP or claim.exists(), "ownership_conflict")
    channel, old = native.checked_channel(worker.admin, model, worker.protocol, gid, cid, legacy=True)
    require(channel["name"] == "A6 Dispatch " + model, "ownership_conflict")
    members = {a["id"] for a in worker.admin.pages("/admin/accounts", group=gid)}
    bound_ids = {r["account_id"] for r in rows} | {
        tx["account_id"] for tx in orders.values() if tx.get("bound")
    }
    require(members == bound_ids and set(old["account_ids"]) <= members, "ownership_conflict")
    # The current generation owns these original token/account IDs, including retired or currently down rows.
    # Match both private exports first. The fresh registry records a pin proof only for an actually published plan.
    for t in targets:
        sid, tid = t["supplier_id"], t["token_id"]
        row = by_sid[sid]
        owner_record = docs["ledger"]["accounts"][str(sid)]
        key = buyer.reveal(worker.buyer, tid)
        require(hmac.compare_digest(key, docs["keys"][str(sid)]), "binding_unverified")
        spot_a6.token_row(worker.buyer, worker.owner, {**t, "name": owner_record["name"]})
        native.inspect(worker.admin, model, "responses", row["account_id"], row, key, gid, legacy=True)
        k = buyer.identity(row)
        tx = {
            "id": "legacy-" + str(tid),
            "candidate": {f: row[f] for f in np.IDENTITY},
            "model": model,
            "token_id": tid,
            "bound": True,
            "account_id": row["account_id"],
            "item": {"name": owner_record["name"]},
        }
        require(worker.record["bindings"].get(k, tx) == tx, "ownership_conflict")
        worker.record["bindings"][k] = tx
    for identity, tx in orders.items():
        prior = worker.record["bindings"].get(identity)
        require(not prior or prior.get("id") == tx["id"], "ownership_conflict")
        if prior:
            # A deployment may hand an older pending journal back to this owner. Never discard the
            # definitive rejection or a subsequent corrected idempotency key already submitted here.
            for field in ("batch_format", "batch_rejection", "corrected_batch"):
                if field in prior:
                    require(field not in tx or prior[field] == tx[field], "ownership_conflict")
                    tx[field] = prior[field]
        worker.record["bindings"][identity] = tx
    if not claim.exists():
        worker.record.update(
            claim_id=secrets.token_hex(24),
            group_id=gid,
            channel_id=cid,
            original_group_description=group.get("description") or "",
        )
        worker.save()
        worker.check()
        provision.store_private(
            claim, {**guard, "claim_id": worker.record["claim_id"], "claimed_at": rc.stamp(rc.now_utc())}
        )
    for row in [*rows, *staged]:
        aid = row["account_id"]
        account = worker.admin.call("GET", f"/admin/accounts/{aid}")
        marker = account["extra"]["a6_pool"]
        require(marker.get("protocol") in (None, "responses"), "ownership_conflict")
        if marker.get("protocol") is None:
            native.update_account(worker.admin, aid, extra={"a6_pool": {**marker, "protocol": "responses"}})
        readback = worker.admin.call("GET", f"/admin/accounts/{aid}")
        np.inspect_account(readback, model, rc.now_utc(), protocol="responses")
    # A legacy reader tolerates the additional fields. Switch the group discriminator last.
    upgraded = {**old, "enabled": old.get("enabled", old.get("feasible") is True), "protocol": "responses"}
    config = native.config_for(model, "responses", upgraded)
    if not native.same(config, channel["features_config"][np.DISPATCH]):
        worker.admin.call(
            "PUT",
            f"/admin/channels/{cid}",
            {"features_config": {**channel["features_config"], np.DISPATCH: config}},
        )
    native.checked_channel(worker.admin, model, "responses", gid, cid)
    if group.get("description") != np.MANAGED_GROUP:
        worker.admin.call("PUT", f"/admin/groups/{gid}", {"description": np.MANAGED_GROUP})
    np.check_group(worker.admin.call("GET", f"/admin/groups/{gid}"), [], model, protocol="responses")
    worker.record.update(adopted=True, group_started=True)
    worker.save()
