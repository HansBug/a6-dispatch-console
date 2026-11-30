#!/usr/bin/env python3
"""Publish and read back one dedicated Sub2API Channel and its account weights."""

import argparse
import contextlib
import json
import sys
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import native_pool as np
import reconcile as rc

KEY = np.DISPATCH
PREFIX = "[A6 首派] "
BINDING = ("supplier_id", "channel_id", "listing_id", "account_id", "model")
ALLOCATION = ("share", "role", "state", "domain")
RETIRED_NOTE = " · 上述份额限该版在册期间，退出成员表后常态 0%"


def same(left, right):
    """Postgres and Go may serialize a whole-valued decimal as an integer."""
    if type(left) in (float, int):
        return type(right) in (float, int) and left == right
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            same(v, right[k]) for k, v in left.items()
        )
    if isinstance(left, list):
        return len(left) == len(right) and all(same(a, b) for a, b in zip(left, right))
    return left == right


@dataclass
class Scope:
    model: str
    group_id: int
    by_id: dict

    @classmethod
    def read(cls, raw):
        rc.need(
            type(raw.get("version")) is int and raw["version"] == 1,
            "invalid native audit version",
        )
        model = np.model_name(raw.get("model"))
        group_id = np.positive_id(raw.get("group_id"), "group ID")
        by_id = {}
        for row in np.plan_rows(raw) if raw.get("accounts") != [] else []:
            aid = np.positive_id(row.get("account_id"), "account ID")
            rc.need(
                aid not in by_id
                and row.get("model") == model and row.get("alias", model) == model,
                "duplicate account ID or invalid pool model",
            )
            by_id[aid] = {k: row[k] for k in BINDING}
        return cls(model, group_id, by_id)

    def check_account(self, row, expected):
        binding = np.inspect_account(row, self.model, rc.now_utc())
        aid = binding["account_id"]
        rc.need(
            row.get("group_ids") == [self.group_id]
            and all(same(binding[k], expected[k]) for k in BINDING),
            "native account identity differs from the allowlist",
        )
        return aid

    def snapshot(self, admin, *, allow_missing=False):
        group = admin.call("GET", f"/admin/groups/{self.group_id}")
        rc.need(group.get("id") == self.group_id, "unexpected group ID")
        channels = admin.pages("/admin/channels")
        np.check_group(group, channels, self.model)
        head = np.group_commit(channels, self.group_id, self.model)
        rows = admin.pages("/admin/accounts", group=self.group_id)
        partial = allow_missing or head.get("continuity_first") is True
        accounts, seen = {}, set()
        for row in rows:
            aid = row.get("id")
            if not partial:
                rc.need(aid not in seen and row.get("group_ids") == [self.group_id], "duplicate or foreign native member")
                seen.add(aid)
            if partial and aid not in self.by_id:
                # A missing or quarantined incumbent is already excluded at runtime. Only an
                # intact previous owner may be touched to finish retiring its staged metadata.
                if aid not in head.get("account_ids", ()) or row.get("group_ids") != [self.group_id]:
                    continue
                try:
                    binding = np.inspect_account(row, self.model, rc.now_utc())
                    if not np.committed_identity(head, binding):
                        continue
                except (ValueError, TypeError, KeyError):
                    continue
            else:
                binding = np.inspect_account(row, self.model, rc.now_utc())
                aid = binding["account_id"]
                if aid in self.by_id:
                    self.check_account(row, self.by_id[aid])
                elif not np.committed_identity(head, binding):
                    rc.need(np.valid_pending(row, binding), "unapproved account in native group")
                    continue
            if partial:
                rc.need(aid not in seen and row.get("group_ids") == [self.group_id], "duplicate or foreign native member")
                seen.add(aid)
            accounts[aid] = row
        rc.need(self.by_id.keys() <= accounts.keys() and (partial or set(head.get("account_ids", ())) <= accounts.keys()),
                "native group lacks an approved or committed member")
        return channels, accounts

    def account(self, admin, aid, binding):
        row = admin.call("GET", f"/admin/accounts/{aid}")
        rc.need(self.check_account(row, binding) == aid, "incorrect native account readback")
        return row


def live_window(doc, now):
    start = rc.instant(doc.get("observed_at"))
    end = rc.instant(doc.get("expires_at"))
    rc.need(
        start <= now < end, "policy or health observation is future-dated or expired"
    )


def check_health(health, revision, model, selected, now):
    if health is None:
        return
    for candidate in (health, health.get("previous") or {}):
        if candidate.get("policy_revision") == revision:
            rc.need(same(candidate.get("version"), 1), "invalid health version")
            live_window(candidate, now)
            down = candidate["models"][model]["down"]
            rc.need(
                isinstance(down, list)
                and all(type(s) is int and s in selected for s in down)
                and len(set(down)) == len(down),
                "invalid health supplier set",
            )
            return
    raise ValueError("health does not cover this policy revision")


def projection(scope, policy, health):
    models = rc.as_object(policy.get("models"), "policy models")
    rc.need(
        same(policy.get("version"), 1)
        and scope.model in models
        and policy.get("revision") == rc.revision(models),
        "invalid policy model/revision",
    )
    revision = policy["revision"]
    live_window(policy, rc.now_utc())
    plan = rc.as_object(models[scope.model], "model policy")
    rc.need(
        plan.get("model") == scope.model and plan.get("protocol") == "responses",
        "policy model or protocol differs from inventory",
    )
    feasible = plan.get("feasible", True)
    rc.need(type(feasible) is bool, "invalid policy feasibility")
    selected, draining = {}, {}
    marker = {
        "group_id": scope.group_id,
        "account_ids": sorted(scope.by_id),
        "members": {},
        "revision": revision,
        "observed_at": policy["observed_at"],
        "expires_at": policy["expires_at"],
        "feasible": feasible,
    }
    if feasible:
        eligible = {(scope.model, b["supplier_id"]): b for b in scope.by_id.values()}
        checked = rc.validate_plan(plan, eligible)
        for row in [*plan["accounts"], *plan.get("draining_accounts", [])]:
            aid = np.positive_id(row.get("account_id"), "policy account ID")
            rc.need(
                aid in scope.by_id
                and all(same(row.get(k), scope.by_id[aid][k]) for k in BINDING),
                "policy account differs from the authorized native binding",
            )
        selected = {r["account_id"]: r for r in checked["accounts"]}
        marker.update(merchant_cap=checked["merchant_cap"], failovers=checked["failovers"])
        if checked.get("continuity_first") is True:
            marker.update({k: checked[k] for k in ("continuity_first", "continuity_state", "normal_merchant_cap",
                                                  "usable_forecast_per_hour", "requested_forecast_per_hour")})
            draining = {r["account_id"]: r for r in checked.get("draining_accounts", [])}
    else:
        rc.need(
            plan.get("accounts") == [] and plan.get("failovers") == {},
            "invalid stopped policy",
        )
    check_health(
        health,
        revision,
        scope.model,
        {r["supplier_id"] for r in selected.values()},
        rc.now_utc(),
    )
    dispatch = {}
    for aid, binding in scope.by_id.items():
        row = selected.get(aid, {})
        state = "selected" if row else "draining" if aid in draining else "excluded" if feasible else "halted"
        allocation = {
            "share": row.get("share", 0),
            "role": row.get("role", "standby"),
            "state": state,
            "domain": row.get("domain", str(binding["supplier_id"])),
        }
        if row and marker.get("continuity_first"):
            allocation["capacity_per_hour"] = row["capacity_per_hour"]
        dispatch[aid] = {"model": scope.model, "revision": revision, **allocation}
        marker["members"][str(aid)] = {**{k: binding[k] for k in np.IDENTITY}, **allocation}
    return marker, dispatch


def percent(share):
    value = Decimal(str(share)) * 100
    rounded = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if rounded == 0:
        return "<0.01%" if value > 0 else "0%"
    return format(rounded, "f").rstrip("0").rstrip(".") + "%"


def tagged(existing, line):
    """Own a single header line and retain the operator's remaining text verbatim."""
    text = existing or ""
    rc.need(isinstance(text, str), "unexpected native notes/description type")
    if text.startswith(PREFIX):
        _, _, text = text.partition("\n")
    return PREFIX + line + ("\n" + text if text else "")


def account_line(binding, item, continuity=False):
    state = {"excluded": "本期未选", "halted": "暂停首派", "draining": "仅续接已有会话"}.get(item["state"])
    if state is None:
        state = "主用" if item["role"] == "primary" else "备用"
    return (
        f"常态 {percent(item['share'])} · {state} · S{binding['supplier_id']} · "
        f"{item['model']} · rev {item['revision']}"
        + (" · A6 采购与派单" if continuity else " · 商户资金见管理菜单「A6 采购额度」")
    )


def set_notes(scope, admin, aid, binding, line):
    row = scope.account(admin, aid, binding)
    notes = tagged(row.get("notes"), line)
    if row.get("notes") == notes:
        return 0
    admin.call("PUT", f"/admin/accounts/{aid}", {"notes": notes})
    checked = scope.account(admin, aid, binding)
    rc.need(checked.get("notes") == notes, f"account {aid} notes readback mismatch")
    return 1


def channel_line(scope, marker, dispatch, show_suppliers):
    state = "正常" if marker["feasible"] else "暂停"
    parts = [f"{scope.model} · 常态首派{state}"]
    if show_suppliers:
        ranked = sorted(
            dispatch,
            key=lambda aid: (-dispatch[aid]["share"], scope.by_id[aid]["supplier_id"]),
        )
        for aid in ranked:
            parts.append(
                f"S{scope.by_id[aid]['supplier_id']} {percent(dispatch[aid]['share'])}"
            )
    if marker.get("continuity_first"):
        mode = "降级接管" if marker["continuity_state"] == "degraded" else "正常保护"
        parts.extend((mode, f"常态故障域上限 {percent(marker['normal_merchant_cap'])}",
                      f"本轮有效上限 {percent(marker['merchant_cap'])}", f"rev {marker['revision']}",
                      f"行情有效至 {marker['expires_at']}", "A6 采购与派单"))
    else:
        if marker["feasible"]:
            parts.append(f"单故障域上限 {percent(marker['merchant_cap'])}")
        parts.extend((f"rev {marker['revision']}", f"有效至 {marker['expires_at']}", "商户资金见管理菜单「A6 采购额度」"))
    return " · ".join(parts)


def channel(scope, admin, listed, name, create=False):
    matches = [
        ch
        for ch in listed
        if ch.get("name") == name or scope.group_id in (ch.get("group_ids") or [])
    ]
    if not matches and create:
        row = admin.call(
            "POST",
            "/admin/channels",
            {
                "name": name,
                "description": tagged("", f"{scope.model} · 等待首次策略"),
                "group_ids": [scope.group_id],
                "billing_model_source": "upstream",
                "restrict_models": False,
                "model_mapping": {},
                "features_config": {KEY: {"version": 1, "models": {}}},
            },
        )
        matches = [row]
    rc.need(
        len(matches) == 1,
        "dedicated Channel missing or multiple Channels claim the name/group",
    )
    cid = np.positive_id(matches[0].get("id"), "Channel ID")
    ch = admin.call("GET", f"/admin/channels/{cid}")
    rc.need(
        ch.get("id") == cid
        and ch.get("name") == name
        and ch.get("status") == "active"
        and ch.get("group_ids") == [scope.group_id]
        and ch.get("billing_model_source") == "upstream"
        and ch.get("restrict_models") is False
        and not (ch.get("model_mapping") or {}).get("openai"),
        "Channel name, group, status, model transformation or billing configuration conflicts",
    )
    return ch


def previous_marker(ch, scope):
    config = rc.as_object(ch.get("features_config") or {}, "Channel features")
    if KEY not in config:
        return None
    prior = rc.as_object(config[KEY], "Channel dispatch marker")
    models = rc.as_object(prior.get("models"), "Channel dispatch models")
    rc.need(
        same(prior.get("version"), 1) and set(models) <= {scope.model},
        "dedicated Channel has another policy owner",
    )
    model = models.get(scope.model)
    if model is not None:
        rc.need(
            isinstance(model, dict) and same(model.get("group_id"), scope.group_id),
            "committed Channel group differs from the inventory",
        )
    return model


def check_order(old, new, previous_revision=None):
    if old is not None:
        when = rc.instant(old["observed_at"])
        new_when = rc.instant(new["observed_at"])
        rc.need(
            when < new_when
            or (
                when == new_when
                and (old.get("revision") == new["revision"] or new["feasible"] is False
                     or new.get("continuity_first") is True and isinstance(previous_revision, str)
                     and previous_revision == old.get("revision"))
            ),
            "Channel already has a newer or conflicting committed policy",
        )


def committed_slot(head, binding, extra):
    """Reconstruct the last committed slot from the channel, including after an interrupted stage."""
    aid = binding["account_id"]
    if head is None or aid not in head["account_ids"]:
        return None
    if "members" in head:
        np.committed_identity(head, binding)
        member = head["members"][str(aid)]
        return {"model": binding["model"], "revision": head["revision"], **{k: member[k] for k in (*ALLOCATION, "capacity_per_hour") if k in member}}
    # First upgrade from a v2 channel: its already committed per-account metadata supplies the old slot.
    for key in (KEY, np.PREVIOUS):
        slot = extra.get(key) or {}
        if slot.get("revision") == head["revision"] and slot.get("model") == binding["model"] and all(k in slot for k in ALLOCATION):
            return {k: slot[k] for k in ("model", "revision", *ALLOCATION)}
    raise ValueError(f"cannot establish previous committed slot for account {aid}")


def stage_accounts(scope, admin, rows, old, marker, dispatch):
    staged = {}
    for aid, row in rows.items():
        binding = np.inspect_account(row, scope.model, rc.now_utc())
        previous = committed_slot(old, binding, row["extra"])
        # Incumbents losing membership keep their old committed slot until the channel switch.
        expected = dispatch.get(aid, dict(model=scope.model, revision=marker["revision"], share=0,
                                          role="standby", state="excluded", domain=str(binding["supplier_id"])))
        changes = {KEY: expected}
        if previous is not None and not same(previous, expected):
            changes[np.PREVIOUS] = previous
        if aid not in dispatch or old and aid not in old["account_ids"]:
            changes[np.PENDING] = True
        staged[aid] = (binding, changes)
    writes = 0
    for aid, (binding, changes) in staged.items():
        row = scope.account(admin, aid, binding)
        if all(same(row["extra"].get(k), v) for k, v in changes.items()):
            continue
        result = admin.call("POST", "/admin/accounts/bulk-update", {"account_ids": [aid], "extra": changes})
        rc.need(result.get("failed") == 0 and result.get("success_ids") == [aid], "account staging failed")
        writes += 1
    return staged, writes


def run(
    mode,
    admin,
    inventory,
    policy=None,
    health=None,
    channel_name=None,
    show_suppliers=True,
    guard=lambda: None,
):
    rc.need(mode in {"ensure", "sync", "verify"}, "invalid console mode")
    scope = Scope.read(inventory)
    name = channel_name if channel_name is not None else "A6 Dispatch " + scope.model
    rc.need(
        isinstance(name, str)
        and name.strip() == name
        and 0 < len(name) <= 100
        and name.isprintable(),
        "invalid Channel name",
    )
    if mode != "ensure":
        marker, dispatch = projection(scope, policy, health)
    continuity = mode != "ensure" and marker.get("continuity_first") is True
    channels, rows = scope.snapshot(admin, allow_missing=continuity)
    ch = channel(scope, admin, channels, name, create=mode != "verify")
    old = previous_marker(ch, scope)
    base = {
        "channel_id": ch["id"],
        "channel_name": name,
        "group_id": scope.group_id,
        "model": scope.model,
    }
    if mode == "ensure":
        return dict(base, status="channel_verified", accounts=len(rows))
    check_order(old, marker, policy.get("previous_revision"))
    managed = {"version": 1, "models": {scope.model: marker}}
    line = channel_line(scope, marker, dispatch, show_suppliers)
    writes = 0
    if mode == "sync":
        staged, writes = stage_accounts(scope, admin, rows, old, marker, dispatch)
        channels, rows = scope.snapshot(admin, allow_missing=continuity)
        for aid, (_, expected) in staged.items():
            rc.need(aid in rows and all(same(rows[aid]["extra"].get(k), v) for k, v in expected.items()),
                    f"account {aid} staged slots did not read back")
        # A retiring account leaves our write scope at the switch. Its note describes
        # both sides of that switch and is verified while we still own its committed ID.
        for aid in rows.keys() - dispatch.keys():
            binding, _ = staged[aid]
            incumbent = committed_slot(old, binding, rows[aid]["extra"])
            writes += set_notes(scope, admin, aid, binding, account_line(binding, incumbent, continuity) + RETIRED_NOTE)
        fresh = channel(scope, admin, channels, name)
        rc.need(
            fresh["id"] == ch["id"] and same(previous_marker(fresh, scope), old),
            "Channel marker changed during publication",
        )
        config = fresh.get("features_config") or {}
        description = tagged(fresh.get("description"), line)
        changes = {}
        if not same(config.get(KEY), managed):
            changes["features_config"] = {**config, KEY: managed}
        if fresh.get("description") != description:
            changes["description"] = description
        guard()
        live_window(policy, rc.now_utc())
        if changes:
            admin.call("PUT", f"/admin/channels/{fresh['id']}", changes)
            writes += 1
        # The channel head now determines routing. Update human-readable notes from its published rows.
        committed = admin.call("GET", f"/admin/channels/{fresh['id']}")
        rc.need(same(previous_marker(committed, scope), marker), "native channel commit was not visible")
        for aid, expected in dispatch.items():
            binding = scope.by_id[aid]
            writes += set_notes(scope, admin, aid, binding, account_line(binding, expected, continuity))
        channels, rows = scope.snapshot(admin, allow_missing=continuity)
        final = channel(scope, admin, channels, name)
        rc.need(final["id"] == ch["id"], "Channel identity changed after commit")
        ch = final

    guard()
    live_window(policy, rc.now_utc())
    for aid, expected in dispatch.items():
        row = rows[aid]
        # A verifier of the active head may race another publisher preparing an unrelated successor.
        rc.need(any(same(row["extra"].get(key), expected) for key in (KEY, np.PREVIOUS)),
                f"account {aid} lacks its committed weight slot")
        notes = row.get("notes")
        note_line = account_line(scope.by_id[aid], expected, continuity)
        rc.need(notes == tagged(notes, note_line) or
                row["extra"].get(np.PENDING) is True and notes == tagged(notes, note_line + RETIRED_NOTE),
                f"account {aid} notes readback mismatch")
    rc.need(
        same((ch.get("features_config") or {}).get(KEY), managed)
        and ch.get("description") == tagged(ch.get("description"), line),
        "Channel policy marker or visible description readback mismatch",
    )
    verified_at = rc.now_utc()
    committed = ch["features_config"][KEY]["models"][scope.model]
    return dict(
        base,
        status="verified",
        revision=committed["revision"],
        observed_at=committed["observed_at"],
        expires_at=committed["expires_at"],
        feasible=committed["feasible"],
        **{k: committed[k] for k in ("continuity_first", "continuity_state", "normal_merchant_cap", "merchant_cap",
                                      "usable_forecast_per_hour", "requested_forecast_per_hour") if k in committed},
        verified_at=rc.stamp(verified_at),
        writes=writes,
        accounts=[
            {
                **scope.by_id[aid],
                **{k: dispatch[aid][k] for k in ("share", "role", "state", "capacity_per_hour") if k in dispatch[aid]},
                "native_status": row["status"],
                "native_schedulable": np.available_now(row, scope.model, verified_at),
            }
            for aid, row in sorted(rows.items()) if aid in scope.by_id
        ],
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("ensure", "sync", "verify"))
    parser.add_argument("--admin-url", required=True)
    parser.add_argument(
        "--inventory",
        required=True,
        type=Path,
        help="approved native_pool audit for this model",
    )
    parser.add_argument("--policy", type=Path, help="reconcile policy envelope")
    parser.add_argument(
        "--health", type=Path, help="optional independently refreshed health envelope"
    )
    parser.add_argument("--channel-name")
    parser.add_argument("--hide-supplier-breakdown", action="store_true")
    parser.add_argument(
        "--out", type=Path, help="write a private JSON readback receipt"
    )
    args = parser.parse_args()
    if args.mode != "ensure" and not args.policy:
        parser.error("--policy is required for sync and verify")
    inputs = [p.resolve() for p in (args.inventory, args.policy, args.health) if p]
    if args.out and args.out.resolve() in inputs:
        parser.error("--out must differ from input files")
    admin = np.Admin(args.admin_url)
    # All local publisher instances for this inventory use the same lock. The
    # policy writer can continue calculating its next observation alongside them.
    target = args.inventory.resolve().with_suffix(".native-console")
    lock = rc.writer_lock(target) if args.mode != "verify" else contextlib.nullcontext()
    with lock:
        inventory = rc.read_json(args.inventory)
        policy = rc.read_json(args.policy) if args.policy else None
        health = rc.read_json(args.health) if args.health else None

        def guard():
            rc.need(
                same(rc.read_json(args.policy), policy),
                "local policy changed during native publication",
            )

        result = run(
            args.mode,
            admin,
            inventory,
            policy,
            health,
            args.channel_name,
            not args.hide_supplier_breakdown,
            guard,
        )
        if args.out:
            rc.atomic_json(args.out, result)
        else:
            print(
                json.dumps(
                    result, ensure_ascii=False, separators=(",", ":"), allow_nan=False
                )
            )


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, KeyError, TypeError, OverflowError) as exc:
        print(f"Native console publication failed: {exc}", file=sys.stderr)
        raise SystemExit(1)
