import json
from pathlib import Path
import tempfile
import unittest

from dispatch.broker import read_broker as rb


class ScopedNativeReaderTest(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.path = Path(t.name) / "owned.json"
        self.row = dict(model=rb.MODEL, account_id=31, supplier_id=41, listing_id=51, channel_id=61)
        self.registry = dict(version=1, model=rb.MODEL, group_id=rb.GROUP, channel_id=rb.CHANNEL, accounts=[self.row])
        self.path.touch(mode=0o600)
        self.path.write_text(json.dumps(self.registry))

    def test_scoped_native_account_skips_secrets_and_rejects_swapped_binding(self):
        scope = rb.owned_accounts(self.path)
        self.assertEqual(rb.route(rb.PREFIX + "accounts/31", scope), ("accounts/31", "", None))
        with self.assertRaises(ValueError):
            rb.route(rb.PREFIX + "accounts/7", scope)
        x = dict(id=31, group_ids=[rb.GROUP], type="apikey", platform="openai",
                 credentials=dict(model_mapping={rb.MODEL:rb.MODEL},api_key="private"),
                 extra=dict(a6_pool={**self.row,"version":1}, a6_dispatch_pending=True, quota_used=0.004))
        view = rb.account_view(x, scope)
        self.assertNotIn("private", json.dumps(view))
        self.assertEqual(view["extra"]["quota_used"], 0.004)
        x["extra"]["a6_pool"]["channel_id"] += 1
        with self.assertRaises(ValueError):
            rb.account_view(x, scope)

    def test_invalid_registry_never_falls_back_to_old_account_ids(self):
        self.path.chmod(0o644)
        with self.assertRaises(ValueError):
            rb.owned_accounts(self.path)
        self.path.chmod(0o600)
        self.registry["accounts"].append({**self.row,"account_id":16})
        self.path.write_text(json.dumps(self.registry))
        with self.assertRaises(ValueError):
            rb.owned_accounts(self.path)


    def test_key_files_reject_empty_duplicate_and_world_readable_values(self):
        path = self.path.with_name("read.env")
        path.touch(mode=0o600)
        key = "local-reader-test"
        path.write_text("SUB2API_ADMIN_KEY=" + key + "\n")
        self.assertEqual(rb.secret(path), key)
        path.chmod(0o644)
        with self.assertRaises(ValueError):
            rb.secret(path)
        path.chmod(0o600)
        for value in ("SUB2API_ADMIN_KEY=\n", "SUB2API_ADMIN_KEY=x\nSUB2API_ADMIN_KEY=y\n"):
            path.write_text(value)
            with self.assertRaises(ValueError):
                rb.secret(path)
