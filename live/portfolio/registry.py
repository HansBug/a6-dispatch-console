"""Validate the atomically materialized, credential-free workspace watch settings."""

import hashlib
import json
import os
import re
from urllib.parse import urlsplit

import reconcile as rc
from dispatch_config import ACTIVE_MODEL as ACTIVE, CHANNEL_ID, GROUP_ID

IDENTIFIER = re.compile(r"[a-z0-9][a-z0-9._-]{0,78}")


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
    active, = [row for row in document["models"] if row["mode"] == "active"]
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
        "mode",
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
        doc[key] = [{k: row[k] for k in public if k in row} for row in source]
    return doc


def rows(document, *, published, archived=False):
    rc.need(
        isinstance(document, dict) and document.get("version") == 1,
        "invalid registry format",
    )
    records = document.get("models")
    maximum = 129 if archived else 48
    rc.need(
        isinstance(records, list) and 1 <= len(records) <= maximum,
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
        aliases, mode = row.get("aliases", []), row.get("mode")
        rc.need(isinstance(name, str) and IDENTIFIER.fullmatch(name), "invalid model")
        rc.need(
            isinstance(display, str)
            and 1 <= len(display) <= 100
            and display.isprintable(),
            "invalid public model label",
        )
        rc.need(
            isinstance(aliases, list)
            and len(aliases) <= 10
            and all(isinstance(a, str) and IDENTIFIER.fullmatch(a) for a in aliases),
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
        if name == ACTIVE:
            rc.need(
                enabled
                and mode == "active"
                and protocol == "responses"
                and group_id == GROUP_ID
                and type(group_id) is int
                and channel_id == CHANNEL_ID
                and type(channel_id) is int,
                "protected live model",
            )
        else:
            rc.need(
                mode == "watch_only" and group_id is None and channel_id is None,
                "invalid watch-only registration",
            )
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
                "mode": mode,
                "enabled": enabled,
                "group_id": group_id,
                "channel_id": channel_id,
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
        any(r["model"] == ACTIVE for r in result)
        and len(result) == len({r["model"] for r in result}),
        "missing protected or duplicate registered model",
    )
    return revision, result
