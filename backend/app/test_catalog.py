"""Real PostgreSQL verification: supply A6_CATALOG_TEST_DSN for a disposable database."""

import json
import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from .tests.pg import TestDatabase

from app import domain


class MarketTests(unittest.TestCase):
    def page(self, model, page, size):
        now = int(datetime.now(timezone.utc).timestamp())
        return {
            "query": {
                "model": model,
                "page": page,
                "page_size": size,
                "exclude_unavailable": False,
                "include_seed": True,
                "route_status": "all",
                "supplier_id": 0,
                "channel_id": 0,
            },
            "snapshot_generated_at": now,
            "total": 1,
            "items": [
                {
                    "model_name": model,
                    "test_endpoint": "chat",
                    "listing_id": 11,
                    "supplier_id": 12,
                    "channel_id": 13,
                }
            ],
        }

    def test_protocol_discovery_preserves_exact_case(self):
        with patch.object(domain, '_market_page', self.page):
            proof = domain.validate_model('Model-Fixture-V2', None)
        self.assertEqual((proof['model'], proof['protocol']), ('Model-Fixture-V2', 'chat'))

    def test_local_account_alias_cannot_be_registered(self):
        for value in ('A6-s351-placeholder', 'a6-S32-Test'):
            with self.subTest(value=value), self.assertRaises(domain.DomainError):
                domain.model_id(value)

    def test_market_requires_exact_fresh_protocol_evidence(self):
        with patch.object(domain, "_market_page", self.page):
            self.assertEqual(domain.validate_model("new-model", "chat")["witness"]["supplier_id"], 12)
            with self.assertRaises(domain.DomainError) as mismatch:
                domain.validate_model("new-model", "messages")
            self.assertEqual(mismatch.exception.code, "protocol_not_listed")
        for modify in (
            lambda d: d.update(stale=True),
            lambda d: d.update(snapshot_generated_at=1),
            lambda d: d["query"].update(model="wrong"),
        ):

            def read(m, p, s, change=modify):
                data = self.page(m, p, s)
                change(data)
                return data

            with patch.object(domain, "_market_page", read), self.assertRaises(domain.DomainError) as bad:
                domain.validate_model("new-model", "chat")
            self.assertEqual(bad.exception.status_code, 503)

        def prefix(m, p, s):
            data = self.page(m, p, s)
            data["items"][0]["model_name"] = m + "-variant"
            return data

        with patch.object(domain, "_market_page", prefix), self.assertRaises(domain.DomainError) as absent:
            domain.validate_model("new-model", "chat")
        self.assertEqual(absent.exception.code, "model_not_listed")

    def test_stale_search_is_only_a_locator_for_an_independently_fresh_exact_listing(self):
        def search(model, page, size, *, supplier=None, channel=None):
            result = self.page(model, page, size)
            if supplier:
                result["query"].update(supplier_id=supplier, channel_id=channel)
            else:
                result["stale"] = True
            return result

        with patch.object(domain, "_market_page", search):
            proof = domain.validate_model("new-model", "chat")
        self.assertEqual(proof["basis"], "exact_listing")
        self.assertEqual(proof["witness"], {"supplier_id": 12, "channel_id": 13, "listing_id": 11})


@unittest.skipUnless(os.getenv("A6_CATALOG_TEST_DSN"), "requires disposable PostgreSQL")
class CatalogTests(unittest.TestCase):
    def connect(self):
        return self.database.sessions.begin()

    def setUp(self):
        self.database = TestDatabase(os.environ['A6_CATALOG_TEST_DSN'])
        self.addCleanup(self.database.close)
        self.database.apply_legacy()
        # Existing registry rows receive procurement state in the same upgrade as production.
        with self.database.raw() as db:
            db.execute("INSERT INTO ws_native_binding VALUES (true,'example-model','responses','other',1,1)")
            db.execute("""INSERT INTO ws_models(model,display_name,protocol,mode,vendor,group_id,channel_id,revision)
                          VALUES ('example-model','example-model','responses','active','other',1,1,1)""")
            db.execute("""INSERT INTO ws_models(model,display_name,protocol,mode,vendor,revision)
                          VALUES ('sample-watch','Watch fixture','responses','watch_only','other',1),
                                 ('sample-chat','Chat fixture','chat','watch_only','other',1)""")
            db.execute('INSERT INTO ws_model_names SELECT model,model FROM ws_models')
            db.execute('INSERT INTO ws_model_history(revision,model,snapshot) SELECT revision,model,to_jsonb(m) FROM ws_models m')
        self.database.upgrade()
        with self.connect() as db:
            domain.bootstrap_catalog(db)
        self.mock = patch.object(domain, '_market_page', MarketTests().page)
        self.mock.start()
        self.addCleanup(self.mock.stop)

    def test_bootstrap_mutate_archive_restore_and_materialize(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.connect() as conn:
                initial = domain.list_models(conn)
                self.assertEqual(initial["models"][0]["model"], "example-model")
                self.assertEqual(len(initial["models"]), 3)
                rev = initial["revision"]
                row = domain.create_model(
                    conn,
                    {
                        "expected_revision": rev,
                        "model": "new-model",
                        "protocol": "chat",
                        "display_name": "New",
                        "vendor": "other",
                        "aliases": ["new-alias"],
                        "interval_seconds": 90,
                    },
                )
                self.assertNotIn('mode', row['model'])
                self.assertFalse(row['model']['exposure']['desired'])
                self.assertEqual(row['allocation']['status'], 'queued')
            with self.connect() as conn:
                domain.materialize(conn, Path(directory))
                p = Path(directory) / "models.json"
                config = json.loads(p.read_text())
                self.assertIn("new-model", [r["model"] for r in config["models"]])
                self.assertEqual(config["revision"], rev + 1)
                mtime = p.stat().st_mtime_ns
                domain.materialize(conn, Path(directory))
                self.assertEqual(p.stat().st_mtime_ns, mtime)
            with self.connect() as conn:
                disabled = domain.update_model(
                    conn, "new-model", {"expected_revision": rev + 1, "enabled": False}
                )
                self.assertIs(disabled["model"]["enabled"], False)
                domain.delete_model(conn, "new-model", {"expected_revision": rev + 2})
            with self.connect() as conn:
                domain.materialize(conn, Path(directory))
                book = json.loads(p.read_text())
                self.assertIn("new-model", [r["model"] for r in book["archived_models"]])
                self.assertNotIn("new-model", [r["model"] for r in book["models"]])
                with self.assertRaises(domain.DomainError):
                    domain.update_model(
                        conn, "example-model", {"expected_revision": rev + 3, "enabled": False}
                    )
                restored = domain.create_model(
                    conn,
                    {
                        "expected_revision": rev + 3,
                        "model": "new-model",
                        "protocol": "chat",
                        "display_name": "Again",
                        "vendor": "other",
                    },
                )
                self.assertEqual(restored["model"]["model"], "new-model")
                self.assertEqual(restored["model"]["interval_seconds"], 90)
                self.assertEqual(restored["model"]["aliases"], ["new-alias"])

    def test_existing_native_binding_survives_restart_and_rejects_rebinding(self):
        with self.connect() as conn:
            domain.bootstrap_catalog(conn)
            with patch.object(domain, "GROUP_ID", domain.GROUP_ID + 1), self.assertRaises(RuntimeError):
                domain.bootstrap_catalog(conn)
            with self.assertRaises(IntegrityError), conn.begin_nested():
                conn.execute(text("UPDATE ws_models SET group_id=group_id+1 WHERE group_id IS NOT NULL"))
            count = conn.scalar(text("SELECT count(*) FROM ws_native_binding"))
            self.assertEqual(count, 1)

    def test_registry_reports_unavailable_when_a_model_has_lost_its_publication_record(self):
        with self.database.raw() as db:
            db.execute("DELETE FROM ws_model_exposures WHERE model='sample-chat'")
        with self.connect() as db, self.assertRaises(domain.DomainError) as missing:
            domain.list_models(db)
        self.assertEqual(missing.exception.status_code, 503)

    def test_registration_rolls_back_if_procurement_cannot_queue_it(self):
        data = {'expected_revision': 1, 'model': 'pending-model', 'protocol': 'chat'}
        with self.assertRaisesRegex(RuntimeError, 'queue unavailable'):
            with patch.object(domain.procurement, 'catalog_changed', side_effect=RuntimeError('queue unavailable')), self.connect() as db:
                domain.create_model(db, data)
        with self.database.raw() as db:
            for table in ('ws_models', 'ws_model_history', 'ws_model_names', 'ws_procurement_state'):
                self.assertEqual(db.execute(f"SELECT count(*) AS n FROM {table} WHERE model='pending-model'").fetchone()['n'], 0)
            self.assertEqual(db.execute('SELECT revision FROM ws_catalog').fetchone()['revision'], 1)

    def test_primary_model_can_be_archived_after_native_closure(self):
        with self.database.raw() as db:
            db.execute("UPDATE ws_model_exposures SET desired=false,effective=false,status='off',checked_at=now() WHERE model='example-model'")
        with tempfile.TemporaryDirectory() as directory, self.connect() as db:
            result = domain.delete_model(db, 'example-model', {'expected_revision': 1})
            self.assertFalse(result['model']['enabled'])
            self.assertEqual(result['allocation']['status'], 'paused')
            domain.materialize(db, directory)
            document = json.loads((Path(directory) / 'models.json').read_text())
            self.assertFalse(any(r['model'] == 'example-model' for r in document['models']))
            archived, = document['archived_models']
            self.assertEqual((archived['model'], archived['mode'], archived['enabled']), ('example-model', 'active', False))

    def test_concurrent_cas_and_protected_aliases(self):
        with self.connect() as conn:
            revision = domain.list_models(conn)["revision"]
        gate = threading.Barrier(2)
        results = []

        def compete(label):
            try:
                with self.connect() as conn:
                    gate.wait()
                    domain.update_model(
                        conn, "sample-watch", {"expected_revision": revision, "display_name": label}
                    )
                results.append("ok")
            except domain.DomainError as exc:
                results.append(exc.code)

        a, b = [threading.Thread(target=compete, args=(label,)) for label in ("A", "B")]
        a.start()
        b.start()
        a.join(8)
        b.join(8)
        self.assertCountEqual(results, ["ok", "revision_conflict"])
        with self.connect() as conn, self.assertRaises(domain.DomainError):
            domain.update_model(
                conn, "sample-watch", {"expected_revision": revision + 1, "aliases": ["example-model"]}
            )

    def test_market_validation_releases_global_writers_and_conflicting_add_rolls_back(self):
        waiting, resume = threading.Event(), threading.Event()
        result = []

        def slow_proof(model, protocol):
            waiting.set()
            resume.wait(5)
            return {"vendor": "openai", "market_brand": "OpenAI"}

        def add():
            try:
                with self.connect() as conn:
                    domain.create_model(
                        conn, {"expected_revision": 1, "model": "new-model", "protocol": "chat"}
                    )
            except domain.DomainError as exc:
                result.append(exc.code)

        with patch.object(domain, "validate_model", slow_proof):
            thread = threading.Thread(target=add)
            thread.start()
            self.assertTrue(waiting.wait(3))
            with self.connect() as conn:
                conn.execute(text("SET LOCAL lock_timeout = '750ms'"))
                domain.update_model(conn, "sample-watch", {"expected_revision": 1, "interval_seconds": 60})
            resume.set()
            thread.join(5)
        self.assertEqual(result, ["revision_conflict"])
        with self.connect() as conn:
            self.assertEqual(conn.scalar(text("SELECT count(*) FROM ws_models")), 3)
            self.assertEqual(conn.scalar(text("SELECT count(*) FROM ws_model_history")), 4)

    def test_expired_failed_source_turns_neutral_while_identity_survives(self):
        then = datetime.now(timezone.utc) - timedelta(seconds=2)
        with self.connect() as conn:
            domain.sync_visuals(conn, self.envelope([19], [27], then))
            previous = domain.get_colors(conn)
            conn.execute(text("""UPDATE ws_color_sources SET observed_at=now()-interval '10 minutes',
                            expires_at=now()-interval '1 minute' WHERE model='sample-watch'"""))
        with self.connect() as conn:
            self.assertTrue(domain.refresh_visuals(conn))
            changed = domain.get_colors(conn)
            self.assertGreater(changed["revision"], previous["revision"])
            sleepy = next(r for r in changed["merchants"] if r["supplier_id"] == 27)
            self.assertFalse(sleepy["selected"])
            self.assertEqual(sleepy["display_color"], changed["neutral"])
            self.assertNotEqual(sleepy["color"], changed["neutral"])
            self.assertFalse(domain.refresh_visuals(conn))

    def test_real_vendor_inference_and_bounded_materialization_recovery(self):
        def classify(m, p, s):
            row = MarketTests().page(m, p, s)
            row["items"][0]["brand"] = "Mistral"
            return row

        data = {"expected_revision": 1, "model": "observed-model", "protocol": "chat"}
        with patch.object(domain, "_market_page", classify), self.connect() as conn:
            with self.assertRaises(domain.DomainError) as wrong:
                domain.create_model(conn, {**data, "vendor": "openai"})
            self.assertEqual(wrong.exception.code, "vendor_mismatch")
            created = domain.create_model(conn, data)["model"]
            self.assertEqual((created["vendor"], created["vendor_name"]), ("other", "Mistral"))
        with tempfile.TemporaryDirectory() as root, self.connect() as conn:
            folder = Path(root)
            original = domain.replace_json

            def interrupt(path, name, payload):
                if name == "colors.json":
                    raise OSError("simulated interrupted volume")
                original(path, name, payload)

            with patch.object(domain, "replace_json", interrupt), self.assertRaises(OSError):
                domain.materialize(conn, folder)
            self.assertTrue((folder / "models.json").exists())
            self.assertFalse((folder / "colors.json").exists())
            domain.materialize(conn, folder)
            registry = json.loads((folder / "models.json").read_text())
            directory = json.loads((folder / "colors.json").read_text())
            self.assertEqual(registry["revision"], directory["registry_revision"])

    def envelope(self, native, watch, time=None, watch_status="verified", ttl=300):
        now = time or datetime.now(timezone.utc)

        def entry(m, source, ids, status):
            return {
                "model": m,
                "source": source,
                "status": status,
                "supplier_ids": ids,
                "observed_at": now.isoformat(),
                "expires_at": (now + timedelta(seconds=ttl)).isoformat(),
            }

        return {
            "version": 1,
            "registry_revision": 1,
            "as_of": now.isoformat(),
            "models": [
                entry("example-model", "native", native, "verified"),
                entry("sample-watch", "market", watch, watch_status),
            ],
        }

    def test_persistent_global_colors_and_explicit_deselection(self):
        t = datetime.now(timezone.utc) - timedelta(seconds=5)
        with self.connect() as conn:
            domain.sync_visuals(conn, self.envelope([101, 102], [101, 103], t))
            first = domain.get_colors(conn)
            directory = {r["supplier_id"]: r["color"] for r in first["merchants"]}
            self.assertEqual(set(directory), {101, 102, 103})
            self.assertEqual(len(set(directory.values())), 3)
            self.assertTrue(all(r["selected"] for r in first["merchants"]))
        with self.connect() as conn:
            domain.sync_visuals(
                conn, self.envelope([101, 104], [], t + timedelta(seconds=1), watch_status="unavailable")
            )
            rows = {r["supplier_id"]: r for r in domain.get_colors(conn)["merchants"]}
            self.assertFalse(rows[102]["selected"])
            self.assertTrue(rows[103]["selected"])
            self.assertEqual(rows[102]["color"], directory[102])
            self.assertNotIn(rows[104]["color"], directory.values())
            domain.sync_visuals(conn, self.envelope([], [], t + timedelta(seconds=2)))
            self.assertFalse(any(r["selected"] for r in domain.get_colors(conn)["merchants"]))
            stale = self.envelope([102], [103], t)
            domain.sync_visuals(conn, stale)
            self.assertFalse(any(r["selected"] for r in domain.get_colors(conn)["merchants"]))
            domain.sync_visuals(conn, self.envelope([102], [101], t + timedelta(seconds=3)))
            resumed = domain.get_colors(conn)
            self.assertEqual(
                {r["supplier_id"]: r["color"] for r in resumed["merchants"] if r["selected"]},
                {i: directory[i] for i in (101, 102)},
            )
            with self.assertRaises(domain.DomainError):
                domain.set_colors(
                    conn,
                    {
                        "expected_revision": resumed["revision"],
                        "merchants": [{"supplier_id": 102, "color": directory[101]}],
                    },
                )
            out = domain.set_colors(
                conn,
                {
                    "expected_revision": resumed["revision"],
                    "merchants": [{"supplier_id": 102, "color": "#293d5e"}],
                },
            )
            self.assertEqual(next(r["color"] for r in out["merchants"] if r["supplier_id"] == 102), "#293d5e")
