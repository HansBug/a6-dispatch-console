import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from dispatch.dispatch_config import ACTIVE_MODEL, CHANNEL_ID, GROUP_ID
from dispatch.monitor.configure import initialize
from dispatch.monitor.runner import Settings, current_status
from dispatch.portfolio import registry, worker
from dispatch import reconcile as rc


class ControllerConfiguration(unittest.TestCase):
    def test_private_setup_and_dry_status(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            initialize(root)
            reader = root / "private/sub2-read.env"
            secret = reader.read_bytes()
            self.assertEqual(reader.stat().st_mode & 0o777, 0o600)
            settings = Settings(root / "private/monitor.json", readonly=True)
            self.assertEqual((settings.model, settings.group, settings.data["channel_id"]),
                             (ACTIVE_MODEL, GROUP_ID, CHANNEL_ID))
            self.assertTrue(settings.policy["continuity_first"])
            self.assertEqual(current_status(settings)["policy_lease"]["state"], "missing")
            policy = root / "private/policy.json"
            preferences = json.loads(policy.read_text())
            preferences["forecast_attempts_per_hour"] = 7
            rc.atomic_json(policy, preferences)
            initialize(root)
            self.assertEqual(reader.read_bytes(), secret)
            self.assertEqual(rc.read_json(policy)["forecast_attempts_per_hour"], 7)

    def test_portfolio_uses_the_same_scope_and_records_failed_read_as_unavailable(self):
        with TemporaryDirectory() as temporary:
            root = initialize(Path(temporary))
            folder = root / "state/portfolio"
            book = worker.Portfolio(root / "private/portfolio.json", folder)
            packaged = worker.Portfolio(worker.BOOK, root / "state/packaged-default")
            self.assertEqual(packaged.models[0]["model"], ACTIVE_MODEL)
            active, = book.models
            self.assertEqual((active["model"], active["group_id"], active["channel_id"]),
                             (ACTIVE_MODEL, GROUP_ID, CHANNEL_ID))
            self.assertEqual(book.policy(active)["model"], ACTIVE_MODEL)
            with patch.object(book.public, "collect", side_effect=ValueError("unavailable")):
                book.cycle(active)
            current = rc.read_json(folder / "models" / registry.key_for(ACTIVE_MODEL) / "current.json")
            self.assertEqual(current["market_status"], "source_unavailable")
            self.assertIsNone(current["observed_at"])
