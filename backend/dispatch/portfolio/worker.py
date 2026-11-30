"""Publish a credential-free, exact-model marketplace portfolio with independently scheduled observations."""

import argparse
import concurrent.futures
import gzip
import json
import os
import re
import signal
import threading
import time
from datetime import date, timedelta
from pathlib import Path

CODE = Path(__file__).resolve().parents[1]
BOOK = Path(__file__).with_name("models.json")

from dispatch.portfolio.analysis import BASE, analyze, dtstamp, listing, summary
from dispatch.portfolio.samples import read_samples
from dispatch.portfolio.incumbents import operating_bindings
from dispatch.portfolio.policy import planning_policy
from dispatch.portfolio.registry import default_book, project, read_document, schedule_fields
from dispatch.portfolio.registry import rows as registered_rows
from dispatch.portfolio.source import ORIGIN, SEARCH, Collector

from dispatch import market
from dispatch import reconcile as rc
from dispatch.monitor.storage import encoded, lock, replace_bytes

MAX_CURRENT = 8 << 20
MAX_DAILY = 16 << 20
DETAIL_KEYS = (
    *market.IDENTITY_FIELDS,
    "p50_ttft_ms",
    "cache_index",
    "cache_hit_state",
    "success_rate_24h",
    "sr_24h_state",
    "available",
    "share",
    "role",
    "recent_successes",
    "recent_attempts",
    "cost_per_attempt",
    "objective_per_attempt",
)


def state_json(path, doc):
    data = encoded(doc)
    if len(data) > MAX_CURRENT:
        raise ValueError("normalized public document exceeds size bound")
    replace_bytes(path, [data])


def planning_version(spec):
    return spec["row_revision"], spec.get("exposure_desired"), spec.get("exposure_effective")


def append(path, row, cap):
    data = encoded(row)
    if len(data) > cap:
        raise ValueError("single observation exceeds journal bound")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.exists() and path.stat().st_size + len(data) > cap:
        with path.open("rb") as src:
            size = src.seek(0, 2)
            src.seek(max(0, size - min(cap // 2, cap - len(data))))
            if src.tell():
                src.readline()
            tail = src.read()
        replace_bytes(path, (tail, data))
    else:
        with path.open("ab") as destination:
            destination.write(data)
            destination.flush()
            os.fsync(destination.fileno())


def history(folder, doc, include_rows):
    ts = doc["last_attempt_at"]
    day = rc.instant(ts).date()
    m = doc.get("market") or {}
    plan = doc.get("analysis") or {}
    proc = doc.get("procurement") or {}
    point = {
        "ts": ts,
        "model": doc["model"],
        "protocol": doc["protocol"],
        "market_status": doc["market_status"],
        "observed_at": doc.get("observed_at"),
        "expires_at": doc.get("expires_at"),
        "market_asof": m.get("asof"),
        **{
            k: m.get(k)
            for k in (
                "scope",
                "exact_listings",
                "suppliers",
                "summary",
                "protocol_counts",
            )
        },
        **{k: plan.get(k) for k in ("eligible", "feasible", "revision", "metrics")},
        "weights": {
            str(r["supplier_id"]): r["share"] for r in plan.get("accounts", [])
        },
        "procurement_state": proc.get("state"),
        "session_id": proc.get("session_id"),
    }
    append(folder / "history.jsonl", point, 8 << 20)
    append(folder / "history" / (day.isoformat() + ".jsonl"), point, 4 << 20)
    if include_rows:
        records = []
        for row in m.get("listings", []):
            usd = (
                row["pricing_currency"] == "USD"
                and row["pricing_unit"] == "per_1m_tokens"
            )
            rate = row["price_micros"]["input_price_micros"]
            records.append(
                {
                    **{k: row.get(k) for k in DETAIL_KEYS},
                    "price_micros": row["price_micros"],
                    "pricing_currency": row["pricing_currency"],
                    "pricing_unit": row["pricing_unit"],
                    "input_usd_per_m": rate / 1e6 if usd and rate is not None else None,
                }
            )
        append(
            folder / "listing-history" / (day.isoformat() + ".jsonl"),
            {
                "ts": ts,
                "model": doc["model"],
                "protocol": doc["protocol"],
                "market_asof": m["asof"],
                "scope": m["scope"],
                "listings": records,
            },
            MAX_DAILY,
        )
    for category in ("history", "listing-history"):
        for file in (folder / category).glob("????-??-??.jsonl"):
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", file.stem) and date.fromisoformat(
                file.stem
            ) < day - timedelta(days=6):
                file.unlink(missing_ok=True)


class Portfolio:
    def __init__(self, config, root, registry=None):
        path = Path(config).resolve()
        raw = default_book(path) if path == BOOK.resolve() else read_document(path)
        self.code, self.root = CODE, Path(root).resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.guard = threading.RLock()
        self.registry = Path(registry) if registry else None
        self.revision, self.models = registered_rows(raw, published=False)
        self.accepted = None
        self.registry_error = None
        self.registry_token = None
        if self.registry:
            # A lost materialization cannot resurrect previously disabled defaults.
            self.models = []
            cache = self.root / "registry-ack.json"
            if cache.exists():
                try:
                    self.apply_registry(read_document(cache), persist=False)
                except (OSError, ValueError, TypeError, KeyError):
                    self.registry_error = "invalid_cached_registry"
        self.config_path = path
        self.concurrency = rc.positive_id(
            raw.get("max_http_concurrency", 3), "HTTP concurrency"
        )
        self.public = Collector(
            raw.get("request_gap_seconds", 0.45),
            self.concurrency,
        )
        if self.registry:
            self.reload()

    @staticmethod
    def schedule(spec, status=None):
        enabled = spec["enabled"] and status != "archived"
        return {
            "watch_enabled": enabled,
            "schedule_status": status or ("scheduled" if enabled else "paused"),
            "registry_revision": spec["registry_revision"],
            "model_revision": spec["row_revision"],
            "vendor": spec["vendor"],
        }

    def apply_registry(self, document, persist=True):
        document = project(document)
        revision, records = registered_rows(document, published=True)
        rc.need(revision >= self.revision, "registry revision regressed")
        if revision == self.revision:
            if document == self.accepted:
                return False
            rc.need(
                self.accepted and schedule_fields(document) == schedule_fields(self.accepted),
                "registry revision reused with different content",
            )
        registered = {s["model"]: s for s in records}
        _, all_archives = registered_rows(dict(document, models=document["archived_models"]),
                                          published=True, archived=True)
        archived = {s["model"]: s for s in all_archives}
        rc.need(
            not registered.keys() & archived.keys()
            and all(not s["enabled"] for s in archived.values()),
            "archived model is still registered or enabled",
        )
        prior = {s["model"]: s for s in self.models}
        for name in prior.keys() & registered.keys():
            old, new = prior[name], registered[name]
            rc.need(
                new["row_revision"] >= old["row_revision"], "model revision regressed"
            )
            if old["row_revision"] and new["row_revision"] == old["row_revision"]:
                rc.need(
                    all(
                        v == old.get(k)
                        for k, v in new.items()
                        if k not in ("registry_revision", "group_id", "channel_id",
                                     "exposure_desired", "exposure_effective")
                    ),
                    "model revision reused with different content",
                )
        with self.guard:
            if persist:
                state_json(self.root / "registry-ack.json", document)
            self.models, self.revision, self.accepted = records, revision, document
            for name in prior.keys() | registered.keys() | archived.keys():
                spec = (
                    registered.get(name)
                    or archived.get(name)
                    or dict(prior[name], registry_revision=revision)
                )
                folder = self.root / "models" / spec["key"]
                folder.mkdir(mode=0o700, parents=True, exist_ok=True)
                target = folder / "current.json"
                doc = self.current_document(target, spec)
                doc.update(
                    {k: spec[k] for k in BASE},
                    official_url=spec["official_url"],
                    **self.schedule(spec, None if name in registered else "archived"),
                )
                state_json(target, doc)
            self.index()
        return True

    def reload(self):
        if not self.registry:
            return False
        try:
            stat = self.registry.stat()
            token = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
            if self.registry_token == token and not self.registry_error:
                return False
            document = read_document(self.registry)
            changed = self.apply_registry(document)
            self.registry_token = token
            if self.registry_error:
                self.registry_error = None
                self.index()
            return changed
        except (OSError, ValueError, TypeError, KeyError) as exc:
            # A malformed revision or interrupted publication preserves the last accepted schedules.
            error = type(exc).__name__
            if self.registry_error != error:
                self.registry_error = error
                self.index()
                print(
                    json.dumps(
                        {
                            "registry_read": "unavailable",
                            "error_type": error,
                            "last_accepted_revision": self.revision,
                        }
                    ),
                    flush=True,
                )
            return False

    def policy(self, spec):
        return planning_policy(spec["model"], spec["protocol"], self.config_path)

    def blank(self, spec):
        return {
            "version": 1,
            **{k: spec[k] for k in BASE},
            **self.schedule(spec),
            "official_url": spec["official_url"],
            "market_status": "pending",
            "observed_at": None,
            "expires_at": None,
            "last_attempt_at": None,
            "market": None,
            "analysis": None,
            "procurement": None,
            "source": {
                "market_url": ORIGIN + SEARCH,
                "official_url": spec["official_url"],
            },
            "native": {
                "observed": False,
                "group_id": spec["group_id"],
                "channel_id": spec["channel_id"],
            },
        }

    def current_document(self, path, spec):
        if not path.is_file():
            return self.blank(spec)
        doc = rc.read_json(path)
        if (doc.get("model"), doc.get("protocol")) != (spec["model"], spec["protocol"]):
            return self.blank(spec)
        doc.pop("mode", None)
        if (doc.get("procurement") or {}).get("kind") == "analysis_only":
            # Old shortlists were never orders. Preserve the dated quotes while the first fresh plan runs.
            market = doc.get("market")
            if isinstance(market, dict):
                rows = [dict(r, share=0, role=None) for r in market.get("listings", [])
                        if r.get("model") == spec["model"] and r.get("protocol") == spec["protocol"]]
                doc["market"] = dict(market, listings=rows, exact_listings=len(rows), summary=summary(rows),
                                     suppliers=len({r["supplier_id"] for r in rows}),
                                     protocol_counts={spec["protocol"]: len(rows)} if rows else {})
            doc.update(analysis=None, procurement=None, market_status="stale" if doc.get("observed_at") else "pending")
        return doc

    def index(self):
        with lock(self.root / ".index.lock"):
            rows = []
            for entry in self.models:
                file = self.root / "models" / entry["key"] / "current.json"
                d = self.current_document(file, entry)
                meta = {
                    **{k: entry[k] for k in BASE},
                    **self.schedule(entry),
                    **{
                        k: d.get(k)
                        for k in (
                            "market_status",
                            "observed_at",
                            "expires_at",
                            "last_attempt_at",
                            "official_url",
                        )
                    },
                }
                m, p = d.get("market") or {}, d.get("analysis") or {}
                rows.append(
                    dict(
                        meta,
                        exact_listings=m.get("exact_listings"),
                        suppliers=m.get("suppliers"),
                        feasible=p.get("feasible"),
                        eligible=p.get("eligible"),
                        summary=m.get("summary"),
                    )
                )
            state_json(
                self.root / "index.json",
                {
                    "version": 1,
                    "updated_at": rc.stamp(rc.now_utc()),
                    "registry_revision": self.revision,
                    "registry_error": self.registry_error,
                    "models": rows,
                },
            )

    def cycle(self, spec, evaluate=analyze):
        folder = self.root / "models" / spec["key"]
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with rc.writer_lock(folder / ".cycle"):
            current = folder / "current.json"
            with self.guard:
                active = next(
                    (m for m in self.models if m["model"] == spec["model"]), None
                )
                if (
                    not active
                    or not active["enabled"]
                    or planning_version(active) != planning_version(spec)
                ):
                    return {"model": spec["model"], "market_status": "schedule_changed"}
                old = self.current_document(current, spec)
                if not current.exists():
                    state_json(current, old)
            snapshot = None
            tracked_doc = None
            try:
                snapshot = self.public.collect(spec["model"])
                now = time.time()
                rc.need(
                    now - spec["ttl_seconds"]
                    <= snapshot["asof"]
                    <= snapshot["asof_end"]
                    <= now + 5,
                    "portfolio snapshot expired",
                )
                rc.need(
                    not old.get("observed_at")
                    or snapshot["asof"] >= rc.instant(old["observed_at"]).timestamp(),
                    "market regressed from last complete observation",
                )
                catalog = self.public.catalog(spec["model"])
                previous = old.get("analysis")
                policy = self.policy(spec)
                events = read_samples(self.root.parent, spec["model"], spec["protocol"], snapshot["asof_end"],
                                     policy["local_window_hours"])
                incumbents = operating_bindings(
                    self.root.parent, spec["model"], spec["protocol"],
                    spec.get("exposure_desired"), spec.get("exposure_effective"),
                )
                doc = evaluate(spec, snapshot, policy, catalog, previous, events, incumbents)
                rc.need(len(encoded(doc)) < MAX_CURRENT, "portfolio document too large")
            except Exception as exc:  # noqa: BLE001 -- an upstream/model fault must leave all other loops running.
                doc = dict(old)
                has_good = old.get("observed_at") is not None
                doc["market_status"] = "stale" if has_good else "source_unavailable"
                doc["last_error"] = type(exc).__name__
                doc["source"] = dict(old["source"], last_read="failed")
                if has_good and snapshot is None:
                    try:
                        tracked = self.public.tracked(spec["model"], old)
                        if tracked:
                            keep = [
                                listing(row, {}, {}, tracked["grid"])
                                for row in tracked["items"]
                            ]
                            tracked_doc = {
                                "model": spec["model"],
                                "scope": "tracked_listings",
                                "observed_at": dtstamp(tracked["asof"]),
                                "listings": keep,
                            }
                            doc["source"]["tracked_asof"] = dtstamp(tracked["asof"])
                    except Exception:  # noqa: BLE001 -- tracked quotes cannot promote or replace the universe.
                        doc["source"]["tracked_status"] = "unavailable"
                snapshot = None
            with self.guard:
                active = next(
                    (m for m in self.models if m["model"] == spec["model"]), None
                )
                if (
                    not active
                    or not active["enabled"]
                    or planning_version(active) != planning_version(spec)
                ):
                    return {"model": spec["model"], "market_status": "schedule_changed"}
                doc.update(self.schedule(active))
                if tracked_doc:
                    state_json(folder / "tracked.json", tracked_doc)
                self.save_cycle(folder, old, doc, snapshot)
        return {
            k: doc.get(k)
            for k in (
                "model",
                "market_status",
                "observed_at",
                "expires_at",
                "last_error",
            )
        }

    def save_cycle(self, folder, old, doc, snapshot):
        doc["last_attempt_at"] = rc.stamp(rc.now_utc())
        changed = snapshot is not None and (
            old.get("observed_at") != doc["observed_at"]
            or old.get("market_status") != doc["market_status"]
        )
        if snapshot is not None:
            compressed = gzip.compress(encoded(snapshot), mtime=0)
            replace_bytes(folder / "market.json.gz", [compressed])
            state_json(folder / "solver.json", doc["analysis"])
            state_json(folder / "procurement.json", doc["procurement"])
            if changed:
                archived = folder / "snapshots"
                archived.mkdir(mode=0o700, exist_ok=True)
                revision = str(snapshot["asof"])
                replace_bytes(archived / (revision + ".json.gz"), [compressed])
                state_json(
                    archived / (revision + ".analysis.json"),
                    {
                        "model": doc["model"],
                        "market_asof": snapshot["asof"],
                        "analysis": doc["analysis"],
                        "procurement": doc["procurement"],
                    },
                )
                for old_snapshot in sorted(archived.glob("[0-9]*.json.gz"))[:-48]:
                    if re.fullmatch(r"[0-9]+\.json\.gz", old_snapshot.name):
                        old_snapshot.with_name(
                            old_snapshot.name.removesuffix(".json.gz")
                            + ".analysis.json"
                        ).unlink(missing_ok=True)
                        old_snapshot.unlink()
        history(folder, doc, changed)
        state_json(folder / "current.json", doc)
        self.index()

    def run(self, once, stop=None):
        if stop is None:
            stop = threading.Event()
            for sig in (signal.SIGTERM, signal.SIGINT):
                signal.signal(sig, lambda *_: stop.set())
        limit = min(6, self.concurrency)
        with (
            rc.writer_lock(self.root / ".portfolio-watch"),
            concurrent.futures.ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="portfolio-highs"
            ) as solver,
            concurrent.futures.ThreadPoolExecutor(max_workers=limit) as pool,
        ):
            # HiGHS maintains a native scheduler. All numerical work uses one
            # long-lived calling thread while each model observes A6 independently.
            def evaluate(*args):
                return solver.submit(analyze, *args).result()

            self.index()
            started, completed, running = {}, {}, {}
            reload_at = 0.0
            while not stop.is_set():
                now = time.monotonic()
                if self.registry and now >= reload_at:
                    self.reload()
                    reload_at = now + 5
                active = {s["model"]: s for s in self.models if s["enabled"]}
                for name, future in list(running.items()):
                    if not future.done():
                        continue
                    try:
                        result = future.result()
                    except Exception as exc:  # noqa: BLE001 -- one model cannot stop the schedule.
                        result = {
                            "model": name,
                            "market_status": "source_unavailable",
                            "error_type": type(exc).__name__,
                        }
                    print(json.dumps(result), flush=True)
                    completed[name] = (started[name][1], result["market_status"])
                    del running[name]
                if once and all(
                    completed.get(name, (None,))[0] == planning_version(spec)
                    for name, spec in active.items()
                ):
                    return int(
                        bool(self.registry_error)
                        or any(
                            completed[n][1] not in ("fresh", "unlisted") for n in active
                        )
                    )
                due = []
                for name, spec in active.items():
                    if name in running:
                        continue
                    version = planning_version(spec)
                    start, old_version = started.get(name, (0, None))
                    if once and completed.get(name, (None,))[0] == version:
                        continue
                    status = completed.get(name, (None, None))[1]
                    interval = spec["interval_seconds"]
                    if status and status not in ("fresh", "unlisted"):
                        interval = min(60, interval)
                    when = start + interval if old_version == version else 0
                    if when <= now:
                        due.append((when, name))
                for _, name in sorted(due)[: max(0, limit - len(running))]:
                    spec = active[name]
                    started[name] = (now, planning_version(spec))
                    running[name] = pool.submit(self.cycle, spec, evaluate)
                stop.wait(0.5 if once else 1)
        return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=BOOK)
    parser.add_argument(
        "--registry",
        type=Path,
        help="atomically published PostgreSQL-backed workspace model settings",
    )
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("action", choices=("watch", "once"))
    args = parser.parse_args()
    os.umask(0o077)
    raise SystemExit(
        Portfolio(args.config, args.state, args.registry).run(args.action == "once")
    )
