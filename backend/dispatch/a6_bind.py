#!/usr/bin/env python3
"""Bind existing A6 buyer tokens to reviewed marketplace channels. Python 3.9+ on Unix."""

import argparse
import contextlib
import fcntl
import hmac
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from dispatch.dispatch_config import API_ORIGIN as BASE
SEARCH = "/api/marketplace/channels/search"
PINS = "/api/marketplace/pins"
POOLS = "/api/subscriptions"
PIN = "/api/marketplace/pin"
UNPIN = "/api/marketplace/unpin"
PRICE_FIELDS = (
    "input_price_micros",
    "output_price_micros",
    "cache_read_price_micros",
    "cache_write_price_micros",
    "per_request_price_micros",
)
TERMS = ("charge_type", "pricing_currency", "pricing_unit")
IDENTITY_FIELDS = ("token_id", "model_name", "supplier_id", "channel_id", "listing_id")
PIN_FIELDS = (
    "id",
    "created_at",
    "token_id",
    "model_name",
    "channel_id",
    "status",
    "route_effective",
    "ineffective_reason",
    "fallback_to_smart_routing",
    "fallback_effective",
    "auto_accept_enabled",
)


class Blocked(Exception):
    pass


class APIError(Blocked):
    """The server or transport did not return a successful API receipt."""

    def __init__(self, message, http_status=None):
        super().__init__(message)
        self.http_status = http_status
        # Keep only platform-defined diagnostics in durable buyer transaction records.
        tag = re.search(r"\(([a-z][a-z0-9_]{0,75})\)$", message)
        self.code = (
            tag.group(1)
            if tag
            and tag.group(1)
            in {
                "token_batch_invalid",
                "token_batch_item_invalid",
                "token_management_key_conflict",
                "token_limit_reached",
                "token_batch_unconfirmed",
                "token_batch_write_failed",
                "token_script_receipt_unavailable",
                "access_token_rate_limit_reached",
                "marketplace_pin_changed",
                "token_quota_exhausted",
            }
            else None
        )


def positive_id(x):
    return type(x) is int and x > 0


def obj(x, note):
    if not isinstance(x, dict):
        raise Blocked(note)
    return x


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise Blocked("duplicate JSON key")
        result[key] = value
    return result


def read_json(path):
    with Path(path).open(encoding="utf-8") as stream:
        return json.load(stream, object_pairs_hook=unique_keys)


def price(row, nested=False):
    fields = obj(row.get("price_micros") if nested else row, "price fields missing")
    rates = {k: fields.get(k) for k in PRICE_FIELDS}
    if any(type(v) is not int or v < 0 for v in rates.values()):
        raise Blocked("incomplete or invalid price_micros")
    terms = {k: row.get(k) for k in TERMS}
    if any(not isinstance(v, str) or not v for v in terms.values()):
        raise Blocked("billing type, currency or unit missing")
    return {**terms, "price_micros": rates}


def check_cost(actual, approved):
    if any(actual[k] != approved[k] for k in TERMS):
        raise Blocked("charge type, currency or pricing unit changed")
    for key, ceiling in approved["price_micros"].items():
        if actual["price_micros"][key] > ceiling:
            raise Blocked(f"price rose above reviewed value for {key}")


def identity(row):
    return {k: row[k] for k in IDENTITY_FIELDS}


def load_targets(plan, mapping=None):
    if plan.get("feasible") is False:
        raise Blocked("plan is explicitly infeasible")
    model = plan.get("model")
    if (
        not isinstance(model, str)
        or not model
        or model != model.strip()
        or "," in model
        or any(ord(c) < 32 for c in model)
    ):
        raise Blocked("plan.model must be one exact model name")
    if not isinstance(plan.get("accounts"), list) or not plan["accounts"]:
        raise Blocked("plan.accounts must contain the selected suppliers")
    targets = []
    used_tokens, suppliers, channels = set(), set(), set()
    for account in plan["accounts"]:
        obj(account, "plan account must be an object")
        keys = {k: account.get(k) for k in ("supplier_id", "channel_id", "listing_id")}
        if not all(positive_id(n) for n in keys.values()):
            raise Blocked(
                "each account requires positive integer supplier_id, channel_id and listing_id"
            )
        token = mapping.get(str(keys["supplier_id"])) if mapping is not None else None
        if mapping is not None and not positive_id(token):
            raise Blocked(
                f"missing positive existing token_id for supplier {keys['supplier_id']}"
            )
        if (
            (mapping is not None and token in used_tokens)
            or keys["supplier_id"] in suppliers
            or keys["channel_id"] in channels
        ):
            raise Blocked("selected plan repeats a token, supplier or channel")
        used_tokens.add(token)
        suppliers.add(keys["supplier_id"])
        channels.add(keys["channel_id"])
        target = {**keys, "token_id": token, "model_name": model}
        if "price_micros" in account or any(k in account for k in TERMS):
            target["approved_quote"] = price(account, nested=True)
        targets.append(target)
    return targets


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class API:
    def __init__(self, user_id, access_token):
        self.opener = urllib.request.build_opener(NoRedirect())
        self.headers = {
            "Accept": "application/json",
            "Cache-Control": "no-cache",
            "New-Api-User": user_id,
            "Authorization": access_token,
        }

    def call(self, method, path, query=None, body=None, extra_headers=None):
        url = BASE + path + ("?" + urllib.parse.urlencode(query) if query else "")
        data = json.dumps(body).encode() if body is not None else None
        headers = {**self.headers, **(extra_headers or {})}
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=30) as response:
                status = getattr(response, "status", None)
                if status is None and hasattr(response, "getcode"):
                    status = response.getcode()
                raw = response.read()
        except urllib.error.HTTPError as exc:
            try:
                details = json.loads(exc.read())
                code = details.get("code") if isinstance(details, dict) else None
            except (OSError, ValueError, UnicodeError):
                code = None
            tag = (
                code
                if isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,75}", code)
                else "see A6 dashboard"
            )
            raise APIError(f"{method} {path} HTTP {exc.code} ({tag})", exc.code) from None
        except (OSError, TimeoutError, ValueError) as exc:
            raise APIError(
                f"{method} {path} transport failure ({type(exc).__name__})"
            ) from None
        try:
            result = obj(json.loads(raw), "A6 returned an invalid envelope")
        except (ValueError, UnicodeError):
            raise APIError(f"{method} {path} returned a non-JSON response", status) from None
        if result.get("success") is not True:
            code = str(result.get("code", ""))
            safe_code = (
                code
                if re.fullmatch(r"[a-z][a-z0-9_]{0,75}", code)
                else "see A6 dashboard"
            )
            raise APIError(f"{method} {path} rejected ({safe_code})", status)
        return result.get("data")


# A6's merchant pin form accepts up to 1000% per billable dimension.
SPOT_BAND_BPS = 100000


def pin_body(target, *, pay_as_used=False):
    return {k: target[k] for k in ("token_id", "model_name", "channel_id")} | {
        "fallback_to_smart_routing": False,
        "auto_accept": {"enabled": pay_as_used, "unit": "percentage_bps",
                        "limit": SPOT_BAND_BPS if pay_as_used else 0},
    }


def get_pin(api, target):
    rows = api.call(
        "GET", PINS, {"token_id": target["token_id"], "model": target["model_name"]}
    )
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise Blocked("invalid pin list")
    same = [
        r
        for r in rows
        if r.get("token_id") == target["token_id"]
        and r.get("model_name") == target["model_name"]
    ]
    if len(same) > 1:
        raise Blocked("multiple pins for the same token/model")
    return same[0] if same else None


def no_pool(api, target):
    data = obj(
        api.call(
            "GET",
            POOLS,
            {
                "token_id": target["token_id"],
                "model_names": target["model_name"],
                "p": 1,
                "page_size": 100,
            },
        ),
        "invalid route-pool response",
    )
    if data.get("total") != 0 or data.get("items") != []:
        raise Blocked(
            "existing personal route pool for this token/model; review its fallback before migration"
        )


def read_market(api, target):
    query = {k: target[k] for k in ("supplier_id", "channel_id")}
    if target.get("token_id") is not None:
        query["token_id"] = target["token_id"]
    query.update(
        model=target["model_name"],
        exclude_unavailable="true",
        page=1,
        page_size=100,
        sort="id",
    )
    data = obj(api.call("GET", SEARCH, query), "invalid marketplace response")
    items = data.get("items")
    if not isinstance(items, list) or not all(isinstance(r, dict) for r in items):
        raise Blocked("invalid marketplace rows")
    if data.get("total") is not None and data["total"] != len(items):
        raise Blocked("targeted channel search is incomplete")
    same = [
        r
        for r in items
        if r.get("channel_id") == target["channel_id"]
        and r.get("model_name") == target["model_name"]
    ]
    if (
        len(same) != 1
        or same[0].get("supplier_id") != target["supplier_id"]
        or same[0].get("listing_id") != target["listing_id"]
    ):
        raise Blocked(
            "exact available supplier/channel/listing/model tuple missing or ambiguous"
        )
    row = same[0]
    if (
        row.get("supplier_channel_disabled") is True
        or row.get("user_channel_disabled") is True
    ):
        raise Blocked("selected channel is disabled")
    return row


def checked_pin(row, target, reviewed):
    if row.get("channel_id") != target["channel_id"]:
        raise Blocked("different channel already pinned; refusing to replace it")
    if row.get("status") != "active" or row.get("route_effective") is not True:
        raise Blocked(
            f"pin inactive ({row.get('status', 'unknown')}); review price notices or availability"
        )
    if row.get("fallback_to_smart_routing") is not False or (
        "fallback_effective" in row
        and row.get("fallback_effective") is not None
        and row["fallback_effective"] is not False
    ):
        raise Blocked("pin fallback is enabled or its configured value is unreported")
    if (
        row.get("auto_accept_enabled") is not None
        and row["auto_accept_enabled"] is not False
    ):
        raise Blocked("pin has automatic price acceptance enabled")
    if (
        row.get("current_charge_type") is not None
        and row["current_charge_type"] != reviewed["charge_type"]
    ):
        raise Blocked("pin readback charge_type differs from approved quote")
    for key, value in reviewed["price_micros"].items():
        active_price = row.get("current_" + key)
        # In per-token mode the live pins API also echoes the output rate in
        # the inactive per-request slot. The confirmed per-request price and
        # the independent live marketplace quote must both explicitly be zero.
        if (key == "per_request_price_micros" and value == 0
                and reviewed["pricing_unit"] == "per_1m_tokens"
                and reviewed["charge_type"] == row.get("current_charge_type") == "per_token"
                and row.get("confirmed_per_request_price_micros") == 0
                and type(active_price) is int and active_price > 0
                and active_price == row.get("current_output_price_micros")
                and active_price <= reviewed["price_micros"]["output_price_micros"]):
            continue
        if active_price is not None and (
            type(active_price) is not int or not 0 <= active_price <= value
        ):
            raise Blocked(f"pin readback exceeds reviewed value for {key}")
    return {k: row[k] for k in PIN_FIELDS if k in row}


def inspected_row(api, target, caps, *, pay_as_used=False):
    if pay_as_used:
        from dispatch.procurement.spot_a6 import binding_proof
        return binding_proof(api, target)
    token = obj(
        api.call("GET", f"/api/token/{target['token_id']}"), "invalid token metadata"
    )
    if token.get("id") != target["token_id"] or token.get("status") != 1:
        raise Blocked(
            "existing token is missing or not enabled; use an enabled dedicated A6 token"
        )
    if token.get("model_limits_enabled"):
        allowed = {
            part.strip() for part in str(token.get("model_limits", "")).split(",")
        }
        if target["model_name"] not in allowed:
            raise Blocked("token model limit excludes the selected model")
    no_pool(api, target)
    row = read_market(api, target)
    quote = price(row)
    for cap in caps:
        check_cost(quote, cap)
    current = get_pin(api, target)
    pin = checked_pin(current, target, quote) if current is not None else None
    out = {
        **identity(target),
        **quote,
        "pin": pin,
        "state": "ready" if pin else "missing",
    }
    if pin:
        out["verified_at"] = (
            datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        )
    return out


def inspect(api, target, caps):
    try:
        return inspected_row(api, target, caps)
    except Blocked as exc:
        raise Blocked(
            f"supplier {target['supplier_id']}, channel {target['channel_id']}, token {target['token_id']}: {exc}"
        ) from None


class Journal:
    def __init__(self, path):
        self.path = path

    def __enter__(self):
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        self.stream = os.fdopen(fd, "w", encoding="utf-8")
        return self

    def __exit__(self, *_):
        self.stream.close()

    def add(self, event, data):
        self.stream.write(
            json.dumps({"event": event, **data}, ensure_ascii=False) + "\n"
        )
        self.stream.flush()
        os.fsync(self.stream.fileno())


def quote_index(path, targets):
    if path is None:
        return {}
    payload = obj(read_json(path), "review file must be an inspect/check report")
    if payload.get("mode") not in ("inspect", "check") or not isinstance(
        payload.get("bindings"), list
    ):
        raise Blocked(
            "use the JSON report from --inspect or --check as --approved-quotes"
        )
    expected = {tuple(identity(t).values()) for t in targets}
    result = {}
    for row in payload["bindings"]:
        obj(row, "invalid price review row")
        key = tuple(row.get(k) for k in IDENTITY_FIELDS)
        if key not in expected or key in result:
            raise Blocked("quote report identities differ from this plan/map")
        if key in result:
            raise Blocked("duplicate binding in price review")
        result[key] = price(row, nested=True)
    if result.keys() != expected:
        raise Blocked("price review missing selected supplier(s)")
    return result


def forward(api, targets, args, owner):
    reviewed = quote_index(args.approved_quotes, targets)

    def ceilings(target):
        key = tuple(identity(target).values())
        return ([target["approved_quote"]] if "approved_quote" in target else []) + (
            [reviewed[key]] if key in reviewed else []
        )

    if args.apply and any(not ceilings(t) for t in targets):
        raise Blocked("supply reviewed plan prices or --approved-quotes from --inspect")
    rows = [inspect(api, t, ceilings(t)) for t in targets]
    mode = "apply" if args.apply else "check" if args.check else "inspect"
    result = {"mode": mode, "bindings": rows}
    if not args.apply:
        return result, (
            2 if args.check and any(r["state"] != "ready" for r in rows) else 0
        )
    if all(r["state"] == "ready" for r in rows):
        return result, 0
    if args.journal is None:
        raise Blocked("--journal is required for the first write")
    with Journal(args.journal) as log:
        log.add("header", {"version": 1, "user_id": owner})
        for t in targets:
            # Pins lack remote compare-and-set. Refresh local state immediately before every mutation.
            current = inspect(api, t, ceilings(t))
            if current["state"] == "ready":
                continue
            log.add("intent", identity(t))
            api.call("POST", PIN, body=pin_body(t))
            verified = inspect(api, t, ceilings(t))
            if verified["state"] != "ready":
                raise Blocked(
                    "POST succeeded but a strict active pin was not visible on readback"
                )
            log.add("created", {**identity(t), "pin": verified["pin"]})
        # Recheck even pins that were already present at preflight.
        result["bindings"] = [inspect(api, t, ceilings(t)) for t in targets]
        if any(r["state"] != "ready" for r in result["bindings"]):
            raise Blocked("one or more final pins no longer effective")
    return result, 0


def undo_status(api, target, entry):
    no_pool(api, target)
    current = get_pin(api, target)
    if current is None:
        return "already_absent"
    before = obj(entry.get("pin"), "journal lacks recorded pin")
    if (
        not positive_id(before.get("created_at"))
        or current.get("created_at") != before["created_at"]
    ):
        raise Blocked(
            "pin creation time changed or unavailable; manual comparison required"
        )
    if before.get("id") is not None and current.get("id") != before["id"]:
        raise Blocked("pin record ID changed; refusing to unpin")
    for key in (
        "channel_id",
        "fallback_to_smart_routing",
        "auto_accept_enabled",
        "fallback_effective",
    ):
        if current.get(key) != before.get(key):
            raise Blocked("pin configuration changed; refusing to unpin")
    return "would_unpin"


def undo(api, targets, args, owner):
    with Path(args.undo).open(encoding="utf-8") as stream:
        entries = [
            json.loads(line, object_pairs_hook=unique_keys)
            for line in stream
            if line.strip()
        ]
    if not entries or entries[0] != {"event": "header", "version": 1, "user_id": owner}:
        raise Blocked("journal belongs to a different A6 user or format")
    by_key = {tuple(identity(t).values()): t for t in targets}
    confirmed = [e for e in entries[1:] if e.get("event") == "created"]
    for entry in confirmed:
        if tuple(identity(entry).values()) not in by_key:
            raise Blocked("journal identities differ from this plan/map")
    pending = [
        e
        for e in entries[1:]
        if e.get("event") == "intent"
        and not any(identity(c) == identity(e) for c in confirmed)
    ]
    if pending:
        raise Blocked(
            "journal has an unconfirmed POST; inspect current pins and reconcile manually"
        )
    rows = []
    for entry in confirmed:
        t = by_key[tuple(identity(entry).values())]
        rows.append({**identity(t), "state": undo_status(api, t, entry)})
    if args.apply:
        for entry in confirmed:
            t = by_key[tuple(identity(entry).values())]
            if undo_status(api, t, entry) == "would_unpin":
                body = {k: t[k] for k in ("token_id", "model_name", "channel_id")}
                api.call("POST", UNPIN, body=body)
                if get_pin(api, t) is not None:
                    raise Blocked(
                        "unpin readback still has a record; reconcile manually"
                    )
        for row in rows:
            row["state"] = "already_absent"
    return {"mode": "undo" if args.apply else "preview_undo", "bindings": rows}, 0


@contextlib.contextmanager
def attest_writer(path, model):
    """Renew only from fresh successful reads. A failed sweep revokes this model's former evidence."""
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        kept = []
        if path.exists() or path.is_symlink():
            if path.is_symlink():
                raise Blocked("attestation output cannot be a symlink")
            prev = obj(read_json(path), "invalid existing attestation document")
            if prev.get("version") != 1 or not isinstance(prev.get("bindings"), list):
                raise Blocked("existing attestation file has another format")
            for entry in prev["bindings"]:
                if not isinstance(entry, dict) or not isinstance(
                    entry.get("model"), str
                ):
                    raise Blocked("invalid existing attestation row")
                if entry["model"] != model:
                    kept.append(entry)

        def publish(rows):
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=path.parent,
                prefix=".a6-attest-",
                delete=False,
            ) as stream:
                tmp = Path(stream.name)
                try:
                    json.dump(
                        {"version": 1, "bindings": kept + rows},
                        stream,
                        ensure_ascii=False,
                    )
                    stream.write("\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                except BaseException:
                    tmp.unlink(missing_ok=True)
                    raise
            try:
                os.replace(tmp, path)
                os.fsync(fd)
            finally:
                tmp.unlink(missing_ok=True)

        try:
            yield publish
        except BaseException:
            publish([])
            raise
    finally:
        os.close(fd)


def attest(api, plan, report, args):
    native = obj(read_json(args.native_inventory), "invalid native inventory")
    group = native.get("group_id")
    if (
        native.get("version") != 1
        or native.get("model") != plan["model"]
        or native.get("protocol") != plan.get("protocol")
        or not positive_id(group)
    ):
        raise Blocked(
            "native inventory version/model/protocol/group does not match the checked plan"
        )
    stamp = native.get("verified_at")
    if not isinstance(stamp, str):
        raise Blocked("native inventory lacks a UTC verification timestamp")
    verified = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if (
        verified.tzinfo is None
        or not 0
        <= (datetime.now(timezone.utc) - verified).total_seconds()
        <= args.max_native_age
    ):
        raise Blocked(
            "native inventory timestamp is stale or in the future; rerun native audit"
        )
    members = native.get("accounts")
    if not isinstance(members, list):
        raise Blocked("native inventory lacks account rows")
    native_ids = {}
    account_ids = set()
    for row in members:
        obj(row, "invalid native account row")
        sid, aid = row.get("supplier_id"), row.get("account_id")
        if (
            not all(
                positive_id(row.get(k))
                for k in ("supplier_id", "listing_id", "channel_id", "account_id")
            )
            or sid in native_ids
            or aid in account_ids
            or row.get("model") != plan["model"]
            or row.get("alias", plan["model"]) != plan["model"]
        ):
            raise Blocked(
                "native inventory has duplicate or invalid account identities"
            )
        native_ids[sid] = row
        account_ids.add(aid)
    key_stat = args.inference_keys.lstat()
    if (
        not args.inference_keys.is_file()
        or args.inference_keys.is_symlink()
        or key_stat.st_uid != os.geteuid()
        or key_stat.st_mode & 0o077
    ):
        raise Blocked("inference key input must be an owner-only regular file")
    local_keys = obj(read_json(args.inference_keys), "invalid inference key map")
    bindings = report["bindings"]
    for start in range(0, len(bindings), 100):
        chunk = bindings[start : start + 100]
        data = obj(
            api.call(
                "POST",
                "/api/token/batch/keys",
                body={"ids": [r["token_id"] for r in chunk]},
            ),
            "invalid A6 key ownership readback",
        )
        keys = obj(data.get("keys"), "missing A6 owned token key map")
        for row in chunk:
            expected, raw = (
                local_keys.get(str(row["supplier_id"])),
                keys.get(str(row["token_id"])),
            )
            if (
                not isinstance(expected, str)
                or not isinstance(raw, str)
                or not raw
                or "*" in raw
                or not hmac.compare_digest(
                    expected.encode(), ("sk-" + raw.removeprefix("sk-")).encode()
                )
            ):
                raise Blocked(
                    f"supplier {row['supplier_id']}: inference key differs from A6 token ownership readback"
                )
    result = []
    for row in bindings:
        nr = native_ids.get(row["supplier_id"])
        if nr is None or any(
            nr.get(k) != row[k] for k in ("supplier_id", "channel_id", "listing_id")
        ):
            raise Blocked(
                f"supplier {row['supplier_id']}: A6 and native inventory identities differ"
            )
        envelope = {
            "model": row["model_name"],
            **{
                k: row[k]
                for k in ("supplier_id", "channel_id", "listing_id", "token_id")
            },
            "account_id": nr["account_id"],
            "group_id": group,
            "verified_at": row["verified_at"],
        }
        envelope["evidence_ref"] = (
            f"A6 GET /api/marketplace/pins?token_id={row['token_id']}&model={urllib.parse.quote(row['model_name'], safe='')}; channel={row['channel_id']}; A6-owned inference key matched"
        )
        result.append(envelope)
    return result


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("plan", type=Path)
    p.add_argument(
        "--token-map",
        type=Path,
        required=True,
        help="JSON object mapping supplier_id strings to existing A6 token_id integers",
    )
    actions = p.add_mutually_exclusive_group()
    actions.add_argument(
        "--inspect",
        action="store_true",
        help="online GET-only inspection and reusable price quote",
    )
    actions.add_argument(
        "--check",
        action="store_true",
        help="online GET-only verification; exit 2 if a pin is missing",
    )
    actions.add_argument(
        "--apply",
        action="store_true",
        help="apply and verify first-time pins or the specified rollback",
    )
    p.add_argument(
        "--native-inventory",
        type=Path,
        help="fresh native_pool audit for controller pin attestations",
    )
    p.add_argument(
        "--inference-keys",
        type=Path,
        help="private supplier-to-inference-key map used by the native installation",
    )
    p.add_argument(
        "--attest-out",
        type=Path,
        help="refresh controller pin attestations only after a fully verified --check",
    )
    p.add_argument(
        "--max-native-age",
        type=int,
        default=1800,
        help="maximum native inventory age in seconds for attestation",
    )
    p.add_argument(
        "--approved-quotes",
        type=Path,
        help="optional stricter price quote, or required if the plan lacks prices",
    )
    p.add_argument(
        "--journal", type=Path, help="new private JSONL journal for first-time pins"
    )
    p.add_argument(
        "--undo",
        type=Path,
        help="preview rollback of positively confirmed creations from this journal",
    )
    args = p.parse_args(argv)
    try:
        plan = obj(read_json(args.plan), "plan must be a JSON object")
        if args.undo and (
            args.approved_quotes or args.journal or args.inspect or args.check
        ):
            raise Blocked("--undo uses the original plan/map and optional --apply only")
        evidence = any((args.native_inventory, args.inference_keys, args.attest_out))
        if evidence:
            if not (
                args.native_inventory
                and args.inference_keys
                and args.attest_out
                and args.check
                and not args.undo
            ):
                raise Blocked(
                    "controller attestation requires --check, --native-inventory, --inference-keys and --attest-out"
                )
            inputs = [
                args.plan,
                args.token_map,
                args.native_inventory,
                args.inference_keys,
                args.approved_quotes,
            ]
            if any(
                path and path.resolve() == args.attest_out.resolve() for path in inputs
            ):
                raise Blocked(
                    "controller attestation output must differ from every input"
                )
            if args.max_native_age <= 0:
                raise Blocked("max native age must be positive")
        with contextlib.ExitStack() as guards:
            publish = (
                guards.enter_context(attest_writer(args.attest_out, plan["model"]))
                if evidence
                else None
            )
            map_stream = guards.enter_context(args.token_map.open(encoding="utf-8"))
            if (
                args.apply
            ):  # Local apply/undo runs share an advisory lock on the token map.
                fcntl.flock(map_stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            mapping = obj(
                json.load(map_stream, object_pairs_hook=unique_keys),
                "token map must be a JSON object",
            )
            targets = load_targets(plan, mapping)
            if not (args.apply or args.check or args.inspect or args.undo):
                result = {
                    "mode": "plan",
                    "bindings": [
                        {**identity(t), "pin_request": pin_body(t)} for t in targets
                    ],
                }
                code = 0
            else:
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
                result, code = (
                    undo(api, targets, args, owner)
                    if args.undo
                    else forward(api, targets, args, owner)
                )
                if publish is not None:
                    publish(attest(api, plan, result, args) if code == 0 else [])
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return code
    except (Blocked, OSError, ValueError, KeyError, TypeError) as exc:
        note = (
            str(exc)
            if isinstance(exc, (Blocked, OSError, ValueError))
            else "invalid input or A6 response"
        )
        print(f"Binding stopped: {note}", file=sys.stderr)
        if args.apply and args.journal and args.journal.exists():
            print(
                f"Inspect the journal before any retry: {args.journal}", file=sys.stderr
            )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
