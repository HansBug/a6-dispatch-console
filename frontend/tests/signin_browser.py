"""Exercise the real workspace login and revocation using only reads and a single browser session."""
import argparse
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


def verify(base, username, password, model, chrome):
    origin = base.rstrip("/")
    assert urlsplit(origin).hostname in ("localhost", "127.0.0.1", "::1")
    name = username
    protected = ["/api/session", "/api/models?hours=1", "/api/model?model=" + model + "&hours=1", "/api/overview",
                 "/api/insights", "/api/colors", "/api/workspace/models", "/api/workspace/models/" + model,
                 "/api/workspace/merchant-colors", "/api/admin/users", "/api/admin/audit"]
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=chrome, args=["--no-sandbox"])
        ctx = browser.new_context(locale="zh-CN", viewport={"width": 1280, "height": 900})
        page = ctx.new_page()
        expect.set_options(timeout=45000)
        requested = []
        page.on("request", lambda req: requested.append(urlsplit(req.url).path))
        for path in protected:
            response = ctx.request.get(origin + path)
            assert response.status == 401 and response.headers["cache-control"] == "no-store", path
        for path in ["/", "/index.html"]:
            response = ctx.request.get(origin + path, max_redirects=0)
            assert response.status == 303 and response.headers["location"] == "/login"
        page.goto(origin + "/#model/" + model + "/market", wait_until="domcontentloaded")
        expect(page.get_by_role("heading", name="登录工作区")).to_be_visible()
        expect(page.locator(".ops-sidebar")).to_have_count(0)
        assert not any(p.startswith("/api/") or p.startswith("/assets/") for p in requested)
        page.get_by_label("用户名", exact=True).fill(name)
        page.get_by_label("密码", exact=True).fill(password)
        page.get_by_role("button", name="登录", exact=True).click()
        expect(page.locator(".work-header code")).to_have_text(model)
        expect(page.locator(".ops-sidebar")).to_be_visible()
        assert page.url.endswith("/#model/" + model + "/market")
        session = next(c for c in ctx.cookies() if c["name"] == "a6_workspace_session")
        assert session["httpOnly"] and session["sameSite"] == "Strict"
        asset = next(p for p in requested if p.startswith("/assets/") and p.endswith(".js"))
        for path in protected + [asset]:
            response = ctx.request.get(origin + path, timeout=30000)
            assert response.status == 200 and response.headers["cache-control"] == "no-store", path
        second = ctx.new_page()
        second.goto(origin + "/#ledger", wait_until="domcontentloaded")
        expect(second.get_by_role("heading", name="采购与账本", exact=True)).to_be_visible()
        page.bring_to_front()
        page.goto(origin + "/index.html#account", wait_until="domcontentloaded")
        expect(page.get_by_role("heading", name=name, exact=True)).to_be_visible()
        page.get_by_role("button", name="退出登录", exact=True).click()
        for tab in (page, second):
            expect(tab.get_by_role("heading", name="登录工作区")).to_be_visible()
            expect(tab.locator(".ops-sidebar")).to_have_count(0)
        assert not any(c["name"] == session["name"] for c in ctx.cookies())
        page.go_back(wait_until="domcontentloaded")
        expect(page.get_by_role("heading", name="登录工作区")).to_be_visible()
        expect(page.locator(".work-header, .ops-sidebar")).to_have_count(0)
        assert re.match(re.escape(origin) + r"/login(?:#|$)", page.url)
        assert ctx.request.get(origin + asset).status == 401
        assert ctx.request.get(origin + "/api/models", headers={
            "Cookie": session["name"] + "=" + session["value"]}).status == 401
        browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", required=True)
    parser.add_argument("--password-file", required=True, type=Path)
    parser.add_argument("--username", default=os.getenv("WORKSPACE_BOOTSTRAP_USERNAME", "workspace-owner"))
    parser.add_argument("--model", default=os.getenv("A6_ACTIVE_MODEL", "example-model"))
    parser.add_argument("--chrome", help="optional Chromium executable; defaults to the Playwright browser")
    args = parser.parse_args()
    verify(args.base, args.username, args.password_file.read_text().strip(), args.model, args.chrome)
    print("Verified anonymous and signed-in reads, market and ledger pages, logout in both tabs, "
          "back navigation, protected assets and revoked-cookie rejection.")
