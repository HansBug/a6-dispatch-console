"""Validate muted assignments and migration from the original PostgreSQL palette."""

import colorsys
import math
import os
import threading
import unittest
import uuid
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from live.workspace_api import domain
from live.workspace_api import merchant_palette as colors

MIGRATIONS = Path(__file__).parent / "migrations"
SUPPLIERS = (2001, 2002, 2003, 2004, 2005, 2006)
ORIGINAL = ("#e82ce8", "#1717d3", "#e82c2c", "#7d0f8a", "#239f23", "#8a280f")


class PaletteTests(unittest.TestCase):
    def test_small_and_extended_palettes_remain_muted_and_legible(self):
        values = colors.allocate(range(1, 49), [])
        self.assertEqual(
            list(values.values())[:6], ["#4d78a0", "#b37963", "#41756d", "#92723c", "#865670", "#81936d"]
        )
        self.assertEqual(len(set(values.values())), len(values))
        for color in values.values():
            self.assertGreaterEqual(colors.contrast(color), 3.1, color)
            self.assertLessEqual(colorsys.rgb_to_hls(*colors.components(color))[2], 0.43, color)
            self.assertLessEqual(math.hypot(*colors.lab(color)[1:]), 0.105, color)
        early = list(values.values())[:6]
        self.assertGreater(
            min(colors.distance(c, v) ** 0.5 for i, c in enumerate(early) for v in early[:i]), 0.072
        )
        stored = [{"supplier_id": sid, "color": c, "selected": False} for sid, c in values.items()]
        self.assertNotIn(colors.allocate([99], stored)[99], set(values.values()))

    def test_curated_preference_yields_to_existing_custom_color(self):
        stored = [{"supplier_id": 1, "color": "#4d78a0", "selected": False}]
        selected = colors.allocate([2, 3], stored)
        self.assertNotIn("#4d78a0", selected.values())
        self.assertEqual(selected, colors.allocate([3, 2], stored))

    def test_expanding_a_long_lived_directory_uses_the_same_muted_gamut(self):
        reserved = set(colors.supplementary())
        first = colors.more_muted_colors(1, reserved)
        second = colors.more_muted_colors(9, reserved | set(first))
        self.assertTrue(first and second)
        self.assertFalse(set(first) & set(second))
        self.assertTrue(all(colors.muted(color) for color in [*first, *second]))


@unittest.skipUnless(os.getenv("A6_CATALOG_TEST_DSN"), "requires disposable PostgreSQL")
class PaletteUpgradeTests(unittest.TestCase):
    def connect(self):
        return psycopg.connect(
            os.environ["A6_CATALOG_TEST_DSN"], options=f"-c search_path={self.schema}", row_factory=dict_row
        )

    def setUp(self):
        self.schema = "palette_" + uuid.uuid4().hex
        with psycopg.connect(os.environ["A6_CATALOG_TEST_DSN"], autocommit=True) as conn:
            conn.execute(sql.SQL("create schema {}").format(sql.Identifier(self.schema)))
        self.addCleanup(self.drop)
        with self.connect() as conn:
            for file in ("001_identity.sql", "020_catalog.sql"):
                conn.execute((MIGRATIONS / file).read_text())
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO ws_merchant_colors(supplier_id,color) VALUES(%s,%s)",
                    [*zip(SUPPLIERS, ORIGINAL), (9999, "#456b79")],
                )

    def drop(self):
        with psycopg.connect(os.environ["A6_CATALOG_TEST_DSN"], autocommit=True) as conn:
            conn.execute(sql.SQL("drop schema {} cascade").format(sql.Identifier(self.schema)))

    def upgrade(self, conn, *audit):
        for action in audit:
            conn.execute("INSERT INTO ws_audit(action) VALUES (%s)", (action,))
        conn.execute((MIGRATIONS / "021_muted_merchant_colors.sql").read_text())

    def palette(self, conn):
        return {
            r["supplier_id"]: (r["color"], r["color_origin"])
            for r in conn.execute(
                "SELECT supplier_id,color,color_origin FROM ws_merchant_colors ORDER BY supplier_id"
            )
        }

    def test_migrate_only_recognized_automatic_prefix_and_replay_once(self):
        with self.connect() as conn:
            self.upgrade(conn, "admin.bootstrap")
        with self.connect() as conn:
            self.assertTrue(domain.refresh_visuals(conn))
            rows = self.palette(conn)
            self.assertEqual(rows[9999], ("#456b79", "legacy_unknown"))
            for sid, old in zip(SUPPLIERS, ORIGINAL):
                self.assertNotEqual(rows[sid][0], old)
                self.assertEqual(rows[sid][1], "automatic")
            revision = domain.get_colors(conn)["revision"]
        with self.connect() as conn:
            self.assertFalse(domain.refresh_visuals(conn))
            self.assertEqual(domain.get_colors(conn)["revision"], revision)
            self.assertEqual(self.palette(conn), rows)
            # Explicitly choosing the current automatic shade records a persistent user preference.
            domain.set_colors(
                conn,
                {"expected_revision": revision, "merchants": [{"supplier_id": 2001, "color": rows[2001][0]}]},
            )
            self.assertEqual(self.palette(conn)[2001], (rows[2001][0], "operator"))
            revision = domain.get_colors(conn)["revision"]
            domain.set_colors(
                conn, {"expected_revision": revision, "merchants": [{"supplier_id": 2001, "color": "#2a3b56"}]}
            )
            domain.refresh_visuals(conn)
            self.assertEqual(self.palette(conn)[2001], ("#2a3b56", "operator"))

    def test_unattributable_historical_edit_preserves_every_existing_color(self):
        with self.connect() as conn:
            self.upgrade(conn, "admin.bootstrap", "colors.update")
            domain.refresh_visuals(conn)
            rows = self.palette(conn)
            self.assertEqual([rows[sid][0] for sid in SUPPLIERS], list(ORIGINAL))
            self.assertEqual({p[1] for p in rows.values()}, {"legacy_unknown"})

    def test_missing_bootstrap_evidence_preserves_legacy_values(self):
        with self.connect() as conn:
            self.upgrade(conn)
            domain.refresh_visuals(conn)
            self.assertEqual(self.palette(conn)[2001], (ORIGINAL[0], "legacy_unknown"))

    def test_legacy_writer_between_schema_upgrade_and_review_is_preserved(self):
        with self.connect() as conn:
            self.upgrade(conn, "admin.bootstrap")
            conn.execute("UPDATE ws_merchant_colors SET color='#2a3b56' WHERE supplier_id=2001")
            conn.execute("INSERT INTO ws_audit(action) VALUES ('colors.update')")
        with self.connect() as conn:
            domain.refresh_visuals(conn)
            rows = self.palette(conn)
            self.assertEqual(rows[2001], ("#2a3b56", "legacy_unknown"))
            self.assertEqual(rows[2002], (ORIGINAL[1], "legacy_unknown"))

    def test_two_restarting_publishers_complete_the_upgrade_once(self):
        with self.connect() as conn:
            self.upgrade(conn, "admin.bootstrap")
        gate = threading.Barrier(2)
        results = []

        def refresh():
            with self.connect() as conn:
                gate.wait()
                results.append(domain.refresh_visuals(conn))

        threads = [threading.Thread(target=refresh) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(8)
        self.assertCountEqual(results, [True, False])
        with self.connect() as conn:
            self.assertEqual(domain.get_colors(conn)["revision"], 2)
            self.assertEqual(len({c for c, _ in self.palette(conn).values()}), 7)
