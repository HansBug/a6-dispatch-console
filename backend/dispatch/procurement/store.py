"""Durable owner-only generations of credentials, identity, plan and restore export."""

import hashlib
import json
import os
import secrets
import shutil
import tempfile
from pathlib import Path

from dispatch.a6_provision import check_private, private_read, store_private, sync_dir
from dispatch.reconcile import need

DOCUMENTS = {
    "plan": "provisioned-plan.json",
    "tokens": "token-map.json",
    "keys": "inference-keys.json",
    "import": "sub2api-accounts.import.json",
    "ledger": "ownership.json",
}

# Historical identities are retained when a different merchant enters a routing portfolio.
# The isolated read broker enforces the same bound on its standalone registry file.
MAX_REGISTRY_ACCOUNTS = 1024


def directory(path):
    path.mkdir(mode=0o700, exist_ok=True)
    check_private(path, directory=True)
    return path


def current(folder):
    parent = (folder / "current").resolve(strict=True)
    need(
        parent.parent == folder.resolve() and parent.name.startswith("gen-"),
        "invalid procurement generation",
    )
    check_private(parent, directory=True)
    return {key: private_read(parent / name) for key, name in DOCUMENTS.items()}


def write(path, value):
    store_private(path, value, replace=True)


def commit(folder, docs):
    directory(folder)
    need(set(docs) == set(DOCUMENTS), "incomplete procurement generation")
    blob = json.dumps(
        docs, sort_keys=True, allow_nan=False, separators=(",", ":")
    ).encode()
    name = "gen-" + hashlib.sha256(blob).hexdigest()[:32]
    dst = folder / name
    if not dst.exists():
        tmp = Path(tempfile.mkdtemp(prefix=".gen-", dir=folder))
        try:
            for key, file in DOCUMENTS.items():
                store_private(tmp / file, docs[key])
            os.rename(tmp, dst)
            sync_dir(folder)
        finally:
            if tmp.exists():
                shutil.rmtree(tmp)
    else:
        check_private(dst, directory=True)
        need(
            all(
                private_read(dst / file) == docs[key] for key, file in DOCUMENTS.items()
            ),
            "generation data conflict",
        )
    link = folder / (".current-" + secrets.token_hex(6))
    try:
        link.symlink_to(name, target_is_directory=True)
        os.replace(link, folder / "current")
        sync_dir(folder)
    finally:
        link.unlink(missing_ok=True)
    return name


def prune(folder):
    """Only the active and immediately previous complete generations are needed for recovery."""
    live = (folder / "current").resolve()
    previous = sorted(
        (p for p in folder.glob("gen-*") if p.resolve() != live),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for p in previous[1:]:
        check_private(p, directory=True)
        shutil.rmtree(p)
    if len(previous) > 1:
        sync_dir(folder)


def scope_document(accounts, model, group, channel):
    fields = ("account_id", "supplier_id", "channel_id", "listing_id", "model")
    rows = sorted(
        ({k: r[k] for k in fields} for r in accounts), key=lambda r: r["account_id"]
    )
    need(
        0 < len(rows) <= MAX_REGISTRY_ACCOUNTS and all(r["model"] == model for r in rows),
        "invalid registry size or model",
    )
    for field in fields[:-1]:
        ids = [r[field] for r in rows]
        need(
            len(set(ids)) == len(ids) and all(type(i) is int and i > 0 for i in ids),
            "invalid registry identity",
        )
    return {
        "version": 1,
        "group_id": group,
        "channel_id": channel,
        "model": model,
        "accounts": rows,
    }


def write_scope(state, scope):
    path = directory(state / "procurement-scope") / "owned.json"
    if path.exists():
        old = private_read(path)
        need(
            all(
                old.get(k) == scope[k]
                for k in ("version", "group_id", "channel_id", "model")
            ),
            "registry model, group or channel changed",
        )
        previous = {r["account_id"]: r for r in old["accounts"]}
        checked = {r["account_id"]: r for r in scope["accounts"]}
        need(
            all(checked.get(aid) == r for aid, r in previous.items()),
            "registry may only append verified ownership",
        )
        if old == scope:
            return
    write(path, scope)


def scope_accounts(docs, pending=None):
    rows = {r["account_id"]: r for r in docs["plan"]["accounts"]}
    stages = [*docs["ledger"].get("held", {}).values(), pending or {}]
    for tx in stages:
        if tx.get("binding") is not None:
            r = tx["binding"]
            if r["account_id"] not in rows:
                rows[r["account_id"]] = r
    return list(rows.values())
