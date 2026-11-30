"""Durable supplier identities shared by every model, chart, and purchase view."""

import re
from datetime import datetime, timedelta, timezone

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


def review_legacy(conn, stored):
    pending = [r for r in stored if r["color_origin"] == "legacy_review"]
    if not pending:
        return False
    # A v1 writer could have committed an explicit edit between the schema
    # upgrade and this first publisher pass. Re-check under the same catalog lock.
    has_audit = conn.execute("SELECT to_regclass('ws_audit') IS NOT NULL AS present").fetchone()["present"]
    auditable = (
        has_audit
        and conn.execute("""
        SELECT EXISTS(SELECT 1 FROM ws_audit WHERE action='admin.bootstrap')
          AND NOT EXISTS(SELECT 1 FROM ws_audit WHERE action='colors.update') AS trusted
    """).fetchone()["trusted"]
    )
    proven = original_automatic_prefix({r["color"] for r in pending}) if auditable else set()
    replace_ids = {r["supplier_id"] for r in pending if r["color"] in proven}
    reserved = [r for r in stored if r["supplier_id"] not in replace_ids]
    muted = allocate(replace_ids, reserved)
    conn.execute(
        "UPDATE ws_merchant_colors SET color_origin='legacy_unknown' WHERE color_origin='legacy_review'"
    )
    if muted:
        with conn.cursor() as cur:
            cur.executemany(
                """UPDATE ws_merchant_colors SET color=%s,color_origin='automatic',
                               color_palette_version=%s WHERE supplier_id=%s""",
                [(value, PALETTE_VERSION, sid) for sid, value in muted.items()],
            )
        for r in stored:
            if r["supplier_id"] in muted:
                r["color"] = muted[r["supplier_id"]]
    return bool(muted)


def reconcile(conn):
    desired = {
        row["id"]
        for row in conn.execute("""SELECT DISTINCT unnest(s.supplier_ids) AS id
                FROM ws_color_sources s JOIN ws_models m USING(model)
                WHERE m.enabled AND m.archived_at IS NULL AND s.expires_at>clock_timestamp()""")
    }
    stored = conn.execute(
        "SELECT supplier_id,color,selected,color_origin FROM ws_merchant_colors ORDER BY supplier_id"
    ).fetchall()
    recolored = review_legacy(conn, stored)
    old = {r["supplier_id"] for r in stored if r["selected"]}
    if desired == old and not recolored:
        return False
    known = {r["supplier_id"] for r in stored}
    new = allocate(desired - known, stored)
    if new:
        with conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO ws_merchant_colors(supplier_id,color,color_origin,color_palette_version)
                   VALUES(%s,%s,'automatic',%s)""",
                [(sid, c, PALETTE_VERSION) for sid, c in new.items()],
            )
    conn.execute(
        """UPDATE ws_merchant_colors SET selected=(supplier_id=ANY(%s::bigint[]))
                    WHERE selected IS DISTINCT FROM (supplier_id=ANY(%s::bigint[]))""",
        (list(desired), list(desired)),
    )
    conn.execute("UPDATE ws_catalog SET color_revision=color_revision+1 WHERE singleton")
    return True


def drop_source(conn, model):
    conn.execute("DELETE FROM ws_color_sources WHERE model=%s", (model,))
    reconcile(conn)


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
        r["model"]: r
        for r in conn.execute(
            "SELECT model,mode,enabled,ttl_seconds FROM ws_models WHERE archived_at IS NULL"
        )
    }
    prepared = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("model"), str) or row["model"] in seen:
            fail("invalid_selection", "选商回读包含重复或无效型号")
        model = row["model"]
        seen.add(model)
        spec = registry.get(model)
        if not spec or not spec["enabled"]:
            continue
        correct = "native" if spec["mode"] == "active" else "market"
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
            or expires - observed > timedelta(seconds=max(spec["ttl_seconds"], 3600) + 30)
        ):
            fail("invalid_selection", "选商有效期未通过核验")
        if expires <= now:
            continue
        prepared.append((model, correct, observed, expires, as_of, sorted(ids)))
    if prepared:
        with conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO ws_color_sources(model,source,observed_at,expires_at,as_of,supplier_ids)
                VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT(model) DO UPDATE SET source=excluded.source,
                observed_at=excluded.observed_at,expires_at=excluded.expires_at,as_of=excluded.as_of,supplier_ids=excluded.supplier_ids
                WHERE excluded.as_of>ws_color_sources.as_of AND excluded.observed_at>=ws_color_sources.observed_at""",
                prepared,
            )
    return {"updated": reconcile(conn), "registry_matches": True}


def directory(conn, vendors):
    state = conn.execute("SELECT color_revision,revision FROM ws_catalog WHERE singleton").fetchone()
    # Source expiry is evaluated even when the background subscriber is temporarily offline.
    rows = conn.execute("""SELECT c.supplier_id,c.color,c.color_origin,c.color_palette_version, EXISTS(
        SELECT 1 FROM ws_color_sources s JOIN ws_models m USING(model)
        WHERE c.supplier_id=ANY(s.supplier_ids) AND s.expires_at>statement_timestamp()
        AND m.enabled AND m.archived_at IS NULL) AS selected FROM ws_merchant_colors c ORDER BY c.supplier_id""").fetchall()
    for row in rows:
        row["display_color"] = row["color"] if row["selected"] else NEUTRAL
    return {
        "version": 1,
        "revision": state["color_revision"],
        "registry_revision": state["revision"],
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
    stored = conn.execute("SELECT supplier_id,color,color_origin FROM ws_merchant_colors").fetchall()
    directory = {r["supplier_id"]: r["color"] for r in stored}
    origins = {r["supplier_id"]: r["color_origin"] for r in stored}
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
        if color != directory[sid] or origins[sid] != "operator":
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
    with conn.cursor() as cur:
        cur.executemany(
            """UPDATE ws_merchant_colors SET color=%s,color_origin='operator',color_palette_version=0
               WHERE supplier_id=%s""",
            [(c, sid) for sid, c in changed.items()],
        )
    conn.execute("UPDATE ws_catalog SET color_revision=color_revision+1 WHERE singleton")
