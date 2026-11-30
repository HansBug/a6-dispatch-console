"""Worker entry point for applying and reading a single model's procurement exposure."""

import hashlib
import os
import re
from pathlib import Path

from dispatch import a6_bind, a6_provision, native_pool
from dispatch.dispatch_config import native_origin
from dispatch.exposure.controller import Exposure, result
from dispatch.exposure.native import Pending, supported_group


def credentials():
    values = {
        k: os.environ[k]
        for k in ("A6_USER_ID", "A6_SYSTEM_ACCESS_TOKEN", "SUB2API_ADMIN_KEY", "SUB2API_ADMIN_TOKEN")
        if os.environ.get(k)
    }
    filename = os.environ.get("A6_EXPOSURE_CREDENTIALS_FILE")
    if filename:
        path = Path(filename)
        a6_provision.check_private(path)
        allowed = {"A6_USER_ID", "A6_SYSTEM_ACCESS_TOKEN", "SUB2API_ADMIN_KEY", "SUB2API_ADMIN_TOKEN"}
        seen = set()
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            k, sep, v = line.partition("=")
            if k not in allowed or k in seen or not sep or not v or v.strip() != v:
                raise ValueError("invalid worker credentials file")
            values[k] = v
            seen.add(k)
    return values


def confirmed_absent(admin, model):
    """Lookup cannot claim a half-created, closed, or orphaned registration as a never-published model."""
    try:
        groups = admin.pages("/admin/groups")
        if not groups:
            return result(reason="incompatible_gateway")
        supported_group(admin, groups[0]["id"])
        for group in groups:
            allow = group.get("model_allowlist") or {}
            if group.get("description") == native_pool.MANAGED_GROUP and model in (allow.get("models") or []):
                return result(reason="ownership_conflict")
        for channel in admin.pages("/admin/channels"):
            config = (channel.get("features_config") or {}).get(native_pool.DISPATCH) or {}
            if model in (config.get("models") or {}):
                return result(reason="ownership_conflict")
    except Pending as exc:
        return result(reason=str(exc))
    except (OSError, ValueError, TypeError, KeyError):
        return result(reason="native_unavailable")
    return result(False, "closed")


def reconcile_exposure(
    model,
    protocol,
    desired,
    plan_id,
    plan,
    *,
    primary=False,
    group_id=None,
    channel_id=None,
    guard=None,
    verify_absence=False,
    on_applied=None,
    recovery=None,
):
    private = os.environ.get("A6_EXPOSURE_PRIVATE_DIR")
    state = os.environ.get("A6_EXPOSURE_STATE_DIR")
    journal = Path(private) / (hashlib.sha256(model.encode()).hexdigest() + ".json") if private else None
    registered = journal is not None and journal.exists()
    unknown = not primary and not desired and not group_id and not channel_id and not registered
    if unknown and not verify_absence:
        return result(False, "closed")
    preflight = result(
        reason="worker_not_configured", group_id=group_id, channel_id=channel_id, no_mutation_attempted=True
    )
    try:
        values = credentials()
        admin = native_pool.Admin(native_origin(), credentials=values)
        if unknown:
            return confirmed_absent(admin, model)
        if not private or not state:
            return preflight
        owner, token = values.get("A6_USER_ID", ""), values.get("A6_SYSTEM_ACCESS_TOKEN")
        buyer = a6_bind.API(owner, token) if re.fullmatch(r"[1-9][0-9]*", owner) and token else None
        legacy_root = os.environ.get("A6_EXPOSURE_LEGACY_ROOT")
        if buyer is None:
            if registered:
                owned = a6_provision.private_read(journal)
                if not owner:
                    owner = owned.get("owner", "")
                if desired or primary and legacy_root and not owned.get("adopted"):
                    return preflight
            elif desired and not (primary and not legacy_root) or primary and legacy_root:
                return preflight
        worker = Exposure(
            private,
            state,
            model,
            protocol,
            buyer=buyer,
            admin=admin,
            owner=owner,
            guard=guard,
            primary=primary,
            group_id=group_id,
            channel_id=channel_id,
            legacy_root=legacy_root,
            on_applied=on_applied,
        )
    except (ValueError, OSError, a6_bind.Blocked):
        return preflight
    try:
        return worker.run(desired, plan_id, plan, recovery=recovery)
    except (ValueError, OSError, a6_bind.Blocked):
        return result(reason="native_readback_unverified", group_id=group_id, channel_id=channel_id)
