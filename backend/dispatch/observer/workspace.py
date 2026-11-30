"""Read immutable snapshots of the PostgreSQL-backed workspace projections."""

import os
import re
import threading
from pathlib import Path
from urllib.parse import urlsplit

from dispatch.observer import portfolio as pf
from . import common as view

NEUTRAL = "#6b7280"
VENDORS = {"openai": ("OpenAI", "#137a69"), "anthropic": ("Anthropic", "#ab5f32"), "other": ("其他", NEUTRAL)}


def official_url(value):
    if not isinstance(value, str) or len(value) > 384 or not value.isascii():
        return None
    link = urlsplit(value)
    if (
        link.scheme == "https"
        and re.fullmatch(r"[a-z0-9.-]+", link.netloc)
        and "." in link.netloc
        and not link.query
        and not link.fragment
        and re.fullmatch(r"/[a-zA-Z0-9._/-]*", link.path)
        and ".." not in link.path
    ):
        return value
    return None


def bootstrap_vendor(url):
    host = urlsplit(url or "").hostname
    if host in ("developers.openai.com", "platform.openai.com"):
        return "openai"
    if host in ("platform.claude.com", "docs.anthropic.com"):
        return "anthropic"
    return "other"


def exposure_record(raw):
    if raw is None:
        return None
    view.require(isinstance(raw, dict) and type(raw.get("desired")) is bool
                 and (raw.get("effective") is None or type(raw["effective"]) is bool))
    version = view.integer(raw.get("version"), 1)
    view.require(version is not None)
    return {
        "desired": raw["desired"],
        "effective": raw.get("effective"),
        "status": view.enum(raw.get("status"), ("off", "on", "pending", "degraded", "effective", "error")),
        "version": version,
        "checked_at": view.stamp(raw.get("checked_at")),
        "applied_plan_id": view.integer(raw.get("applied_plan_id"), 1),
        "applied_revision": pf.plan_revision(raw.get("applied_revision")),
        "group_id": view.integer(raw.get("group_id"), 1),
        "channel_id": view.integer(raw.get("channel_id"), 1),
    }


def newer_readbacks(previous, candidate):
    """The exposure worker updates verified bindings independently of catalog edits."""
    if previous.keys() != candidate.keys():
        return False
    for name, row in candidate.items():
        before = previous[name]
        if {**row, "exposure": None} != {**before, "exposure": None}:
            return False
        old, new = before.get("exposure"), row.get("exposure")
        if old is None:
            continue
        if new is None or new["version"] < old["version"]:
            return False
        if new["version"] == old["version"]:
            if new["desired"] != old["desired"]:
                return False
            if old["checked_at"] and (not new["checked_at"] or view.instant(new["checked_at"]) < view.instant(old["checked_at"])):
                return False
    return True


def model_table(doc, *, bootstrap=False):
    revision = 0 if bootstrap else view.integer(doc.get("revision"), 1)
    view.require(revision is not None)
    rows = {}
    names = set()
    for archived, items in (
        (False, pf.public_rows(doc.get("models"), pf.MAX_MODELS)),
        (True, pf.public_rows(doc.get("archived_models", []), 128)),
    ):
        for raw in items:
            model = view.native_pool.model_name(raw.get("model"))
            view.require(model not in rows)
            row = pf.registered({**raw, "key": pf.model_key(model)})
            view.require(len(row["aliases"]) == len(raw.get("aliases", [])))
            url = official_url(raw.get("official_url"))
            vendor = raw.get("vendor", bootstrap_vendor(url) if bootstrap else None)
            enabled = pf.boolean(raw.get("enabled", True if bootstrap else None))
            row_revision = 0 if bootstrap else view.integer(raw.get("revision"), 1)
            view.require(
                vendor in VENDORS
                and enabled is not None
                and row_revision is not None
                and row_revision <= revision
            )
            view.require(row["protocol"] in ("responses", "chat", "messages"))
            view.require(raw.get("official_url") is None or url is not None)
            view.require(not archived or not enabled)
            if not archived:
                aliases = {model, *row["aliases"]}
                view.require(len(aliases) == 1 + len(row["aliases"]) and not aliases.intersection(names))
                names.update(aliases)
            else:
                view.require(model not in names)
            seconds = view.integer(raw.get("interval_seconds", doc.get("interval_seconds")), 1)
            row.update(
                vendor=vendor,
                vendor_name=pf.label(raw.get("vendor_name"), VENDORS[vendor][0]),
                provider=vendor,
                official_url=url,
                enabled=enabled,
                desired_enabled=enabled,
                archived=archived,
                archived_at=view.stamp(raw.get("archived_at")) if archived else None,
                model_revision=row_revision,
                exposure=exposure_record(raw.get("exposure")),
                registry_revision=revision,
                interval_seconds=seconds,
                ttl_seconds=view.integer(raw.get("ttl_seconds", doc.get("ttl_seconds")), 1),
            )
            rows[model] = row
    return rows, revision


def valid_colors(doc):
    revision = view.integer(doc.get("revision"), 0)
    view.require(revision is not None and doc.get("neutral") == NEUTRAL)
    vendors, seen = [], set()
    for row in pf.public_rows(doc.get("vendors"), 3):
        key = row.get("key")
        view.require(
            key in VENDORS and key not in seen and (row.get("label"), row.get("color")) == VENDORS[key]
        )
        vendors.append({"key": key, "label": VENDORS[key][0], "color": VENDORS[key][1]})
        seen.add(key)
    merchants = []
    seen.clear()
    for row in pf.public_rows(doc.get("merchants"), 15000):
        sid = view.integer(row.get("supplier_id"), 1)
        color = row.get("color")
        selected = pf.boolean(row.get("selected"))
        view.require(
            sid
            and sid not in seen
            and selected is not None
            and isinstance(color, str)
            and re.fullmatch(r"#[a-fA-F0-9]{6}", color)
        )
        color = color.lower()
        merchants.append(
            {
                "supplier_id": sid,
                "color": color,
                "display_color": color if selected else NEUTRAL,
                "selected": selected,
            }
        )
        seen.add(sid)
    return {
        "version": 1,
        "revision": revision,
        "registry_revision": view.integer(doc.get("registry_revision"), 1),
        "neutral": NEUTRAL,
        "vendors": vendors,
        "merchants": sorted(merchants, key=lambda r: r["supplier_id"]),
    }, revision


class Projection:
    def __init__(self, path, validator, limit):
        self.path = path
        self.validator = validator
        self.limit = limit
        self.lock = threading.Lock()
        self.identity = self.revision = self.value = self.updated_at = None
        self.seen_file = False

    def read(self):
        with self.lock:
            status = "ok"
            try:
                file_tag = pf.file_id(self.path, self.limit)
                self.seen_file = True
                if file_tag != self.identity:
                    raw = pf.frozen_json(self.path, file_tag, self.limit)
                    candidate, revision = self.validator(raw)
                    same = candidate == self.value
                    if not same and self.validator is model_table and self.value is not None:
                        same = newer_readbacks(self.value, candidate)
                    if not same and self.validator is valid_colors and self.value is not None:
                        current = self.value.get("registry_revision") or 0
                        proposed = candidate.get("registry_revision") or 0
                        same = proposed >= current and {**candidate, "registry_revision": current} == {
                            **self.value,
                            "registry_revision": current,
                        }
                    if self.revision is not None and (
                        revision < self.revision or revision == self.revision and not same
                    ):
                        status = "conflict"
                    else:
                        self.identity, self.revision, self.value = file_tag, revision, candidate
                        self.updated_at = view.stamp(raw.get("updated_at"))
            except FileNotFoundError:
                status = "missing"
            except view.DATA_ERRORS:
                status = "invalid"
            if self.value is not None and status != "ok":
                status = "cached_" + status
            return self.value, {
                **view.availability(status, self.updated_at),
                "source": "workspace",
                "revision": self.revision,
                "source_status": status,
            }


class Catalog:
    def __init__(self, path, pools):
        self.path = Path(path)
        self.pools = pools
        self.worker = next(iter(self.pools.values())).state / "portfolio"
        self.config = Projection(self.path, model_table, view.MAX_DOCUMENT)
        self.palette = Projection(self.path.with_name("colors.json"), valid_colors, 2 << 20)

    def initial_boot(self):
        if self.config.seen_file or self.palette.path.exists() or (self.worker / "registry-ack.json").exists():
            return False
        collector = view.document(self.worker / "index.json")
        models = collector.get("models")
        return not view.integer(collector.get("registry_revision"), 1) and not (
            isinstance(models, list)
            and any(view.integer(r.get("registry_revision"), 1) for r in models if isinstance(r, dict))
        )

    def configured_pools(self):
        for bound in self.pools.values():
            pool = bound.pool
            if pool != view.PILOT or os.environ.get("A6_ACTIVE_MODEL") == pool.model:
                yield bound
                continue
            inventory = view.document(bound.state / "inventory.json")
            if (inventory.get("version"), inventory.get("model"), inventory.get("protocol"), inventory.get("group_id")) == (
                1, pool.model, pool.protocol, pool.group_id
            ):
                yield bound

    def models(self):
        rows, source = self.config.read()
        if rows is None:
            restored = self.worker / "registry-ack.json"
            try:
                ack = pf.frozen_json(restored, pf.file_id(restored, view.MAX_DOCUMENT), view.MAX_DOCUMENT)
                recovered, revision = model_table(ack)
                with self.config.lock:
                    if self.config.value is None:
                        self.config.value, self.config.revision, self.config.updated_at = (
                            recovered,
                            revision,
                            view.stamp(ack.get("updated_at")),
                        )
                rows, source = self.config.read()
            except view.DATA_ERRORS:
                pass
        if rows is None and source["status"] == "missing" and self.initial_boot():
            try:
                # On a new installation the explicitly bound pools are the only known models.
                models = []
                for bound in self.configured_pools():
                    pool = bound.pool
                    vendor = os.getenv("A6_ACTIVE_VENDOR", "other") if pool.model == view.MODEL else "other"
                    models.append({"model": pool.model, "protocol": pool.protocol,
                                   "group_id": pool.group_id, "channel_id": pool.channel_id, "vendor": vendor})
                rows, _ = model_table({"models": models, "interval_seconds": 300, "ttl_seconds": 900}, bootstrap=True)
                source = {
                    **view.availability("bootstrap"),
                    "source": "bootstrap",
                    "revision": 0,
                    "source_status": "bootstrap",
                }
            except view.DATA_ERRORS:
                pass
        if rows is not None:
            return rows, source
        out = {}
        for bound in self.configured_pools():
            pool = bound.pool
            model = pool.model
            out[model] = {
                "model": model,
                "display_name": model,
                "protocol": pool.protocol,
                "group_id": pool.group_id,
                "channel_id": pool.channel_id,
                "key": pf.model_key(model),
                "aliases": [],
                "interval_seconds": None,
                "ttl_seconds": None,
                "vendor": "other",
                "vendor_name": VENDORS["other"][0],
                "provider": "other",
                "official_url": None,
                "enabled": True,
                "desired_enabled": True,
                "archived": False,
                "archived_at": None,
                "model_revision": None,
                "exposure": None,
                "registry_revision": source["revision"],
            }
        return out, source

    def colors(self, *, selected_only=False):
        raw, source = self.palette.read()
        if raw is None:
            raw = {
                "version": 1,
                "revision": None,
                "registry_revision": None,
                "neutral": NEUTRAL,
                "vendors": [{"key": key, "label": name, "color": c} for key, (name, c) in VENDORS.items()],
                "merchants": [],
            }
        rows = [r for r in raw["merchants"] if r["selected"]] if selected_only else raw["merchants"]
        return {
            **raw,
            "merchants": rows,
            "scope": "global_selected" if selected_only else "full_directory",
            "source": source,
            "source_status": source["status"],
        }
