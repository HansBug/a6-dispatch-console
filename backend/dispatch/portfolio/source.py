"""Anonymous A6 public catalog and exact, fresh marketplace listings."""

import concurrent.futures
import json
import threading
import time
from datetime import datetime, timezone
from urllib.parse import quote

import requests

from dispatch import market
from dispatch import optimize

from dispatch.dispatch_config import MARKET_ORIGIN as ORIGIN
SEARCH = "/api/marketplace/public/channels/search"
MAX_LISTINGS = 1500
HTTP_LIMIT = 16 << 20


class PublicReadError(ValueError):
    pass


class Collector:
    def __init__(self, gap, concurrency):
        self.gap = gap
        self.next_request = 0
        self.pacing = threading.Lock()
        self.slots = threading.Semaphore(concurrency)
        self.catalog_lock = threading.Lock()
        self.cache = {}

    def get(self, path, params):
        with self.slots:
            with self.pacing:
                delay = self.next_request - time.monotonic()
                self.next_request = max(time.monotonic(), self.next_request) + self.gap
            if delay > 0:
                time.sleep(delay)
            with requests.Session() as session:
                session.trust_env = False
                with session.get(
                    ORIGIN + path,
                    params=params,
                    allow_redirects=False,
                    stream=True,
                    headers={"Accept": "application/json", "Cache-Control": "no-cache"},
                    timeout=(5, 12),
                ) as response:
                    if response.status_code != 200:
                        raise PublicReadError(
                            "public_http_" + str(response.status_code)
                        )
                    raw = response.raw.read(HTTP_LIMIT + 1, decode_content=True)
            if len(raw) > HTTP_LIMIT:
                raise PublicReadError("public_response_too_large")
            result = json.loads(raw)
            if result.get("success") is not True:
                raise PublicReadError("public_api_rejected")
            return result["data"]

    def page(self, model, page, size, *, supplier=None, channel=None):
        params = {
            "model": model,
            "page": page,
            "page_size": size,
            "sort": "default",
            "route_status": "all",
            "exclude_unavailable": "false",
            "include_seed": "true",
        }
        if supplier is not None:
            params.update(supplier_id=supplier, channel_id=channel)
        for delay in (0, 2, 5, 9, 14):
            if delay:
                time.sleep(delay)
            data = self.get(SEARCH, params)
            stamp = data.get("snapshot_generated_at")
            total, rows = data.get("total"), data.get("items")
            if (
                type(total) is not int
                or not 0 <= total <= MAX_LISTINGS
                or not isinstance(rows, list)
                or len(rows) != min(size, max(total - size * (page - 1), 0))
            ):
                raise PublicReadError("incomplete_market_page")
            query = data.get("query") or {}
            expected = {
                "model": model,
                "page": page,
                "page_size": size,
                "route_status": "all",
                "exclude_unavailable": False,
                "include_seed": True,
                "supplier_id": supplier or 0,
                "channel_id": channel or 0,
            }
            if not isinstance(query, dict) or any(type(query.get(k)) is not type(v) or query[k] != v
                                                  for k, v in expected.items()):
                raise PublicReadError("market_query_changed")
            if (
                data.get("stale")
                or type(stamp) is not int
                or not -5 <= time.time() - stamp <= 600
            ):
                continue
            return data, {
                "url": ORIGIN + SEARCH,
                "asof": stamp,
                "count": len(rows),
                "total": total,
                "source": data.get("source"),
                "effective_query": query,
            }
        raise market.SourceMarkedStale("market_source_stale")

    def collect(self, model):
        # A fresh exact zero is meaningful only after checking the actual query and timestamp.
        bulk = self.page(model, 1, 500)
        if bulk[0]["total"] == 0:
            stamp = bulk[1]["asof"]
            return {
                "schema": 1,
                "scope": "full_public_search",
                "model": model,
                "asof": stamp,
                "asof_end": stamp,
                "public_search_total": 0,
                "exact_listings": 0,
                "items": [],
                "bulk": bulk[1],
                "pages": [],
                "fetched_at": datetime.now(timezone.utc).isoformat(),
            }

        def read(name, n, size, **options):
            return (
                bulk
                if (name, n, size) == (model, 1, 500) and not options
                else self.page(name, n, size, **options)
            )

        return market.collect_once(model, read, allow_quote_only=True)

    def tracked(self, model, prior, limit=8):
        """Refresh selected bindings only for a dated market comparison."""
        plan = prior.get("analysis") or {}
        accounts = plan.get("accounts") if plan.get("feasible") is True else []
        prioritized = sorted(accounts or [], key=lambda r: (-r["share"], r["supplier_id"]))[:limit]
        if not prioritized:
            return None

        def read(target):
            data, meta = self.page(
                model,
                1,
                100,
                supplier=target["supplier_id"],
                channel=target["channel_id"],
            )
            ids = tuple(target[k] for k in market.IDENTITY_FIELDS)
            hits = [
                r
                for r in data["items"]
                if r.get("model_name") == model and r.get("test_endpoint") == prior.get("protocol")
                and tuple(r.get(k) for k in market.IDENTITY_FIELDS) == ids
            ]
            if (
                data["total"] != len(data["items"])
                or len(hits) != 1
                or not isinstance(hits[0].get("b24"), list)
                or not hits[0]["b24"]
                or any(
                    type(hits[0].get(k)) is not int or hits[0][k] < 0
                    for k in market.BID_FIELDS
                )
            ):
                raise PublicReadError("tracked_listing_missing_or_incomplete")
            return hits[0], meta

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            result = list(pool.map(read, prioritized))
        stamps = [meta["asof"] for _, meta in result]
        if max(stamps) - min(stamps) > 120 or time.time() - min(stamps) > 600:
            raise market.SourceMarkedStale("tracked_grid_out_of_window")
        snap = {
            "schema": 1,
            "scope": "tracked_listings",
            "model": model,
            "items": [r for r, _ in result],
            "pages": [m for _, m in result],
            "asof": min(stamps),
            "asof_end": max(stamps),
            "public_search_total": None,
            "exact_listings": len(result),
        }
        try:
            grid = optimize.market_times(snap)[-6:]
        except (KeyError, TypeError, ValueError) as exc:
            raise market.StaleSnapshot("tracked_grid_incomplete") from exc
        if snap["asof"] - (grid[-1] + 7200) >= 7200:
            raise market.SourceMarkedStale("tracked_grid_out_of_window")
        for row in snap["items"]:
            buckets = {b["t"]: b for b in row["b24"]}
            for t in grid:
                b = buckets.get(t, {})
                if (
                    len(buckets) != len(row["b24"])
                    or type(b.get("s")) is not int
                    or type(b.get("k", 0)) is not int
                    or not 0 <= b.get("k", 0) <= b["s"]
                ):
                    raise market.StaleSnapshot("tracked_grid_incomplete")
        snap["grid"] = grid
        return snap

    def catalog(self, model):
        sources = {
            "pricing": (
                "/api/pricing",
                {},
                ("model_name", "vendor_id", "quota_type", "supported_endpoint_types"),
            ),
            "hot": (
                "/api/marketplace/hot-models",
                {"limit": 1000},
                (
                    "model_name",
                    "brand",
                    "category",
                    "usage_rank",
                    "listing_count",
                    "charge_type",
                    "min_input_price_micros",
                    "min_per_request_price_micros",
                ),
            ),
            "price_range": (
                "/api/marketplace/platform-models/"
                + quote(model, safe="")
                + "/price-range",
                {},
                (
                    "platform_model",
                    "listing_count",
                    "pricing_currency",
                    *(
                        k.replace("_micros", "_" + side + "_micros")
                        for k in market.BID_FIELDS
                        for side in ("min", "max")
                    ),
                ),
            ),
        }
        result = {}
        for label, (path, params, fields) in sources.items():
            try:
                with self.catalog_lock:
                    old = self.cache.get(path)
                    if old is None or time.monotonic() - old[0] >= 120:
                        old = (
                            time.monotonic(),
                            self.get(path, params),
                            datetime.now(timezone.utc).isoformat(),
                        )
                        self.cache[path] = old
                _, data, observed_at = old
                if label == "price_range":
                    record = data if data.get("platform_model") == model else None
                else:
                    entries = data if label == "pricing" else data["items"]
                    hits = [r for r in entries if r.get("model_name") == model]
                    if len(hits) > 1:
                        raise PublicReadError("ambiguous_catalog_identity")
                    record = hits[0] if hits else None
                safe = {}
                if record:
                    for field in fields:
                        value = record.get(field)
                        if type(value) is int and value >= 0 or (
                                isinstance(value, str) and len(value) <= 160 and value.isprintable()):
                            safe[field] = value
                        elif field == "supported_endpoint_types" and isinstance(value, list):
                            safe[field] = [s for s in value[:50] if isinstance(s, str) and len(s) <= 80 and s.isprintable()]
                result[label] = {
                    "source_url": ORIGIN + path,
                    "observed_at": observed_at,
                    "status": "listed" if record else "unlisted",
                    "record": safe if record else None,
                }
            except (
                OSError,
                ValueError,
                KeyError,
                TypeError,
                requests.RequestException,
            ):
                result[label] = {
                    "source_url": ORIGIN + path,
                    "status": "unavailable",
                    "record": None,
                }
        return result
