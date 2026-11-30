"""Extend the production allocator to the full exact-model market, within procurement limits."""

import math

IDENTITY = ("supplier_id", "channel_id", "listing_id")


def identity(row):
    return tuple(row[k] for k in IDENTITY)


def complete(snap, model, now):
    if (
        not isinstance(snap, dict)
        or snap.get("scope") != "full_public_search"
        or snap.get("model") != model
    ):
        return False
    items = snap.get("items")
    start = snap.get("asof")
    end = snap.get("asof_end")
    if (
        not isinstance(items, list)
        or not items
        or len(items) != snap.get("exact_listings")
        or type(start) is not int
        or type(end) is not int
        or not 0 <= now - start <= 600
        or not start <= end <= now + 3
        or end - start > 120
        or not snap.get("pages")
        or snap.get("public_search_total", 0) < len(items)
    ):
        return False
    total = snap.get("public_search_total")
    if type(total) is not int or snap.get("schema") != 1:
        return False
    pages = snap["pages"]
    if not isinstance(pages, list) or len(pages) != math.ceil(total / 100):
        return False

    def checked(meta, page, size):
        if not isinstance(meta, dict):
            return False
        q = meta.get("effective_query") or {}
        return (
            q.get("model") == model
            and q.get("page") == page
            and q.get("page_size") == size
            and q.get("supplier_id") == 0
            and q.get("channel_id") == 0
            and q.get("route_status") == "all"
            and q.get("exclude_unavailable") is False
            and q.get("include_seed") is True
            and meta.get("total") == total
            and meta.get("count") == min(size, total - (page - 1) * size)
            and type(meta.get("asof")) is int
            and start <= meta["asof"] <= end
        )

    if not checked(snap.get("bulk"), 1, 500) or not all(
        checked(m, i, 100) for i, m in enumerate(pages, 1)
    ):
        return False
    return all(
        isinstance(row, dict)
        and row.get("model_name") == model
        and all(type(row.get(k)) is int and row[k] > 0 for k in IDENTITY)
        for row in items
    ) and len({row["listing_id"] for row in items}) == len(items)


def peaks(plan):
    scores = {r["supplier_id"]: r["share"] for r in plan.get("accounts", [])}
    for scenario in plan.get("failovers", {}).values():
        for sid, v in scenario["weights"].items():
            scores[int(sid)] = max(v, scores.get(int(sid), 0))
    return scores


def costs(plan, *, objective=False):
    if not plan["feasible"]:
        return None

    def value(metrics):
        cash = metrics["usd_per_expected_delivery"]
        return (
            metrics.get("objective_per_expected_delivery", cash) if objective else cash
        )

    main = value(plan["metrics"])
    return main, max([main] + [value(v["metrics"]) for v in plan["failovers"].values()])
