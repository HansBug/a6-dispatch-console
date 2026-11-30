#!/usr/bin/env python3
"""Prepare model-scoped A6 inference keys for a reviewed supplier plan (Unix)."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import sys
import tempfile
import time
from pathlib import Path

from dispatch.a6_bind import API, APIError, Blocked, load_targets, obj, positive_id, read_json

BATCH = "/api/token/batch-create"
REVEAL = "/api/token/batch/keys"
RECEIPT_WINDOW = (
    24 * 3600
)  # Documented default. An uncertain retry always needs an explicit flag.

BATCH_FIELDS = {
    "name",
    "remain_quota",
    "unlimited_quota",
    "expired_time",
    "model_limits_enabled",
    "model_limits",
    "allow_ips",
    "group",
    "cross_group_retry",
}


def submit_batch(api, items, state, key, save):
    """Resume the same request parameters and key. A confirmed invalid legacy request can be corrected."""
    # supplier_id and the desired pin fallback setting are local purchase policy, outside the batch wire schema.
    if any(set(item) - BATCH_FIELDS - {"supplier_id", "routing_allow_fallback"} for item in items):
        raise Blocked("unknown buyer token field")
    first = state.get("attempted_at")
    if first is None:
        state.update(batch_format=2, attempted_at=int(time.time()))
        first = state["attempted_at"]
        save()
    version = state.get("batch_format", 1)
    if type(version) is not int or version not in (1, 2):
        raise Blocked("unknown buyer batch format")
    legacy = version == 1 and any("routing_allow_fallback" in item for item in items)
    previous = {"tokens": [{k: v for k, v in item.items() if k != "supplier_id"} for item in items]}
    approved = {"tokens": [{k: v for k, v in item.items() if k in BATCH_FIELDS} for item in items]}
    fingerprint = hashlib.sha256(
        json.dumps(previous, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    correction = state.get("corrected_batch")
    at = correction["attempted_at"] if correction else first
    if type(at) is not int or not 0 <= time.time() - at < RECEIPT_WINDOW:
        raise Blocked("A6 issuance receipt expired; reconcile the exact token name")
    rejection = state.get("batch_rejection")
    if correction or rejection:
        if not (
            legacy
            and rejection
            and rejection.get("key") == key
            and rejection.get("body_sha256") == fingerprint
            and rejection.get("http_status") == 400
            and rejection.get("code") == "token_batch_invalid"
        ):
            raise Blocked("corrected batch lacks the exact original rejection")
        if correction and (
            not isinstance(correction.get("key"), str)
            or correction["key"] == key
            or not re.fullmatch(r"[0-9a-f]{48}", correction["key"])
        ):
            raise Blocked("invalid corrected batch identity")
        if correction is None:
            if search_names(api, items):
                raise Blocked("exact token name appeared after the rejected batch; recheck ownership")
            correction = {"key": secrets.token_hex(24), "attempted_at": int(time.time())}
            state["corrected_batch"] = correction
            save()
    body = previous if legacy and not correction else approved
    request_key = correction["key"] if correction else key
    try:
        return api.call("POST", BATCH, body=body, extra_headers={"Idempotency-Key": request_key})
    except APIError as exc:
        # An unknown outcome or an expired receipt never permits a new idempotency key.
        if legacy and not correction and exc.http_status == 400 and exc.code == "token_batch_invalid":
            state["batch_rejection"] = {
                "key": key,
                "body_sha256": fingerprint,
                "http_status": 400,
                "phase": "token_issue",
                "code": exc.code,
                "observed_at": int(time.time()),
            }
            save()
        raise


def items_for(plan, namespace, quota, expiry, suppliers=None, *, pay_as_used=False):
    if not re.fullmatch(r"[a-zA-Z0-9-]{1,12}", namespace):
        raise Blocked("namespace must be 1 to 12 ASCII letters, digits or hyphens")
    quota_valid = quota is None if pay_as_used else positive_id(quota)
    if not quota_valid or (
        expiry != -1 and (not positive_id(expiry) or expiry <= time.time())
    ):
        raise Blocked(
            "choose a positive finite quota or pay-as-used, with a future Unix expiration or -1"
        )
    targets = load_targets(plan)
    if suppliers is not None:
        available = {str(t["supplier_id"]) for t in targets}
        requested = suppliers.split(",")
        if len(requested) != len(set(requested)) or not set(requested) <= available:
            raise Blocked(
                "--suppliers must be unique supplier IDs from this exact-model plan"
            )
        targets = [t for t in targets if str(t["supplier_id"]) in requested]
    if len(targets) > 100:
        raise Blocked("A6 atomic token batch must contain at most 100 suppliers")
    model = plan["model"]
    digest = hashlib.sha256(model.encode("utf-8")).hexdigest()[:16]
    items = []
    for target in sorted(targets, key=lambda t: t["supplier_id"]):
        supplier = target["supplier_id"]
        name = f"{namespace}-a6-{digest}-s{supplier}"
        if len(name.encode("ascii")) > 50:
            raise Blocked("generated name exceeds A6 limit; choose a shorter namespace")
        items.append(
            {
                "supplier_id": supplier,
                "name": name,
                "remain_quota": 0 if pay_as_used else quota,
                "expired_time": expiry,
                "unlimited_quota": pay_as_used,
                "model_limits_enabled": True,
                "model_limits": model,
                "cross_group_retry": False,
                **({"routing_allow_fallback": False} if pay_as_used else {}),
            }
        )
    return items


def check_private(path, directory=False):
    mode = path.lstat()
    test = stat.S_ISDIR if directory else stat.S_ISREG
    if not test(mode.st_mode) or mode.st_uid != os.geteuid() or mode.st_mode & 0o077:
        raise Blocked(
            f"expected an owner-only {'directory' if directory else 'file'} at {path}"
        )


def private_read(path):
    check_private(path)
    return read_json(path)


def sync_dir(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def store_private(path, value, *, replace=False):
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=path.parent,
        prefix=".a6-provision-",
        delete=False,
    ) as stream:
        temp = Path(stream.name)
        try:
            json.dump(value, stream, sort_keys=True, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
    try:
        if replace:
            os.replace(temp, path)
        else:
            # Link rather than replace existing keys from a different run.
            os.link(temp, path)
        sync_dir(path.parent)
    finally:
        temp.unlink(missing_ok=True)


def search_names(api, items):
    found = {}
    for item in items:
        name = item["name"]
        data = obj(
            api.call(
                "GET", "/api/token/search", {"keyword": name, "p": 1, "page_size": 2}
            ),
            "bad exact-name response",
        )
        rows = data.get("items")
        if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
            raise Blocked("invalid token-name search results")
        if (
            data.get("total") != len(rows)
            or len(rows) > 1
            or any(r.get("name") != name or not positive_id(r.get("id")) for r in rows)
        ):
            raise Blocked(
                f"ambiguous or incomplete exact token-name search for supplier {item['supplier_id']}"
            )
        if rows:
            found[str(item["supplier_id"])] = rows[0]["id"]
    return found


def verify_owned(api, items, ids):
    if not isinstance(ids, dict) or set(ids) != {
        str(item["supplier_id"]) for item in items
    }:
        raise Blocked("token ID map differs from the reviewed supplier set")
    if not all(positive_id(v) for v in ids.values()) or len(set(ids.values())) != len(
        items
    ):
        raise Blocked("token IDs must be unique positive integers")
    for item in items:
        token_id = ids[str(item["supplier_id"])]
        row = obj(api.call("GET", f"/api/token/{token_id}"), "bad token readback")
        if (
            row.get("id") != token_id
            or row.get("name") != item["name"]
            or row.get("model_limits_enabled") is not True
            or row.get("model_limits") != item["model_limits"]
            or row.get("unlimited_quota") is not item["unlimited_quota"]
            or row.get("cross_group_retry") is not False
            or row.get("expired_time") != item["expired_time"]
        ):
            raise Blocked(
                f"token {token_id} failed ownership, name, quota-profile or exact-model readback"
            )
        if not item["unlimited_quota"]:
            used = row.get("used_quota")
            remaining = row.get("remain_quota")
            if (
                type(used) is not int or used < 0
                or type(remaining) is not int or remaining < 0
                or used + remaining != item["remain_quota"]
            ):
                raise Blocked(f"token {token_id} finite quota differs from the reviewed allocation")


def full_key(raw):
    if (
        not isinstance(raw, str)
        or not re.fullmatch(r"[A-Za-z0-9_./~+=-]{8,256}", raw)
        or "*" in raw
    ):
        raise Blocked("A6 did not return a complete inference key")
    return raw if raw.startswith("sk-") else "sk-" + raw


def materialize(api, folder, items, ids, raw_keys):
    verify_owned(api, items, ids)
    if raw_keys is None:
        data = obj(
            api.call("POST", REVEAL, body={"ids": list(ids.values())}),
            "invalid key-reveal result",
        )
        raw_keys = obj(data.get("keys"), "A6 did not return a key map")
    if set(raw_keys) != {str(t) for t in ids.values()}:
        raise Blocked("one or more owned token keys are missing from the A6 receipt")
    current_keys = {
        sup: full_key(raw_keys[str(token_id)]) for sup, token_id in ids.items()
    }
    keyfile = folder / "inference-keys.json"
    if keyfile.exists() or keyfile.is_symlink():
        stored = obj(
            private_read(keyfile), "private inference key file must be an object"
        )
        if set(stored) != set(ids) or any(
            not isinstance(v, str) or not v.startswith("sk-") or full_key(v) != v
            for v in stored.values()
        ):
            raise Blocked(
                "existing protected inference key file differs from this batch; inspect locally"
            )
        if stored != current_keys:
            raise Blocked(
                "existing key file differs from A6 receipt; review key rotation locally before replacing it"
            )
    else:
        store_private(keyfile, current_keys)
    mapfile = folder / "token-map.json"
    if mapfile.exists() or mapfile.is_symlink():
        if private_read(mapfile) != ids:
            raise Blocked(
                "existing token map differs from A6 receipt; refusing to overwrite"
            )
    else:
        store_private(mapfile, ids)


def provision(api, owner, items, args):
    folder = args.out
    folder.mkdir(mode=0o700, exist_ok=True)
    check_private(folder, directory=True)
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state_file = folder / "provision-state.json"
        spec = {"version": 1, "user_id": owner, "tokens": items}
        if state_file.exists() or state_file.is_symlink():
            state = obj(private_read(state_file), "invalid private state")
            if state.get("spec") != spec:
                raise Blocked(
                    "output directory belongs to another account, quota, model or supplier set"
                )
        else:
            if any(folder.iterdir()):
                raise Blocked(
                    "first provisioning requires an empty private output directory"
                )
            state = {
                "spec": spec,
                "idempotency_key": secrets.token_hex(24),
                "attempted_at": None,
            }
            store_private(state_file, state)
        if "ids" not in state:
            found = search_names(api, items)
            if args.recover_map:
                recovered = obj(
                    read_json(args.recover_map),
                    "recovery IDs must be a supplier-to-token map",
                )
                if not state.get("attempted_at") or found != recovered:
                    raise Blocked(
                        "manual recovery map must match every existing exact token name after a submitted batch"
                    )
                verify_owned(api, items, recovered)
                state["ids"] = recovered
                store_private(state_file, state, replace=True)
            else:
                if found:
                    raise Blocked(
                        "names already exist; use existing-key mapping after ownership checks; for this uncertain batch use --recover-map with verified IDs"
                    )
                first = state.get("attempted_at")
                if first is not None:
                    if not args.retry_same_batch or not (
                        0 <= time.time() - first < RECEIPT_WINDOW
                    ):
                        raise Blocked(
                            "previous POST is uncertain; reconcile names and receipt; explicit same-key retry is allowed only inside the default 24h receipt window"
                        )
                receipt = submit_batch(
                    api, items, state, state["idempotency_key"],
                    lambda: store_private(state_file, state, replace=True),
                )
                if (
                    not isinstance(receipt, list)
                    or len(receipt) != len(items)
                    or any(
                        not isinstance(r, dict) or not positive_id(r.get("id"))
                        for r in receipt
                    )
                ):
                    raise Blocked(
                        "unexpected batch receipt; reconcile exact names, keep original batch key"
                    )
                ids = {
                    str(item["supplier_id"]): row["id"]
                    for item, row in zip(items, receipt)
                }
                if len(set(ids.values())) != len(items):
                    raise Blocked("duplicate token IDs in batch receipt")
                state["ids"] = ids
                store_private(state_file, state, replace=True)
                raw = {str(row["id"]): full_key(row.get("key")) for row in receipt}
                materialize(api, folder, items, ids, raw)
                return
        materialize(api, folder, items, state["ids"], None)
    finally:
        os.close(fd)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("plan", type=Path)
    p.add_argument(
        "--out",
        type=Path,
        required=True,
        help="new or existing 0700 private output directory",
    )
    limits = p.add_mutually_exclusive_group(required=True)
    limits.add_argument(
        "--quota-units",
        type=int,
        help="positive A6 quota units per new token",
    )
    limits.add_argument("--pay-as-used", action="store_true",
                        help="unlimited A6 token quota, charged to the shared wallet")
    p.add_argument(
        "--suppliers",
        help="optional comma-separated plan supplier IDs for controlled incremental onboarding",
    )
    p.add_argument(
        "--namespace", default="sub2", help="stable prefix for exact token names"
    )
    p.add_argument(
        "--expire-at",
        type=int,
        default=-1,
        help="Unix expiration timestamp; default -1",
    )
    p.add_argument(
        "--apply",
        action="store_true",
        help="create the batch or finalize its private files",
    )
    p.add_argument(
        "--inspect", action="store_true", help="online GET-only exact-name search"
    )
    p.add_argument(
        "--retry-same-batch",
        action="store_true",
        help="replay the recorded key/body after an uncertain POST with zero visible names",
    )
    p.add_argument(
        "--recover-map",
        type=Path,
        help="adopt verified existing IDs after an uncertain result; no creation",
    )
    args = p.parse_args(argv)
    try:
        if (
            (args.apply and args.inspect)
            or ((args.retry_same_batch or args.recover_map) and not args.apply)
            or (args.retry_same_batch and args.recover_map)
        ):
            raise Blocked("choose one provisioning action; recovery requires --apply")
        plan = obj(read_json(args.plan), "plan must be a JSON object")
        items = items_for(
            plan, args.namespace, args.quota_units, args.expire_at, args.suppliers,
            pay_as_used=args.pay_as_used,
        )
        result = {"mode": "plan", "model": plan["model"], "tokens": items}
        if args.apply or args.inspect:
            owner = os.getenv("A6_USER_ID", "")
            secret = os.getenv("A6_SYSTEM_ACCESS_TOKEN", "")
            if (
                not re.fullmatch(r"[1-9][0-9]*", owner)
                or not secret
                or secret != secret.strip()
            ):
                raise Blocked(
                    "online mode requires A6_USER_ID and A6_SYSTEM_ACCESS_TOKEN in the environment"
                )
            api = API(owner, secret)
            if args.inspect:
                result["mode"] = "inspect"
                result["existing_ids_by_supplier"] = search_names(api, items)
            else:
                provision(api, owner, items, args)
                result = {
                    "mode": "ready",
                    "model": plan["model"],
                    "count": len(items),
                    "token_map": str(args.out / "token-map.json"),
                    "key_file": str(args.out / "inference-keys.json"),
                }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (Blocked, OSError, ValueError, KeyError, TypeError) as exc:
        note = (
            str(exc)
            if isinstance(exc, (Blocked, OSError, ValueError))
            else "invalid input or A6 response"
        )
        print(f"Provisioning stopped: {note}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
