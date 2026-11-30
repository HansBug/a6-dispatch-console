"""Native management operations for one explicitly owned dynamic dispatch group."""

import hmac
from datetime import datetime, timezone

from dispatch import native_pool as np
from dispatch import reconcile as rc
from dispatch.publisher.publish import ALLOCATION, same


class Pending(ValueError):
    """Fixed, non-sensitive outcome suitable for persistence and display."""


def require(condition, reason):
    if not condition:
        raise Pending(reason)


def supported_group(admin, gid):
    group = admin.call("GET", f"/admin/groups/{np.positive_id(gid, 'group ID')}")
    require(group.get("id") == gid, "ownership_conflict")
    version = group.get("a6_procurement_gate_version")
    require(type(version) is int and version == 1, "incompatible_gateway")
    return group


def when(value):
    if type(value) in (int, float):
        return datetime.fromtimestamp(value, timezone.utc)
    return rc.instant(value)


def check_window(plan):
    try:
        observed, expires = when(plan["asof"]), when(plan["expires_at"])
        require(observed <= rc.now_utc() < expires, "stale_plan")
        return rc.stamp(observed), rc.stamp(expires)
    except (KeyError, ValueError, OverflowError, TypeError, OSError):
        raise Pending("stale_plan") from None


def allocation(model, head, account_id):
    member = (head.get("members") or {}).get(str(account_id))
    if member is None:
        return None
    return {
        "model": model,
        "revision": head["revision"],
        **{key: member[key] for key in (*ALLOCATION, "capacity_per_hour") if key in member},
    }


def checked_channel(admin, model, protocol, gid, cid, *, legacy=False):
    channel = admin.call("GET", f"/admin/channels/{cid}")
    platform, _, _ = np.protocol_profile(protocol)
    require(
        channel.get("id") == cid
        and channel.get("status") == "active"
        and channel.get("group_ids") == [gid]
        and channel.get("billing_model_source") == "upstream"
        and not (channel.get("model_mapping") or {}).get(platform)
        and channel.get("restrict_models") is False,
        "ownership_conflict",
    )
    attached = [c["id"] for c in admin.pages("/admin/channels") if gid in (c.get("group_ids") or [])]
    require(attached == [cid], "ownership_conflict")
    config = (channel.get("features_config") or {}).get(np.DISPATCH) or {}
    require(config.get("version") == 1 and set(config.get("models") or {}) == {model}, "ownership_conflict")
    head = config["models"][model]
    require(head.get("group_id") == gid, "ownership_conflict")
    if not legacy:
        require(
            config.get("protocol") == head.get("protocol") == np.NATIVE_PROTOCOL[protocol]
            and type(head.get("enabled")) is bool,
            "ownership_conflict",
        )
    return channel, head


def closed_head(model, protocol, gid):
    observed = rc.stamp(rc.now_utc())
    return {
        "group_id": gid,
        "protocol": np.NATIVE_PROTOCOL[protocol],
        "enabled": False,
        "feasible": False,
        "account_ids": [],
        "members": {},
        "failovers": {},
        "observed_at": observed,
        "expires_at": observed,
        "revision": rc.revision([model, protocol, gid, "closed", observed]),
    }


def config_for(model, protocol, head):
    return {"version": 1, "protocol": np.NATIVE_PROTOCOL[protocol], "models": {model: head}}


def dedicated(admin, record, save, model, protocol, *, create=True):
    platform, _, _ = np.protocol_profile(protocol)
    gid = record.get("group_id")
    name = "A6 Dispatch " + model
    if not gid:
        matches = [g for g in admin.pages("/admin/groups") if g.get("name") == name]
        require(len(matches) <= 1 and (not matches or record.get("group_started")), "ownership_conflict")
        if not matches and not create:
            return None, None
        if not matches:
            record["group_started"] = True
            save()
            spec = {
                "name": name,
                "description": np.MANAGED_GROUP,
                "platform": platform,
                "is_exclusive": True,
                "subscription_type": "standard",
                "rate_multiplier": 1.0,
                "require_oauth_only": False,
                "allow_messages_dispatch": False,
                "model_allowlist": {"enabled": True, "models": [model]},
            }
            matches = [admin.call("POST", "/admin/groups", spec)]
        gid = np.positive_id(matches[0].get("id"), "group ID")
        group = supported_group(admin, gid)
        np.check_group(group, [], model, protocol=protocol)
        require(group["name"] == name and group["id"] == gid, "ownership_conflict")
        record["group_id"] = gid
        save()
    group = supported_group(admin, gid)
    require(group.get("id") == gid, "ownership_conflict")
    np.check_group(group, [], model, protocol=protocol)
    cid = record.get("channel_id")
    if not cid:
        matches = [
            c
            for c in admin.pages("/admin/channels")
            if c.get("name") == name or gid in (c.get("group_ids") or [])
        ]
        require(len(matches) <= 1 and (not matches or record.get("channel_started")), "ownership_conflict")
        if not matches and not create:
            return None, None
        if not matches:
            if not record.get("channel_started"):
                record["channel_started"] = closed_head(model, protocol, gid)
                save()
            fields = {
                "name": name,
                "group_ids": [gid],
                "billing_model_source": "upstream",
                "restrict_models": False,
                "model_mapping": {},
                "features_config": {np.DISPATCH: config_for(model, protocol, record["channel_started"])},
            }
            matches = [admin.call("POST", "/admin/channels", fields)]
        cid = np.positive_id(matches[0].get("id"), "channel ID")
        channel, head = checked_channel(admin, model, protocol, gid, cid)
        require(channel["name"] == name and same(head, record["channel_started"]), "ownership_conflict")
        record["channel_id"] = cid
        save()
    return checked_channel(admin, model, protocol, gid, cid)


def inspect(admin, model, protocol, account_id, target, key, gid, *, legacy=False, allow_unbound=False):
    row = admin.call("GET", f"/admin/accounts/{account_id}")
    mode = None if legacy else protocol
    binding = np.inspect_account(row, model, rc.now_utc(), protocol=mode)
    require(
        binding["account_id"] == account_id
        and all(binding[k] == target[k] for k in np.IDENTITY)
        and (row.get("group_ids") == [gid] or allow_unbound and not row.get("group_ids")),
        "binding_unverified",
    )
    # The account listing redacts the secret. The native full export and A6's reveal must agree.
    bundle = admin.call("GET", f"/admin/accounts/data?ids={account_id}&include_proxies=false")
    require(bundle.get("proxies") == [] and len(bundle.get("accounts") or []) == 1, "binding_unverified")
    (entry,) = bundle["accounts"]
    restored = np.inspect_account(
        {**entry, "id": account_id, "credentials_status": {"has_api_key": True}},
        model,
        rc.now_utc(),
        protocol=mode,
    )
    supplied = (entry.get("credentials") or {}).get("api_key")
    require(
        isinstance(supplied, str)
        and isinstance(key, str)
        and hmac.compare_digest(supplied, key)
        and all(restored[k] == target[k] for k in np.IDENTITY),
        "binding_unverified",
    )
    return row


def update_account(admin, account_id, **changes):
    response = admin.call("POST", "/admin/accounts/bulk-update", {"account_ids": [account_id], **changes})
    require(response.get("failed") == 0 and response.get("success_ids") == [account_id], "native_unavailable")


def ensure_account(admin, model, protocol, gid, tx, key, save):
    target = tx["candidate"]
    platform, base, profile = np.protocol_profile(protocol)
    account_id = tx.get("account_id")
    if not account_id:
        marker = {
            "version": 1,
            "model": model,
            "protocol": np.NATIVE_PROTOCOL[protocol],
            **{k: target[k] for k in np.IDENTITY},
        }
        matches = []
        for row in admin.pages("/admin/accounts", platform=platform):
            extra = row.get("extra") or {}
            if extra.get("a6_procurement_txid") == tx["id"] or extra.get("a6_pool") == marker:
                matches.append(row)
        require(
            len(matches) <= 1
            and (
                not matches
                or tx.get("native_started")
                and matches[0]["extra"].get("a6_procurement_txid") == tx["id"]
            ),
            "ownership_conflict",
        )
        if not matches:
            tx["native_started"] = True
            save()
            spec = {
                "name": np.account_name(target["supplier_id"], model),
                "type": "apikey",
                "platform": platform,
                "credentials": {"api_key": key, "base_url": base, "model_mapping": {model: model}},
                "priority": 50,
                "rate_multiplier": 1.0,
                "extra": {
                    "a6_pool": marker,
                    np.PENDING: True,
                    np.DISPATCH: np.pending_dispatch(model, target["supplier_id"]),
                    "a6_procurement_txid": tx["id"],
                    "upstream_request_id_header": np.REQUEST_ID_HEADER,
                    **profile,
                },
            }
            data = {"type": "sub2api-data", "version": 1, "proxies": [], "accounts": [spec]}
            receipt = admin.call(
                "POST", "/admin/accounts/data", {"data": data, "skip_default_group_bind": True}
            )
            require(
                receipt.get("account_created") == 1
                and receipt.get("account_failed") == 0
                and not receipt.get("errors"),
                "native_unavailable",
            )
            matches = [
                a
                for a in admin.pages("/admin/accounts", platform=platform)
                if (a.get("extra") or {}).get("a6_procurement_txid") == tx["id"]
            ]
        require(len(matches) == 1, "ownership_conflict")
        account_id = np.positive_id(matches[0].get("id"), "account ID")
        row = inspect(admin, model, protocol, account_id, target, key, gid, allow_unbound=True)
        require(
            row["extra"].get("a6_procurement_txid") == tx["id"]
            and np.valid_pending(row, {"model": model, **target}),
            "ownership_conflict",
        )
        tx["account_id"] = account_id
        save()
    row = inspect(admin, model, protocol, account_id, target, key, gid, allow_unbound=not tx.get("bound"))
    if not row.get("group_ids"):
        require(not tx.get("bound"), "binding_unverified")
        update_account(admin, account_id, group_ids=[gid])
        row = inspect(admin, model, protocol, account_id, target, key, gid)
    tx["bound"] = True
    return row


def stage(admin, model, protocol, gid, records, old, head):
    known = {t["account_id"]: t for t in records if t.get("bound")}
    members = admin.pages("/admin/accounts", group=gid)
    require(len({r["id"] for r in members}) == len(members), "ownership_conflict")
    require(set(head["account_ids"]) <= {r["id"] for r in members}, "binding_unverified")
    for row in members:
        aid = row["id"]
        require(aid in known and row.get("group_ids") == [gid], "ownership_conflict")
        actual = np.inspect_account(row, model, rc.now_utc(), protocol=protocol)
        target = known[aid]["candidate"]
        require(all(actual[k] == target[k] for k in np.IDENTITY), "ownership_conflict")
        previous = allocation(model, old, aid)
        slot = allocation(model, head, aid) or {
            "model": model,
            "revision": head["revision"],
            "share": 0,
            "role": "standby",
            "state": "excluded",
            "domain": str(target["supplier_id"]),
        }
        changes = {np.DISPATCH: slot, np.PENDING: True}
        if previous and not same(previous, slot):
            changes[np.PREVIOUS] = previous
        if any(not same(row["extra"].get(k), v) for k, v in changes.items()):
            update_account(admin, aid, extra=changes)
        checked = admin.call("GET", f"/admin/accounts/{aid}")
        require(
            checked.get("group_ids") == [gid]
            and all(same(checked["extra"].get(k), v) for k, v in changes.items()),
            "binding_unverified",
        )


def verify_slots(admin, model, protocol, head):
    for aid in head["account_ids"]:
        row = admin.call("GET", f"/admin/accounts/{aid}")
        binding = np.inspect_account(row, model, rc.now_utc(), protocol=protocol)
        member = head["members"][str(aid)]
        slot = allocation(model, head, aid)
        require(
            row.get("group_ids") == [head["group_id"]]
            and all(binding[k] == member[k] for k in np.IDENTITY)
            and any(same(slot, row["extra"].get(k)) for k in (np.DISPATCH, np.PREVIOUS)),
            "binding_unverified",
        )


def commit(admin, model, protocol, gid, cid, old, head):
    group = supported_group(admin, gid)
    require(group.get("id") == gid, "ownership_conflict")
    np.check_group(group, [], model, protocol=protocol)
    channel, before = checked_channel(admin, model, protocol, gid, cid)
    require(same(before, old), "ownership_conflict")
    config = channel["features_config"]
    if not same(head, old):
        try:
            admin.call(
                "PUT",
                f"/admin/channels/{cid}",
                {"features_config": {**config, np.DISPATCH: config_for(model, protocol, head)}},
            )
        except (np.PoolError, OSError):
            # The remote commit may have succeeded. Only its complete native readback settles the outcome.
            pass
    np.check_group(supported_group(admin, gid), [], model, protocol=protocol)
    _, observed = checked_channel(admin, model, protocol, gid, cid)
    require(same(observed, head), "native_unavailable")
    verify_slots(admin, model, protocol, observed)
    return observed
