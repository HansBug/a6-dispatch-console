#!/usr/bin/env python3
"""Render, install and audit an isolated stock Sub2API OpenAI Responses pool."""

import argparse
import datetime as dt
import hashlib
import ipaddress
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from urllib import error, parse, request

from dispatch.dispatch_config import INFERENCE_BASE_URL as A6_BASE_URL
from dispatch.dispatch_config import is_public_model_id

REQUEST_ID_HEADER = "X-Oneapi-Request-Id"
IDENTITY = ("supplier_id", "channel_id", "listing_id")
DEFAULT_CONCURRENCY = None
DISPATCH = "a6_dispatch"
PENDING = "a6_dispatch_pending"
PREVIOUS = "a6_dispatch_previous"


class PoolError(ValueError):
    pass


MANAGED_GROUP = "a6-procurement:v1"
NATIVE_PROTOCOL = {"responses": "responses", "chat": "chat_completions", "messages": "messages"}


def protocol_profile(protocol):
    if protocol not in NATIVE_PROTOCOL:
        raise PoolError("unsupported A6 protocol")
    if protocol == "messages":
        return "anthropic", A6_BASE_URL.removesuffix("/v1"), {"anthropic_passthrough": True}
    mode = "force_" + NATIVE_PROTOCOL[protocol]
    return "openai", A6_BASE_URL, {
        "openai_passthrough": False, "openai_ws_force_http": True, "openai_responses_mode": mode,
    }


def unique_object(pairs):
    result = {}
    for k, v in pairs:
        if k in result:
            raise PoolError("duplicate JSON property")
        result[k] = v
    return result


def load_json(path):
    with Path(path).open(encoding="utf-8") as source:
        return json.load(source, object_pairs_hook=unique_object)


def atomic_json(path, value):
    """Write private output with the final name becoming visible only after fsync."""
    path = Path(path)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as dest:
        tmp = Path(dest.name)
        try:
            json.dump(value, dest, ensure_ascii=False, indent=2, allow_nan=False)
            dest.write("\n")
            dest.flush()
            os.fsync(dest.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def positive_id(value, field):
    if type(value) is not int or value < 1:
        raise PoolError(f"{field} must be a positive integer")
    return value


def model_name(value):
    if not is_public_model_id(value):
        raise PoolError("invalid public model name")
    return value


def account_name(supplier_id, model):
    model_name(model)
    return f"A6 S{positive_id(supplier_id, 'supplier_id')}"


def usage_model_matches(requested, model, supplier_id):
    """Old usage rows keep their original requested model. Caller has already matched the native ID."""
    return requested == model or requested == f"a6-s{supplier_id}-{model}"


def pending_dispatch(model, sid):
    return {"model": model, "revision": "", "share": 0, "role": "standby",
            "state": "managed_pending", "domain": str(sid)}


def valid_pending(account, binding):
    extra = account.get("extra") or {}
    slot = extra.get(DISPATCH)
    if extra.get(PENDING) is not True or not isinstance(slot, dict) or slot.get("model") != binding["model"]:
        return False
    if slot.get("state") == "managed_pending":
        return slot == pending_dispatch(binding["model"], binding["supplier_id"]) and type(slot.get("share")) in (float, int)
    share, role, state = slot.get("share"), slot.get("role"), slot.get("state")
    return (type(share) in (float, int) and 0 <= share <= 1 and role == ("primary" if share > 0 else "standby")
            and (state == "selected" or state in ("excluded", "halted", "draining") and share == 0)
            and isinstance(slot.get("domain"), str) and bool(slot["domain"])
            and isinstance(slot.get("revision"), str) and re.fullmatch(r"[a-f0-9]{16}", slot["revision"]) is not None)


def plan_rows(plan):
    if not isinstance(plan, dict) or plan.get("protocol") != "responses":
        raise PoolError("expected a Responses plan")
    model = model_name(plan.get("model"))
    rows = plan.get("accounts")
    if not isinstance(rows, list) or not rows:
        raise PoolError("plan needs at least one account")
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise PoolError("invalid plan account")
        if row.get("model", model) != model or row.get("alias", model) != model:
            raise PoolError("plan account model differs from the dedicated public model")
        for field in IDENTITY:
            positive_id(row.get(field), field)
        if "account_id" in row:
            positive_id(row["account_id"], "account ID")
        if row["supplier_id"] in seen:
            raise PoolError(f"duplicate supplier {row['supplier_id']}")
        seen.add(row["supplier_id"])
    return sorted(rows, key=lambda x: x["supplier_id"])


def checked_secrets(plan, supplied):
    if not isinstance(supplied, dict):
        raise PoolError("expected a JSON object keyed by supplier ID")
    seen = set()
    result = {}
    for row in plan_rows(plan):
        supplier = str(row["supplier_id"])
        value = supplied.get(supplier)
        if (
            not isinstance(value, str)
            or not value
            or not value.isascii()
            or any(ch.isspace() or not ch.isprintable() for ch in value)
            or any(ch in value for ch in "<>${}")
            or value.lower() in {"changeme", "replace-me", "replace_me", "your-api-key", "todo", "..."}
        ):
            raise PoolError(f"missing or invalid API key for supplier {supplier}")
        if value in seen:
            raise PoolError("each supplier needs a distinct API key")
        result[supplier] = value
        seen.add(value)
    return result


def read_secrets(plan, file):
    supplied = (
        load_json(file)
        if file
        else {
            str(r["supplier_id"]): os.environ.get(f"A6_KEY_{r['supplier_id']}") for r in plan_rows(plan)
        }
    )
    return checked_secrets(plan, supplied)


def render(plan, supplied, concurrency, exported_at):
    if concurrency is not None and (type(concurrency) is not int or concurrency < 0):
        raise PoolError("concurrency must be a nonnegative native slot limit")
    keys = checked_secrets(plan, supplied)
    model = plan["model"]
    accounts = []
    for row in plan_rows(plan):
        supplier = row["supplier_id"]
        identity = {field: row[field] for field in IDENTITY}
        accounts.append(
            {
                "name": account_name(supplier, model),
                "platform": "openai",
                "type": "apikey",
                "credentials": {
                    "api_key": keys[str(supplier)],
                    "base_url": A6_BASE_URL,
                    "model_mapping": {model: model},
                },
                "extra": {
                    "a6_pool": {"version": 1, "model": model, **identity},
                    PENDING: True, DISPATCH: pending_dispatch(model, supplier),
                    "openai_passthrough": False,
                    "openai_ws_force_http": True,
                    "openai_responses_mode": "force_responses",
                    "upstream_request_id_header": REQUEST_ID_HEADER,
                },
                **({"concurrency": concurrency} if concurrency is not None else {}),
                "priority": 50,
                "rate_multiplier": 1.0,
            }
        )
    return {
        "type": "sub2api-data",
        "version": 1,
        "exported_at": exported_at,
        "proxies": [],
        "accounts": accounts,
    }


def group_payload(plan):
    plan_rows(plan)
    model = plan["model"]
    return {
        "name": "A6 Responses " + model,
        "platform": "openai",
        "rate_multiplier": 1.0,
        "is_exclusive": True,
        "subscription_type": "standard",
        "require_oauth_only": False,
        "allow_messages_dispatch": False,
        "model_allowlist": {
            "enabled": True,
            "models": [model],
        },
    }


def check_group(group, channels, model, *, protocol=None):
    group_id = positive_id(group.get("id"), "group ID")
    platform, _, _ = protocol_profile(protocol or "responses")
    if (
        group.get("platform") != platform
        or (protocol is not None and group.get("description") != MANAGED_GROUP)
        or group.get("status") != "active"
        or group.get("is_exclusive") is not True
        or group.get("subscription_type") not in ("standard", "subscription")
        or group.get("require_oauth_only") is not False
        or group.get("allow_messages_dispatch") is not False
        or group.get("fallback_group_id")
        or group.get("fallback_group_id_on_invalid_request")
        or group.get("default_mapped_model")
        or group.get("model_routing_enabled")
    ):
        raise PoolError(
            "group must be a dedicated, active OpenAI group with the generated policy"
        )
    allow = group.get("model_allowlist")
    if not isinstance(allow, dict) or allow.get("enabled") is not True or allow.get("models") != [model_name(model)]:
        raise PoolError("group must allow only the exact canonical model")
    for ch in channels:
        if ch.get("status") == "active" and group_id in (ch.get("group_ids") or []):
            if (
                ch.get("billing_model_source") != "upstream"
                or (ch.get("model_mapping") or {}).get(platform)
                or ch.get("restrict_models")
            ):
                raise PoolError(
                    "active Sub2API channel must preserve account mapping and upstream-model billing for this pool"
                )
    return {model}


def available_now(account, model, now):
    if account.get("status") != "active" or account.get("schedulable") is not True:
        return False
    if (
        account.get("auto_pause_on_expired")
        and account.get("expires_at") is not None
        and account["expires_at"] <= now.timestamp()
    ):
        return False
    # Native DTOs already zero expired daily/weekly usage before returning it.
    for prefix in ("quota", "quota_daily", "quota_weekly"):
        limit = account.get(prefix + "_limit") or 0
        if limit > 0 and (account.get(prefix + "_used") or 0) >= limit:
            return False
    model_limits = (account.get("extra") or {}).get("model_rate_limits") or {}
    cutoff = (model_limits.get(model) or {}).get("rate_limit_reset_at")
    if cutoff and timestamp(cutoff) > now:
        return False
    for field in ("rate_limit_reset_at", "overload_until", "temp_unschedulable_until"):
        limit = account.get(field)
        if limit and timestamp(limit) > now:
            return False
    return True


def inspect_account(account, model, now, *, slots=None, protocol=None):
    extra = account.get("extra") or {}
    marker = extra.get("a6_pool") or {}
    if not isinstance(marker, dict) or marker.get("version") != 1 or marker.get("model") != model:
        raise PoolError("unexpected account in dedicated group")
    platform, base_url, profile = protocol_profile(protocol or "responses")
    if protocol is not None and marker.get("protocol") != NATIVE_PROTOCOL[protocol]:
        raise PoolError("native account has a different procurement protocol")
    identity = {f: positive_id(marker.get(f), f) for f in IDENTITY}
    name = account_name(identity["supplier_id"], model)
    creds = account.get("credentials") or {}
    if (
        account.get("name") != name
        or account.get("type") != "apikey"
        or account.get("platform") != platform
        or type(account.get("concurrency")) is not int or account["concurrency"] < 0
        or (slots is not None and account["concurrency"] != slots)
        or creds.get("base_url") != base_url
        or creds.get("model_mapping") != {model: model}
        or creds.get("header_overrides")
        or creds.get("pool_mode") is True
        or any(extra.get(k) != v or type(extra.get(k)) is not type(v) for k, v in profile.items())
        or extra.get("upstream_request_id_header") != REQUEST_ID_HEADER
        or (account.get("credentials_status") or {}).get("has_api_key") is not True
    ):
        raise PoolError(f"invalid name, mapping, credential presence, concurrency, or Responses configuration for {name}")
    return {
        **identity,
        "account_id": positive_id(account.get("id"), "account ID"),
        "model": model,
        "schedulable": available_now(account, model, now),
    }


def group_commit(channels, gid, model):
    heads = [((ch.get("features_config") or {}).get(DISPATCH) or {}).get("models", {}).get(model)
             for ch in channels if ch.get("status") == "active" and gid in (ch.get("group_ids") or [])]
    if len(heads) > 1:
        raise PoolError("multiple active native channels for dedicated group")
    head = (heads[0] if heads else None) or {}
    if head and head.get("group_id") != gid:
        raise PoolError("native allocation belongs to another group")
    return head


def committed_identity(head, binding):
    aid = binding["account_id"]
    if aid not in (head.get("account_ids") or []):
        return False
    member = (head.get("members") or {}).get(str(aid))
    if not isinstance(member, dict) or any(member.get(k) != binding[k] for k in IDENTITY):
        raise PoolError("committed native account lacks its exact merchant identity")
    return True


def inspect_pool(plan, group, members, channels, *, provisioned_only=False, slots=None, allow_missing=False):
    check_group(group, channels, plan["model"])
    rows = plan_rows(plan)
    now = dt.datetime.now(dt.timezone.utc)
    native = {}
    ids = set()
    approved = {tuple(r[k] for k in IDENTITY): r for r in rows}
    head = group_commit(channels, group["id"], plan["model"]) if provisioned_only else {}
    ambiguous = set()
    for member in members:
        if allow_missing and provisioned_only:
            # A partial read is an inventory of individually proven bindings. Never infer a
            # replacement from an account name, a matching supplier, or an incomplete group.
            try:
                item = inspect_account(member, plan["model"], now, slots=slots)
                sid, aid = item["supplier_id"], item["account_id"]
                expected = approved.get(tuple(item[k] for k in IDENTITY))
                if not expected or expected.get("account_id", aid) != aid or member.get("group_ids") != [group["id"]]:
                    continue
                if aid in head.get("account_ids", ()) and "members" in head:
                    committed_identity(head, item)
            except (ValueError, TypeError, KeyError):
                continue
            if sid in native:
                ambiguous.add(sid)
            native[sid] = item
            continue
        item = inspect_account(member, plan["model"], now, slots=slots if provisioned_only else None)
        aid = item["account_id"]
        if aid in ids or member.get("group_ids") != [group["id"]]:
            raise PoolError("duplicate merchant or inconsistent account/group membership")
        ids.add(aid)
        committed = aid in head.get("account_ids", ())
        if committed and "members" in head:
            committed_identity(head, item)
        expected = approved.get(tuple(item[k] for k in IDENTITY))
        if provisioned_only and (expected is None or expected.get("account_id", aid) != aid):
            # A previously committed incumbent remains valid until the head switches. A newly
            # provisioned account belongs to no committed policy until explicitly included.
            if committed:
                committed_identity(head, item)
            elif not valid_pending(member, item):
                raise PoolError("unapproved native account in dedicated group")
            continue
        if item["supplier_id"] in native:
            raise PoolError("duplicate merchant in dedicated group")
        native[item["supplier_id"]] = item
    if not allow_missing and not set(head.get("account_ids", ())) <= ids:
        raise PoolError("dedicated group lacks a committed native member")
    for sid in ambiguous:
        native.pop(sid, None)
    for row in rows:
        if allow_missing and row["supplier_id"] not in native:
            continue
        current = native.get(row["supplier_id"], {})
        if any(row[k] != current.get(k) for k in IDENTITY):
            raise PoolError(f"plan and native account disagree for supplier {row['supplier_id']}")
    return {
        "version": 1,
        "model": plan["model"],
        "protocol": "responses",
        "group_id": group["id"],
        "verified_at": iso(now),
        "accounts": sorted(native.values(), key=lambda x: x["supplier_id"]),
    }


def timestamp(value):
    try:
        value = re.sub(
            r"(T\d{2}:\d{2}:\d{2})\.(\d+)", lambda m: m[1] + "." + (m[2] + "000000")[:6], value
        )
        result = dt.datetime.fromisoformat(
            value.removesuffix("Z") + ("+00:00" if value.endswith("Z") else "")
        )
    except (ValueError, AttributeError, TypeError):
        raise PoolError("expected an ISO-8601 timestamp including its timezone") from None
    if result.tzinfo is None:
        raise PoolError("timestamp requires a timezone")
    return result.astimezone(dt.timezone.utc)


def iso(value):
    return value.astimezone(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def export_time(plan, supplied):
    value = supplied or plan.get("generated_at") or plan.get("observed_at")
    if value:
        return iso(timestamp(value))
    if type(plan.get("asof")) in (int, float):
        return iso(dt.datetime.fromtimestamp(plan["asof"], dt.timezone.utc))
    if isinstance(plan.get("asof"), str):
        return iso(timestamp(plan["asof"]))
    if "SOURCE_DATE_EPOCH" in os.environ:
        return iso(dt.datetime.fromtimestamp(int(os.environ["SOURCE_DATE_EPOCH"]), dt.timezone.utc))
    return iso(dt.datetime.now(dt.timezone.utc))


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Admin:
    def __init__(self, url, *, credentials=None):
        parts = parse.urlsplit(url)
        try:
            loopback = ipaddress.ip_address(parts.hostname or "").is_loopback
        except ValueError:
            loopback = parts.hostname == "localhost"
        if (
            not parts.hostname
            or parts.username
            or parts.password
            or parts.query
            or parts.fragment
            or not (parts.scheme == "https" or (loopback and parts.scheme == "http"))
        ):
            raise PoolError(
                "admin URL must be HTTPS or loopback HTTP without embedded credentials, query, or fragment"
            )
        self.base = url.rstrip("/")
        if not self.base.endswith("/api/v1"):
            self.base += "/api/v1"
        config = os.environ if credentials is None else credentials
        token, key = config.get("SUB2API_ADMIN_TOKEN"), config.get("SUB2API_ADMIN_KEY")
        if bool(token) == bool(key):
            raise PoolError("supply exactly one of SUB2API_ADMIN_TOKEN (admin JWT) or SUB2API_ADMIN_KEY")
        self.auth = {"Authorization": "Bearer " + token} if token else {"x-api-key": key}
        self.opener = request.build_opener(NoRedirect())

    def call(self, method, path, body=None):
        payload = (
            None
            if body is None
            else json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        )
        headers = {**self.auth, "Accept": "application/json"}
        if payload is not None:
            headers["Content-Type"] = "application/json"
            headers["Idempotency-Key"] = (
                "a6-pool-" + hashlib.sha256(path.encode() + b"\0" + payload).hexdigest()
            )
        req = request.Request(self.base + path, data=payload, method=method, headers=headers)
        try:
            with self.opener.open(req, timeout=45) as res:
                obj = json.load(res)
        except error.HTTPError as err:
            raise PoolError(f"{method} {path.split('?')[0]} returned HTTP {err.code}") from None
        except (OSError, ValueError):
            raise PoolError(
                f"cannot read valid Sub2API response from {method} {path.split('?')[0]}"
            ) from None
        if not isinstance(obj, dict) or obj.get("code") != 0 or "data" not in obj:
            raise PoolError("Sub2API rejected the request or returned an unexpected response")
        return obj["data"]

    def pages(self, path, **query):
        result = []
        count = None
        page = 1
        while True:
            data = self.call("GET", path + "?" + parse.urlencode(dict(query, page=page, page_size=100)))
            if (
                not isinstance(data, dict)
                or not isinstance(data.get("items"), list)
                or type(data.get("total")) is not int
            ):
                raise PoolError("invalid paginated admin response")
            if count is None:
                count = data["total"]
            if count != data["total"] or (not data["items"] and len(result) < count):
                raise PoolError("group inventory changed while listing, retry audit")
            result.extend(data["items"])
            if len(result) >= count:
                if len(result) != count or len({a["id"] for a in result}) != count:
                    raise PoolError("unstable paginated inventory, retry audit")
                return result
            page += 1


def group_state(admin, group_id):
    group = admin.call("GET", f"/admin/groups/{positive_id(group_id, 'group ID')}")
    if group.get("id") != group_id:
        raise PoolError("admin returned the wrong group")
    channels = admin.pages("/admin/channels", status="active")
    members = admin.pages("/admin/accounts", group=group_id)
    return group, members, channels


def audit(admin, plan, group_id):
    group, members, channels = group_state(admin, group_id)
    return inspect_pool(plan, group, members, channels)


def audit_provisioned(admin, plan, group_id, *, slots=None, allow_missing=False):
    group, members, channels = group_state(admin, group_id)
    return inspect_pool(plan, group, members, channels, provisioned_only=True, slots=slots, allow_missing=allow_missing)


def find_account(admin, row, model):
    # The same merchant display name may exist in multiple single-model groups.
    matches = []
    for account in admin.pages("/admin/accounts", platform="openai"):
        marker = (account.get("extra") or {}).get("a6_pool") or {}
        if (isinstance(marker, dict) and marker.get("model") == model
                and all(marker.get(field) == row[field] for field in IDENTITY)):
            matches.append(account)
    if len(matches) > 1:
        raise PoolError(f"duplicate native binding for supplier {row['supplier_id']}")
    if not matches:
        return None
    account = admin.call("GET", f"/admin/accounts/{positive_id(matches[0]['id'], 'account ID')}")
    inspected = inspect_account(account, model, dt.datetime.now(dt.timezone.utc))
    if (inspected["account_id"] != matches[0]["id"] or row.get("account_id", inspected["account_id"]) != inspected["account_id"]
            or any(row[field] != inspected[field] for field in IDENTITY)):
        raise PoolError(f"identity mismatch for supplier {row['supplier_id']}")
    return account


def bind(admin, plan, group_id, bundle=None):
    rows = plan_rows(plan)
    model = plan["model"]
    group, members, channels = group_state(admin, group_id)
    check_group(group, channels, model)
    head = group_commit(channels, group_id, model)
    planned = {row["supplier_id"]: row for row in rows}
    member_ids = set()
    for member in members:
        account = inspect_account(member, model, dt.datetime.now(dt.timezone.utc))
        aid = account["account_id"]
        if aid in member_ids or member.get("group_ids") != [group_id]:
            raise PoolError("duplicate or foreign native group member")
        member_ids.add(aid)
        if "members" in head and aid in head["account_ids"]:
            committed_identity(head, account)
        expected = planned.get(account["supplier_id"])
        matches = expected and all(account[field] == expected[field] for field in IDENTITY) and expected.get("account_id", aid) == aid
        if not matches and not committed_identity(head, account) and not valid_pending(member, account):
            raise PoolError(f"unapproved grouped account for supplier {account['supplier_id']}")
    if not set(head.get("account_ids", ())) <= member_ids:
        raise PoolError("dedicated group lacks a committed native member")
    existing = {row["supplier_id"]: find_account(admin, row, model) for row in rows}
    for account in existing.values():
        if account and account.get("group_ids") and account["group_ids"] != [group_id]:
            raise PoolError(
                f"account {account['id']} already belongs to another group; existing memberships preserved"
            )
    missing = [r for r in rows if existing[r["supplier_id"]] is None]
    if any("account_id" in r for r in missing):
        raise PoolError("explicitly approved native account is missing")
    if missing and bundle is None:
        raise PoolError(
            "some native accounts are missing; import the data file or use install before binding"
        )
    if missing:
        by_supplier = {a["extra"]["a6_pool"]["supplier_id"]: a for a in bundle["accounts"]}
        for row in missing:
            name = account_name(row["supplier_id"], model)
            data = {"type": "sub2api-data", "version": 1, "proxies": [], "accounts": [by_supplier[row["supplier_id"]]]}
            # The optional exported_at is omitted for a stable per-account idempotency payload.
            result = admin.call(
                "POST", "/admin/accounts/data", {"data": data, "skip_default_group_bind": True}
            )
            if (
                result.get("account_created") != 1
                or result.get("account_failed") != 0
                or result.get("errors")
            ):
                raise PoolError(
                    f"native import failed for {name}. Inspect the admin account list before retrying"
                )
    unbound = []
    for row in rows:
        account = find_account(admin, row, model)
        if account is None:
            raise PoolError("imported account was not visible for group binding")
        groups = account.get("group_ids") or []
        if groups == [group_id]:
            continue
        if groups:
            raise PoolError(
                f"account {account['id']} changed groups during bind; existing memberships preserved"
            )
        if head:
            binding = inspect_account(account, model, dt.datetime.now(dt.timezone.utc))
            if not valid_pending(account, binding):
                extra = {PENDING: True, DISPATCH: pending_dispatch(model, row["supplier_id"])}
                result = admin.call("POST", "/admin/accounts/bulk-update", {"account_ids": [account["id"]], "extra": extra})
                checked = find_account(admin, row, model)
                if (result.get("failed") != 0 or result.get("success_ids") != [account["id"]] or checked is None
                        or checked.get("group_ids") or not valid_pending(checked, binding)):
                    raise PoolError("uncommitted native account staging did not read back")
        unbound.append(account["id"])
    if unbound:
        result = admin.call(
            "POST",
            "/admin/accounts/bulk-update",
            {"account_ids": sorted(unbound), "group_ids": [group_id]},
        )
        if result.get("failed") != 0 or set(result.get("success_ids") or []) != set(unbound):
            raise PoolError(
                "native group binding did not succeed for every selected account; repeat after inspection"
            )
    return audit_provisioned(admin, plan, group_id)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    modes = cli.add_subparsers(dest="command", required=True)
    for op in ("group", "render", "install", "bind", "audit"):
        sub = modes.add_parser(op)
        sub.add_argument("--plan", type=Path, required=True)
        sub.add_argument("--out", type=Path, required=True, help="new/replaced private JSON file")
        if op in ("install", "render"):
            sub.add_argument(
                "--keys",
                type=Path,
                help="JSON object of supplier ID strings to A6 keys; otherwise use A6_KEY_<id>",
            )
            sub.add_argument(
                "--concurrency", type=int, default=DEFAULT_CONCURRENCY, help="optional native slots per account (0 for unlimited); omitted by default"
            )
        if op == "render":
            sub.add_argument(
                "--exported-at",
                help="RFC3339 export timestamp; defaults to plan time, SOURCE_DATE_EPOCH or current UTC",
            )
        if op in ("bind", "install", "audit"):
            sub.add_argument("--admin-url", required=True, help="Sub2API origin or origin/api/v1")
            sub.add_argument("--group-id", required=True, type=int)
        if op == "audit":
            sub.add_argument("--provisioned-only", action="store_true",
                             help="only return approved plan identities")
    args = cli.parse_args(argv)
    inputs = [args.plan, getattr(args, "keys", None)]
    if args.out.resolve() in [x.resolve() for x in inputs if x]:
        raise PoolError("output must be separate from plan and secret inputs")
    plan = load_json(args.plan)
    plan_rows(plan)
    if args.command == "group":
        output = group_payload(plan)
    elif args.command == "render":
        output = render(
            plan, read_secrets(plan, args.keys), args.concurrency, export_time(plan, args.exported_at)
        )
    else:
        admin = Admin(args.admin_url)
        if args.command == "audit":
            output = (audit_provisioned if args.provisioned_only else audit)(admin, plan, args.group_id)
        elif args.command == "bind":
            output = bind(admin, plan, args.group_id)
        else:
            bundle = render(plan, read_secrets(plan, args.keys), args.concurrency, "")
            output = bind(admin, plan, args.group_id, bundle)
    atomic_json(args.out, output)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (PoolError, ValueError, OSError, KeyError, OverflowError) as exc:
        print(f"native pool: {exc}", file=sys.stderr)
        sys.exit(1)
