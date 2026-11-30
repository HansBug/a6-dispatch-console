"""PostgreSQL-backed model registry, its operator revisions, and atomically published read models."""

import json
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from psycopg.types.json import Jsonb

from dispatch_config import ACTIVE_MODEL, GROUP_ID, CHANNEL_ID

from . import catalog_market, visual_directory
from .catalog_market import PROTOCOLS, DomainError, model_id, positive, stamp

_market_page = catalog_market.market_page
MAX_MODELS = 48
FIELDS = (
    "model",
    "display_name",
    "protocol",
    "mode",
    "enabled",
    "vendor",
    "aliases",
    "interval_seconds",
    "ttl_seconds",
    "official_url",
    "group_id",
    "channel_id",
    "revision",
)
EDITABLE = {"display_name", "vendor", "aliases", "interval_seconds", "ttl_seconds", "official_url", "enabled"}
VENDORS = {
    "openai": {"developers.openai.com", "platform.openai.com", "openai.com"},
    "anthropic": {"platform.claude.com", "docs.anthropic.com", "anthropic.com", "www.anthropic.com"},
    "other": {
        "ai.google.dev",
        "cloud.google.com",
        "docs.mistral.ai",
        "api-docs.deepseek.com",
        "docs.x.ai",
        "qwenlm.github.io",
        "www.llama.com",
        "llama.meta.com",
    },
}
DEFAULTS = {
    "aliases": [],
    "interval_seconds": 300,
    "ttl_seconds": 900,
    "official_url": None,
    "enabled": True,
    "vendor": "other",
}


def bootstrap_catalog(conn):
    model = model_id(ACTIVE_MODEL)
    vendor = os.getenv("A6_ACTIVE_VENDOR", "other")
    if vendor not in VENDORS:
        raise ValueError("A6_ACTIVE_VENDOR must be openai, anthropic or other.")
    binding = (model, "responses", vendor, GROUP_ID, CHANNEL_ID)
    saved = conn.execute("SELECT model,protocol,vendor,group_id,channel_id FROM ws_native_binding").fetchone()
    if saved:
        if tuple(saved[k] for k in ("model", "protocol", "vendor", "group_id", "channel_id")) != binding:
            raise RuntimeError("The configured native binding differs from this workspace database.")
        return
    conn.execute("INSERT INTO ws_native_binding VALUES(true,%s,%s,%s,%s,%s)", binding)
    conn.execute("""INSERT INTO ws_models(model,display_name,protocol,mode,vendor,group_id,channel_id,revision)
                    VALUES(%s,%s,%s,'active',%s,%s,%s,1)""", (model, *binding))
    conn.execute("INSERT INTO ws_model_names(name,model) VALUES(%s,%s)", (model, model))
    conn.execute("""INSERT INTO ws_model_history(revision,model,snapshot)
                    SELECT revision,model,to_jsonb(m) FROM ws_models AS m WHERE model=%s""", (model,))


def validate_model(model, protocol):
    return catalog_market.verify(model, protocol, _market_page)


def error(code, message, status=422):
    raise DomainError(status, code, message)


def lock_catalog(conn, write=False):
    suffix = "FOR UPDATE" if write else "FOR SHARE"
    return conn.execute("SELECT revision,color_revision FROM ws_catalog WHERE singleton " + suffix).fetchone()


def cas(data, current):
    if not isinstance(data, dict) or not positive(data.get("expected_revision")):
        error("expected_revision_required", "请带上当前设置版本号")
    if data["expected_revision"] != current:
        error("revision_conflict", "设置已变更，请刷新后重试", 409)


def vendor_rows(conn):
    return conn.execute(
        "SELECT key,label,color FROM ws_vendors ORDER BY CASE key WHEN 'openai' THEN 1 WHEN 'anthropic' THEN 2 ELSE 3 END"
    ).fetchall()


def public_model(row):
    out = {key: row[key] for key in FIELDS}
    out["archived_at"] = stamp(row["archived_at"]) if row["archived_at"] else None
    out["vendor_name"] = (row.get("verification") or {}).get("market_brand") or {
        "openai": "OpenAI",
        "anthropic": "Anthropic",
        "other": "其他",
    }[row["vendor"]]
    if row.get("verification"):
        out["verification"] = row["verification"]
    return out


def list_models(conn):
    state = lock_catalog(conn)
    current = conn.execute(
        "SELECT * FROM ws_models WHERE archived_at IS NULL ORDER BY (mode='active') DESC,created_at,model"
    ).fetchall()
    archived = conn.execute(
        "SELECT * FROM ws_models WHERE archived_at IS NOT NULL ORDER BY archived_at DESC,model LIMIT 128"
    ).fetchall()
    return {
        "revision": state["revision"],
        "models": [public_model(r) for r in current],
        "archived_models": [public_model(r) for r in archived],
        "vendors": vendor_rows(conn),
    }


def lookup(conn, model):
    return conn.execute("SELECT * FROM ws_models WHERE model=%s", (model_id(model),)).fetchone()


def get_model(conn, model):
    row = lookup(conn, model)
    if not row:
        error("model_not_found", "模型尚未登记", 404)
    return public_model(row)


def valid_fields(values, allowed):
    if not isinstance(values, dict) or values.keys() - allowed:
        error("invalid_fields", "含有不支持或不可修改的模型字段")


def settings(model, current, data):
    values = {k: current[k] for k in EDITABLE}
    values.update({k: v for k, v in data.items() if k in EDITABLE})
    label = values["display_name"]
    aliases = values["aliases"]
    if (
        not isinstance(label, str)
        or not 1 <= len(label) <= 100
        or label.strip() != label
        or not label.isprintable()
    ):
        error("invalid_display_name", "显示名需要 1 至 100 个可显示字符")
    if not isinstance(aliases, list) or len(aliases) > 10:
        error("invalid_aliases", "最多可设置 10 个检索别名")
    aliases = [model_id(v) for v in aliases]
    if len(aliases) != len(set(aliases)) or model in aliases:
        error("alias_conflict", "别名与模型名称或其他别名重复", 409)
    if (
        type(values["enabled"]) is not bool
        or not isinstance(values["vendor"], str)
        or values["vendor"] not in VENDORS
    ):
        error("invalid_settings", "型号厂商或启用状态无效")
    cadence, ttl = values["interval_seconds"], values["ttl_seconds"]
    if (
        type(cadence) is not int
        or type(ttl) is not int
        or not 30 <= cadence <= 86400
        or not cadence <= ttl <= 259200
    ):
        error("invalid_interval", "采集周期应为 30 至 86400 秒，有效期须不少于周期且不超过 259200 秒")
    url = values["official_url"]
    if url is not None:
        if not isinstance(url, str) or len(url) > 250:
            error("invalid_official_url", "官方文档链接无效")
        try:
            parsed = urlsplit(url)
        except ValueError:
            error("invalid_official_url", "官方文档链接无效")
        if (
            parsed.scheme != "https"
            or parsed.netloc not in VENDORS[values["vendor"]]
            or parsed.query
            or parsed.fragment
            or not re.fullmatch(r"/[A-Za-z0-9_./-]*", parsed.path)
            or ".." in parsed.path
        ):
            error("invalid_official_url", "请使用已知厂商的 HTTPS 官方文档地址")
    return values


def check_names(conn, model, aliases):
    exists = conn.execute(
        "SELECT 1 FROM ws_model_names WHERE name=ANY(%s) AND model<>%s LIMIT 1", ([model, *aliases], model)
    ).fetchone()
    if exists:
        error("alias_conflict", "模型名称或别名已被其他型号占用", 409)


def persist(conn, model, values, revision, proof):
    params = (
        values["display_name"],
        values["vendor"],
        values["aliases"],
        values["interval_seconds"],
        values["ttl_seconds"],
        values["official_url"],
        values["enabled"],
        revision,
        Jsonb(proof) if proof else None,
        model,
    )
    conn.execute(
        """UPDATE ws_models SET display_name=%s,vendor=%s,aliases=%s,interval_seconds=%s,
        ttl_seconds=%s,official_url=%s,enabled=%s,revision=%s,verification=COALESCE(%s,verification),
        archived_at=NULL WHERE model=%s""",
        params,
    )
    conn.execute("DELETE FROM ws_model_names WHERE model=%s AND name<>model", (model,))
    conn.execute(
        "INSERT INTO ws_model_names(name,model) SELECT unnest(%s::text[]),%s ON CONFLICT(name) DO NOTHING",
        ([model, *values["aliases"]], model),
    )
    return record_change(conn, model, revision)


def record_change(conn, model, revision):
    conn.execute("UPDATE ws_catalog SET revision=%s WHERE singleton", (revision,))
    conn.execute(
        """INSERT INTO ws_model_history(revision,model,snapshot)
                    SELECT revision,model,to_jsonb(m) FROM ws_models m WHERE model=%s""",
        (model,),
    )
    return {"revision": revision, "model": get_model(conn, model)}


def verified_settings(model, current, data, proof):
    observed = proof.get("vendor")
    if observed and "vendor" in data and data["vendor"] != observed:
        error("vendor_mismatch", "所选厂商与 A6 精确型号挂牌的实际厂商不一致")
    return settings(model, current, {**data, **({"vendor": observed} if observed else {})})


def create_model(conn, data):
    valid_fields(data, EDITABLE | {"model", "protocol", "expected_revision"})
    initial = conn.execute("SELECT revision FROM ws_catalog WHERE singleton").fetchone()
    cas(data, initial["revision"])
    model = model_id(data.get("model"))
    protocol = data.get("protocol")
    if protocol not in PROTOCOLS:
        error("invalid_protocol", "协议须为 responses、chat 或 messages")
    old = lookup(conn, model)
    if old and not old["archived_at"]:
        error("model_exists", "该模型已登记", 409)
    if old and old["protocol"] != protocol:
        error("immutable_identity", "恢复存档型号须使用原始协议", 409)
    if (
        conn.execute("SELECT count(*) AS n FROM ws_models WHERE archived_at IS NULL").fetchone()["n"]
        >= MAX_MODELS
    ):
        error("model_limit", "当前登记型号已达 48 个", 409)
    defaults = {**old, "enabled": True} if old else {**DEFAULTS, "display_name": model}
    if not data.get("official_url") or "vendor" in data:
        settings(model, defaults, data)
    proof = validate_model(model, protocol)
    values = verified_settings(model, defaults, data, proof)
    state = lock_catalog(conn, True)
    cas(data, state["revision"])
    check_names(conn, model, values["aliases"])
    revision = initial["revision"] + 1
    if not old:
        conn.execute(
            """INSERT INTO ws_models(model,display_name,protocol,mode,vendor,revision)
                        VALUES (%s,%s,%s,'watch_only',%s,%s)""",
            (model, values["display_name"], protocol, values["vendor"], revision),
        )
    return persist(conn, model, values, revision, proof)


def update_model(conn, model, data):
    valid_fields(data, EDITABLE | {"expected_revision"})
    state = conn.execute("SELECT revision FROM ws_catalog WHERE singleton").fetchone()
    cas(data, state["revision"])
    row = lookup(conn, model)
    if not row or row["archived_at"]:
        error("model_not_found", "该模型未在当前观察目录内", 404)
    must_verify = (
        not row["enabled"]
        and data.get("enabled") is True
        or "vendor" in data
        and data["vendor"] != row["vendor"]
        and row["mode"] != "active"
    )
    proof = validate_model(model, row["protocol"]) if must_verify else None
    values = verified_settings(model, row, data, proof) if proof else settings(model, row, data)
    if row["mode"] == "active" and (not values["enabled"] or row["vendor"] != values["vendor"]):
        error("immutable_serving_model", "在服型号的原生身份、厂商和启用状态由原生采购控制器管理", 409)
    state = lock_catalog(conn, True)
    cas(data, state["revision"])
    check_names(conn, model, values["aliases"])
    if all(row[k] == v for k, v in values.items()):
        return {"revision": state["revision"], "model": public_model(row)}
    result = persist(conn, model, values, state["revision"] + 1, proof)
    if not values["enabled"]:
        visual_directory.drop_source(conn, model)
    return result


def delete_model(conn, model, data):
    valid_fields(data, {"expected_revision"})
    state = lock_catalog(conn, True)
    cas(data, state["revision"])
    row = lookup(conn, model)
    if not row or row["archived_at"]:
        error("model_not_found", "该模型未在当前观察目录内", 404)
    if row["mode"] == "active":
        error("immutable_serving_model", "在服型号须保留原生分组和渠道", 409)
    revision = state["revision"] + 1
    conn.execute(
        "UPDATE ws_models SET enabled=false,archived_at=clock_timestamp(),revision=%s WHERE model=%s",
        (revision, model),
    )
    conn.execute("DELETE FROM ws_model_names WHERE model=%s AND name<>model", (model,))
    visual_directory.drop_source(conn, model)
    return record_change(conn, model, revision)


def get_colors(conn):
    lock_catalog(conn)
    return visual_directory.directory(conn, vendor_rows(conn))


def set_colors(conn, data):
    state = lock_catalog(conn, True)
    cas(data, state["color_revision"])
    visual_directory.override(conn, data)
    return visual_directory.directory(conn, vendor_rows(conn))


def sync_visuals(conn, snapshot):
    state = lock_catalog(conn, True)
    return visual_directory.ingest(conn, snapshot, state["revision"])


def refresh_visuals(conn):
    """Settle independently expired observations before publishing the committed directory."""
    lock_catalog(conn, True)
    return visual_directory.reconcile(conn)


def replace_json(directory, name, payload):
    target = directory / name
    raw = (json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode()
    if target.exists() and target.read_bytes() == raw:
        return
    path = None
    try:
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as file:
            path = Path(file.name)
            file.write(raw)
            file.flush()
            os.fchmod(file.fileno(), 0o644)
            os.fsync(file.fileno())
        os.replace(path, target)
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if path:
            path.unlink(missing_ok=True)


def materialize(conn, directory):
    """Read current committed DB state under the writer lock; a later worker repairs any interrupted file pair."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    lock_catalog(conn, True)
    book = list_models(conn)
    common = {
        "version": 1,
        "revision": book["revision"],
        "interval_seconds": 300,
        "ttl_seconds": 900,
        "request_gap_seconds": 0.45,
        "max_http_concurrency": 3,
        "analysis_overrides": {"forecast_attempts_per_hour": 30},
    }

    # Public worker files contain registry fields and source identifiers only.
    def entry(row):
        return {k: row[k] for k in (*FIELDS, "archived_at", "vendor_name")}

    config = {
        **common,
        "models": [entry(r) for r in book["models"]],
        "archived_models": [entry(r) for r in book["archived_models"]],
        "vendors": book["vendors"],
    }
    colors = visual_directory.directory(conn, book["vendors"])
    replace_json(directory, "models.json", config)
    replace_json(directory, "colors.json", colors)
    return {"revision": book["revision"], "color_revision": colors["revision"]}
