"""Collect independent native usage/Ops and A6 buyer ledgers, keeping private DTOs in memory."""

import hashlib
import math
from collections import Counter, defaultdict
from decimal import Decimal

from dispatch import billing_join as bj
from dispatch import native_ops
from dispatch import reconcile as rc
from dispatch.a6_bind import PRICE_FIELDS
from dispatch.native_pool import usage_model_matches

EDGE_FIELDS = (
    "source",
    "policy_channel_id",
    "ts",
    "request_id",
    "native_client_request_id",
    "upstream_request_id",
    "model",
    "plan_version",
    "supplier_id",
    "channel_id",
    "listing_id",
    "account_id",
    "token_id",
    "route_kind",
    "stream",
    "terminal",
    "upstream_attempted",
    "http_status",
    "outcome",
    "ttft_ms",
    "duration_ms",
    "input_tokens",
    "output_tokens",
    "cached_input_tokens",
    "cache_creation_input_tokens",
    "price_micros",
    "fault_scope",
)


def reference(value):
    return hashlib.sha256(value.encode()).hexdigest() if bj.identifier(value) else None


def edge_refs(event):
    rid = event.get("request_id")
    client = event.get("native_client_request_id")
    refs = {rid, "local:" + rid} if bj.identifier(rid) else set()
    if bj.identifier(client):
        refs.update((client, "client:" + client))
    if bj.identifier(event.get("upstream_request_id")):
        refs.add(event["upstream_request_id"])
    return refs


def auth_event(event):
    return event.get("http_status") in (401, 403) or event.get("fault_scope") in (
        "operator",
        "customer",
        "ingress",
        "site_egress",
        "platform_outage",
    )


def bound_token(account, inventory, token_map):
    # Legacy procurement enrolled one binding per merchant. Current scopes can retain a retired listing
    # beside that supplier's replacement. Each native account has its own dedicated buyer token.
    key = account["account_id"] if inventory.get("tokens_by_account") else account["supplier_id"]
    return token_map.get(str(key))


def clean_edge(rows, inventory, token_map):
    """Use the enrolled binding for native events and count cutover mirrors once."""
    accounts = {r["account_id"]: r for r in inventory["accounts"]}
    native_refs = {}
    events = []
    for row in rows:
        event = {k: row[k] for k in EDGE_FIELDS if k in row}
        event.setdefault("source", "legacy_edge")
        if event["source"] == "sub2_native":
            aid = rc.positive_id(row.get("account_id"), "native dispatch account")
            account = accounts.get(aid)
            rc.need(
                rc.positive_id(row.get("group_id"), "native dispatch group") == inventory["group_id"]
                and (inventory.get("policy_channel_id") is None or
                     rc.positive_id(row.get("policy_channel_id"), "native policy Channel") == inventory["policy_channel_id"])
                and account and rc.ids(account) == rc.ids(row) and row.get("model") == inventory["model"],
                "native dispatch differs from enrolled binding",
            )
            token = bound_token(account, inventory, token_map)
            if token is not None or not inventory.get("allow_unknown_tokens"):
                rc.positive_id(token, "enrolled token record")
            rc.need("token_id" not in row or type(row["token_id"]) is int and row["token_id"] == token,
                    "native dispatch token conflicts with enrollment")
            event["token_id"] = token
            rid = row.get("request_id")
            rc.need(bj.identifier(rid) and rid == row.get("native_client_request_id"),
                    "missing native dispatch identity")
            native_refs[rid] = event
        events.append(event)
    result, seen = [], {}
    for event in events:
        rid = event.get("request_id")
        if event["source"] == "legacy_edge":
            mirror = native_refs.get(event.get("native_client_request_id")) or native_refs.get(rid)
            if mirror is not None:
                rc.need(all(mirror.get(k) == event.get(k) for k in (*rc.ID_FIELDS, "account_id", "model")),
                        "conflicting dispatch identities")
                continue
        if bj.identifier(rid) and rid in seen:
            rc.need(event == seen[rid], "conflicting duplicate dispatch attempt")
            continue
        if bj.identifier(rid):
            seen[rid] = event
        if not auth_event(event):
            if event.get("upstream_attempted") is False:
                event = dict(event, fault_scope="ingress")
            result.append(event)
    return result


def apply_native_quotes(events, policy, previous):
    """Attach only the price schedule authenticated by the revision on the native decision."""
    quotes = {}
    models = policy.get("models")
    if isinstance(models, dict) and policy.get("version") == 1 and policy.get("revision") == rc.revision(models):
        for model, plan in models.items():
            for row in plan.get("accounts") or []:
                identity = (policy["revision"], model, *rc.ids(row), row["account_id"])
                quotes[identity] = row.get("price_micros")
    for event in events:
        if event.get("source") != "sub2_native":
            continue
        event.pop("price_micros", None)
        identity = tuple(event.get(k) for k in bj.BINDING)
        quote = quotes.get(identity)
        prior = previous.get(event.get("request_id"))
        if quote is None and prior and prior.get("token_id") == event.get("token_id") and all(
                prior.get(k) == event.get(k) for k in bj.BINDING):
            quote = prior.get("price_micros")
        if isinstance(quote, dict) and all(bj.integer(quote.get(k)) for k in PRICE_FIELDS):
            event["price_micros"] = {k: quote[k] for k in PRICE_FIELDS}


def usage_rows(admin, group, start, end, max_pages):
    rows = native_ops.paged(
        admin,
        "/admin/usage",
        {
            "group_id": group,
            "timezone": "UTC",
            "start_date": start.date().isoformat(),
            "end_date": end.date().isoformat(),
            "exact_total": "true",
        },
        max_pages,
    )
    if len({rc.positive_id(row.get("id"), "native usage id") for row in rows}) != len(
        rows
    ):
        raise ValueError("native usage pages changed")
    return [
        r
        for r in rows
        if r.get("group_id") == group and start <= rc.instant(r["created_at"]) < end
    ]


def provider_rows(api, model, start, end, max_pages, kind=0):
    """A6 presents one representative row per request in the paginated display feed."""
    lower, upper = int(start.timestamp()), math.ceil(end.timestamp())
    seen, rows, total = set(), [], None
    for page in range(1, max_pages + 1):
        data = api.call(
            "GET",
            "/api/log/self",
            {
                "p": page,
                "page_size": 100,
                "type": kind,
                "model_name": model,
                "start_timestamp": lower,
                "end_timestamp": upper - 1,
            },
        )
        count = data.get("total")
        batch = data.get("items")
        if (
            data.get("total_capped") is True
            or not bj.integer(count)
            or total not in (None, count)
            or not isinstance(batch, list)
            or len(batch) != min(100, count - len(seen))
        ):
            raise ValueError("provider ledger pagination incomplete")
        total = count
        for row in batch:
            i = rc.positive_id(row.get("id"), "provider log id")
            if i in seen:
                raise ValueError("provider pages changed")
            seen.add(i)
            ts = row.get("created_at")
            if not bj.integer(ts):
                raise ValueError("invalid provider log timestamp")
            if lower <= ts < upper:
                rows.append({**row, "_a6_ledger_source": "request_summary"})
        if len(seen) == total:
            return rows
    raise ValueError("provider ledger exceeds configured page bound")


def provider_ledger(api, model, start, end, max_pages, token_ids):
    """Token-scoped detail includes wrong-model costs. The grouped feed supplies only diagnostics."""
    rows, watermarks, delays = [], [], []
    pending = False
    for token_id in sorted(set(token_ids)):
        collection = bj.incremental_window(
            lambda path, params: api.call("GET", path, params),
            int(start.timestamp()),
            math.ceil(end.timestamp()),
            max_pages,
            token_id=token_id,
        )
        rows.extend(collection["rows"])
        watermarks.append(collection["data_through"])
        delays.append(collection["settlement_delay_seconds"])
        pending |= collection["pending"]
    errors = provider_rows(api, model, start, end, max_pages, kind=5)
    rows.extend(row for row in errors if row.get("type") == 5)
    return {
        "rows": rows,
        "data_through": min(watermarks, default=None),
        "settlement_delay_seconds": max(delays, default=None),
        "pending": pending,
    }


def provider_exact(api, key, max_pages):
    rows = []
    total = None
    for page in range(1, max_pages + 1):
        data = api.call(
            "GET", "/api/log/self", {"p": page, "page_size": 100, "request_id": key}
        )
        batch, count = data.get("items"), data.get("total")
        if (
            data.get("total_capped") is True
            or not bj.integer(count)
            or total not in (None, count)
            or not isinstance(batch, list)
            or len(batch) != min(100, count - len(rows))
        ):
            raise bj.SourceUnavailable()
        total = count
        rows.extend(batch)
        if len(rows) == count:
            if (
                len({rc.positive_id(r.get("id"), "provider log id") for r in rows})
                != count
            ):
                raise bj.SourceUnavailable()
            return [
                {**r, "_a6_ledger_source": "request_summary"}
                for r in rows
                if r.get("request_id") == key
            ]
    raise bj.SourceUnavailable()


def unavailable(_):
    raise bj.SourceUnavailable()


def join_window(
    edges, usage, bills, inventory, token_map, per_usd=None, exact_misses=None
):
    model, gid = inventory["model"], inventory["group_id"]
    by_account = {r["account_id"]: r for r in inventory["accounts"]}
    by_token = {
        token: r for r in by_account.values() if (token := bound_token(r, inventory, token_map)) is not None
    }
    events = clean_edge(edges, inventory, token_map)
    native = [r for r in (usage or []) if r.get("group_id") == gid]
    native_reader = bj.index_rows(native) if usage is not None else unavailable
    cached_bills = bj.index_rows(bills or [])

    def a6_reader(rid):
        if bills is None:
            return unavailable(rid)
        found = cached_bills(rid)
        return found if found or exact_misses is None else exact_misses(rid)

    joined = bj.enrich(events, native_reader, a6_reader, per_usd=per_usd)
    by_request = defaultdict(set)
    for event in events:
        for ref in edge_refs(event):
            by_request[(event.get("account_id"), ref)].add(event.get("request_id"))
    native_counts, provider_counts, conflicts = Counter(), Counter(), set()
    receipts = []
    known_a6 = set()
    for r in native:
        key = r.get("upstream_request_id"), r.get("account_id")
        if bj.identifier(key[0]):
            known_a6.add(key)
    a6_owners = Counter(
        (
            r.get("upstream_request_id"),
            bound_token(by_account[r["account_id"]], inventory, token_map),
        )
        for r in native
        if r.get("account_id") in by_account
        and bj.identifier(r.get("upstream_request_id"))
    )
    costs = defaultdict(Decimal)
    for row in native:
        account = by_account.get(row.get("account_id"))
        if not account or not usage_model_matches(row.get("model"), model, account["supplier_id"]):
            native_counts["native_unmanaged_rows"] += 1
            continue
        sid = account["supplier_id"]
        upstream = row.get("upstream_request_id")
        token = bound_token(account, inventory, token_map)
        refs = by_request[(account["account_id"], row.get("request_id"))]
        if len(refs) != 1:
            native_counts[
                "native_without_edge" if not refs else "native_ambiguous_edge"
            ] += 1
        info = {"token_id": token, "upstream_request_id": upstream}
        if row.get("upstream_model") and row["upstream_model"] != model:
            status = "model_mismatch"
        elif not bj.integer(token, 1):
            status = "token_binding_missing"
        elif not bj.identifier(upstream):
            status = "a6_request_id_missing"
        elif a6_owners[(upstream, token)] > 1:
            status = "a6_request_reused"
        else:
            status = bj.a6_match(
                {"channel_id": account["channel_id"], "model": model},
                info,
                a6_reader,
                per_usd,
            )
        if status in bj.KNOWN_MISMATCH:
            conflicts.add(sid)
        amount = row.get("actual_cost")
        if type(amount) in (int, float) and math.isfinite(amount) and amount >= 0:
            costs[str(sid)] += Decimal(str(amount))
        receipts.append(
            {
                "native_id": row.get("id"),
                "model": model,
                "group_id": gid,
                "native_request_sha256": reference(row.get("request_id")),
                "a6_request_sha256": reference(upstream),
                "created_at": row.get("created_at"),
                "supplier_id": sid,
                "channel_id": account["channel_id"],
                "listing_id": account["listing_id"],
                "account_id": account["account_id"],
                "token_id": token,
                "edge_request_sha256": reference(next(iter(refs)))
                if len(refs) == 1
                else None,
                "status": status,
                **{
                    k: info[k]
                    for k in (
                        "actual_channel_id",
                        "fallback_used",
                        "route_evidence",
                        "settlement",
                        "quota_units",
                        "cost_usd",
                    )
                    if k in info
                },
            }
        )
    for event in joined:
        info = event["billing_join"]
        if info["mismatch"] and event.get("account_id") in by_account:
            account = by_account[event["account_id"]]
            if rc.ids(account) == tuple(event.get(k) for k in rc.ID_FIELDS):
                conflicts.add(account["supplier_id"])
    for bill in bills or []:
        if not bj.integer(bill.get("token_id"), 1):
            provider_counts["provider_unknown_token_rows"] += 1
        account = by_token.get(bill.get("token_id"))
        if not account:
            continue
        provider_counts["provider_scoped_rows"] += 1
        if bill.get("type") == 2:
            provider_counts["provider_consumption_rows"] += 1
            if bj.integer(bill.get("quota")):
                provider_counts["provider_quota_units"] += bill["quota"]
            if (bill.get("request_id"), account["account_id"]) not in known_a6:
                provider_counts["provider_consumption_without_native"] += 1
    report = {
        "model": model,
        "group_id": gid,
        "policy_channel_id": inventory.get("policy_channel_id"),
        "native_usage_rows": len(native) if usage is not None else None,
        "provider_consumption_rows": provider_counts["provider_consumption_rows"]
        if bills is not None
        else None,
        "provider_quota_units": provider_counts["provider_quota_units"]
        if bills is not None
        else None,
        "provider_scoped_rows": provider_counts["provider_scoped_rows"]
        if bills is not None
        else None,
        "provider_unknown_token_rows": provider_counts["provider_unknown_token_rows"]
        if bills is not None
        else None,
        "provider_consumption_without_native": provider_counts[
            "provider_consumption_without_native"
        ]
        if bills is not None and usage is not None
        else None,
        "native_without_edge": native_counts["native_without_edge"]
        if usage is not None
        else None,
        "native_ambiguous_edge": native_counts["native_ambiguous_edge"]
        if usage is not None
        else None,
        "native_unmanaged_rows": native_counts["native_unmanaged_rows"]
        if usage is not None
        else None,
        "native_customer_actual_cost_by_supplier": {
            k: format(v, "f") for k, v in costs.items()
        },
        "auth_rejections_excluded": sum(auth_event(e) for e in edges),
        "attempt_sources": dict(Counter(e["source"] for e in events)),
        "edge_attempts": len(joined),
        "edge_join_status": dict(Counter(e["billing_join"]["status"] for e in joined)),
        "native_receipt_status": dict(Counter(r["status"] for r in receipts)),
        "billing_conflict_suppliers": sorted(conflicts),
        "idle": (
            not events
            and usage == []
            and bills is not None
            and not provider_counts["provider_scoped_rows"]
            and not provider_counts["provider_unknown_token_rows"]
        ),
    }
    return {"events": joined, "ledger": receipts, "report": report}


def provider_failures(requests, provider, edges, inventory, token_map):
    """Only a distinct final Ops error with independent provider classification can trip health."""
    accounts = {r["account_id"]: r for r in inventory["accounts"]}
    gid, model = inventory["group_id"], inventory["model"]
    upstream = {r["id"]: r for r in provider if r.get("group_id") == gid}
    observed = {(e.get("account_id"), ref) for e in edges for ref in edge_refs(e)}
    output = {}
    for row in requests:
        aid = row.get("account_id")
        account = accounts.get(aid)
        entity = upstream.get(row.get("error_id"))
        code = row.get("status_code")
        if (
            row.get("kind") != "error"
            or row.get("group_id") != gid
            or not account
            or not entity
            or entity.get("account_id") != aid
            or not usage_model_matches(row.get("model"), model, account["supplier_id"])
            or not (code in (408, 429) or type(code) is int and 500 <= code <= 599)
            or (aid, row.get("request_id")) in observed
        ):
            continue
        rid = "ops-final-" + str(rc.positive_id(row["error_id"], "native error id"))
        output[rid] = {
            **{k: account[k] for k in (*rc.ID_FIELDS, "account_id")},
            "model": model,
            "token_id": bound_token(account, inventory, token_map),
            "ts": rc.stamp(rc.instant(row["created_at"])),
            "request_id": rid,
            "outcome": "upstream_error",
            "http_status": code,
            "duration_ms": 0,
            "fault_scope": "provider",
            "source": "sub2api_ops",
            "native_ref_sha256": reference(row.get("request_id")),
        }
    return list(output.values())


def native_error_window(admin, inventory, start, end, max_pages):
    props = {
        "group_id": inventory["group_id"],
        "platform": "anthropic" if inventory.get("protocol") == "messages" else "openai",
        "start_time": rc.stamp(start),
        "end_time": rc.stamp(end),
    }
    requests = native_ops.paged(
        admin, "/admin/ops/requests", dict(props, kind="error"), max_pages
    )
    provider = native_ops.paged(
        admin, "/admin/ops/upstream-errors", dict(props, view="all"), max_pages
    )
    return (
        [r for r in requests if start <= rc.instant(r["created_at"]) < end],
        [r for r in provider if start <= rc.instant(r["created_at"]) <= end],
    )
