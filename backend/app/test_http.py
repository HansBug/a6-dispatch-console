"""HTTP integration checks run with a dedicated disposable a6workspace PostgreSQL DB."""
import os
import json
import secrets
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread, Barrier
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch

import psycopg
from fastapi.testclient import TestClient

from .main import app
from .tests.pg import TestDatabase
from . import domain


class ReadFixture(BaseHTTPRequestHandler):
    calls = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.calls.append((self.path, dict(self.headers)))
        if self.path == "/api/color-selections":
            self.send_error(503)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"readonly":true}')


@unittest.skipUnless(os.environ.get("WORKSPACE_TEST_DSN_FILE"), "requires disposable PostgreSQL")
class WorkspaceHTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.admin_pass = secrets.token_urlsafe(24)
        (root / "admin.password").write_text(cls.admin_pass)
        cls.observer_token = secrets.token_urlsafe(32)
        (root / "observer.token").write_text(cls.observer_token)
        cls.database = TestDatabase(Path(os.environ['WORKSPACE_TEST_DSN_FILE']).read_text().strip())
        cls.addClassCleanup(cls.database.close)
        cls.dsn = cls.database.dsn
        (root / 'db.dsn').write_text(cls.dsn)
        (root / 'assets').mkdir()
        (root / 'index.html').write_text('private-vue-entry')
        (root / 'assets' / 'GuideView-example.js').write_text('private-js-bundle')
        cls.up = ThreadingHTTPServer(("127.0.0.1", 0), ReadFixture)
        Thread(target=cls.up.serve_forever, daemon=True).start()
        cls.origin = "http://127.0.0.1:8000"
        cls.env = patch.dict(os.environ, {
            "A6_BOOTSTRAP_NATIVE_BINDING": "1", "A6_ACTIVE_MODEL": "example-model", "A6_ACTIVE_VENDOR": "other", "A6_GROUP_ID": "1", "A6_CHANNEL_ID": "1",
            "WORKSPACE_BOOTSTRAP_USERNAME": "suite-owner", "WORKSPACE_PUBLIC_ORIGINS": cls.origin, "WORKSPACE_DATABASE_URL_FILE": str(root / "db.dsn"), "WORKSPACE_STATIC_DIR": str(root),
            "WORKSPACE_ADMIN_PASSWORD_FILE": str(root / "admin.password"), "WORKSPACE_CONFIG_PATH": str(root / "models.json"),
            "WORKSPACE_DASHBOARD_URL": f"http://127.0.0.1:{cls.up.server_port}",
            "WORKSPACE_OBSERVER_TOKEN_FILE": str(root / "observer.token")})
        cls.env.start()
        cls.client = TestClient(app, base_url=cls.origin)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)
        cls.env.stop()
        cls.up.shutdown()
        cls.up.server_close()
        cls.tmp.cleanup()

    def setUp(self):
        self.client.cookies.clear()

    def sign(self, user="suite-owner", password=None):
        reply = self.client.post("/api/session/login",json={"username":user,"password":password or self.admin_pass},headers={"origin":self.origin})
        self.assertEqual(reply.status_code,200,reply.text)
        return {"origin":self.origin, "x-csrf-token":reply.json()["csrf_token"]}

    def test_bootstrap_session_csrf_roles_and_atomic_last_admin(self):
        self.assertEqual(self.client.get("/api/session").status_code,401)
        self.assertEqual(self.client.get("/api/admin/users").status_code,401)
        self.assertEqual(self.client.post("/api/session/login",json={"username":"suite-owner","password":self.admin_pass}).status_code,403)
        headers = self.sign()
        self.assertIn("HttpOnly",self.client.post("/api/session/login",json={"username":"suite-owner","password":self.admin_pass},headers={"origin":self.origin}).headers["set-cookie"])
        headers = self.sign()
        listed = self.client.get("/api/admin/users").json()["users"]
        admin = next(x for x in listed if x["username"]=="suite-owner")
        for key in ("password","password_hash","csrf_token"):
            self.assertNotIn(key,admin)
        route = "/api/admin/users/"+str(admin["id"])
        self.assertEqual(self.client.patch(route,json={"active":False},headers={"origin":self.origin}).status_code,403)
        self.assertEqual(self.client.patch(route,json={"active":False},headers=dict(headers,origin="http://attacker.invalid")).status_code,403)
        self.assertEqual(self.client.patch(route,json={"active":False},headers=headers).status_code,409)
        self.assertEqual(self.client.patch(route,json={"role":"viewer"},headers=headers).status_code,409)
        password = secrets.token_urlsafe(20)
        result = self.client.post("/api/admin/users",json={"username":"test_view","password":password,"role":"viewer"},headers=headers)
        self.assertEqual(result.status_code,201,result.text)
        stored = self.client.cookies.get("a6_workspace_session")
        self.client.cookies.clear()
        view = self.sign("test_view",password)
        self.assertEqual(self.client.get("/api/workspace/models").status_code,200)
        self.assertEqual(self.client.get("/api/admin/users").status_code,403)
        self.assertEqual(self.client.put("/api/workspace/merchant-colors",json={"expected_revision":1,"merchants":[]},headers=view).status_code,403)
        self.assertEqual(self.client.post("/api/workspace/models",json={"model":"test"},headers=view).status_code,403)
        self.assertEqual(self.client.post("/api/session/logout",headers=view).status_code,200)
        self.assertEqual(self.client.get("/api/session").status_code,401)
        with psycopg.connect(self.dsn) as c:
            hashed=c.execute("select password_hash from ws_users where username='test_view'").fetchone()[0]
            self.assertNotIn(password,hashed)
            self.assertNotIn(stored,repr(c.execute("select token_hash from ws_sessions").fetchall()))
            self.assertNotIn(password,repr(c.execute("select action,subject from ws_audit").fetchall()))

    def test_durable_catalog_revision_and_recovery(self):
        headers = self.sign()
        previous = self.client.get("/api/workspace/models").json()
        self.assertEqual(len(previous["models"]), 1)
        revision = previous["revision"]
        protected = self.client.patch("/api/workspace/models/example-model",
            json={"expected_revision":revision, "enabled":False}, headers=headers)
        self.assertEqual(protected.status_code,409,protected.text)
        model = "Workspace-HTTP-Fixture"
        proof = {"model":model, "protocol":"responses", "vendor":"other"}
        with patch.object(domain,"validate_model",return_value=proof):
            data = {"model":model,"expected_revision":revision}
            created = self.client.post("/api/workspace/models",json=data,headers=headers)
        self.assertEqual(created.status_code,201,created.text)
        current = created.json()["revision"]
        registered = self.client.get('/api/workspace/models/'+model).json()['model']
        self.assertNotIn('mode', registered)
        self.assertEqual((registered['model'], registered['protocol']), (model, 'responses'))
        self.assertIs(registered['exposure']['desired'], False)
        self.assertEqual(created.json()['allocation']['status'], 'queued')
        stale = self.client.patch("/api/workspace/models/"+model,json={"expected_revision":revision,"display_name":"old"},headers=headers)
        self.assertEqual(stale.status_code,409)
        with patch.object(app.state.runtime,"publish",side_effect=OSError("synthetic unavailable projection")):
            update=self.client.patch("/api/workspace/models/"+model,json={"expected_revision":current,"display_name":"Changed operator label"},headers=headers)
        self.assertEqual(update.status_code,200,update.text)
        committed=self.client.get("/api/workspace/models/"+model).json()["model"]
        self.assertEqual(committed["display_name"],"Changed operator label")
        app.state.runtime.publish()
        disk=json.loads((Path(self.tmp.name)/"models.json").read_text())
        self.assertEqual(next(x for x in disk["models"] if x["model"]==model)["display_name"],"Changed operator label")
        removed=self.client.request("DELETE","/api/workspace/models/"+model,
                                    json={"expected_revision":update.json()["revision"]},headers=headers)
        self.assertEqual(removed.status_code,200,removed.text)
        latest = self.client.get("/api/workspace/models").json()
        self.assertIn(model,[r["model"] for r in latest["archived_models"]])
        self.assertEqual(len(latest["models"]),1)

    def test_limits_private_proxy_and_read_scope(self):
        for route in ("/", "/index.html"):
            response = self.client.get(route, follow_redirects=False)
            self.assertEqual(response.status_code, 303)
            self.assertEqual(response.headers["location"], "/login")
        self.assertEqual(self.client.get("/login").status_code, 200)
        for route in ("/api/models", "/api/model?model=example-model", "/api/overview", "/api/insights",
                      "/api/colors", "/api/workspace/models", "/api/workspace/models/example-model",
                      "/api/workspace/merchant-colors", "/api/admin/audit", "/api/admin/users",
                      "/assets/GuideView-example.js", "/api/session", "/docs", "/openapi.json", "/api/workspace/models/example-model/allocation"):
            with self.subTest(route=route):
                res = self.client.get(route, headers={"Authorization": "Bearer " + self.observer_token})
                self.assertEqual(res.status_code, 401)
                self.assertEqual(res.headers["cache-control"], "no-store")
        self.assertFalse(any(p == "/api/overview" for p, _ in ReadFixture.calls))
        credentials = self.sign()
        self.assertEqual(self.client.get('/').text, 'private-vue-entry')
        self.assertEqual(self.client.get('/assets/GuideView-example.js').text, 'private-js-bundle')
        self.assertEqual(self.client.get("/api/overview?hours=6",headers={"Authorization":"Bearer test-canary","X-A6-Route-Hint":"canary"}).status_code,200)
        path, headers = next((p,h) for p,h in reversed(ReadFixture.calls) if p.startswith("/api/overview"))
        self.assertEqual(path,"/api/overview?hours=6")
        self.assertEqual(headers.get("Authorization"), "Bearer " + self.observer_token)
        self.assertNotIn("X-A6-Route-Hint",headers)
        self.assertNotIn("Cookie",headers)
        for path in ("/v1/responses","/api/color-selections","/api/v1/admin/accounts","/unrelated"):
            self.assertEqual(self.client.get(path).status_code,404)
        self.assertEqual(self.client.get("/api/models",headers={"Host":"untrusted.example"}).status_code,403)
        self.assertEqual(self.client.post("/api/session/logout", headers=credentials).status_code, 200)
        self.assertEqual(self.client.get("/api/overview?hours=6").status_code, 401)
        r=self.client.post("/api/session/login",headers={"origin":self.origin,"content-type":"application/json"},content=b"x"*17000)
        self.assertEqual(r.status_code,413)
        for _ in range(8):
            r=self.client.post("/api/session/login",json={"username":"unknown_test","password":"invalid"},headers={"origin":self.origin})
            self.assertEqual(r.status_code,401)
        r=self.client.post("/api/session/login",json={"username":"unknown_test","password":"invalid"},headers={"origin":self.origin})
        self.assertEqual(r.status_code,429)

    def test_password_rotation_role_revocation_and_admin_audit(self):
        headers=self.sign()
        password=secrets.token_urlsafe(20)
        result=self.client.post("/api/admin/users",json={"username":"test_operator","role":"operator","password":password},headers=headers)
        self.assertEqual(result.status_code,201,result.text)
        uid=result.json()["user"]["id"]
        self.client.cookies.clear()
        op=self.sign("test_operator",password)
        token=self.client.cookies.get("a6_workspace_session")
        changed=secrets.token_urlsafe(20)
        result=self.client.post("/api/session/password",json={"current_password":password,"new_password":changed},headers=op)
        self.assertEqual(result.status_code,200,result.text)
        new_token=self.client.cookies.get("a6_workspace_session")
        self.assertNotEqual(new_token,token)
        self.client.cookies.clear();self.client.cookies.set("a6_workspace_session",token)
        self.assertEqual(self.client.get("/api/session").status_code,401)
        self.client.cookies.clear()
        headers=self.sign()
        self.assertEqual(self.client.patch("/api/admin/users/"+str(uid),json={"active":False},headers=headers).status_code,200)
        events=self.client.get("/api/admin/audit").json()["events"]
        self.assertTrue(any(e["action"]=="user.change_password" for e in events))
        self.client.cookies.clear();self.client.cookies.set("a6_workspace_session",new_token)
        self.assertEqual(self.client.get("/api/session").status_code,401)

    def test_two_administrators_cannot_deactivate_each_other_concurrently(self):
        first_headers=self.sign()
        admin_id=self.client.get("/api/session").json()["user"]["id"]
        password=secrets.token_urlsafe(24)
        reply=self.client.post("/api/admin/users",json={"username":"concurrent_admin","password":password,"role":"admin"},headers=first_headers)
        self.assertEqual(reply.status_code,201,reply.text)
        other_id=reply.json()["user"]["id"]
        independent=TestClient(app,base_url=self.origin)
        try:
            token=independent.post("/api/session/login",json={"username":"concurrent_admin","password":password},headers={"origin":self.origin}).json()["csrf_token"]
            second_headers={"origin":self.origin,"x-csrf-token":token}
            gate=Barrier(2)
            def disable(client,headers,uid):
                gate.wait(timeout=5)
                return client.patch("/api/admin/users/"+str(uid),json={"active":False},headers=headers).status_code
            with ThreadPoolExecutor(2) as pool:
                first=pool.submit(disable,self.client,first_headers,other_id)
                second=pool.submit(disable,independent,second_headers,admin_id)
                codes=[first.result(),second.result()]
            self.assertEqual(codes.count(200),1,codes)
            self.assertTrue(all(x in (200,401,403,409) for x in codes),codes)
            with psycopg.connect(self.dsn) as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM ws_users WHERE active AND role='admin'").fetchone()[0],1)
        finally:
            independent.close()

    def test_catalog_is_visible_to_observer_before_response_headers_are_sent(self):
        headers = self.sign()
        before = self.client.get('/api/workspace/models').json()['revision']
        visible = []
        model = 'Before-Response'
        path = Path(self.tmp.name) / 'models.json'

        async def capture(scope, receive, send):
            async def observe(message):
                if message['type'] == 'http.response.start':
                    document = json.loads(path.read_text())
                    visible.append((document['revision'], [r['model'] for r in document['models']]))
                await send(message)
            await app(scope, receive, observe)

        with closing(TestClient(capture, base_url=self.origin)) as browser:
            browser.cookies.update(self.client.cookies)
            with patch.object(domain, 'validate_model', return_value={'model': model, 'protocol': 'chat'}):
                created = browser.post('/api/workspace/models', json={'expected_revision': before, 'model': model}, headers=headers)
            self.assertEqual(created.status_code, 201, created.text)
            removed = browser.request('DELETE', '/api/workspace/models/'+model, json={'expected_revision': created.json()['revision']}, headers=headers)
            self.assertEqual(removed.status_code, 200, removed.text)
        self.assertEqual(visible[0][0], before + 1)
        self.assertIn(model, visible[0][1])
        self.assertEqual(visible[1][0], before + 2)
        self.assertNotIn(model, visible[1][1])

    def test_concurrent_username_creation_reserves_one_account(self):
        headers = self.sign()
        data = {'username': 'reserved-name', 'role': 'viewer', 'password': secrets.token_urlsafe(24)}
        gate = Barrier(2)

        def attempt(_):
            gate.wait(timeout=5)
            return self.client.post('/api/admin/users', json=data, headers=headers)

        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(attempt, range(2)))
        self.assertCountEqual([r.status_code for r in replies], [201, 409])
        self.assertEqual(next(r for r in replies if r.status_code == 409).json()['error']['code'], 'username_in_use')
        with psycopg.connect(self.dsn) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM ws_users WHERE username=%s', (data['username'],)).fetchone()[0], 1)

    def test_admin_password_reset_revokes_old_cookie_and_password(self):
        headers = self.sign()
        username = 'reset-fixture'
        old, new = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        result = self.client.post('/api/admin/users', json={'username': username, 'role': 'viewer', 'password': old}, headers=headers)
        self.assertEqual(result.status_code, 201, result.text)
        uid = result.json()['user']['id']
        with closing(TestClient(app, base_url=self.origin)) as viewer:
            def login(password):
                return viewer.post('/api/session/login', json={'username': username, 'password': password}, headers={'origin': self.origin})
            self.assertEqual(login(old).status_code, 200)
            self.assertEqual(viewer.get('/api/session').status_code, 200)
            self.assertEqual(self.client.patch(f'/api/admin/users/{uid}', json={'password': new}, headers=headers).status_code, 200)
            self.assertEqual(viewer.get('/api/session').status_code, 401)
            self.assertEqual(login(old).status_code, 401)
            self.assertEqual(login(new).status_code, 200)
