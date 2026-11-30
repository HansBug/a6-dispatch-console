"""Handoff of an existing single-writer Responses installation on its original lock inodes."""

import hmac
from pathlib import Path

from dispatch import a6_provision as provision
from dispatch import native_pool as np
from dispatch import reconcile as rc
from dispatch.procurement import spot_a6, store
from . import buyer, native
from .controller import result
from .native import Pending, require


def legacy_locks(stack, worker):
    state = worker.legacy_root / "state"
    require(state.is_dir() and worker.protocol == "responses" and worker.gid and worker.cid, "ownership_conflict")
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
    require(isinstance(head.get("revision"), str) and type(head.get("feasible")) is bool, "ownership_conflict")
    if head["feasible"]:
        for aid in head["account_ids"]:
            row = worker.admin.call("GET", f"/admin/accounts/{aid}")
            member = head["members"][str(aid)]
            binding = np.inspect_account(row, worker.model, rc.now_utc())
            slot = native.allocation(worker.model, head, aid)
            require(row.get("group_ids") == [gid] and all(binding[k] == member[k] for k in np.IDENTITY)
                    and any(native.same(row["extra"].get(k), slot) for k in (np.DISPATCH, np.PREVIOUS)),
                    "binding_unverified")
    return result(head["feasible"], "legacy", "legacy_writer", group_id=gid, channel_id=cid,
                  applied_revision=head["revision"])


def adopt(worker):
    model, gid, cid = worker.model, worker.gid, worker.cid
    state, private = worker.legacy_root / "state", worker.legacy_root / "private" / "procurement"
    claim = state / "exposure-owner.json"
    guard = {"version": 1, "model": model, "protocol": "responses", "group_id": gid, "channel_id": cid,
             "owner": "procurement-worker"}
    if claim.exists():
        actual = provision.private_read(claim)
        require(all(actual.get(k) == v for k, v in guard.items()) and
                worker.record.get("claim_id") and actual.get("claim_id") == worker.record["claim_id"], "ownership_conflict")
    docs = store.current(private)
    plan = docs["plan"]
    require(plan.get("model") == model and plan.get("protocol") == "responses" and
            str(docs["ledger"]["owner"]) == worker.owner, "ownership_conflict")
    for name in ("continuous-enrollments.json", "transaction.json"):
        if (private / name).exists():
            held = provision.private_read(private / name)
            require(not held.get("pending") and not held.get("candidate") and not held.get("id"), "legacy_writer")
    require(not docs["ledger"].get("held"), "legacy_writer")
    targets = spot_a6.owned(docs, worker.owner)
    np.checked_secrets(plan, docs["keys"])
    rows = np.plan_rows(plan)
    by_sid = {row["supplier_id"]: row for row in rows}
    require(store.scope_document(rows, model, gid, cid) ==
            provision.private_read(state / "procurement-scope" / "owned.json"), "ownership_conflict")
    group = worker.admin.call("GET", f"/admin/groups/{gid}")
    require(group.get("id") == gid, "ownership_conflict")
    np.check_group(group, [], model)
    require(group.get("description") != np.MANAGED_GROUP or claim.exists(), "ownership_conflict")
    channel, old = native.checked_channel(worker.admin, model, worker.protocol, gid, cid, legacy=True)
    require(channel["name"] == "A6 Dispatch " + model, "ownership_conflict")
    members = {a["id"] for a in worker.admin.pages("/admin/accounts", group=gid)}
    require(members == {r["account_id"] for r in rows} and set(old["account_ids"]) <= members, "ownership_conflict")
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
        tx = {"id": "legacy-" + str(tid), "candidate": {f: row[f] for f in np.IDENTITY}, "model": model,
              "token_id": tid, "bound": True, "account_id": row["account_id"], "item": {"name": owner_record["name"]}}
        require(worker.record["bindings"].get(k, tx) == tx, "ownership_conflict")
        worker.record["bindings"][k] = tx
    if not claim.exists():
        import secrets
        worker.record.update(claim_id=secrets.token_hex(24), group_id=gid, channel_id=cid,
                             original_group_description=group.get("description") or "")
        worker.save()
        worker.check()
        provision.store_private(claim, {**guard, "claim_id": worker.record["claim_id"], "claimed_at": rc.stamp(rc.now_utc())})
    for row in rows:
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
        worker.admin.call("PUT", f"/admin/channels/{cid}", {"features_config": {**channel["features_config"], np.DISPATCH: config}})
    native.checked_channel(worker.admin, model, "responses", gid, cid)
    if group.get("description") != np.MANAGED_GROUP:
        worker.admin.call("PUT", f"/admin/groups/{gid}", {"description": np.MANAGED_GROUP})
    np.check_group(worker.admin.call("GET", f"/admin/groups/{gid}"), [], model, protocol="responses")
    worker.record.update(adopted=True, group_started=True)
    worker.save()
