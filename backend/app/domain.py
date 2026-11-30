"""PostgreSQL-backed model registry, its operator revisions, and atomically published read models."""

import json
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from datetime import datetime, timezone

from sqlalchemy import case, delete, func, select
from sqlalchemy.orm import Session

from .models import Catalog, CatalogModel, ModelHistory, ModelName, NativeBinding, Vendor
from .procurement_api import service as procurement

from dispatch.dispatch_config import ACTIVE_MODEL, GROUP_ID, CHANNEL_ID

from . import catalog_market, visual_directory
from .catalog_market import DomainError, model_id, positive, stamp

_market_page = catalog_market.market_page
MAX_MODELS = 48
FIELDS = (
    "model",
    "display_name",
    "protocol",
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


def bootstrap_catalog(db: Session):
    binding = db.get(NativeBinding, True)
    if binding is None:
        option = os.getenv("A6_BOOTSTRAP_NATIVE_BINDING", "0")
        if option == "0":
            return
        if option != "1":
            raise RuntimeError("A6_BOOTSTRAP_NATIVE_BINDING must be 0 or 1.")
        required = ("A6_ACTIVE_MODEL", "A6_ACTIVE_VENDOR", "A6_GROUP_ID", "A6_CHANNEL_ID")
        missing = [name for name in required if not os.getenv(name)]
        if missing:
            raise RuntimeError("Native bootstrap requires explicit " + ", ".join(missing))
        if db.scalar(select(CatalogModel.model).limit(1)) is not None:
            raise RuntimeError("Native bootstrap requires an empty model catalog.")
    model = model_id(ACTIVE_MODEL)
    vendor = os.getenv("A6_ACTIVE_VENDOR", "other")
    if vendor not in VENDORS:
        raise ValueError("A6_ACTIVE_VENDOR must be openai, anthropic or other.")
    identity = dict(
        model=model, protocol="responses", vendor=vendor, group_id=GROUP_ID, channel_id=CHANNEL_ID
    )
    if binding:
        if any(getattr(binding, key) != value for key, value in identity.items()):
            raise RuntimeError("The configured native binding differs from this workspace database.")
        if db.get(CatalogModel, model) is None:
            raise RuntimeError("The workspace native binding has no registered model.")
        return
    db.add(NativeBinding(singleton=True, **identity))
    db.flush()
    row = CatalogModel(display_name=model, revision=1, **identity)
    db.add(row)
    db.flush()
    db.add(ModelName(name=model, model=model))
    save_history(db, row)
    procurement.catalog_changed(db, row)


def validate_model(model, protocol):
    return catalog_market.verify(model, protocol, _market_page)


def error(code, message, status=422):
    raise DomainError(status, code, message)


def lock_catalog(db, write=False):
    return db.scalars(
        select(Catalog)
        .where(Catalog.singleton)
        .with_for_update(read=not write)
        .execution_options(populate_existing=True)
    ).one()


def cas(data, current):
    if not isinstance(data, dict) or not positive(data.get("expected_revision")):
        error("expected_revision_required", "请带上当前设置版本号")
    if data["expected_revision"] != current:
        error("revision_conflict", "设置已变更，请刷新后重试", 409)


def vendor_rows(db):
    order = case({"openai": 1, "anthropic": 2}, value=Vendor.key, else_=3)
    return [
        dict(r) for r in db.execute(select(Vendor.key, Vendor.label, Vendor.color).order_by(order)).mappings()
    ]


def public_model(row, exposure):
    out = {key: getattr(row, key) for key in FIELDS}
    out["archived_at"] = stamp(row.archived_at) if row.archived_at else None
    out["vendor_name"] = (row.verification or {}).get("market_brand") or {
        "openai": "OpenAI",
        "anthropic": "Anthropic",
        "other": "其他",
    }[row.vendor]
    if row.verification:
        out["verification"] = row.verification
    out["exposure"] = exposure
    return out


def list_models(db):
    state = lock_catalog(db)
    current = db.scalars(
        select(CatalogModel)
        .where(CatalogModel.archived_at.is_(None))
        .order_by(CatalogModel.group_id.is_(None), CatalogModel.created_at, CatalogModel.model)
    ).all()
    archived = db.scalars(
        select(CatalogModel)
        .where(CatalogModel.archived_at.is_not(None))
        .order_by(CatalogModel.archived_at.desc(), CatalogModel.model)
        .limit(128)
    ).all()
    rows = [*current, *archived]
    exposures = procurement.exposures_for(db, rows)
    if len(exposures) != len(rows):
        error("procurement_unavailable", "型号的发布状态暂不可用", 503)
    return {
        "revision": state.revision,
        "models": [public_model(row, exposures[row.model]) for row in current],
        "archived_models": [public_model(row, exposures[row.model]) for row in archived],
        "vendors": vendor_rows(db),
    }


def lookup(db, model, *, lock=False):
    return db.get(CatalogModel, model_id(model), with_for_update=lock, populate_existing=lock)


def get_model(db, model):
    row = lookup(db, model)
    if row is None:
        error("model_not_found", "模型尚未登记", 404)
    return public_model(row, procurement.exposure_for(db, row.model))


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


def check_names(db, model, aliases):
    conflict = (
        select(ModelName.name).where(ModelName.name.in_([model, *aliases]), ModelName.model != model).limit(1)
    )
    if db.scalar(conflict) is not None:
        error("alias_conflict", "模型名称或别名已被其他型号占用", 409)


def save_history(db, row):
    snapshot = {key: getattr(row, key) for key in (*FIELDS, "verification", "created_at", "archived_at")}
    for key in ("created_at", "archived_at"):
        if snapshot[key] is not None:
            snapshot[key] = stamp(snapshot[key])
    db.add(ModelHistory(revision=row.revision, model=row.model, snapshot=snapshot))


def save_change(db, catalog, row, aliases):
    catalog.revision += 1
    row.revision = catalog.revision
    db.flush()
    names = set(db.scalars(select(ModelName.name).where(ModelName.model == row.model)))
    wanted = {row.model, *aliases}
    if names - wanted:
        db.execute(delete(ModelName).where(ModelName.model == row.model, ModelName.name.in_(names - wanted)))
    db.add_all(ModelName(name=name, model=row.model) for name in wanted - names)
    save_history(db, row)
    allocation = procurement.catalog_changed(db, row)
    return {"revision": row.revision, "model": get_model(db, row.model), "allocation": allocation}


def verified_settings(model, current, data, proof):
    observed = proof.get("vendor")
    if observed and "vendor" in data and data["vendor"] != observed:
        error("vendor_mismatch", "所选厂商与 A6 精确型号挂牌的实际厂商不一致")
    return settings(model, current, {**data, **({"vendor": observed} if observed else {})})


def create_model(db, data):
    valid_fields(data, EDITABLE | {"model", "protocol", "expected_revision"})
    cas(data, db.get(Catalog, True).revision)
    model = model_id(data.get("model"))
    old = lookup(db, model)
    if old and not old.archived_at:
        error("model_exists", "该模型已登记", 409)
    protocol = data.get("protocol") or (old.protocol if old else None)
    if old and old.protocol != protocol:
        error("immutable_identity", "恢复存档型号须使用原始协议", 409)
    defaults = (
        {**DEFAULTS, "display_name": model}
        if not old
        else {k: getattr(old, k) for k in EDITABLE} | {"enabled": True}
    )
    if not data.get("official_url") or "vendor" in data:
        settings(model, defaults, data)
    proof = validate_model(model, protocol)
    protocol = protocol or proof["protocol"]
    values = verified_settings(model, defaults, data, proof)
    # Marketplace I/O above never holds the catalog writer lock. Re-read the revision
    # after acquiring it so a competing change cannot reserve an alias or exceed the limit.
    catalog = lock_catalog(db, True)
    cas(data, catalog.revision)
    if (
        db.scalar(select(func.count()).select_from(CatalogModel).where(CatalogModel.archived_at.is_(None)))
        >= MAX_MODELS
    ):
        error("model_limit", "当前登记型号已达 48 个", 409)
    check_names(db, model, values["aliases"])
    row = lookup(db, model, lock=True) if old else CatalogModel(model=model, protocol=protocol)
    if row.group_id is not None and values["vendor"] != row.vendor:
        error("immutable_identity", "保留原生绑定的型号须使用已登记厂商", 409)
    for key, value in values.items():
        setattr(row, key, value)
    row.archived_at = None
    row.verification = proof
    db.add(row)
    return save_change(db, catalog, row, row.aliases)


def update_model(db, model, data):
    valid_fields(data, EDITABLE | {"expected_revision"})
    cas(data, db.get(Catalog, True).revision)
    row = lookup(db, model)
    if not row or row.archived_at:
        error("model_not_found", "型号未登记或已归档", 404)
    current = {key: getattr(row, key) for key in EDITABLE}
    if row.group_id is not None and data.get("vendor", row.vendor) != row.vendor:
        error("immutable_identity", "保留原生绑定的型号须使用已登记厂商", 409)
    verify = not row.enabled and data.get("enabled") is True or data.get("vendor", row.vendor) != row.vendor
    proof = validate_model(model, row.protocol) if verify else None
    values = verified_settings(model, current, data, proof) if proof else settings(model, current, data)
    catalog = lock_catalog(db, True)
    cas(data, catalog.revision)
    row = lookup(db, model, lock=True)
    if row.enabled and not values["enabled"]:
        procurement.assert_can_pause(db, row)
    check_names(db, model, values["aliases"])
    if current == values:
        return {
            "revision": catalog.revision,
            "model": get_model(db, model),
            "allocation": procurement.allocation_for(db, model),
        }
    for key, value in values.items():
        setattr(row, key, value)
    if proof:
        row.verification = proof
    if not row.enabled:
        visual_directory.drop_source(db, model)
    return save_change(db, catalog, row, row.aliases)


def delete_model(db, model, data):
    valid_fields(data, {"expected_revision"})
    catalog = lock_catalog(db, True)
    cas(data, catalog.revision)
    row = lookup(db, model, lock=True)
    if not row or row.archived_at:
        error("model_not_found", "型号未登记或已归档", 404)
    procurement.assert_can_pause(db, row)
    row.enabled = False
    row.archived_at = datetime.now(timezone.utc)
    visual_directory.drop_source(db, model)
    return save_change(db, catalog, row, [])


def get_colors(conn):
    lock_catalog(conn)
    return visual_directory.directory(conn, vendor_rows(conn))


def set_colors(conn, data):
    state = lock_catalog(conn, True)
    cas(data, state.color_revision)
    visual_directory.override(conn, data)
    return visual_directory.directory(conn, vendor_rows(conn))


def sync_visuals(conn, snapshot):
    state = lock_catalog(conn, True)
    return visual_directory.ingest(conn, snapshot, state.revision)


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
    # Older observer releases read mode exclusively from the materialized v1 file.
    primary = conn.scalar(select(NativeBinding.model))

    def entry(row):
        return {
            **{k: row[k] for k in (*FIELDS, "archived_at", "vendor_name", "exposure")},
            "mode": "active" if row["model"] == primary else "watch_only",
        }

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
