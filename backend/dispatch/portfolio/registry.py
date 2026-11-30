"""Validate the atomically materialized, credential-free workspace watch settings."""

import hashlib
import json
import os
from urllib.parse import urlsplit

from dispatch import reconcile as rc
from dispatch.dispatch_config import ACTIVE_MODEL as ACTIVE, CHANNEL_ID, GROUP_ID, is_public_model_id


def key_for(model):
    return hashlib.sha256(model.encode()).hexdigest()[:24]


def integer(value, low, high, label):
    rc.need(type(value) is int and low <= value <= high, "invalid registry " + label)
    return value


def read_document(path):
    with path.open("rb") as source:
        raw = source.read(256 * 1024 + 1)
    rc.need(len(raw) <= 256 * 1024, "registry too large")
    return json.loads(raw)


def default_book(path):
    document = read_document(path)
    active, = [row for row in document["models"] if row.get("group_id") and row.get("channel_id")]
    vendor = os.environ.get("A6_ACTIVE_VENDOR", "other")
    rc.need(vendor in ("openai", "anthropic", "other"), "invalid A6_ACTIVE_VENDOR")
    active.update(model=ACTIVE, display_name=ACTIVE, group_id=GROUP_ID, channel_id=CHANNEL_ID, vendor=vendor)
    return document


def project(document):
    """Retain only scheduling fields from the shared catalog and its independent visual directory."""
    rc.need(isinstance(document, dict), "invalid registry document")
    options = (
        "version",
        "revision",
        "interval_seconds",
        "ttl_seconds",
        "request_gap_seconds",
        "max_http_concurrency",
        "analysis_overrides",
    )
    public = (
        "model",
        "display_name",
        "protocol",
        "vendor",
        "aliases",
        "enabled",
        "group_id",
        "channel_id",
        "interval_seconds",
        "ttl_seconds",
        "official_url",
        "revision",
    )
    doc = {k: document[k] for k in options if k in document}
    for key in ("models", "archived_models"):
        source = document.get(key, [])
        rc.need(
            isinstance(source, list)
            and len(source) <= (48 if key == "models" else 128)
            and all(isinstance(r, dict) for r in source),
            "invalid public registry list",
        )
        doc[key] = []
        for row in source:
            entry = {k: row[k] for k in public if k in row}
            exposure = row.get("exposure") or {}
            rc.need(isinstance(exposure, dict), "invalid native binding")
            flags = {k: exposure[k] for k in ("desired", "effective") if k in exposure}
            if flags:
                entry["exposure"] = flags
            if entry.get("group_id") is None and entry.get("channel_id") is None:
                entry.update(group_id=exposure.get("group_id"), channel_id=exposure.get("channel_id"))
            doc[key].append(entry)
    return doc


def schedule_fields(document):
    # Exposure readback may assign group/channel between two catalog edits.
    scheduling = dict(document)
    for key in ("models", "archived_models"):
        scheduling[key] = [
            {k: v for k, v in row.items() if k not in ("group_id", "channel_id", "exposure")}
            for row in document[key]
        ]
    return scheduling


def rows(document, *, published, archived=False):
    rc.need(
        isinstance(document, dict) and document.get("version") == 1,
        "invalid registry format",
    )
    records = document.get("models")
    maximum = 129 if archived else 48
    rc.need(
        isinstance(records, list) and len(records) <= maximum,
        "invalid registry size",
    )
    revision = integer(
        document.get("revision") if published else 0,
        1 if published else 0,
        2**63 - 1,
        "revision",
    )
    labels = set()
    result = []
    for row in records:
        rc.need(isinstance(row, dict), "invalid registered model")
        name, display = row.get("model"), row.get("display_name")
        aliases = row.get("aliases", [])
        rc.need(is_public_model_id(name), "invalid model")
        rc.need(
            isinstance(display, str)
            and 1 <= len(display) <= 100
            and display.isprintable(),
            "invalid public model label",
        )
        rc.need(
            isinstance(aliases, list)
            and len(aliases) <= 10
            and all(is_public_model_id(a) for a in aliases),
            "invalid model aliases",
        )
        names = {name, *aliases}
        rc.need(
            len(names) == 1 + len(aliases)
            and (archived or not labels.intersection(names)),
            "model/alias collision",
        )
        labels |= names
        protocol = row.get("protocol")
        rc.need(protocol in ("chat", "responses", "messages"), "invalid model protocol")
        vendor = row.get(
            "vendor",
            "anthropic"
            if name.startswith("claude-")
            else "openai"
            if name.startswith("gpt-")
            else "other",
        )
        rc.need(vendor in ("openai", "anthropic", "other"), "invalid model vendor")
        enabled = row.get("enabled") if published else row.get("enabled", True)
        rc.need(type(enabled) is bool, "invalid model schedule switch")
        group_id, channel_id = row.get("group_id"), row.get("channel_id")
        exposure = row.get("exposure") or {}
        rc.need(isinstance(exposure, dict), "invalid native binding")
        rc.need(
            all(exposure.get(k) is None or type(exposure[k]) is bool for k in ("desired", "effective")),
            "invalid native exposure status",
        )
        if group_id is None and channel_id is None:
            group_id, channel_id = exposure.get("group_id"), exposure.get("channel_id")
        rc.need((group_id is None and channel_id is None) or
                (type(group_id) is int and group_id > 0 and type(channel_id) is int and channel_id > 0),
                "invalid native group/channel binding")
        interval = integer(
            row.get("interval_seconds", document.get("interval_seconds", 300)),
            30,
            86400,
            "interval",
        )
        ttl = integer(
            row.get("ttl_seconds", document.get("ttl_seconds", 900)),
            interval,
            259200,
            "TTL",
        )
        version = integer(
            row.get("revision") if published else 0,
            1 if published else 0,
            2**63 - 1,
            "model revision",
        )
        url = row.get("official_url")
        if url is not None:
            rc.need(
                isinstance(url, str) and len(url) <= 1000 and url.isprintable(),
                "invalid official URL",
            )
            parts = urlsplit(url)
            rc.need(
                parts.scheme == "https"
                and parts.hostname
                and not parts.username
                and not parts.password,
                "invalid official HTTPS URL",
            )
        overrides = row.get("analysis_overrides", {})
        rc.need(
            isinstance(overrides, dict) and (not published or not overrides),
            "invalid registry policy overrides",
        )
        result.append(
            {
                "model": name,
                "display_name": display,
                "aliases": aliases,
                "protocol": protocol,
                "enabled": enabled,
                "group_id": group_id,
                "channel_id": channel_id,
                "exposure_desired": exposure.get("desired"),
                "exposure_effective": exposure.get("effective"),
                "official_url": url,
                "interval_seconds": interval,
                "ttl_seconds": ttl,
                "key": key_for(name),
                "vendor": vendor,
                "row_revision": version,
                "registry_revision": revision,
                "analysis_overrides": overrides,
            }
        )
    rc.need(
        len(result) == len({r["model"] for r in result}),
        "duplicate registered model",
    )
    return revision, result
