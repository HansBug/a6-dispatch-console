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
    legacy_accounts: frozenset[int] = frozenset()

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
        if type(doc.get("effective")) is not bool:
            # During supply recovery the native gate has a confirmed state while route effectiveness is unknown.
            prep = doc.get("preparation")
            attempt, revision = doc.get("preparation_plan_id"), doc.get("applied_revision")
            rc.need(
                "effective" in doc
                and doc["effective"] is None
                and type(doc.get("gate_enabled")) is bool
                and isinstance(prep, dict)
                and type(prep.get("version")) is int
                and prep["version"] == 1
                and isinstance(attempt, str)
                and re.fullmatch(r"[1-9][0-9]*", attempt)
                and isinstance(revision, str)
                and re.fullmatch(r"[0-9a-f]{16}", revision),
                "invalid effective readback",
            )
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
        frozenset(accounts) if legacy else frozenset(),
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
    primary = next((p for p in pools if p.model == ACTIVE_MODEL), None)
    if primary or include_legacy:
        try:
            legacy = read_pool(state / "procurement-scope/owned.json", legacy=True)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            legacy = None
        if (
            legacy
            and primary
            and (primary.protocol, primary.group_id, primary.channel_id)
            == (legacy.protocol, legacy.group_id, legacy.channel_id)
        ):
            # The old owner file binds the retired per-merchant alias to these exact account/listing IDs.
            # Newly enrolled accounts in the same native group do not inherit this permission.
            primary.legacy_accounts = frozenset(
                aid
                for aid, bound in primary.accounts.items()
                if aid in legacy.accounts and all(bound[k] == legacy.accounts[aid][k] for k in IDENTITY)
            )
        elif legacy and include_legacy and model_hash(ACTIVE_MODEL) + ".json" not in {p.name for p in files}:
            pools.append(legacy)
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


def usage_in_pool(row, pool):
    binding = pool.accounts.get(row.get("account_id"))
    if not binding or type(row.get("account_id")) is not int:
        return False
    expected = pool.model
    requested = row.get("model")
    canonical = requested == expected and row.get("requested_model", requested) == expected
    alias = f"a6-s{binding['supplier_id']}-{expected}"
    historical = (
        row["account_id"] in pool.legacy_accounts
        and requested == alias
        and row.get("requested_model", requested) == alias
        and row.get("upstream_model") == expected
        and row.get("upstream_response_model") in (None, "", expected)
    )
    return (
        type(row.get("group_id")) is int
        and row["group_id"] == pool.group_id
        and type(row.get("channel_id")) is int
        and row["channel_id"] == pool.channel_id
        and (canonical or historical)
        and row.get("upstream_model") in (None, "", expected)
        and row.get("upstream_model_mismatch") is not True
        and row.get("inbound_endpoint") == ENDPOINTS[pool.protocol]
        and row.get("upstream_endpoint") == ENDPOINTS[pool.protocol]
        and row.get("request_type") != "cyber_blocked"
    )
