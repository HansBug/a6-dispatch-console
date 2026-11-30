"""Verify exclusive native group and channel ownership before changing a binding."""

from dispatch import native_pool as np
from dispatch import reconcile as rc

from . import planning, store


def group(admin, docs, cfg, *, pending=None):
    plan = docs["plan"]
    gid = cfg["group_id"]
    group_row, members, channels = np.group_state(admin, gid)
    np.check_group(group_row, channels, plan["model"])
    linked = [c for c in channels if gid in (c.get("group_ids") or [])]
    rc.need(
        len(linked) == 1
        and linked[0]["id"] == cfg["channel_id"]
        and linked[0]["group_ids"] == [gid],
        "unexpected native policy channel",
    )
    allowed = {r["account_id"]: r for r in store.scope_accounts(docs)}
    if pending is not None:
        allowed[pending["account_id"]] = pending
    verified = {}
    for r in members:
        observed = np.inspect_account(r, plan["model"], rc.now_utc())
        aid = observed["account_id"]
        expected = allowed.get(aid)
        rc.need(
            expected
            and aid not in verified
            and r["group_ids"] == [gid]
            and planning.identity(expected) == planning.identity(observed),
            "native group outside owned scope",
        )
        verified[aid] = r
    rc.need(
        {r["account_id"] for r in plan["accounts"]} <= verified.keys(),
        "owned member is absent from group",
    )
    return linked[0], verified
