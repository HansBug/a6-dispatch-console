"""Initialize operator-owned controller configuration and a separate observer credential."""

import argparse
import json
import os
from pathlib import Path
import secrets
import tempfile

from dispatch.a6_provision import check_private, private_read, store_private, sync_dir
from dispatch.dispatch_config import ACTIVE_MODEL, CHANNEL_ID, GROUP_ID
from dispatch.portfolio.registry import default_book

CODE = Path(__file__).resolve().parents[1]


def template(name):
    return json.loads((CODE / name).read_text(encoding="utf-8"))


def initialize_reader(path):
    """Install the reader's secret once, so concurrent starts and retries share one identity."""
    with tempfile.NamedTemporaryFile(mode="w", encoding="ascii", dir=path.parent, delete=False) as handle:
        tmp = Path(handle.name)
        try:
            handle.write("SUB2API_ADMIN_KEY=" + secrets.token_urlsafe(48) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
            try:
                os.link(tmp, path)
                sync_dir(path.parent)
            except FileExistsError:
                pass
        finally:
            tmp.unlink(missing_ok=True)
    check_private(path)


def initialize(root):
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    private, state = root / "private", root / "state"
    for directory in (private, state, state / "portfolio"):
        directory.mkdir(mode=0o700, exist_ok=True)
        check_private(directory, directory=True)

    policy = template("policy.json")
    policy["model"] = ACTIVE_MODEL
    monitor = template("monitor/monitor.example.json")
    monitor.update(group_id=GROUP_ID, channel_id=CHANNEL_ID)
    portfolio = default_book(CODE / "portfolio/models.json")
    portfolio.update(allocation_policy="policy.json", selector_preferences="portfolio-preferences.json")
    documents = {
        "policy.json": policy,
        "monitor.json": monitor,
        "continuous-preferences.json": template("monitor/continuous-preferences.json"),
        "portfolio-preferences.json": template("monitor/selector-preferences.json"),
        "portfolio.json": portfolio,
    }
    for name, value in documents.items():
        try:
            store_private(private / name, value)
        except FileExistsError:
            check_private(private / name)
    current_monitor = private_read(private / "monitor.json")
    current_policy = private_read(private / "policy.json")
    if (current_monitor["group_id"], current_monitor["channel_id"], current_policy["model"]) != (
        GROUP_ID, CHANNEL_ID, ACTIVE_MODEL
    ):
        raise ValueError("the existing configuration and the active model/group/channel environment differ")
    initialize_reader(private / "sub2-read.env")
    return root


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=os.environ.get("A6_APP_ROOT"), required="A6_APP_ROOT" not in os.environ)
    args = parser.parse_args()
    os.umask(0o077)
    destination = initialize(args.root)
    print(f"Controller configuration is in {destination / 'private'}")
