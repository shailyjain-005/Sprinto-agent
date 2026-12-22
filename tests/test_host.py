"""Running online: login, first start from Supabase, and only one active copy. Offline: Supabase is faked."""
import http.client
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from scraper import cloud, host, web

ONLINE = {"RAILWAY_PROJECT_ID": "test", "APP_PASSWORD": "TestPassword123"}


class FakePg:
    """Just enough of the Supabase connection for the agent_host table."""
    row = None          # None = no table

    def __enter__(self): return self
    def __exit__(self, *a): return False

    def execute(self, sql, args=()):
        out = None
        if "to_regclass" in sql: out = ("agent_host" if FakePg.row else None,)
        elif sql.startswith("SELECT url"): out = FakePg.row
        elif sql.startswith("INSERT INTO agent_host"): FakePg.row = args
        elif sql.startswith("DROP TABLE"): FakePg.row = None
        return mock.Mock(fetchone=lambda: out)


class HostTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory(); self.addCleanup(self.dir.cleanup)
        self.db = Path(self.dir.name) / "leads.db"
        FakePg.row = None
        host._FAILS.clear()
        for p in (mock.patch.dict(os.environ, {"DB_PATH": str(self.db), "DATABASE_URL": "postgresql://u:p@fake/db"}),
                  mock.patch.dict(host.ACTIVE, {"known": True, "online_url": None}),
                  mock.patch.object(cloud, "connect", FakePg),
                  mock.patch.object(host.time, "sleep")):
            p.start(); self.addCleanup(p.stop)
        for k in ("RAILWAY_PROJECT_ID", "RAILWAY_ENVIRONMENT_NAME", "APP_PASSWORD", "LOGIN"):
            os.environ.pop(k, None)

    def serve(self, **env):
        os.environ.update(env)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close); self.addCleanup(srv.shutdown)
        self.port = srv.server_address[1]

    def ask(self, method, path, body=None, cookie=""):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request(method, path, body, {"Cookie": cookie})
        r = c.getresponse(); data = r.read(); c.close()
        return r.status, data, r.getheader("Set-Cookie") or ""

    # ── login ──
    def test_everything_is_closed_without_login(self):
        self.serve(**ONLINE)
        self.assertEqual(self.ask("GET", "/health")[0], 200)
        for p in ("/api/leads", "/api/agent", "/api/drafts", "/api/feedback", "/api/state"):
            self.assertEqual(self.ask("GET", p)[0], 401, p)
        for p in ("/api/run", "/api/agent/send", "/api/agent/check", "/api/agent/prefs", "/api/drafts/send"):
            self.assertEqual(self.ask("POST", p, "{}")[0], 401, p)
        body = self.ask("GET", "/")[1]
        self.assertIn(b'type="password"', body)
        self.assertNotIn(b"Outreach agent", body)

    def test_login_logout_and_forged_cookies(self):
        self.serve(**ONLINE)
        self.assertEqual(self.ask("POST", "/login", "password=nope")[0], 401)
        code, _, cookie = self.ask("POST", "/login", "password=TestPassword123")
        self.assertEqual(code, 303)
        for flag in ("HttpOnly", "Secure", "SameSite=Strict"):
            self.assertIn(flag, cookie)
        good = cookie.split(";")[0]
        self.assertEqual(self.ask("GET", "/api/leads", cookie=good)[0], 200)
        self.assertIn(b"Outreach agent", self.ask("GET", "/", cookie=good)[1])
        self.assertTrue(json.loads(self.ask("GET", "/api/agent", cookie=good)[1])["status"]["login"])
        self.assertEqual(self.ask("POST", "/api/run", "not json", good)[0], 400)
        self.assertEqual(self.ask("POST", "/api/agent/connect_google", "{}", good)[0], 400)
        for bad in (good[:-1] + ("0" if good[-1] != "0" else "1"), host.COOKIE + "=99999999999.abc", host.COOKIE + "=x"):
            self.assertEqual(self.ask("GET", "/api/leads", cookie=bad)[0], 401)
        self.assertIn("Max-Age=0", self.ask("POST", "/logout", "", good)[2])
        os.environ["APP_PASSWORD"] = "AnotherPassword1"          # a new password ends every old session
        self.assertEqual(self.ask("GET", "/api/leads", cookie=good)[0], 401)

    def test_expired_session(self):
        os.environ.update(ONLINE)
        self.assertFalse(host.logged_in(f"{host.COOKIE}=1000.{host._sign('1000')}"))

    def test_too_many_wrong_passwords(self):
        self.serve(**ONLINE)
        for _ in range(8):
            self.ask("POST", "/login", "password=nope")
        code, body, _ = self.ask("POST", "/login", "password=TestPassword123")
        self.assertEqual(code, 401); self.assertIn(b"Too many", body)

    def test_online_without_a_password_stays_closed(self):
        self.serve(RAILWAY_PROJECT_ID="test")
        self.assertEqual(self.ask("GET", "/health")[0], 200)
        self.assertEqual(self.ask("GET", "/")[0], 503)
        self.assertEqual(self.ask("GET", "/api/leads")[0], 503)
        self.assertEqual(self.ask("POST", "/login", "password=")[0], 503)

    def test_login_can_be_switched_off_on_purpose(self):
        self.serve(**ONLINE, LOGIN="off")
        self.assertIn(b"Outreach agent", self.ask("GET", "/")[1])
        self.assertEqual(self.ask("GET", "/api/leads")[0], 200)
        self.assertFalse(json.loads(self.ask("GET", "/api/agent")[1])["status"]["login"])
        for value in ("", "on", "no"):                            # anything else keeps it closed
            os.environ["LOGIN"] = value
            self.assertEqual(self.ask("GET", "/api/leads")[0], 401, value)

    def test_laptop_needs_no_login(self):
        self.serve()
        self.assertEqual(self.ask("GET", "/api/leads")[0], 200)
        self.assertIn(b"Outreach agent", self.ask("GET", "/")[1])

    # ── one active copy ──
    def test_laptop_rests_while_the_online_copy_is_active(self):
        FakePg.row = ("https://demo.up.railway.app",)
        host.check_active()
        self.assertFalse(host.may_work())
        self.assertIn("error", web.agent_check())
        self.serve()
        self.assertIn(b"https://demo.up.railway.app", self.ask("GET", "/")[1])
        self.assertEqual(self.ask("POST", "/api/agent/send", "{}")[0], 409)
        web._make_schema(self.db)
        with self.assertRaises(cloud.CloudError):
            cloud.sync(self.db, force=True)
        host.release(); host.check_active()
        self.assertTrue(host.may_work())

    def test_unknown_means_do_not_act(self):
        host.ACTIVE["known"] = False
        with mock.patch.object(cloud, "connect", side_effect=cloud.CloudError("offline")):
            host.check_active()
        self.assertFalse(host.may_work())

    # ── first start ──
    def test_first_start_rebuilds_from_supabase(self):
        def restore(p):
            c = sqlite3.connect(p); c.execute("INSERT INTO companies (name) VALUES ('Acme')"); c.commit(); c.close()
        with mock.patch.object(cloud, "restore", restore):
            host.first_start(self.db, web._make_schema)
        c = sqlite3.connect(self.db)
        self.assertEqual(c.execute("SELECT name FROM companies").fetchall(), [("Acme",)]); c.close()
        self.assertEqual(sorted(p.name for p in self.db.parent.iterdir()), ["leads.db"])

    def test_failed_first_start_leaves_no_database(self):
        with mock.patch.object(cloud, "restore", side_effect=cloud.CloudError("down")):
            with self.assertRaises(cloud.CloudError):
                host.first_start(self.db, web._make_schema)
        self.assertFalse(self.db.exists())        # so nothing empty can be copied over Supabase

    def test_database_is_kept_on_restart_but_not_after_a_laptop_was_active(self):
        os.environ.update(ONLINE)
        web._make_schema(self.db)
        FakePg.row = ("",)
        host.claim(self.db); self.assertTrue(self.db.exists())
        FakePg.row = None
        host.claim(self.db); self.assertFalse(self.db.exists())
        self.assertEqual(len(list(self.db.parent.glob("leads.old-*.db"))), 1)


if __name__ == "__main__":
    unittest.main()
