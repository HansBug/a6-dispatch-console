#!/usr/bin/env python3
"""Collect, solve, or supply a reconciler with inventory-constrained allocation plans."""

import argparse
import csv
import datetime as dt
import io
import json
import os
import sys
import time
from collections import defaultdict
from pathlib import Path

from dispatch.market import fetch, load_snapshot, save_snapshot
from dispatch.optimize import local_stats, solve


def atomic(path, text):
    path = Path(path)
    temp = path.with_name("." + path.name + "." + str(os.getpid()) + ".tmp")
    temp.write_text(text, encoding="utf-8")
    os.replace(temp, path)


def products(folder, plan, rows):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    selected = {r["listing_id"]: r for r in plan["accounts"]}
    if not rows:
        raise ValueError("cannot export an empty listing inventory")
    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, fieldnames=list(rows[0]) + ["role", "share"])
    writer.writeheader()
    for row in rows:
        hit = selected.get(row["listing_id"], {})
        fields = {
            k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v)
            for k, v in row.items()
        }
        writer.writerow(
            dict(
                fields,
                role=hit.get(
                    "role", "excluded" if row["exclusions"] else "not_selected"
                ),
                share=hit.get("share", 0),
            )
        )
    atomic(folder / "candidates.csv", buf.getvalue())
    by_supplier = defaultdict(list)
    for row in rows:
        by_supplier[row["supplier_id"]].append(row)
    suppliers = io.StringIO(newline="")
    writer = csv.DictWriter(
        suppliers,
        fieldnames=[
            "supplier_id",
            "listing_count",
            "eligible_listings",
            "badges",
            "listing_ids",
            "channel_ids",
            "selected_listing",
            "selected_channel",
            "role",
            "share",
        ],
    )
    writer.writeheader()
    for supplier, items in sorted(by_supplier.items()):
        chosen = [
            selected[r["listing_id"]] for r in items if r["listing_id"] in selected
        ]
        if len(chosen) > 1:
            raise ValueError("a supplier has more than one selected channel")
        pick = chosen[0] if chosen else {}
        writer.writerow(
            dict(
                supplier_id=supplier,
                listing_count=len(items),
                eligible_listings=sum(not r["exclusions"] for r in items),
                badges="|".join(sorted({r["badge"] for r in items})),
                listing_ids="|".join(str(r["listing_id"]) for r in items),
                channel_ids="|".join(str(r["channel_id"]) for r in items),
                selected_listing=pick.get("listing_id"),
                selected_channel=pick.get("channel_id"),
                role=pick.get("role", "unselected"),
                share=pick.get("share", 0),
            )
        )
    atomic(folder / "suppliers.csv", suppliers.getvalue())
    atomic(
        folder / "plan.json",
        json.dumps(plan, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("--model", required=True)
    f.add_argument("--out", required=True)
    for name in ["solve", "produce"]:
        c = sub.add_parser(name)
        c.add_argument("--policy", required=True)
        c.add_argument("--telemetry")
        if name == "solve":
            c.add_argument("--snapshot", required=True)
            c.add_argument("--out", required=True)
            c.add_argument(
                "--previous",
                help="revalidate the previous published plan with configured hysteresis",
            )
        else:
            c.add_argument("--max-snapshot-age", type=int, default=600)
    args = parser.parse_args()
    if args.cmd == "fetch":
        d = fetch(args.model)
        save_snapshot(args.out, d)
        print(
            json.dumps(
                {
                    k: d[k]
                    for k in (
                        "model",
                        "asof",
                        "asof_end",
                        "exact_listings",
                        "fetched_at",
                    )
                }
            )
        )
        return
    p = json.loads(Path(args.policy).read_text())
    inventory = None
    telemetry = args.telemetry
    previous = None
    if args.cmd == "produce":
        job = json.load(sys.stdin)
        if not isinstance(job.get("inventory"), list):
            raise ValueError("controller inventory is required")
        inventory = job["inventory"]
        previous = (job.get("previous_models") or {}).get(p["model"])
        telemetry = telemetry or (job.get("telemetry") or {}).get("path")
        d = fetch(p["model"])
        age = time.time() - d["asof"]
        if not -30 <= age <= args.max_snapshot_age:
            raise ValueError("unfresh A6 snapshot")
    else:
        d = load_snapshot(args.snapshot)
        if args.previous:
            previous = json.loads(Path(args.previous).read_text())
    events = local_stats(telemetry, p["model"], d["asof_end"], p)
    plan, rows = solve(d, p, events, inventory, previous=previous)
    if args.cmd == "produce":
        stamp = dt.datetime.fromtimestamp(d["asof"], dt.timezone.utc).isoformat()
        print(json.dumps({"observed_at": stamp, "policies": [plan]}, allow_nan=False))
    else:
        products(args.out, plan, rows)
        print(
            json.dumps(
                {
                    "feasible": plan["feasible"],
                    "eligible": plan["eligible"],
                    "suppliers": plan["eligible_suppliers"],
                    "accounts": [
                        (
                            r["supplier_id"],
                            r["channel_id"],
                            round(r["share"], 7),
                            r["role"],
                        )
                        for r in plan["accounts"]
                    ],
                    "metrics": plan.get("metrics"),
                    "reason": plan.get("reason"),
                },
                ensure_ascii=False,
            )
        )


if __name__ == "__main__":
    main()
