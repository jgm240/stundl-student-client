"""Signing in to GitHub (a token only to raise the API limit): kept in the vault, sent only to api.github.com, device flow, admin routes."""
import os as _os, tempfile as _tf
_os.environ.setdefault("SSC_DATA_DIR", _tf.mkdtemp(prefix="ssc-test-"))
import http.server
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path

if sys.platform == "win32":
    raise unittest.SkipTest("the server install path is POSIX only")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "server"))
import updater  # noqa: E402

TOKEN = "ghp_" + "a1B2c3D4" * 4


class Fake(http.server.BaseHTTPRequestHandler):
    seen = []
    token_ok = True
    device_answers = []

    def log_message(self, *a):
        pass

    def reply(self, code, obj, headers=None):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        Fake.seen.append((self.path, self.headers.get("Authorization")))
        auth = self.headers.get("Authorization")
        if auth and not Fake.token_ok:
            return self.reply(401, {"message": "Bad credentials"})
        if self.path == "/rate_limit":
            return self.reply(200, {"resources": {"core": {"limit": 5000 if auth else 60, "remaining": 4999 if auth else 3, "reset": 1800000000}}})
        if self.path == "/user":
            return self.reply(200, {"login": "teacher"})
        if self.path == "/limited":
            return self.reply(403, {"message": "rate limit"}, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1800000000"})
        if self.path == "/redir":
            self.send_response(302)
            self.send_header("Location", "http://localhost:%d/landing" % self.server.server_port)
            self.end_headers()
            return
        self.reply(200, {"ok": True})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        form = urllib.parse.parse_qs(self.rfile.read(n).decode())
        if self.path.endswith("/device/code"):
            return self.reply(200, {"device_code": "dc123", "user_code": "ABCD-1234", "verification_uri": "https://github.com/login/device", "expires_in": 900, "interval": 5})
        if self.path.endswith("/access_token"):
            assert form["device_code"] == ["dc123"]
            a = Fake.device_answers.pop(0)
            return self.reply(200, a)
        self.reply(404, {})


class Base(unittest.TestCase):
    def setUp(self):
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % self.srv.server_port
        Fake.seen, Fake.token_ok, Fake.device_answers = [], True, []
        self.d = tempfile.mkdtemp()
        self._env = os.environ.get("SSC_VAULT")
        os.environ["SSC_VAULT"] = "file"
        import vault
        self.vault = vault
        vault.delete(updater.GH_VAULT_KEY)
        self.old = (updater.API, updater._TEST_ALLOW_LOCAL, updater.flavor, updater.github_token, updater.client_id)
        updater.API, updater._TEST_ALLOW_LOCAL = self.base, True
        updater.flavor = lambda: "server"
        updater.github_token = self._token
        updater.client_id = lambda: "Iv1.test"
        updater.TRUSTED_HOSTS = updater.TRUSTED_HOSTS
        self.real_trusted = updater._trusted
        updater._trusted = lambda url: url.startswith(self.base) or url.startswith("http://localhost:") or self.real_trusted(url)
        self.gh_post_real = updater._gh_post

    def _token(self):
        return self.vault.get(updater.GH_VAULT_KEY) or None

    def tearDown(self):
        updater.API, updater._TEST_ALLOW_LOCAL, updater.flavor, updater.github_token, updater.client_id = self.old
        updater._trusted = self.real_trusted
        self.vault.delete(updater.GH_VAULT_KEY)
        if self._env is None:
            os.environ.pop("SSC_VAULT", None)
        else:
            os.environ["SSC_VAULT"] = self._env
        self.srv.shutdown()
        self.srv.server_close()
        updater._DEVICE.clear()


class TokenTests(Base):
    def test_no_token_no_header(self):
        with updater._open(self.base + "/x") as r:
            r.read()
        self.assertIsNone(Fake.seen[-1][1])

    def test_saved_token_is_sent_to_the_api(self):
        updater.save_token(TOKEN)
        with updater._open(self.base + "/x"):
            pass
        self.assertEqual(Fake.seen[-1][1], "Bearer " + TOKEN)

    def test_bad_shape_and_refused_tokens_are_not_saved(self):
        for bad in ("", "short", "a b c" * 10, "x" * 300, "ghp_ evil\nline" * 3):
            with self.assertRaises(updater.UpdateError):
                updater.save_token(bad)
        Fake.token_ok = False
        with self.assertRaises(updater.UpdateError):
            updater.save_token(TOKEN)
        self.assertIsNone(self._token())

    def test_revoked_token_falls_back_to_anonymous(self):
        updater.save_token(TOKEN)
        Fake.token_ok = False
        with updater._open(self.base + "/x") as r:
            self.assertTrue(json.loads(r.read())["ok"])
        self.assertIsNone(Fake.seen[-1][1])

    def test_token_is_not_followed_to_another_host(self):
        updater.save_token(TOKEN)
        with updater._open(self.base + "/redir") as r:           # redirect to 'localhost' (another host name than 127.0.0.1 / api.github.com)
            r.read()
        self.assertEqual(Fake.seen[-1][0], "/landing")
        self.assertIsNone(Fake.seen[-1][1])

    def test_forget_and_status(self):
        updater.save_token(TOKEN)
        s = updater.github_status()
        self.assertTrue(s["signed_in"])
        self.assertEqual((s["login"], s["limit"], s["remaining"]), ("teacher", 5000, 4999))
        self.assertNotIn(TOKEN, json.dumps(s))
        updater.forget_token()
        s = updater.github_status()
        self.assertEqual((s["signed_in"], s["limit"]), (False, 60))

    def test_the_rate_limit_message(self):
        with self.assertRaises(updater.UpdateError) as e:
            updater._open(self.base + "/limited")
        self.assertIn("too many update checks", str(e.exception))

    def test_vault_file_is_private(self):
        updater.save_token(TOKEN)
        import core
        f = core.HOME / "secrets.json"
        self.assertTrue(f.exists())
        self.assertEqual(f.stat().st_mode & 0o077, 0)


class DeviceFlowTests(Base):
    def setUp(self):
        super().setUp()
        base = self.base
        real = updater._gh_post

        def post(url, fields, timeout=20):
            return real(url.replace("https://github.com", base), fields, timeout)
        updater._gh_post = post

    def tearDown(self):
        updater._gh_post = self.gh_post_real
        super().tearDown()

    def test_full_flow(self):
        d = updater.device_start()
        self.assertEqual(d["user_code"], "ABCD-1234")
        self.assertNotIn("device_code", d)                         # the browser never gets the device code
        Fake.device_answers = [{"error": "authorization_pending"}, {"error": "slow_down"}, {"access_token": TOKEN, "token_type": "bearer"}]
        self.assertEqual(updater.device_poll(), {"done": False, "wait": 5})
        self.assertEqual(updater.device_poll(), {"done": False, "wait": 10})
        self.assertEqual(updater.device_poll(), {"done": True})
        self.assertEqual(self._token(), TOKEN)
        with self.assertRaises(updater.UpdateError):               # nothing pending any more
            updater.device_poll()

    def test_denied_and_expired(self):
        updater.device_start()
        Fake.device_answers = [{"error": "access_denied"}]
        with self.assertRaises(updater.UpdateError) as e:
            updater.device_poll()
        self.assertIn("no", str(e.exception))
        self.assertIsNone(self._token())
        updater.device_start()
        updater._DEVICE["until"] = 0
        with self.assertRaises(updater.UpdateError):
            updater.device_poll()

    def test_no_client_id(self):
        updater.client_id = lambda: ""
        with self.assertRaises(updater.UpdateError) as e:
            updater.device_start()
        self.assertIn("client id", str(e.exception))


class PageAndConfigTests(unittest.TestCase):
    def test_page_and_routes(self):
        html = (ROOT / "server/admin.html").read_text(encoding="utf-8")
        for needle in ("Sign in with GitHub", "/api/admin/github/start", "/api/admin/github/poll", "/api/admin/github/token", "/api/admin/github/forget", "Use a token instead"):
            self.assertIn(needle, html)
        app = (ROOT / "server/serverapp.py").read_text(encoding="utf-8")
        self.assertIn('what="github-token"', app)

    def test_client_id_validated(self):
        import serverconf
        self.assertEqual(serverconf.validate({"update": {"github_client_id": "Iv1.0123abcd"}})["update"]["github_client_id"], "Iv1.0123abcd")
        with self.assertRaises(ValueError):
            serverconf.validate({"update": {"github_client_id": "bad id; rm"}})


if __name__ == "__main__":
    unittest.main()
