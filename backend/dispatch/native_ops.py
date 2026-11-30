#!/usr/bin/env python3
"""Observe Sub2API request outcomes or explicitly change one managed scheduling switch."""

import argparse
import contextlib
import json
import math
import sys
from collections import Counter, defaultdict
from datetime import timedelta
from urllib.parse import urlencode

from dispatch import native_pool
from dispatch import reconcile as rc
from dispatch.health_feed import recent_attempts


def paged(admin, endpoint, query, max_pages):
    rows = []
    total = None
    size = 100
    for page in range(1, max_pages + 1):
        params = dict(query, page=page, page_size=size)
        data = rc.as_object(
            admin.call("GET", endpoint + "?" + urlencode(params)), "Ops list response"
        )
        count = data.get("total")
        rc.need(
            type(count) is int
            and count >= 0
            and data.get("page") == page
            and data.get("page_size") == size,
            "invalid Ops pagination metadata",
        )
        if total is None:
            total = count
        rc.need(
            total == count,
            "Ops window changed during pagination; retry with ingestion lag",
        )
        batch = data.get("items")
        rc.need(
            isinstance(batch, list)
            and len(batch) == min(size, max(0, total - len(rows))),
            "incomplete Ops page",
        )
        rows.extend(batch)
        if len(rows) == total:
            return rows
    raise ValueError("Ops window exceeds max_pages; use a smaller window")


def managed_toggle(cfg, admin, model, sid, desired, apply, clock=rc.now_utc):
    rc.need(model in cfg.models, "unmanaged model")
    now = clock()
    inventory, _ = rc.inventory_rows(cfg, model, rc.get_inventory(cfg, model), now)
    rc.need(sid in inventory, "unmanaged supplier")
    binding = inventory[sid]
    if desired:
        pins = rc.pin_evidence(cfg, now)
        end, _ = pins.get(rc.pin_key(model, binding), (None, None))
        rc.need(
            end and end > now,
            "enabling this account requires fresh A6 pin verification",
        )
    aid, gid = binding["account_id"], binding["group_id"]
    path = f"/admin/accounts/{aid}"

    def read_flag():
        account = admin.call("GET", path)
        checked = native_pool.inspect_account(account, model, clock())
        rc.need(
            checked["account_id"] == aid and rc.ids(checked) == rc.ids(binding)
            and account.get("group_ids") == [gid]
            and type(account.get("schedulable")) is bool,
            "current native account identity or group changed",
        )
        return account["schedulable"]

    # No batch changes and no overlapping local switch writes. Read back even if the POST times out.
    with rc.writer_lock(cfg.output) if apply else contextlib.nullcontext():
        before = read_flag()
        status = "unchanged"
        if before != desired:
            status = "dry-run"
            if apply:
                try:
                    admin.call("POST", path + "/schedulable", {"schedulable": desired})
                except (OSError, ValueError):
                    if read_flag() != desired:
                        raise
                rc.need(
                    read_flag() == desired,
                    "native switch did not converge; refresh native inventory",
                )
                status = "applied"
        return {
            "status": status,
            "model": model,
            "supplier_id": sid,
            "account_id": aid,
            "field": "schedulable",
            "before": before,
            "desired": desired,
        }


def inspect_requests(cfg, admin, model, start, end, max_pages=400, clock=rc.now_utc,
                     *, exclude_auth_rejections=False):
    rc.need(
        model in cfg.models and timedelta(0) < end - start <= timedelta(days=30),
        "invalid model or Ops time range",
    )
    inventory, _ = rc.inventory_rows(cfg, model, rc.get_inventory(cfg, model), clock())
    by_id = {r["account_id"]: r for r in inventory.values()}
    group = cfg.models[model]["group_id"]
    common = dict(
        platform="openai",
        group_id=group,
        start_time=rc.stamp(start),
        end_time=rc.stamp(end),
    )
    requests = paged(admin, "/admin/ops/requests", dict(common, kind="all"), max_pages)
    provider = paged(
        admin, "/admin/ops/upstream-errors", dict(common, view="all"), max_pages
    )
    provider_ids = set()
    scores = {sid: Counter() for sid in inventory}
    totals = Counter()
    row_seen = set()
    edge_seen = {}
    mapping = defaultdict(set)
    if cfg.telemetry:
        events, _ = recent_attempts(cfg, start)
        for finished, e in events:
            if finished >= end or e.get("model") != model:
                continue
            aid, rid = e.get("account_id"), e.get("request_id")
            account = by_id.get(aid)
            if (
                not account
                or not rid
                or rc.ids(account)
                != (e.get("supplier_id"), e.get("channel_id"), e.get("listing_id"))
            ):
                totals["edge_unmapped"] += 1
                continue
            key = (aid, rid)
            identity = (finished, e.get("outcome"))
            if key in edge_seen:
                rc.need(
                    edge_seen[key] == identity, "conflicting duplicate edge observation"
                )
                totals["edge_duplicate_rows"] += 1
                continue
            edge_seen[key] = identity
            scores[account["supplier_id"]]["edge_attempts"] += 1
            # Billed successes normally use client:<server-generated X-Client-Request-ID>.
            # Final Ops errors normally use our outbound X-Request-ID. Both are scoped to the account.
            refs = {rid, "local:" + rid}
            if e.get("native_client_request_id"):
                refs.update(
                    (
                        e["native_client_request_id"],
                        "client:" + e["native_client_request_id"],
                    )
                )
            if e.get("upstream_request_id"):
                refs.add(e["upstream_request_id"])
            for ref in refs:
                mapping[aid, ref].add(key)

    for row in provider:
        rc.need(
            row["id"] not in provider_ids,
            "duplicate upstream error ID across pages; retry audit",
        )
        provider_ids.add(row["id"])
        rc.need(
            start <= rc.instant(row["created_at"]) <= end,
            "upstream error outside requested window",
        )
        b = by_id.get(row.get("account_id"))
        if (
            not b
            or row.get("group_id") != group
            or not native_pool.usage_model_matches(row.get("requested_model") or row.get("model"), model, b["supplier_id"])
        ):
            totals["upstream_summary_unmapped"] += 1
            continue
        if exclude_auth_rejections and row.get("status_code") in (401, 403):
            totals["upstream_auth_rejections_excluded"] += 1
            continue
        if 200 <= (row.get("status_code") or 0) < 400:
            scores[b["supplier_id"]]["recovered_provider_log_rows"] += 1

    matched = set()
    for row in requests:
        kind = row.get("kind")
        rc.need(
            kind in ("success", "error")
            and start <= rc.instant(row["created_at"]) < end,
            "invalid Ops request row",
        )
        if exclude_auth_rejections and kind == "error" and row.get("status_code") in (401, 403):
            totals["auth_rejections_excluded"] += 1
            continue
        b = by_id.get(row.get("account_id"))
        if (
            not b
            or row.get("group_id") != group
            or not native_pool.usage_model_matches(row.get("model"), model, b["supplier_id"])
        ):
            totals["unmapped_" + kind + "_rows"] += 1
            continue
        sid, aid = b["supplier_id"], b["account_id"]
        rid = row.get("request_id")
        if kind == "error":
            identifier = ("error", rc.positive_id(row.get("error_id"), "Ops error_id"))
        else:
            if not rid:
                totals["uncorrelatable_usage_rows"] += 1
                continue
            identifier = ("success", aid, row.get("api_key_id"), rid)
        if identifier in row_seen:
            totals["native_duplicate_rows"] += 1
            continue
        row_seen.add(identifier)
        metric = scores[sid]
        metric["billed_usage_rows" if kind == "success" else "final_error_rows"] += 1
        if kind == "error" and row["error_id"] in provider_ids:
            metric["provider_final_error_rows"] += 1
        if (
            kind == "success"
            and type(row.get("first_token_ms")) in (int, float)
            and math.isfinite(row["first_token_ms"])
        ):
            metric["native_ttft_samples"] += 1
        candidates = mapping.get((aid, rid), set()) if rid else set()
        if len(candidates) == 1:
            key = next(iter(candidates))
            matched.add(key)
            if kind == "success" and edge_seen[key][1] != "success":
                metric["billed_rows_with_edge_non_success"] += 1
        elif candidates:
            totals["ambiguous_native_join_rows"] += 1
        else:
            metric["native_rows_without_unique_edge_join"] += 1
    for aid, _ in matched:
        scores[by_id[aid]["supplier_id"]]["edge_attempts_with_native_row"] += 1
    metrics = {}
    for sid, counts in scores.items():
        count = counts["edge_attempts"]
        metrics[str(sid)] = {
            **counts,
            "account_id": inventory[sid]["account_id"],
            "edge_join_fraction": counts["edge_attempts_with_native_row"] / count
            if count
            else None,
        }
    return {
        "model": model,
        "group_id": group,
        "start": rc.stamp(start),
        "end": rc.stamp(end),
        "native_request_rows": len(requests),
        "native_provider_summary_rows": len(provider),
        "coverage": dict(totals),
        "suppliers": metrics,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    action = parser.add_subparsers(dest="action", required=True)
    audit = action.add_parser("observe")
    audit.add_argument("--model", required=True)
    audit.add_argument("--minutes", default=60, type=int)
    audit.add_argument("--lag-seconds", default=30, type=int)
    audit.add_argument("--max-pages", default=400, type=int)
    toggle = action.add_parser("schedulable")
    toggle.add_argument("--model", required=True)
    toggle.add_argument("--supplier-id", required=True, type=int)
    toggle.add_argument("--state", choices=("on", "off"), required=True)
    toggle.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        from dispatch.native_pool import Admin

        cfg = rc.Config(args.config)
        admin = Admin(cfg.data["native_admin_url"])
        if args.action == "observe":
            rc.need(
                args.lag_seconds >= 0 and args.minutes > 0 and args.max_pages > 0,
                "invalid observer limits",
            )
            end = rc.now_utc() - timedelta(seconds=args.lag_seconds)
            result = inspect_requests(
                cfg,
                admin,
                args.model,
                end - timedelta(minutes=args.minutes),
                end,
                args.max_pages,
            )
        else:
            result = managed_toggle(
                cfg, admin, args.model, args.supplier_id, args.state == "on", args.apply
            )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (
        ValueError,
        OSError,
        KeyError,
        TypeError,
        ImportError,
        OverflowError,
    ) as exc:
        print(
            json.dumps({"status": "error", "reason": str(exc)}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
