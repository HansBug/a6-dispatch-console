"""Read verified, credential-free native bindings published by the procurement owner."""

import hashlib
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from dispatch import reconcile as rc
from dispatch.dispatch_config import ACTIVE_MODEL, CHANNEL_ID, GROUP_ID
from dispatch.native_pool import model_name

IDENTITY = ("account_id", "supplier_id", "channel_id", "listing_id")
PROTOCOLS = {"responses": "responses", "chat": "chat_completions", "messages": "messages"}
ENDPOINTS = {"responses": "/v1/responses", "chat": "/v1/chat/completions", "messages": "/v1/messages"}
MAX_REGISTRY_ACCOUNTS = 1024
MAX_REGISTRY_BYTES = 1 << 20


def private_bytes(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        meta = os.fstat(f.fileno())
        if (
            not stat.S_ISREG(meta.st_mode)
            or meta.st_mode & 0o077
            or meta.st_uid not in {0, os.geteuid()}
            or not 1 <= meta.st_size <= limit
        ):
            raise ValueError("invalid private file")
        raw = f.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("private file too large")
        return raw


def model_hash(name):
    return hashlib.sha256(model_name(name).encode()).hexdigest()


@dataclass
class Pool:
    model: str
    protocol: str
    group_id: int
    channel_id: int
    accounts: dict
    verified_at: str | None
    revision: str | None
    effective: bool | None = None

    @property
    def platform(self):
        return "anthropic" if self.protocol == "messages" else "openai"


def read_pool(path, *, legacy=False):
    doc = rc.decode_json(private_bytes(path, MAX_REGISTRY_BYTES))
    rc.need(doc["version"] == 1 and type(doc["version"]) is int, "unsupported scope version")
    name = model_name(doc["model"])
    gid = rc.positive_id(doc["group_id"], "native group")
    cid = rc.positive_id(doc["channel_id"], "native channel")
    protocol = doc.get("protocol", "responses" if legacy else None)
    rc.need(protocol in PROTOCOLS, "invalid registered protocol")
    if legacy:
        rc.need(
            (name, gid, cid, protocol) == (ACTIVE_MODEL, GROUP_ID, CHANNEL_ID, "responses"),
            "legacy scope differs from configured primary",
        )
    else:
        rc.need(
            path.name == model_hash(name) + ".json" and doc.get("native_protocol") == PROTOCOLS[protocol],
            "scope model or protocol differs",
        )
        rc.instant(doc["verified_at"])
        rc.need(type(doc.get("effective")) is bool, "invalid effective readback")
    rows = doc["accounts"]
    rc.need(
        isinstance(rows, list) and len(rows) <= MAX_REGISTRY_ACCOUNTS and (rows or not legacy),
        "invalid scope size",
    )
    accounts = {}
    for row in rows:
        rc.need(row["model"] == name, "unexpected registered model")
        member = {k: rc.positive_id(row[k], k) for k in IDENTITY}
        member["model"] = name
        if row.get("token_id") is not None:
            member["token_id"] = rc.positive_id(row["token_id"], "token_id")
        for k in (
            "price_micros",
            "pin_verified_at",
            "applied_revision",
            "pricing_currency",
            "pricing_unit",
            "charge_type",
        ):
            if k in row:
                member[k] = row[k]
        accounts[member["account_id"]] = member
    unique = (*IDENTITY, "token_id") if legacy else ("account_id", "token_id")
    for k in unique:
        values = [r[k] for r in rows if r.get(k) is not None]
        rc.need(len(set(values)) == len(values), "duplicate registered identity")
    return Pool(
        name,
        protocol,
        gid,
        cid,
        accounts,
        doc.get("verified_at"),
        doc.get("applied_revision"),
        doc.get("effective"),
    )


def read_scopes(state, directory=None, *, include_legacy=True):
    """An invalid or colliding scope cannot authorize a native read, including during handover."""
    state = Path(state)
    directory = directory or Path(os.environ.get("A6_EXPOSURE_STATE_DIR", state / "procurement-scopes"))
    files = [p for p in Path(directory).glob("*.json") if re.fullmatch(r"[a-f0-9]{64}\.json", p.name)]
    rc.need(len(files) <= 256, "too many model scopes")
    pools = []
    for p in files:
        try:
            pools.append(read_pool(p))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    if include_legacy and model_hash(ACTIVE_MODEL) + ".json" not in {p.name for p in files}:
        p = state / "procurement-scope/owned.json"
        try:
            pools.append(read_pool(p, legacy=True))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
    owners = {}
    collisions = set()
    for pool in pools:
        identifiers = [("group", pool.group_id), ("channel", pool.channel_id)]
        identifiers.extend(("account", aid) for aid in pool.accounts)
        identifiers.extend(("token", row["token_id"]) for row in pool.accounts.values() if "token_id" in row)
        for key in identifiers:
            if key in owners:
                collisions.update((pool.model, owners[key]))
            owners[key] = pool.model
    return {p.model: p for p in pools if p.model not in collisions}


def usage_in_pool(row, pool, *, legacy_alias=False):
    binding = pool.accounts.get(row.get("account_id"))
    if not binding or type(row.get("account_id")) is not int:
        return False
    expected = pool.model
    requested = row.get("model")
    if legacy_alias:
        names = (expected, f"a6-s{binding['supplier_id']}-{expected}")
    else:
        names = (expected,)
    return (
        type(row.get("group_id")) is int
        and row["group_id"] == pool.group_id
        and type(row.get("channel_id")) is int
        and row["channel_id"] == pool.channel_id
        and requested in names
        and row.get("requested_model", requested) in names
        and row.get("upstream_model") in (None, "", expected)
        and row.get("upstream_model_mismatch") is not True
        and row.get("inbound_endpoint") == ENDPOINTS[pool.protocol]
        and row.get("upstream_endpoint") == ENDPOINTS[pool.protocol]
        and row.get("request_type") != "cyber_blocked"
    )
