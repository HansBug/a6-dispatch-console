"""Durable supplier identities shared by every model, chart, and purchase view."""

import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert

from .models import Audit, Catalog, CatalogModel, ColorSource, MerchantColor, NativeBinding
from .procurement_api.service import selected_plan_suppliers
from .catalog_market import DomainError, positive
from .merchant_palette import (
    NEUTRAL,
    PALETTE_VERSION,
    allocate,
    contrast,
    distance,
    original_automatic_prefix,
)

HEX = re.compile(r"#[0-9a-fA-F]{6}")


def fail(code, message, status=422):
    raise DomainError(status, code, message)


def timestamp(value):
    if not isinstance(value, str) or len(value) > 45:
        fail("invalid_selection", "行情选择时间格式无效")
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        fail("invalid_selection", "行情选择时间格式无效")
    if dt.tzinfo is None:
        fail("invalid_selection", "行情选择时间没有时区")
    return dt.astimezone(timezone.utc)


def review_legacy(db, stored):
    pending = [r for r in stored if r.color_origin == "legacy_review"]
    if not pending:
        return False

    def recorded(action):
        return db.scalar(select(select(Audit.id).where(Audit.action == action).exists()))

    trusted = recorded("admin.bootstrap") and not recorded("colors.update")
    proven = original_automatic_prefix({r.color for r in pending}) if trusted else set()
    replace_ids = {r.supplier_id for r in pending if r.color in proven}
    reserved = [{"color": r.color} for r in stored if r.supplier_id not in replace_ids]
    muted = allocate(replace_ids, reserved)
    for row in pending:
        if row.supplier_id in muted:
            row.color = muted[row.supplier_id]
            row.color_origin = "automatic"
            row.color_palette_version = PALETTE_VERSION
        else:
            row.color_origin = "legacy_unknown"
    return bool(muted)


def selected_suppliers(db):
    observed = set(
        db.scalars(
            select(func.unnest(ColorSource.supplier_ids))
            .join(CatalogModel, CatalogModel.model == ColorSource.model)
            .where(
                CatalogModel.enabled,
                CatalogModel.archived_at.is_(None),
                ColorSource.expires_at > func.clock_timestamp(),
            )
        )
    )
    return observed | selected_plan_suppliers(db)


def reconcile(db):
    desired = selected_suppliers(db)
    stored = db.scalars(select(MerchantColor).order_by(MerchantColor.supplier_id)).all()
    recolored = review_legacy(db, stored)
    old = {row.supplier_id for row in stored if row.selected}
    if old == desired and not recolored:
        return False
    known = {row.supplier_id for row in stored}
    for sid, color in allocate(desired - known, [{"color": row.color} for row in stored]).items():
        db.add(
            MerchantColor(
                supplier_id=sid,
                color=color,
                color_origin="automatic",
                color_palette_version=PALETTE_VERSION,
                selected=True,
            )
        )
    for row in stored:
        row.selected = row.supplier_id in desired
    db.get(Catalog, True).color_revision += 1
    return True


def drop_source(db, model):
    db.execute(delete(ColorSource).where(ColorSource.model == model))
    reconcile(db)


def ingest(conn, snapshot, revision):
    if not isinstance(snapshot, dict) or type(snapshot.get("version")) is not int or snapshot["version"] != 1:
        fail("invalid_selection", "无效的选商回读格式")
    if not positive(snapshot.get("registry_revision")) or snapshot["registry_revision"] != revision:
        return {"updated": reconcile(conn), "registry_matches": False}
    now = datetime.now(timezone.utc)
    as_of = timestamp(snapshot.get("as_of"))
    rows = snapshot.get("models")
    if (
        not isinstance(rows, list)
        or len(rows) > 48
        or not now - timedelta(minutes=5) <= as_of <= now + timedelta(seconds=5)
    ):
        fail("invalid_selection", "选商回读的时间或模型范围无效")
    registry = {
        r.model: r for r in conn.scalars(select(CatalogModel).where(CatalogModel.archived_at.is_(None)))
    }
    primary = conn.scalar(select(NativeBinding.model))
    prepared = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("model"), str) or row["model"] in seen:
            fail("invalid_selection", "选商回读包含重复或无效型号")
        model = row["model"]
        seen.add(model)
        spec = registry.get(model)
        if not spec or not spec.enabled:
            continue
        correct = "native" if model == primary else "market"
        if row.get("source") != correct or row.get("status") not in ("verified", "unavailable"):
            fail("invalid_selection", "选商来源与官方登记不符")
        if row["status"] == "unavailable":
            continue
        ids = row.get("supplier_ids")
        if (
            not isinstance(ids, list)
            or len(ids) > 128
            or not all(positive(i) for i in ids)
            or len(set(ids)) != len(ids)
        ):
            fail("invalid_selection", "无效或重复的商户编号")
        observed, expires = timestamp(row.get("observed_at")), timestamp(row.get("expires_at"))
        if (
            observed > as_of + timedelta(seconds=5)
            or expires <= observed
            or expires - observed > timedelta(seconds=max(spec.ttl_seconds, 3600) + 30)
        ):
            fail("invalid_selection", "选商有效期未通过核验")
        if expires <= now:
            continue
        prepared.append(
            dict(
                model=model,
                source=correct,
                observed_at=observed,
                expires_at=expires,
                as_of=as_of,
                supplier_ids=sorted(ids),
            )
        )
    if prepared:
        statement = insert(ColorSource).values(prepared)
        newer = statement.excluded
        conn.execute(
            statement.on_conflict_do_update(
                index_elements=[ColorSource.model],
                set_={
                    key: getattr(newer, key)
                    for key in ("source", "observed_at", "expires_at", "as_of", "supplier_ids")
                },
                where=(newer.as_of > ColorSource.as_of) & (newer.observed_at >= ColorSource.observed_at),
            )
        )
    return {"updated": reconcile(conn), "registry_matches": True}


def directory(conn, vendors):
    state = conn.get(Catalog, True)
    # Compute selection at read time so an expired feed immediately turns neutral.
    selected = selected_suppliers(conn)
    rows = []
    for color in conn.scalars(select(MerchantColor).order_by(MerchantColor.supplier_id)):
        active = color.supplier_id in selected
        rows.append(
            {
                "supplier_id": color.supplier_id,
                "color": color.color,
                "color_origin": color.color_origin,
                "color_palette_version": color.color_palette_version,
                "selected": active,
                "display_color": color.color if active else NEUTRAL,
            }
        )
    return {
        "version": 1,
        "revision": state.color_revision,
        "registry_revision": state.revision,
        "neutral": NEUTRAL,
        "vendors": vendors,
        "merchants": rows,
    }


def override(conn, data):
    updates = data.get("merchants")
    if (
        set(data) != {"expected_revision", "merchants"}
        or not isinstance(updates, list)
        or not 1 <= len(updates) <= 128
    ):
        fail("invalid_colors", "每次可更新 1 至 128 个已登记商户的色值")
    stored = {row.supplier_id: row for row in conn.scalars(select(MerchantColor))}
    directory = {sid: row.color for sid, row in stored.items()}
    changed = {}
    seen = set()
    for row in updates:
        if not isinstance(row, dict) or set(row) != {"supplier_id", "color"}:
            fail("invalid_colors", "颜色设置字段无效")
        sid = row["supplier_id"]
        raw = row["color"]
        if (
            not positive(sid)
            or sid in seen
            or sid not in directory
            or not isinstance(raw, str)
            or not HEX.fullmatch(raw)
        ):
            fail("invalid_colors", "请使用已登记的商户编号与六位十六进制颜色")
        seen.add(sid)
        color = raw.lower()
        if color != directory[sid] and (contrast(color) < 3 or distance(color, NEUTRAL) < 0.055**2):
            fail("color_contrast", "颜色需要与图表背景和未选灰色有足够区分")
        if color != directory[sid] or stored[sid].color_origin != "operator":
            changed[sid] = color
    if not changed:
        return
    prospective = {**directory, **changed}
    if len(set(prospective.values())) != len(prospective):
        fail("color_collision", "此颜色已分配给其他商户", 409)
    for sid, color in changed.items():
        if color != directory[sid] and any(
            distance(color, existing) < 0.045**2 for peer, existing in prospective.items() if peer != sid
        ):
            fail("color_contrast", "新颜色与已登记商户的保留色过于接近")
    for sid, color in changed.items():
        row = stored[sid]
        row.color = color
        row.color_origin = "operator"
        row.color_palette_version = 0
    conn.get(Catalog, True).color_revision += 1
