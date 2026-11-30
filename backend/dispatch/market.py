"""Collect a complete public A6 marketplace snapshot with rich per-listing statistics."""

import argparse
import concurrent.futures
import datetime as dt
import gzip
import json
import math
import os
import pathlib
import sys
import time

import requests

from dispatch.dispatch_config import API_ORIGIN, MARKET_ORIGIN

SEARCH_PATH = "/api/marketplace/public/channels/search"
URL = MARKET_ORIGIN + SEARCH_PATH
PUBLIC_API_URL = API_ORIGIN + SEARCH_PATH
BID_FIELDS = (
    "input_price_micros",
    "output_price_micros",
    "cache_read_price_micros",
    "cache_write_price_micros",
    "per_request_price_micros",
)
IDENTITY_FIELDS = ("supplier_id", "channel_id", "listing_id")


class StaleSnapshot(RuntimeError):
    pass


class SourceMarkedStale(StaleSnapshot):
    """A6 is refreshing a snapshot and has not certified the response as current."""


def fetch_page(model, page, size, *, supplier=None, channel=None):
    params = dict(
        model=model,
        page=page,
        page_size=size,
        exclude_unavailable="false",
        include_seed="true",
        route_status="all",
        sort="default",
    )
    if supplier is not None:
        params["supplier_id"] = supplier
    if channel is not None:
        params["channel_id"] = channel
    url = PUBLIC_API_URL if supplier is not None and channel is not None else URL
    last_error = None
    for use_env in (False, True, False):
        try:
            with requests.Session() as session:
                session.trust_env = use_env
                response = session.get(
                    url,
                    params=params,
                    headers={"Cache-Control": "no-cache"},
                    timeout=(5, 20),
                )
                response.raise_for_status()
                obj = response.json()
                if obj.get("success") is not True or not isinstance(
                    obj.get("data", {}).get("items"), list
                ):
                    raise ValueError("unexpected A6 response schema")
                d = obj["data"]
                if d.get("stale") or not d.get("snapshot_generated_at"):
                    raise SourceMarkedStale("A6 marks its snapshot stale or undated")
                return d, dict(
                    url=response.url,
                    server_date=response.headers.get("date"),
                    asof=d["snapshot_generated_at"],
                    source=d.get("source"),
                    effective_query=d["query"],
                    count=len(d["items"]),
                    total=d["total"],
                )
        except (requests.RequestException, ValueError) as exc:
            last_error = exc
    raise RuntimeError(f"A6 snapshot page {page} failed: {last_error}")


def fresh_public_page(model, page, size, **filters):
    # A6 serves stale-while-refresh per query. Keep pages already certified
    # fresh and retry only the query still being regenerated.
    for delay in (0, 2, 5, 7):
        if delay:
            time.sleep(delay)
        try:
            return fetch_page(model, page, size, **filters)
        except SourceMarkedStale:
            if delay == 7:
                raise


def collect_once(model, page_reader=None, *, allow_quote_only=False):
    read = page_reader or fetch_page
    bulk, head = read(model, 1, 500)
    n = bulk["total"]
    if n == 0:
        raise ValueError("no advertised listings for the query")
    pages = range(1, math.ceil(n / 100) + 1)
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda page: read(model, page, 100), pages))
    rows = [v for d, _ in results for v in d["items"]]
    stamps = [head["asof"], *(meta["asof"] for _, meta in results)]
    inventory = {
        r["listing_id"]: (
            r.get("channel_id"),
            r.get("supplier_id"),
            r.get("model_name"),
        )
        for r in bulk["items"]
    }
    rich = {
        r["listing_id"]: (
            r.get("channel_id"),
            r.get("supplier_id"),
            r.get("model_name"),
        )
        for r in rows
    }
    if n > len(bulk["items"]):
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            for d, meta in pool.map(
                lambda page: read(model, page, 500),
                range(2, math.ceil(n / 500) + 1),
            ):
                stamps.append(meta["asof"])
                inventory.update(
                    {
                        r["listing_id"]: (
                            r.get("channel_id"),
                            r.get("supplier_id"),
                            r.get("model_name"),
                        )
                        for r in d["items"]
                    }
                )
    repair_pages = []
    missing = sorted(inventory.keys() - rich.keys())
    if (
        0 < len(missing) <= 12
        and len(inventory) == n
        and all(inventory.get(lid) == triple for lid, triple in rich.items())
    ):
        # Marketplace ordering can change between equally fresh pages. A targeted
        # read may close this gap only if it proves the original listing identity.
        indexed = {r["listing_id"]: r for r in rows}

        def repair(lid):
            cid, sid, model_name = inventory[lid]
            d, meta = read(model_name, 1, 100, supplier=sid, channel=cid)
            hits = [
                r
                for r in d["items"]
                if (
                    r["listing_id"],
                    r.get("channel_id"),
                    r.get("supplier_id"),
                    r.get("model_name"),
                )
                == (lid, cid, sid, model_name)
            ]
            if len(hits) != 1 or not allow_quote_only and "b24" not in hits[0]:
                raise StaleSnapshot(
                    "targeted marketplace row no longer matches original inventory"
                )
            return hits[0], meta

        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            for row, meta in pool.map(repair, missing):
                indexed[row["listing_id"]] = row
                rich[row["listing_id"]] = inventory[row["listing_id"]]
                stamps.append(meta["asof"])
                repair_pages.append(meta)
        rows = list(indexed.values())
    distinct = {r["listing_id"] for r in rows}
    checks = [
        len(rows) == len(distinct) == n,
        all(meta["total"] == n for _, meta in results),
        inventory == rich,
        max(stamps) - min(stamps) <= 120,
        allow_quote_only or any("b24" in r for r in rows),
    ]
    if all(checks):
        exact = sorted(
            (r for r in rows if r.get("model_name") == model),
            key=lambda x: x["listing_id"],
        )
        if not exact and not allow_quote_only:
            raise ValueError("A6 returned no exact model match")
        return {
            "schema": 1,
            "scope": "full_public_search",
            "model": model,
            "fetched_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "asof": min(stamps),
            "asof_end": max(stamps),
            "bulk": head,
            "pages": [m for _, m in results],
            "repair_pages": repair_pages,
            "public_search_total": n,
            "exact_listings": len(exact),
            "items": exact,
        }
    raise StaleSnapshot(
        f"consistency checks {checks} across {len(distinct)} distinct IDs, reported {n}"
    )


def collect_provisioned(model, targets, *, now=None, max_age=600):
    """Recover only the authenticated deployment's entire enrolled set from public quotes."""
    if (
        not isinstance(targets, list)
        or not targets
        or any(not isinstance(r, dict) for r in targets)
    ):
        raise ValueError("target inventory must be a nonempty array")
    identities = [tuple(r.get(k) for k in IDENTITY_FIELDS) for r in targets]
    if any(
        type(i) is not int or i <= 0 for triple in identities for i in triple
    ) or any(len(set(ids)) != len(identities) for ids in zip(*identities)):
        raise ValueError(
            "enrolled accounts require distinct positive supplier, channel and listing IDs"
        )

    def read(identity):
        supplier, channel, _ = identity
        try:
            data, meta = fetch_page(model, 1, 100, supplier=supplier, channel=channel)
        except SourceMarkedStale:
            return None
        query = meta["effective_query"]
        expected = {
            "model": model,
            "supplier_id": supplier,
            "channel_id": channel,
            "page": 1,
            "page_size": 100,
        }
        if (
            any(query.get(k) != v for k, v in expected.items())
            or data.get("total") != len(data["items"])
            or meta.get("total") != data.get("total")
        ):
            raise StaleSnapshot(
                "targeted search filters or complete-page coverage were not confirmed"
            )
        hits = [
            r
            for r in data["items"]
            if r.get("model_name") == model
            and tuple(r.get(k) for k in IDENTITY_FIELDS) == identity
        ]
        if len(hits) != 1:
            raise StaleSnapshot(
                "enrolled binding is absent or ambiguous in current public quotes"
            )
        row = hits[0]
        if (
            not isinstance(row.get("b24"), list)
            or not row["b24"]
            or any(type(row.get(k)) is not int or row[k] < 0 for k in BID_FIELDS)
        ):
            raise StaleSnapshot(
                "enrolled quote lacks rich statistics or a complete price"
            )
        return row, meta

    observed = {}
    pending = sorted(identities)
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as workers:
        for retries, delay in enumerate((0, 4, 8, 15, 18)):
            if delay:
                time.sleep(delay)
            fresh = list(workers.map(read, pending))
            observed.update(
                {
                    identity: value
                    for identity, value in zip(pending, fresh)
                    if value is not None
                }
            )
            pending = [identity for identity in pending if identity not in observed]
            if not pending:
                break
    if pending:
        raise SourceMarkedStale(
            "enrolled quotes still marked stale after bounded refresh attempts"
        )
    results = [observed[identity] for identity in sorted(identities)]
    stamps = [meta["asof"] for _, meta in results]
    moment = time.time() if now is None else now
    if (
        any(type(t) is not int for t in stamps)
        or max(stamps) - min(stamps) > 120
        or min(stamps) < moment - max_age
        or max(stamps) > moment + 5
    ):
        raise StaleSnapshot(
            "enrolled marketplace snapshots are stale, future-dated or inconsistent"
        )
    horizon = min(stamps)
    common_grid = None
    for row, _ in results:
        counts = {}
        for bucket in row["b24"]:
            t, seen, good = bucket.get("t"), bucket.get("s", 0), bucket.get("k", 0)
            if (
                type(t) is not int
                or t in counts
                or type(seen) is not int
                or type(good) is not int
                or not 0 <= good <= seen
            ):
                raise StaleSnapshot("invalid enrolled marketplace observations")
            counts[t] = seen
        # A6 rolls its 24h grid by one hour, while each bucket spans two hours.
        # Match the solver's advertised completed grid and require all six in every listing.
        completed = sorted(t for t in counts if t + 7200 <= horizon)[-6:]
        if (
            len(completed) != 6
            or horizon - (completed[-1] + 7200) >= 7200
            or any(b - a != 7200 for a, b in zip(completed, completed[1:]))
            or common_grid is not None
            and common_grid != completed
        ):
            raise StaleSnapshot(
                "enrolled listing lacks the latest six completed two-hour windows"
            )
        common_grid = completed
    return {
        "schema": 1,
        "scope": "provisioned_only",
        "model": model,
        "fetched_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "asof": min(stamps),
        "asof_end": max(stamps),
        "public_search_total": None,
        "provisioned_count": len(identities),
        "exact_listings": len(identities),
        "stale_retry_rounds": retries,
        "pages": [meta for _, meta in results],
        "items": sorted((r for r, _ in results), key=lambda r: r["listing_id"]),
    }


def fetch(model):
    for delay in (4, 8, 13, 6, 9, 7, 11, 6, 0):
        try:
            return collect_once(model)
        except StaleSnapshot:
            if not delay:
                raise
            time.sleep(delay)


def save_snapshot(path, data):
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("." + path.name + "." + str(os.getpid()) + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def load_snapshot(path):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)


if __name__ == "__main__":
    # The supervised worker needs only requests. Importing the optimization stack here
    # would initialize an unnecessary native BLAS thread pool inside a PID-limited service.
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument(
        "--scope", required=True, choices=("full_public_search", "provisioned_only")
    )
    parser.add_argument("--max-age", type=int, default=600)
    args = parser.parse_args()
    try:
        snapshot = (
            collect_once(args.model, fresh_public_page)
            if args.scope == "full_public_search"
            else collect_provisioned(
                args.model, json.load(sys.stdin), max_age=args.max_age
            )
        )
        save_snapshot(args.out, snapshot)
    except StaleSnapshot:
        raise SystemExit(2) from None
    except (
        requests.RequestException,
        OSError,
        ValueError,
        RuntimeError,
        TypeError,
        KeyError,
    ):
        raise SystemExit(3) from None
