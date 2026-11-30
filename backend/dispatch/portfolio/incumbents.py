"""Read the active model's owned contract identities without opening buyer credentials."""

import os
from collections import defaultdict
from dataclasses import dataclass, replace
from pathlib import Path

from dispatch import reconcile
from dispatch.broker.scope import MAX_REGISTRY_BYTES, model_hash, private_bytes, read_scopes
from dispatch.dispatch_config import ACTIVE_MODEL
from dispatch.market import IDENTITY_FIELDS


def identity(row):
    return tuple(row[k] for k in IDENTITY_FIELDS)


@dataclass(frozen=True)
class Incumbents:
    source: str
    available: frozenset
    registered: frozenset
    verified: frozenset
    bootstrap_pending: bool = False

    def summary(self):
        return {
            "binding_source": self.source,
            "registered_bindings": len(self.registered),
            "verified_bindings": len(self.verified),
            "available_bindings": len(self.available),
            "bootstrap_pending": self.bootstrap_pending,
        }


def operating_bindings(root, model, protocol, desired=None, effective=None):
    if desired is False:
        return None
    directory = Path(os.environ.get("A6_EXPOSURE_STATE_DIR", root / "procurement-scopes"))
    modern = directory / (model_hash(model) + ".json")
    legacy = root / "procurement-scope" / "owned.json"
    for _ in range(2):
        modern_present = modern.is_file()
        if not modern_present and not (
            model == ACTIVE_MODEL and protocol == "responses" and legacy.is_file()
        ):
            return None
        path = modern if modern_present else legacy
        raw = private_bytes(path, MAX_REGISTRY_BYTES)
        pool = read_scopes(root, directory).get(model)
        if raw != private_bytes(path, MAX_REGISTRY_BYTES) or modern_present != modern.is_file():
            continue
        if pool is None or pool.protocol != protocol:
            raise ValueError("ambiguous operating scope")
        if not pool.accounts:
            return None
        document = reconcile.decode_json(raw)
        gate = document.get("gate_enabled") if modern_present and pool.effective is None else pool.effective
        if gate is False:
            if (
                desired is not True
                or (document.get("preparation") or {}).get("bootstrap_pending") is not True
            ):
                return None
            # The first open can bind only part of the requested set while its gate is still closed.
            # Use those proved contracts now. The rest can be prepared separately after publication.
            members = _members(pool, document, modern_present)
            proved = members.available & members.verified
            return replace(members, available=proved, bootstrap_pending=True) if proved else None
        if not modern_present:
            if effective is False:
                return None
            applied = root / "native-applied.json"
            if applied.is_file():
                head = reconcile.read_json(applied)
                if head.get("channel_id") != pool.channel_id or type(head.get("feasible")) is not bool:
                    raise ValueError("invalid primary channel readback")
                if not head["feasible"]:
                    return None
            elif effective is not True and desired is not True:
                return None
        return _members(pool, document, modern_present)
    raise ValueError("binding scope changed during planning")


def _members(pool, document, modern):
    status = {}
    preparation = document.get("preparation") or {}
    if preparation and (preparation.get("version") != 1 or not isinstance(preparation.get("bindings"), list)):
        raise ValueError("invalid procurement preparation")
    for receipt in preparation.get("bindings", []):
        aid = reconcile.positive_id(receipt["account_id"], "prepared account")
        token_id = reconcile.positive_id(receipt["token_id"], "prepared token")
        key = tuple(reconcile.positive_id(receipt[k], k) for k in IDENTITY_FIELDS)
        row = pool.accounts.get(aid)
        if (
            not row
            or key != identity(row)
            or token_id != row.get("token_id")
            or aid in status
            or receipt.get("state") not in ("verified", "registered", "unavailable")
        ):
            raise ValueError("preparation differs from its registered account")
        status[aid] = receipt["state"]

    by_seller = defaultdict(list)
    registered, available, verified = set(), set(), set()
    for row in document["accounts"]:
        aid, key = row["account_id"], identity(row)
        registered.add(key)
        if status.get(aid) != "unavailable":
            by_seller[key[0]].append(row)
        if status.get(aid) == "verified":
            verified.add(key)
    for members in by_seller.values():
        if len(members) > 1:
            # On a historical rebind, retain only the incumbent in the native channel's committed head.
            members = [
                r
                for r in members
                if pool.revision
                and r.get("applied_revision") == pool.revision
                and r.get("state") not in (None, "excluded", "draining")
            ]
            if len(members) != 1:
                raise ValueError("ambiguous current merchant binding")
        available.add(identity(members[0]))
    return Incumbents(
        "exposure_registry" if modern else "legacy_registry",
        frozenset(available),
        frozenset(registered),
        frozenset(verified),
    )
