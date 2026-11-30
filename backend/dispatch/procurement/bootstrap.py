"""Read back an operator's first spot bindings and optionally install their private ownership registry."""

import argparse
from contextlib import nullcontext
import hmac
import json
import os
from pathlib import Path
import re
import sys

from dispatch import a6_bind as bind
from dispatch import a6_provision as provision
from dispatch import native_pool
from dispatch import reconcile as rc
from dispatch.dispatch_config import ACTIVE_MODEL, CHANNEL_ID, GROUP_ID, native_origin
from dispatch.monitor.runner import Settings
from dispatch.procurement import continuous, native, spot_a6, store



class SeedError(ValueError):
    """A local precondition failed with a message suitable for the operator."""


def require(condition, message):
    if not condition:
        raise SeedError(message)


def verified_generation(settings, plan, token_map, keys, api, admin, owner):
    model = settings.model
    require(settings.continuous and plan.get("model") == model and settings.native_url == native_origin(),
            "seed plan, continuous policy and native management origin must agree")
    require((model, settings.group, settings.data["channel_id"]) == (ACTIVE_MODEL, GROUP_ID, CHANNEL_ID),
            "configured scope and active model/group/channel environment differ")
    rows = native_pool.plan_rows(plan)
    targets = bind.load_targets(plan, token_map)
    suppliers = {str(row["supplier_id"]) for row in rows}
    require(suppliers == set(token_map) == set(keys) and len(rows) <= store.MAX_REGISTRY_ACCOUNTS,
            "seed plan and credential maps must have identical supplier membership")
    native_pool.checked_secrets(plan, keys)
    inventory = native_pool.audit_provisioned(admin, plan, settings.group)
    accounts = {row["supplier_id"]: row["account_id"] for row in inventory["accounts"]}
    require({str(sid) for sid in accounts} == suppliers, "native inventory differs from the seed")
    bindings, records = [], {}
    for target in targets:
        quote = target.get("approved_quote")
        require(quote, "each seed row must carry its reviewed billing terms and prices")
        token = spot_a6.token_row(api, owner, target)
        require(isinstance(token.get("name"), str) and token["name"], "dedicated token has no name")
        target.update(name=token["name"], minimum_badge=settings.policy["minimum_badge"])
        status = spot_a6.new_status(target)
        # The preflight never accepts notices, changes a pin, edits a token or issues a model request.
        spot_a6.binding(api, owner, target, status, confirm=False)
        bind.check_cost(status["price"], quote)
        sid = target["supplier_id"]
        bindings.append({field: target[field] for field in native_pool.IDENTITY} | {
            "account_id": accounts[sid], "model": model, **status["price"],
        })
        records[str(sid)] = {"token_id": token_map[str(sid)], "name": token["name"]}

    # A6 exposes key readback as a POST. Match every full value before preparing local ownership.
    ids = sorted(token_map.values())
    owners = {tid: sid for sid, tid in token_map.items()}
    for start in range(0, len(ids), 100):
        batch = ids[start:start + 100]
        received = api.call("POST", provision.REVEAL, body={"ids": batch})["keys"]
        require(set(received) == {str(tid) for tid in batch}, "unexpected key readback membership")
        require(all(hmac.compare_digest(provision.full_key(received[str(tid)]), keys[owners[tid]]) for tid in batch),
                "provider and local credential differ")

    verified = {"version": 1, "protocol": "responses", "model": model,
                "accounts": sorted(bindings, key=lambda row: row["supplier_id"])}
    docs = {"plan": verified, "tokens": token_map, "keys": keys,
            "ledger": {"version": 1, "owner": owner, "accounts": records}}
    spot_a6.owned(docs, owner)
    ch, _ = native.group(admin, docs, {"group_id": settings.group, "channel_id": settings.data["channel_id"]})
    require(ch.get("name") == "A6 Dispatch " + model, "native channel name differs from publisher scope")
    docs["import"] = continuous.verified_export(admin, verified, keys)
    return docs


def install(settings, docs):
    folder = store.directory(settings.private / "procurement")
    scope = store.scope_document(docs["plan"]["accounts"], settings.model, settings.group, settings.data["channel_id"])
    owned = settings.state / "procurement-scope" / "owned.json"
    if owned.exists():
        require(provision.private_read(owned) == scope, "existing ownership scope differs from the seed")
    if (folder / "current").exists():
        old = store.current(folder)
        require(old["tokens"] == docs["tokens"] and old["keys"] == docs["keys"] and old["ledger"] == docs["ledger"]
                and store.scope_document(old["plan"]["accounts"], old["plan"]["model"], settings.group,
                                         settings.data["channel_id"]) == scope,
                "another ownership generation is already installed")
        plan = old["plan"]
    else:
        store.commit(folder, docs)
        plan = docs["plan"]
    store.write_scope(settings.state, scope)
    rc.atomic_json(settings.state / "provisioned-plan.json", plan)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("config", "plan", "token-map", "keys"):
        parser.add_argument("--" + key, required=True, type=Path)
    parser.add_argument("--apply", action="store_true", help="install the locally verified generation")
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        settings = Settings(args.config, readonly=True)
        owner = os.environ.get("A6_USER_ID", "")
        secret = os.environ.get("A6_SYSTEM_ACCESS_TOKEN")
        require(re.fullmatch(r"[1-9][0-9]*", owner) and secret and secret == secret.strip(),
                "proper A6 management credentials are required")
        api, admin = bind.API(owner, secret), native_pool.Admin(settings.native_url)
        with rc.writer_lock(settings.state / "inventory.native-console") if args.apply else nullcontext():
            docs = verified_generation(settings, provision.private_read(args.plan),
                                       provision.private_read(args.token_map), provision.private_read(args.keys),
                                       api, admin, owner)
            if args.apply:
                install(settings, docs)
        print(json.dumps({"verified": True, "installed": args.apply, "accounts": len(docs["tokens"])}))
        return 0
    except (KeyError, TypeError, ValueError, OSError, bind.Blocked) as exc:
        detail = str(exc) if isinstance(exc, (bind.Blocked, native_pool.PoolError, SeedError)) else type(exc).__name__
        print(f"Seed verification stopped ({detail})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
