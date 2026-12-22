"""The Windows program: same web service, Linux-only functions switched off."""
import os as _os, tempfile as _tf
_os.environ.setdefault("SSC_DATA_DIR", _tf.mkdtemp(prefix="ssc-test-"))
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "server"))


class WinServerTests(unittest.TestCase):
    """In a process of its own: the program sets the environment and core reads its data folder at import."""

    def run_py(self, code):
        d = tempfile.mkdtemp(prefix="ssc-win-")
        env = {k: v for k, v in os.environ.items() if not k.startswith("SSC_")}
        env["SSC_DATA_DIR"] = d
        head = f"import sys; sys.path[:0]=[{str(ROOT)!r},{str(ROOT / 'server')!r}]\nimport winserver; f=winserver.setup(); ctl=winserver.Controller(f)\n"
        r = subprocess.run([sys.executable, "-c", head + code], capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def test_smoke(self):
        self.run_py("winserver.smoke(ctl); assert not ctl.service.running")

    def test_admin_accounts(self):
        self.run_py("""
assert not ctl.has_admin()
assert ctl.set_admin('Admin', 'first-password') == 'administrator created'
assert ctl.has_admin()
assert ctl.set_admin('admin', 'second-password') == 'password changed'
ctl.auth.create('kid', 'kid-password', 'user')
try:
    ctl.set_admin('kid', 'x-password'); raise SystemExit('a user was turned into an admin')
except ValueError:
    pass
""")

    def test_linux_only_routes_are_off(self):
        self.run_py("""
import json, socket, urllib.request, urllib.error, http.cookiejar
s = socket.socket(); s.bind(('127.0.0.1', 0)); port = s.getsockname()[1]; s.close()
c = ctl.settings(); c['web'].update(port=port, bind='127.0.0.1'); ctl.conf.save(c)
ctl.set_admin('admin', 'a-long-password'); ctl.start()
base = f'http://127.0.0.1:{port}'
op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
def call(path, body=None):
    req = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(), headers={'Content-Type': 'application/json'})
    try:
        with op.open(req, timeout=20) as r: return r.status, r.read()
    except urllib.error.HTTPError as e: return e.code, e.read()
assert call('/api/login', {'name': 'admin', 'password': 'a-long-password'})[0] == 200
st, b = call('/api/admin/status'); assert st == 200 and json.loads(b)['edition'] == 'windows', (st, b)
for p in ('/api/admin/config', '/api/admin/system', '/api/admin/sessions', '/api/admin/health', '/api/admin/tls', '/api/admin/mail', '/api/admin/backup'):
    st, b = call(p); assert st == 200, (p, st, b)
for p, body in (('/api/admin/power', {'action': 'poweroff'}), ('/api/admin/terminal/enable', {}), ('/api/admin/files/open', {}), ('/api/admin/wifi', {}),
                ('/api/admin/service', {}), ('/api/update/install', {}), ('/api/admin/github/start', {})):
    st, b = call(p, body); assert st == 404 and b'Windows' in b, (p, st, b)
assert not (f / 'apply' / 'request.json').exists()
ctl.stop()
""")

    @unittest.skipUnless(shutil.which("openssl"), "needs openssl to make a test certificate")
    def test_https_with_own_certificate(self):
        d = Path(tempfile.mkdtemp())
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=localhost",
                        "-keyout", str(d / "key.pem"), "-out", str(d / "cert.pem")], check=True, capture_output=True)
        self.run_py(f"""
import ssl, socket, urllib.request
def free():
    s = socket.socket(); s.bind(('127.0.0.1', 0)); p = s.getsockname()[1]; s.close(); return p
a, b = free(), free()
try:
    ctl.save(a, b, False, False, False); raise SystemExit('HTTPS without a certificate was accepted')
except ValueError:
    pass
try:
    ctl.save(a, b, False, False, False, {str(d / 'cert.pem')!r}, {str(d / 'cert.pem')!r}); raise SystemExit('a bad key was accepted')
except ValueError:
    pass
ctl.save(a, b, False, False, False, {str(d / 'cert.pem')!r}, {str(d / 'key.pem')!r})
c = ctl.settings(); c['web']['bind'] = '127.0.0.1'; ctl.conf.save(c)
ctl.start()
ctx = ssl._create_unverified_context()
with urllib.request.urlopen(f'https://127.0.0.1:{{b}}/health', context=ctx, timeout=15) as r: assert r.status == 200
ctl.stop()
""")


if __name__ == "__main__":
    unittest.main()
