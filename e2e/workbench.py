"""Exercise the shipped Vue, API and queue worker against a private Compose project."""

import argparse
import hashlib
import json
import math
import os
import secrets
import subprocess
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


CATALOG = "/api/workspace/models"
MODELS = {
    "Acme-Responses.1": "responses",
    "Orbit-Chat.2": "chat",
    "nova-messages.3": "messages",
}


def compose(*args, stdin=None):
    return subprocess.run(
        ["docker", "compose", "--env-file", "/dev/null", *args],
        input=stdin, stdout=subprocess.PIPE, check=True, text=True, timeout=120,
    ).stdout.strip()


def fixture(action):
    return json.loads(compose("exec", "-T", "e2e-market", "python", "/fixture/market.py", action))


def credentials(page, base):
    return page.context.request.get(base + "/api/session").json()


def api(page, base, method, path, *, expected=200, body=None, csrf=None):
    headers = {"Origin": base}
    if csrf is not None:
        headers["X-CSRF-Token"] = csrf
    response = page.context.request.fetch(base + path, method=method, data=body, headers=headers)
    assert response.status == expected, (method, path, response.status, expected)
    return response.json()


def login(page, base, name, password):
    page.goto(base)
    expect(page.get_by_role("heading", name="登录工作区")).to_be_visible()
    page.get_by_label("用户名").fill(name)
    page.get_by_label("密码").fill(password)
    page.get_by_role("button", name="登录", exact=True).click()
    expect(page).to_have_url(base + "/")
    token_info = credentials(page, base)
    assert token_info["user"]["username"] == name
    cookie = next(c for c in page.context.cookies() if c["name"] == "a6_workspace_session")
    assert cookie["httpOnly"] and cookie["sameSite"] == "Strict"
    return token_info["csrf_token"]


def register(page, base, model):
    page.get_by_role("link", name="添加模型", exact=True).first.click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_label("精确型号").fill(model)
    with page.expect_response(lambda r: r.url == base + CATALOG and r.request.method == "POST") as result:
        dialog.get_by_role("button", name="添加模型", exact=True).click()
    assert result.value.status == 201, (model, result.value.status)
    assert "protocol" not in result.value.request.post_data_json
    saved = result.value.json()
    identity = (saved["model"]["model"], saved["model"]["protocol"])
    assert identity == (model, MODELS[model]), (identity, (model, MODELS[model]))
    assert saved["model"].get("mode") != "watch_only"
    assert saved["allocation"]["status"] == "queued"
    assert saved["allocation"]["exposure"]["desired"] is False
    expect(page).to_have_url(base + "/#model/" + model + "/overview")
    expect(page.get_by_role("heading", name=model, exact=True)).to_be_visible()


def read_until(page, base, model, predicate, *, timeout=90):
    path = f"{CATALOG}/{model}/allocation"
    deadline = time.monotonic() + timeout
    while True:
        data = api(page, base, "GET", path)
        if predicate(data):
            return data
        if time.monotonic() >= deadline:
            latest = data.get("latest") or {}
            raise AssertionError((model, data.get("status"), latest.get("reason"), data.get("exposure")))
        page.wait_for_timeout(300)


def shares(allocation, model):
    run = allocation["latest"]
    plan = run["plan"]
    assert run["status"] == "ready" and plan["feasible"]
    assert (plan["model"], plan["protocol"]) == (model, MODELS[model])
    selected = {a["supplier_id"]: a["share"] for a in plan["accounts"] if a["share"] > 0}
    assert len(selected) >= 2 and math.isclose(sum(selected.values()), 1, abs_tol=1e-6), selected
    market_rows = run["evidence"]["market"]["listings"]
    known = {(a["supplier_id"], a["channel_id"], a["listing_id"])
             for a in market_rows if a["model"] == model and a["protocol"] == MODELS[model]}
    assert all((a["supplier_id"], a["channel_id"], a["listing_id"]) in known for a in plan["accounts"])
    assert all(a.get("model", model) == model for a in plan["accounts"])
    assert allocation["last_success"]["id"] == run["id"]
    return selected


def expect_allocation(page, run_shares):
    table = page.get_by_role("table", name="预计采购分配")
    expect(table).to_be_visible(timeout=30000)
    for supplier, fraction in run_shares.items():
        row = table.get_by_role("row").filter(has_text=f"Fixture merchant {supplier}")
        expect(row).to_have_count(1)
        share_cell = row.get_by_role("cell").nth(1)
        percent = (Decimal(str(fraction)) * 100).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
        displayed = format(percent, "f").rstrip("0").rstrip(".")
        # A revisited model can render its cached plan while Vue fetches the newly committed revision.
        expect(share_cell).to_have_text(f"{displayed}%", timeout=30000)


def recalculate(page, base, model, previous_id):
    # Change the clock of one job. All input reads, assignment and persistence still belong to the worker.
    compose("exec", "-T", "db", "psql", "-X", "-v", "ON_ERROR_STOP=1", "-v", "model=" + model,
            "-U", "a6workspace", "-d", "a6workspace", stdin="""
                UPDATE ws_procurement_state SET next_run_at=clock_timestamp() WHERE model=:'model';
            """)
    return read_until(page, base, model, lambda a: a["status"] == "ready" and a["latest"]["id"] != previous_id)


def seed_native_receipts(model, listing, revision):
    """Write settled synthetic Sub2API events in the monitor's file format, on the test state mount."""
    def digest(value):
        return hashlib.sha256(value.encode()).hexdigest()

    state = Path(os.environ["A6_CONTROLLER_STATE"])
    assert state.is_absolute() and state.is_dir()
    directory = state / "models" / digest(model)[:24]
    directory.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    supplier = listing["supplier_id"]
    prices = listing["price_micros"]
    account, token, channel = supplier + 900, supplier + 1000, listing["channel_id"]
    # An expensive verified receipt for a previously cheap account makes the model-specific evidence visible.
    charge = (prices["input_price_micros"] * 800 + prices["cache_read_price_micros"] * 800
              + prices["output_price_micros"] * 400) / 1e12 * 15
    with (directory / "enriched.jsonl").open("x", encoding="utf-8") as file:
        for i in range(25):
            record = {"ts": (now - timedelta(seconds=10 + i)).isoformat(), "model": model,
                      "protocol": MODELS[model], "plan_version": revision, "source": "sub2_native",
                      "supplier_id": supplier, "channel_id": channel, "listing_id": listing["listing_id"],
                      "account_id": account, "token_id": token, "request_id": digest(f"test-attempt-{i}"),
                      "upstream_attempted": True, "outcome": "success", "stream": True, "ttft_ms": 900,
                      "input_tokens": 1600, "cached_input_tokens": 800, "output_tokens": 400,
                      "price_micros": prices, "billing_join": {"status": "verified", "settlement": "incremental",
                          "actual_channel_id": channel, "native_account_id": account, "token_id": token,
                          "fallback_used": False, "a6_request_sha256": digest(f"fixture-receipt-{i}"), "cost_usd": charge}}
            file.write(json.dumps(record) + "\n")
        # One duplicate receipt/attempt and one foreign protocol should both be ignored in this model's count.
        file.write(json.dumps(record) + "\n")
        file.write(json.dumps(dict(record, protocol="chat", request_id=digest("fixture-other-protocol"))) + "\n")


def fresh_context(browser, browser_errors):
    context = browser.new_context(locale="zh-CN", viewport={"height": 900, "width": 1440})

    def watch(page):
        page.on("pageerror", lambda exc: browser_errors.append(str(exc)))
        def failed_response(response):
            if response.status >= 400:
                browser_errors.append(f"{response.request.method} {urlsplit(response.url).path} -> {response.status}")
        page.on("response", failed_response)

        def console(msg):
            if msg.type == "error" or "[Vue warn]" in msg.text:
                path = urlsplit(msg.location.get("url", "")).path
                browser_errors.append(f"{path}: {msg.text}")
        page.on("console", console)

    context.on("page", watch)
    return context


def exercise(browser, base):
    browser_errors = []
    owner = fresh_context(browser, browser_errors)
    page = owner.new_page()
    model = next(iter(MODELS))
    path = f"{CATALOG}/{model}"
    assert owner.request.get(base + path + "/allocation").status == 401
    password = compose("exec", "-T", "api", "cat", "/run/workspace/api/admin.password")
    owner_csrf = login(page, base, "workspace-owner", password)
    assert api(page, base, "GET", CATALOG)["models"] == [], "a fresh workspace must start with an empty catalog"
    viewer_password = secrets.token_urlsafe(24)
    api(page, base, "POST", "/api/admin/users", expected=201, csrf=owner_csrf,
        body={"username": "e2e-reader", "password": viewer_password, "role": "viewer"})

    # The worker starts after registration. This exposes the durable queued state in the actual UI.
    register(page, base, model)
    state = read_until(page, base, model, lambda a: a["status"] == "queued")
    assert state["latest"] is None and state["history"] == []
    expect(page.get_by_text("等待计算", exact=False).first).to_be_visible()
    expect(page.get_by_role("switch", name="向 Sub2API 开放")).not_to_be_checked()
    compose("up", "-d", "--no-build", "collector")

    runs = {}
    for name in MODELS:
        if name != model:
            register(page, base, name)
        data = read_until(page, base, name, lambda a: a["status"] == "ready")
        allocation = shares(data, name)
        expect_allocation(page, allocation)
        assert data["exposure"]["effective"] is not True and data["exposure"]["status"] == "off"
        assert data["latest"]["evidence"]["analysis"]["telemetry"]["sample_requests"] == 0
        runs[name] = {"id": data["latest"]["id"], "shares": allocation}
    page.get_by_role("link", name="市场分析", exact=True).click()
    expect(page.get_by_role("heading", name="模型市场行情")).to_be_visible()
    stats = fixture("stats")
    assert not stats["writes"] and not stats["credentials"] and not stats["inference"], stats
    assert all(stats["full_searches"].get(name, 0) >= 1 for name in MODELS), stats

    fixture("advance")
    repriced = recalculate(page, base, model, runs[model]["id"])
    repriced_shares = shares(repriced, model)
    assert repriced_shares != runs[model]["shares"], (runs[model], repriced_shares)
    market = repriced["latest"]["evidence"]["market"]["listings"]
    chosen = max(repriced_shares, key=repriced_shares.get)
    listing = next(row for row in market if row["supplier_id"] == chosen)
    seed_native_receipts(model, listing, repriced["latest"]["plan"]["revision"])
    changed = recalculate(page, base, model, repriced["latest"]["id"])
    next_shares = shares(changed, model)
    assert next_shares.get(chosen, 0) < repriced_shares[chosen], (chosen, repriced_shares, next_shares)
    observed = changed["latest"]["evidence"]["analysis"]["telemetry"]
    assert (observed["sample_requests"], observed["verified_receipts"]) == (25, 25), observed
    recalibrated = next(row for row in changed["latest"]["evidence"]["market"]["listings"]
                        if row["supplier_id"] == chosen)
    assert recalibrated["price_local_weight"] > 0 and recalibrated["last_sample_at"], recalibrated
    assert {r["id"] for r in changed["history"]}.issuperset({runs[model]["id"], repriced["latest"]["id"],
                                                             changed["latest"]["id"]})
    page.goto(base + "/#model/" + model + "/overview")
    expect_allocation(page, next_shares)
    history = page.get_by_text("最近计算记录", exact=True)
    history.click()
    for run_id in [runs[model]["id"], repriced["latest"]["id"], changed["latest"]["id"]]:
        expect(page.get_by_text(f"计算完成 · #{run_id}", exact=True)).to_be_visible()

    reader = fresh_context(browser, browser_errors)
    viewer_page = reader.new_page()
    viewer_csrf = login(viewer_page, base, "e2e-reader", viewer_password)
    # Slow the actual browser's transport while the first query belongs to a new principal.
    transport = reader.new_cdp_session(viewer_page)
    transport.send("Network.enable")
    transport.send("Network.emulateNetworkConditions",
                   {"offline": False, "latency": 1000, "downloadThroughput": -1, "uploadThroughput": -1})
    viewer_page.goto(base + "/#model/" + model + "/overview", wait_until="commit")
    expect(viewer_page.get_by_text("正在读取采购方案", exact=True)).to_be_visible()
    expect_allocation(viewer_page, next_shares)
    transport.detach()
    expect(viewer_page.get_by_role("switch", name="向 Sub2API 开放")).to_be_disabled()
    assert api(viewer_page, base, "GET", path + "/allocation")["latest"]["id"] == changed["latest"]["id"]
    # Use the reader's own valid cookie and CSRF, exercising the authorization check.
    api(viewer_page, base, "POST", CATALOG, csrf=viewer_csrf, expected=403,
        body={"model": "viewer-attempt", "expected_revision": 1})
    api(viewer_page, base, "PUT", path + "/exposure", csrf=viewer_csrf, expected=403,
        body={"desired": True, "expected_version": changed["exposure"]["version"]})

    with page.expect_response(lambda r: "/exposure" in r.url and r.request.method == "PUT") as opened:
        page.get_by_role("switch", name="向 Sub2API 开放").click()
    assert opened.value.ok, opened.value.status
    publication = read_until(page, base, model, lambda a: bool(a["exposure"].get("reason")))
    assert publication["exposure"]["desired"] and publication["exposure"]["effective"] is not True
    assert publication["exposure"]["status"] == "error"
    assert publication["exposure"]["reason"] == "worker_not_configured", publication["exposure"]
    expect(page.get_by_text("发布失败", exact=True)).to_be_visible()
    # Cancelling the failed intent is a real UI + worker round trip too.
    with page.expect_response(lambda r: "/exposure" in r.url and r.request.method == "PUT") as off:
        page.get_by_role("switch", name="向 Sub2API 开放").click()
    assert off.value.ok, off.value.status
    closed = read_until(page, base, model, lambda a: a["exposure"]["status"] == "off")
    assert closed["exposure"]["desired"] is False and closed["exposure"]["effective"] is False
    expect(page.get_by_text("未开放", exact=True).first).to_be_visible()

    archived = "nova-messages.3"
    page.goto(base + "/#settings")
    page.get_by_role("table", name="模型登记表").get_by_role("button", name="归档模型 " + archived, exact=True).click()
    dialog = page.get_by_role("dialog", name="归档模型")
    expect(dialog).to_contain_text(archived)
    with page.expect_response(lambda r: r.url == base + CATALOG + "/" + archived and r.request.method == "DELETE") as removed:
        dialog.get_by_role("button", name="确认归档").click()
    assert removed.value.ok, removed.value.status
    directory = api(page, base, "GET", CATALOG)
    assert {row["model"] for row in directory["models"]} == set(MODELS) - {archived}
    assert [row["model"] for row in directory["archived_models"]] == [archived]
    paused = read_until(page, base, archived, lambda a: a["status"] == "paused")
    assert paused["last_success"]["id"] == runs[archived]["id"] and paused["next_run_at"] is None

    # Persisted cookies work across tabs; logging one principal out never revokes the other's session.
    second = owner.new_page()
    second.goto(base + "/#model/" + model + "/overview")
    expect_allocation(second, next_shares)
    page.goto(base + "/#account")
    page.get_by_role("button", name="退出登录", exact=True).click()
    for tab in (page, second):
        expect(tab.get_by_role("heading", name="登录工作区")).to_be_visible()
    assert owner.request.get(base + path + "/allocation").status == 401
    expect_allocation(viewer_page, next_shares)
    assert credentials(viewer_page, base)["user"]["role"] == "viewer"
    stats = fixture("stats")
    assert not stats["writes"] and not stats["inference"] and not stats["credentials"], stats
    assert not stats["gateway_writes"], stats
    assert not stats["gateway_reads"], "the worker recorded that this publication failed before any native mutation"
    assert not browser_errors, browser_errors
    print(json.dumps({"models": runs, "after_market_change": repriced_shares, "after_native_receipts": next_shares,
                      "verified_receipts": observed["verified_receipts"], "publication_failure": publication["exposure"]["reason"],
                      "closed": closed["exposure"]["status"], "native_reads": stats["gateway_reads"],
                      "public_full_searches": stats["full_searches"], "a6_writes": len(stats["writes"]),
                      "inference_calls": len(stats["inference"]), "browser_errors": browser_errors},
                     ensure_ascii=False, sort_keys=True))
    reader.close()
    owner.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", required=True)
    args = parser.parse_args()
    if urlsplit(args.base).hostname != "127.0.0.1" or not os.getenv("COMPOSE_PROJECT_NAME", "").startswith("a6-e2e-"):
        parser.error("run this acceptance suite through e2e/run.sh against its disposable local project")
    with sync_playwright() as playwright:
        expect.set_options(timeout=15000)
        chromium = playwright.chromium.launch()
        try:
            exercise(chromium, args.base)
        finally:
            chromium.close()
