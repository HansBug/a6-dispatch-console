#!/usr/bin/env python3
"""Enrich admitted Responses attempts with exact native usage and A6 consumption evidence."""

import argparse
import json
import os
import time
from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from dispatch.dispatch_config import API_ORIGIN
from urllib.request import HTTPRedirectHandler, Request, build_opener

BINDING = ("plan_version", "model", "supplier_id", "channel_id", "listing_id", "account_id")
NATIVE_FIELDS = ("id", "request_id", "account_id", "upstream_request_id")
KNOWN_MISMATCH = {
    "native_account_mismatch",
    "channel_mismatch",
    "model_mismatch",
    "fallback",
    "route_mode_mismatch",
    "route_evidence_conflict",
    "a6_error_channel_mismatch",
    "a6_error_fallback",
    "a6_error_route_mismatch",
}
PAGE_SIZE = 100


def integer(value, minimum=0):
    return type(value) is int and value >= minimum


def identifier(value):
    return isinstance(value, str) and 0 < len(value) <= 256 and all(32 < ord(c) < 127 for c in value)


def signature(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def decode(raw):
    def fields(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate field in JSON object")
            result[key] = value
        return result

    return json.loads(raw, object_pairs_hook=fields)


def index_rows(rows):
    index = defaultdict(list)
    for row in rows:
        key = row.get("request_id")
        if identifier(key):
            index[key].append(row)
    return lambda key: index.get(key, [])


def distinct(rows, project):
    """Collapse repeated copies of one stable row. Conflicting copies remain ambiguous."""
    seen = set()
    result = []
    for row in rows:
        selected = project(row)
        key = signature(selected) if integer(row.get("id"), 1) else None
        if key is None or key not in seen:
            result.append(selected)
        seen.add(key)
    return result


def consumption(row):
    other = row.get("other")
    if isinstance(other, str):
        try:
            other = decode(other)
        except ValueError:
            other = None
    if not isinstance(other, dict):
        other = {}
    fields = ("id", "model_name", "quota", "prompt_tokens", "completion_tokens")
    item = {field: row.get(field) for field in fields}
    channel = other.get("actual_channel_id")
    fallback = other.get("smart_route_fallback_used")
    item["route_evidence"] = "explicit_flag" if type(fallback) is bool else None
    item["route_issue"] = None
    # Current A6 documents the final routing method and channel as top-level fields.
    route = row.get("route_type")
    if route in ("pin", "smart", "default"):
        top_channel = row.get("channel")
        pool = row.get("smart_route_subscription_id")
        if not integer(channel, 1):
            channel = top_channel
        if (
            integer(top_channel, 1)
            and top_channel != channel
            or other.get("route_type") not in (None, route)
            or route == "pin"
            and integer(pool, 1)
        ):
            item["route_issue"] = "route_evidence_conflict"
        elif route != "pin":
            item["route_issue"] = "route_mode_mismatch"
        elif fallback is None and integer(pool) and pool == 0:
            fallback = False
            item["route_evidence"] = "pin_no_pool"
    item["actual_channel_id"] = channel
    item["fallback_used"] = fallback
    return item


class SourceUnavailable(Exception):
    pass


def incremental_window(fetch, start, end, max_pages, *, token_id):
    """Read actual A6 consumption rows for this token. Cursors, list display IDs and log IDs differ."""
    if not integer(token_id, 1):
        raise ValueError("A6 incremental scope requires a positive token ID")
    params = {"start_timestamp": start, "token_id": token_id, "limit": 1000}
    rows = []
    seen_ids = {}
    cursors = set()
    last_id = 0
    for _ in range(max_pages):
        data = fetch("/api/log/self/incremental", params)
        batch = data.get("items")
        through, delay = data.get("data_through"), data.get("settlement_delay_seconds")
        if not (
            isinstance(batch, list)
            and integer(through)
            and integer(delay)
            and type(data.get("has_more")) is bool
            and type(data.get("pending")) is bool
        ):
            raise SourceUnavailable()
        for row in batch:
            if not isinstance(row, dict):
                raise SourceUnavailable()
            log_id, when = row.get("id"), row.get("created_at")
            if not (
                integer(log_id, 1)
                and integer(when)
                and integer(row.get("type"))
                and row["type"] == 2
                and integer(row.get("token_id"), 1)
                and row["token_id"] == token_id
            ):
                raise SourceUnavailable()
            projected = (row.get("request_id"), when, consumption(row))
            if log_id in seen_ids:
                if seen_ids[log_id] != projected:
                    raise SourceUnavailable()
                continue
            if log_id <= last_id:
                raise SourceUnavailable()
            last_id = log_id
            seen_ids[log_id] = projected
            if start <= when < end:
                rows.append({**row, "_a6_ledger_source": "incremental"})
        if not data["has_more"]:
            return {
                "rows": rows,
                "data_through": through,
                "settlement_delay_seconds": delay,
                "pending": data["pending"],
            }
        cursor = data.get("next_cursor")
        if not isinstance(cursor, str) or not cursor or cursor in cursors:
            raise SourceUnavailable()
        cursors.add(cursor)
        params = {"cursor": cursor, "limit": 1000}
    raise SourceUnavailable()


def lookup(reader, key):
    try:
        return [r for r in reader(key) if r.get("request_id") == key]
    except SourceUnavailable:
        return None


def native_match(event, info, reader):
    client_id = event.get("native_client_request_id")
    if not identifier(client_id):
        return "native_client_id_missing"
    key = "client:" + client_id
    rows = lookup(reader, key)
    if rows is None:
        return "native_read_unavailable"
    records = distinct(rows, lambda r: {k: r.get(k) for k in NATIVE_FIELDS})
    if not records:
        return "native_usage_missing"
    if len(records) != 1:
        return "native_usage_ambiguous"
    native = records[0]
    info["native_account_id"] = native["account_id"] if integer(native["account_id"], 1) else None
    if not integer(event.get("account_id"), 1) or info["native_account_id"] is None:
        return "native_account_unknown"
    if info["native_account_id"] != event["account_id"]:
        return "native_account_mismatch"
    if not identifier(native["upstream_request_id"]):
        return "a6_request_id_missing"
    info["upstream_request_id"] = native["upstream_request_id"]
    return None


def token_mapping(rows):
    mappings = defaultdict(set)
    for row in rows:
        key = tuple(row.get(k) for k in BINDING)
        if not (
            identifier(key[0])
            and identifier(key[1])
            and all(integer(i, 1) for i in key[2:])
            and integer(row.get("token_id"), 1)
        ):
            raise ValueError("archived binding requires a revision, model and positive IDs")
        mappings[key].add(row["token_id"])
    return mappings


def token_match(event, info, bindings):
    key = tuple(event.get(k) for k in BINDING)
    if not (identifier(key[0]) and identifier(key[1]) and all(integer(i, 1) for i in key[2:])):
        return "binding_identity_missing"
    options = set(bindings.get(key, ()))
    token = event.get("token_id")
    if token is not None:
        if not integer(token, 1):
            return "token_binding_invalid"
        options.add(token)
    if not options:
        return "token_binding_missing"
    if len(options) != 1:
        return "token_binding_conflict"
    info["token_id"] = options.pop()
    return None


def a6_match(event, info, reader, per_usd):
    rows = lookup(reader, info["upstream_request_id"])
    if rows is None:
        return "a6_read_unavailable"
    if not rows:
        return "a6_log_missing"
    same = [r for r in rows if integer(r.get("token_id"), 1) and r["token_id"] == info["token_id"]]
    if not same:
        info["observed_other_token_ids"] = sorted(
            {r["token_id"] for r in rows if integer(r.get("token_id"), 1)}
        )
        return "a6_token_unmatched"
    charges = [r for r in same if integer(r.get("type")) and r["type"] == 2]
    if not charges:
        errors = [consumption(r) for r in same if integer(r.get("type")) and r["type"] == 5]
        if not errors:
            return "a6_consumption_missing"
        channels = {r["actual_channel_id"] for r in errors if integer(r["actual_channel_id"], 1)}
        info["observed_error_channel_ids"] = sorted(channels)
        if any(r["fallback_used"] is True for r in errors):
            info["fallback_used"] = True
            return "a6_error_fallback"
        if channels - {event["channel_id"]}:
            return "a6_error_channel_mismatch"
        if any(r["route_issue"] for r in errors):
            return "a6_error_route_mismatch"
        return "a6_error_only"
    details = [r for r in charges if r.get("_a6_ledger_source") != "request_summary"]
    consumed = distinct(details or charges, consumption)
    if len(consumed) != 1:
        return "a6_ambiguous"
    row = consumed[0]
    if details:
        info["settlement"] = (
            "incremental"
            if all(r.get("_a6_ledger_source") == "incremental" for r in details)
            else "exported_detail"
        )
        for raw, out in (
            ("quota", "quota_units"),
            ("prompt_tokens", "prompt_tokens"),
            ("completion_tokens", "completion_tokens"),
        ):
            if integer(row[raw]):
                info[out] = row[raw]
    else:
        info["settlement"] = "representative_only"
    if per_usd is not None and "quota_units" in info:
        info["cost_usd"] = format(Decimal(info["quota_units"]) / per_usd, "f")
    channel = row["actual_channel_id"]
    info["actual_channel_id"] = channel if integer(channel, 1) else None
    fallback = row["fallback_used"]
    info["fallback_used"] = fallback if type(fallback) is bool else None
    if row["route_evidence"]:
        info["route_evidence"] = row["route_evidence"]
    if info["fallback_used"] is True:
        return "fallback"
    if row["route_issue"]:
        return row["route_issue"]
    if integer(channel, 1) and channel != event.get("channel_id"):
        return "channel_mismatch"
    if row["model_name"] and row["model_name"] != event.get("model"):
        return "model_mismatch"
    if not details:
        return "a6_settlement_unconfirmed"
    if info["actual_channel_id"] is None:
        return "channel_unknown"
    if info["fallback_used"] is None:
        return "fallback_unknown"
    return "verified"


def enrich(events, native_reader, a6_reader, bindings=(), per_usd=None):
    if per_usd is not None and (not per_usd.is_finite() or per_usd <= 0):
        raise ValueError("quota units per USD must be positive and finite")
    mappings = token_mapping(bindings)
    envelopes = []
    edge_ids = defaultdict(set)
    native_owners = defaultdict(set)
    for event in events:
        raw = {k: v for k, v in event.items() if k != "billing_join"}
        edge_id = raw.get("request_id")
        envelopes.append(raw)
        if not identifier(edge_id):
            continue
        edge_ids[edge_id].add(signature(raw))
        native_id = raw.get("native_client_request_id")
        if identifier(native_id):
            native_owners[native_id].add(edge_id)

    seen = set()
    a6_owners = Counter()
    for event in envelopes:
        edge_id = event.get("request_id")
        known_id = identifier(edge_id)
        info = {"count_attempt": not known_id or edge_id not in seen}
        if not known_id:
            status = "edge_id_missing"
        elif edge_id in seen:
            status = "duplicate_edge"
        elif len(edge_ids[edge_id]) != 1:
            status = "edge_id_conflict"
        elif (
            identifier(event.get("native_client_request_id"))
            and len(native_owners[event["native_client_request_id"]]) > 1
        ):
            status = "native_request_reused"
        else:
            status = native_match(event, info, native_reader) or token_match(event, info, mappings)
        if known_id:
            seen.add(edge_id)
        if status is None:
            a6_owners[(info["upstream_request_id"], info["token_id"])] += 1
        info["status"] = status
        event["billing_join"] = info

    for event in envelopes:
        info = event["billing_join"]
        if info["status"] is None:
            key = (info["upstream_request_id"], info["token_id"])
            info["status"] = (
                "a6_request_reused" if a6_owners[key] > 1 else a6_match(event, info, a6_reader, per_usd)
            )
        info["mismatch"] = info["status"] in KNOWN_MISMATCH
    return envelopes


def documents(path):
    raw = Path(path).read_text(encoding="utf-8")
    if not raw.strip():
        return []
    try:
        return [decode(raw)]
    except json.JSONDecodeError:
        return [decode(line) for line in raw.splitlines() if line.strip()]


def rows_from(value, source):
    detail = source == "charges"
    if isinstance(value, dict) and ("data" in value or source == "bindings" and "bindings" in value):
        if ("code" in value and value["code"] != 0) or (
            "success" in value and value["success"] is not True
        ):
            raise ValueError("export contains an unsuccessful API response")
        value = value["bindings"] if source == "bindings" else value["data"]
    if isinstance(value, dict) and "items" in value:
        if source == "charges" and "total" in value:
            raise ValueError("a grouped A6 request summary cannot serve as per-charge detail")
        if source == "a6" and "next_cursor" in value and type(value.get("has_more")) is bool:
            detail = True
        value = value["items"]
    if isinstance(value, dict):
        if "request_id" not in value and source not in ("edge", "bindings"):
            raise ValueError("expected a row or an items envelope")
        value = [value]
    if not isinstance(value, list) or not all(isinstance(r, dict) for r in value):
        raise ValueError("expected an array or JSONL of objects")
    if source in ("a6", "charges"):
        if detail and any(
            not integer(r.get("id"), 1) or not integer(r.get("type")) or r["type"] != 2 for r in value
        ):
            raise ValueError("incremental export requires positive log IDs and type 2 consumption rows")
        tag = "incremental" if detail else "request_summary"
        return [{**r, "_a6_ledger_source": tag} for r in value]
    return value


def load_rows(paths, source):
    return [r for path in paths for doc in documents(path) for r in rows_from(doc, source)]


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def live_windows(edges, bindings, now):
    mappings = token_mapping(bindings)
    windows = {}
    for edge in edges:
        info = {}
        if token_match(edge, info, mappings):
            continue
        try:
            # Python 3.10 accepts an explicit UTC offset in ISO dates.
            raw = str(edge.get("ts", ""))
            stamp = datetime.fromisoformat(raw[:-1] + "+00:00" if raw.endswith("Z") else raw)
            if stamp.tzinfo is None:
                continue
            ts = int(stamp.timestamp())
        except (ValueError, OSError, OverflowError):
            continue
        if not now - 15 * 86400 + 300 <= ts <= now:
            continue
        token = info["token_id"]
        start, end = windows.get(token, (ts, ts))
        windows[token] = min(start, ts - 300), max(end, min(now + 1, ts + 86400))
    return windows


def online(source, base, *, windows=None):
    is_a6 = source == "a6"
    if is_a6:
        user, token = os.getenv("A6_USER_ID", ""), os.getenv("A6_SYSTEM_ACCESS_TOKEN", "")
        if not user.isdecimal() or int(user) <= 0 or not token:
            raise ValueError("require A6_USER_ID and A6_SYSTEM_ACCESS_TOKEN")
        headers = {"New-Api-User": user, "Authorization": token}
        origin, endpoint = API_ORIGIN, "/api/log/self"
    else:
        url = urlsplit(base)
        local_http = url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1", "::1")
        if (
            not url.hostname
            or not (url.scheme == "https" or local_http)
            or url.username is not None
            or url.password is not None
            or url.query
            or url.fragment
            or url.path.rstrip("/") not in ("", "/api/v1")
        ):
            raise ValueError("invalid Sub2API HTTPS origin (or loopback HTTP)")
        key, token = os.getenv("SUB2API_ADMIN_KEY"), os.getenv("SUB2API_ADMIN_TOKEN")
        if bool(key) == bool(token):
            raise ValueError("require exactly one of SUB2API_ADMIN_KEY and SUB2API_ADMIN_TOKEN")
        headers = {"x-api-key": key} if key else {"Authorization": "Bearer " + token}
        origin, endpoint = f"{url.scheme}://{url.netloc}", "/api/v1/admin/usage"
    opener = build_opener(NoRedirect())
    blocked = False
    charges = None

    def fetch(path, query):
        nonlocal blocked
        req = Request(
            origin + path + "?" + urlencode(query),
            headers={**headers, "Accept": "application/json"},
            method="GET",
        )
        try:
            with opener.open(req, timeout=12) as response:
                body = response.read(4 * 1024 * 1024 + 1)
            if len(body) > 4 * 1024 * 1024:
                raise ValueError()
            envelope = decode(body)
            if envelope.get("success") is not True if is_a6 else envelope.get("code") != 0:
                raise ValueError()
            data = envelope["data"]
            if not isinstance(data, dict):
                raise TypeError("invalid data envelope")
            return data
        except HTTPError as exc:
            blocked = exc.code in (401, 403, 429) or exc.code >= 500
            raise SourceUnavailable() from None
        except (URLError, OSError, TimeoutError, ValueError, KeyError, TypeError, AttributeError):
            blocked = True
            raise SourceUnavailable() from None

    def read(key):
        nonlocal blocked, charges
        if blocked:
            raise SourceUnavailable()
        if is_a6 and windows:
            if charges is None:
                details = []
                try:
                    for token_id, (start, end) in windows.items():
                        detail = incremental_window(fetch, start, end, 20, token_id=token_id)
                        details.extend(detail["rows"])
                except SourceUnavailable:
                    blocked = True
                    raise
                charges = index_rows(details)
            if found := charges(key):
                return found
        rows, total = [], None
        for page in range(1, 21):
            query = {"request_id": key, "page_size": PAGE_SIZE, ("p" if is_a6 else "page"): page}
            if not is_a6:
                query["exact_total"] = "true"
            data = fetch(endpoint, query)
            batch, count = data.get("items"), data.get("total")
            if (
                data.get("total_capped") is True
                or not isinstance(batch, list)
                or not all(isinstance(r, dict) for r in batch)
                or not integer(count)
                or total not in (None, count)
            ):
                raise SourceUnavailable()
            total = count
            rows.extend(batch)
            if len(rows) == total:
                # If a moving page repeated an ID we cannot establish full coverage.
                ids = [r["id"] for r in rows if integer(r.get("id"), 1)]
                if len(set(ids)) < len(ids):
                    raise SourceUnavailable()
                return [{**r, "_a6_ledger_source": "request_summary"} for r in rows] if is_a6 else rows
            if not batch or len(rows) > total:
                break
        raise SourceUnavailable()

    return read


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--edge",
        required=True,
        action="append",
        help="ingress attempts JSONL, repeat for multiple files",
    )
    native = parser.add_mutually_exclusive_group(required=True)
    native.add_argument("--sub2-usage", action="append", help="native usage export (repeatable)")
    native.add_argument("--sub2-url", help="query an authorized Sub2API origin with read-only GET")
    parser.add_argument(
        "--a6-log", action="append", default=[], help="A6 grouped logs or incremental envelopes"
    )
    parser.add_argument(
        "--a6-charges", action="append", default=[], help="actual A6 incremental rows or pages"
    )
    parser.add_argument(
        "--a6-live", action="store_true", help="read token-scoped A6 consumption and request summaries"
    )
    parser.add_argument(
        "--bindings", action="append", default=[], help="optional immutable per-revision token bindings"
    )
    parser.add_argument(
        "--quota-per-usd", help="explicit verified quota units per US dollar for this window"
    )
    args = parser.parse_args(argv)
    if bool(args.a6_live) == bool(args.a6_charges or args.a6_log):
        parser.error("choose --a6-live or an A6 export")
    try:
        edges = load_rows(args.edge, "edge")
        bindings = load_rows(args.bindings, "bindings")
        native_read = (
            index_rows(load_rows(args.sub2_usage, "native"))
            if args.sub2_usage
            else online("native", args.sub2_url)
        )
        a6_read = (
            online("a6", None, windows=live_windows(edges, bindings, int(time.time())))
            if args.a6_live
            else index_rows(load_rows(args.a6_log, "a6") + load_rows(args.a6_charges, "charges"))
        )
        per_usd = Decimal(args.quota_per_usd) if args.quota_per_usd is not None else None
        output = enrich(edges, native_read, a6_read, bindings, per_usd)
        for row in output:
            print(signature(row))
    except (OSError, ValueError, InvalidOperation) as exc:
        parser.exit(2, f"billing_join: {exc}\n")


if __name__ == "__main__":
    main()
