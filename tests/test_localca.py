"""'Generate certificate': a private CA on the server issues the server's certificate; its PUBLIC certificate is offered for macOS (.cer / profile),
iOS (.mobileconfig profile), Windows, Android, Linux. The keys never leave the server, and the CA can only vouch for local names."""
import os as _os, tempfile as _tf
_os.environ.setdefault("SSC_DATA_DIR", _tf.mkdtemp(prefix="ssc-test-"))      # before core is imported: the tests must never touch the real ~/.ssc
import http.client
import json
import os
import plistlib
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

if sys.platform == "win32":
    raise unittest.SkipTest("SSC Server is POSIX only")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "server"))
import core  # noqa: E402

OPENSSL = shutil.which("openssl")
_SAVED = {}


def setUpModule():
    _SAVED.update(env={k: os.environ.get(k) for k in ("SSC_DATA_DIR", "SSC_VAULT", "SSC_PROFILE", "SSC_ROOT")}, home=core.HOME, db=core.DB)


def tearDownModule():
    for k, v in _SAVED["env"].items():
        os.environ.pop(k, None)
        if v is not None:
            os.environ[k] = v
    core.HOME, core.DB = _SAVED["home"], _SAVED["db"]
    core.set_profile(None)


def isolate():
    d = tempfile.mkdtemp(prefix="ssc-ca-")
    os.environ["SSC_DATA_DIR"], os.environ["SSC_VAULT"] = d, "file"
    os.environ.pop("SSC_PROFILE", None)
    os.environ.pop("SSC_ROOT", None)
    core.HOME, core.DB = Path(d), Path(d) / "data.db"
    core.set_profile(None)
    return d


import applycfg  # noqa: E402
import auth  # noqa: E402
import health  # noqa: E402
import serverconf  # noqa: E402
import tls  # noqa: E402

PW = "longenough1"


def real(cmd):
    return subprocess.run(cmd, capture_output=True, text=True)


class R:
    def __init__(self, rc=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


def openssl(*args, input=None):
    return subprocess.run([OPENSSL, *args], capture_output=True, input=input)


@unittest.skipUnless(OPENSSL, "openssl not installed")
class GenerateTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(isolate())
        self.root = self.d / "root"
        self.ca, self.tls = self.root / "etc/ssc/ca", self.root / "etc/ssc/tls"

    def gen(self, ips=("192.168.1.9",), **kw):
        return tls.local_ca("schule", list(ips), real, self.root, **kw)

    def text(self, path, *extra):
        return openssl("x509", "-in", str(path), "-noout", "-text", *extra).stdout.decode()

    def test_files_and_permissions(self):
        note = self.gen()
        self.assertIn("new certificate authority", note)
        self.assertEqual(sorted(p.name for p in self.ca.iterdir()), ["ca.crt", "ca.key"])                # no leftovers (work folder, csr, config)
        self.assertEqual(oct((self.ca / "ca.key").stat().st_mode & 0o777), "0o600")                      # the CA key: root only
        self.assertEqual(oct((self.ca / "ca.crt").stat().st_mode & 0o777), "0o644")
        self.assertEqual(oct(self.ca.stat().st_mode & 0o777), "0o755")
        self.assertEqual(sorted(p.name for p in self.tls.iterdir()), ["cert.pem", "key.pem", "meta.json"])
        self.assertEqual(oct((self.tls / "key.pem").stat().st_mode & 0o777), "0o640")
        self.assertEqual(json.loads((self.tls / "meta.json").read_text())["source"], "local-ca")

    def test_the_server_certificate_is_signed_by_the_ca_and_verifies(self):
        self.gen()
        r = openssl("verify", "-CAfile", str(self.ca / "ca.crt"), str(self.tls / "cert.pem"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(b"OK", r.stdout)
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(self.tls / "cert.pem", self.tls / "key.pem")      # and the key belongs to it
        text = self.text(self.tls / "cert.pem")
        for name in ("DNS:schule", "DNS:schule.local", "DNS:localhost", "IP Address:192.168.1.9", "IP Address:127.0.0.1"):
            self.assertIn(name, text)
        self.assertIn("TLS Web Server Authentication", text)
        self.assertIn("CA:FALSE", text)
        self.assertNotIn("CA:TRUE", text)

    def test_the_ca_is_a_ca_that_can_only_sign_certificates(self):
        self.gen()
        text = self.text(self.ca / "ca.crt")
        self.assertIn("CA:TRUE", text)
        self.assertIn("pathlen:0", text)                                                                   # no intermediate CAs below it
        self.assertIn("Certificate Sign", text)
        self.assertNotIn("Digital Signature", text.split("X509v3 Key Usage")[1].split("\n")[1])           # it can't sign anything else
        self.assertIn("SSC Server CA (schule)", text)

    def test_the_ca_can_only_vouch_for_local_names_and_private_addresses(self):
        self.gen()
        text = self.text(self.ca / "ca.crt")
        self.assertIn("Name Constraints", text)
        for permitted in ("DNS:.local", "DNS:localhost", "IP:192.168.0.0/255.255.0.0", "IP:10.0.0.0/255.0.0.0", "IP:172.16.0.0/255.240.0.0"):
            self.assertIn(permitted, text)
        # not just written down: a certificate for a real website, signed by this very CA, is rejected when it is checked
        for bad_san in ("DNS:www.example.com", "DNS:bank.example.org,DNS:schule.local", "IP:8.8.8.8"):
            w = self.d / "evil"
            w.mkdir(exist_ok=True)
            (w / "evil.cnf").write_text(f"[req]\ndistinguished_name=dn\nprompt=no\n[dn]\nCN=evil\n[v3]\nbasicConstraints=CA:FALSE\nextendedKeyUsage=serverAuth\nsubjectAltName={bad_san}\n")
            openssl("req", "-new", "-newkey", "rsa:2048", "-nodes", "-keyout", str(w / "k.pem"), "-out", str(w / "c.csr"), "-config", str(w / "evil.cnf"))
            openssl("x509", "-req", "-in", str(w / "c.csr"), "-CA", str(self.ca / "ca.crt"), "-CAkey", str(self.ca / "ca.key"), "-out", str(w / "evil.pem"), "-days", "30",
                    "-extfile", str(w / "evil.cnf"), "-extensions", "v3", "-set_serial", "0x1234")
            r = openssl("verify", "-CAfile", str(self.ca / "ca.crt"), str(w / "evil.pem"))
            self.assertNotEqual(r.returncode, 0, (bad_san, r.stdout))
            self.assertNotIn(b"evil.pem: OK", r.stdout, bad_san)

    def test_running_it_again_changes_nothing_when_nothing_changed(self):
        self.gen()
        before = (self.tls / "cert.pem").read_text(), (self.ca / "ca.crt").read_text()
        self.assertIn("still good", self.gen())
        self.assertEqual(((self.tls / "cert.pem").read_text(), (self.ca / "ca.crt").read_text()), before)

    def test_new_addresses_get_a_new_certificate_from_the_same_ca(self):
        self.gen()
        ca_before = (self.ca / "ca.crt").read_text()
        cert_before = (self.tls / "cert.pem").read_text()
        note = self.gen(ips=("192.168.1.9", "10.0.0.7"))
        self.assertNotIn("still good", note)
        self.assertNotIn("new certificate authority", note)                                                # the CA stays: devices need no new installation
        self.assertEqual((self.ca / "ca.crt").read_text(), ca_before)
        self.assertNotEqual((self.tls / "cert.pem").read_text(), cert_before)
        self.assertIn("IP Address:10.0.0.7", self.text(self.tls / "cert.pem"))
        self.assertEqual(openssl("verify", "-CAfile", str(self.ca / "ca.crt"), str(self.tls / "cert.pem")).returncode, 0)

    def test_a_certificate_that_is_nearly_due_is_issued_again(self):
        self.gen(server_days=10)                                                                           # (a short one, to see the renewal)
        old = (self.tls / "cert.pem").read_text()
        note = self.gen()
        self.assertNotIn("still good", note)
        self.assertNotEqual((self.tls / "cert.pem").read_text(), old)
        self.assertIn(tls.details(self.root)["days_left"], range(790, 801))

    def test_a_new_ca_replaces_the_old_one_only_when_everything_worked(self):
        self.gen()
        old_ca, old_key = (self.ca / "ca.crt").read_text(), (self.ca / "ca.key").read_text()
        note = self.gen(new_ca=True)
        self.assertIn("new certificate authority", note)
        self.assertNotEqual((self.ca / "ca.crt").read_text(), old_ca)
        self.assertNotEqual((self.ca / "ca.key").read_text(), old_key)
        self.assertEqual(openssl("verify", "-CAfile", str(self.ca / "ca.crt"), str(self.tls / "cert.pem")).returncode, 0)

    def test_a_failure_leaves_everything_as_it_was(self):
        self.gen()
        snap = {p: p.read_bytes() for p in list(self.ca.iterdir()) + list(self.tls.iterdir())}

        def failing(cmd):
            if cmd[:2] == ["openssl", "x509"] or (cmd[0] == "openssl" and "-CA" in cmd):
                return R(1, "", "signing failed")
            return real(cmd)
        with self.assertRaisesRegex(RuntimeError, "could not sign"):
            tls.local_ca("schule", ["10.9.9.9"], failing, self.root, new_ca=True, force=True)
        self.assertEqual({p: p.read_bytes() for p in list(self.ca.iterdir()) + list(self.tls.iterdir())}, snap)    # the old CA and certificate are untouched
        self.assertEqual([p for p in self.ca.glob(".work-*")], [])                                          # and no work folder with a key is left behind

    def test_bad_names(self):
        for bad in ("bad host", "-n", "a;b", ""):
            with self.assertRaises(RuntimeError, msg=bad):
                tls.local_ca(bad, [], real, self.root)
        with self.assertRaises(ValueError):
            tls.local_ca("schule", ["not-an-ip"], real, self.root)

    def test_the_ca_key_is_never_where_the_web_service_reads(self):
        self.gen()
        self.assertIn("BEGIN CERTIFICATE", tls.ca_pem(self.root))
        self.assertNotIn("PRIVATE KEY", tls.ca_pem(self.root))
        info = tls.ca_info(self.root)
        self.assertTrue(info["present"])
        self.assertEqual(len(info["fingerprint"].split(":")), 32)
        self.assertIn("SSC Server CA", info["subject"])
        self.assertGreater(info["days_left"], 3600)
        self.assertEqual(tls.ca_info(self.d / "nowhere"), {"present": False})


@unittest.skipUnless(OPENSSL, "openssl not installed")
class FormatTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(isolate())
        self.root = self.d / "root"
        tls.local_ca("schule", ["192.168.1.9"], real, self.root)

    def test_crt_is_the_pem(self):
        ctype, name, data = tls.ca_download("crt", self.root)
        self.assertEqual((name, ctype), ("ssc-server-ca.crt", "application/x-x509-ca-cert"))
        self.assertEqual(data.decode(), tls.ca_pem(self.root))
        self.assertTrue(data.startswith(b"-----BEGIN CERTIFICATE-----"))

    def test_cer_is_the_same_certificate_as_der(self):
        ctype, name, der = tls.ca_download("cer", self.root)
        self.assertEqual(name, "ssc-server-ca.cer")
        back = openssl("x509", "-inform", "der", "-outform", "pem", input=der).stdout.decode().strip()
        self.assertEqual(back, tls.ca_pem(self.root).strip())                                               # DER and PEM are one certificate
        self.assertFalse(der.startswith(b"-----"))

    def test_the_apple_profile(self):
        ctype, name, data = tls.ca_download("mobileconfig", self.root, "schule")
        self.assertEqual((name, ctype), ("ssc-server-ca.mobileconfig", "application/x-apple-aspen-config"))
        p = plistlib.loads(data)
        self.assertEqual(p["PayloadType"], "Configuration")
        self.assertEqual(p["PayloadVersion"], 1)
        self.assertIn("SSC Server CA (schule)", p["PayloadDisplayName"])
        self.assertFalse(p["PayloadRemovalDisallowed"])                                                     # the user can remove it again
        self.assertEqual(len(p["PayloadContent"]), 1)
        c = p["PayloadContent"][0]
        self.assertEqual(c["PayloadType"], "com.apple.security.root")                                       # a trusted root certificate
        self.assertEqual(c["PayloadContent"], tls.ca_der(self.root))                                        # exactly the CA's certificate
        self.assertEqual(c["PayloadCertificateFileName"], "ssc-server-ca.cer")
        for u in (p["PayloadUUID"], c["PayloadUUID"]):
            self.assertRegex(u, r"^[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}$")
        self.assertNotEqual(p["PayloadUUID"], c["PayloadUUID"])
        self.assertNotIn(b"PRIVATE KEY", data)                                                              # the profile holds nothing secret
        self.assertEqual(tls.ca_download("mobileconfig", self.root, "schule")[2], data)                    # the same CA gives the same profile (installing again replaces it)

    def test_a_new_ca_is_a_new_profile(self):
        before = plistlib.loads(tls.ca_download("mobileconfig", self.root)[2])
        tls.local_ca("schule", ["192.168.1.9"], real, self.root, new_ca=True)
        after = plistlib.loads(tls.ca_download("mobileconfig", self.root)[2])
        self.assertNotEqual(before["PayloadUUID"], after["PayloadUUID"])
        self.assertNotEqual(before["PayloadIdentifier"], after["PayloadIdentifier"])

    def test_unknown_formats_and_no_ca(self):
        for bad in ("p12", "pem", "key", "", None, "../ca.key"):
            with self.assertRaises(ValueError, msg=bad):
                tls.ca_download(bad, self.root)
        with self.assertRaises(ValueError):
            tls.ca_download("crt", self.d / "nowhere")
        with self.assertRaises(ValueError):
            tls.mobileconfig(self.d / "nowhere")


class SettingsTests(unittest.TestCase):
    def test_settings(self):
        c = serverconf.validate({})
        self.assertFalse(c["tls"]["ca_public"])
        self.assertTrue(serverconf.validate({"tls": {"source": "local-ca", "ca_public": "yes"}})["tls"]["ca_public"])
        self.assertIn("local-ca", serverconf.TLS_SOURCES)

    def test_expiring_certificates_are_reported(self):
        h = serverconf.DEFAULTS["health"]
        self.assertEqual(health.alerts({}, None, h, cert_days=200), [])
        self.assertEqual(health.alerts({}, None, h, cert_days=None), [])
        a = health.alerts({}, None, h, cert_days=20)
        self.assertEqual([(x["id"], x["level"]) for x in a], [("cert", "warn")])
        self.assertEqual(health.alerts({}, None, h, cert_days=5)[0]["level"], "crit")
        a = health.alerts({}, None, h, cert_days=-2)
        self.assertIn("has expired", a[0]["text"])


@unittest.skipUnless(OPENSSL, "openssl not installed")
class ApplyTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(isolate())
        self.root = self.d / "root"

    def apply(self, cfg):
        seen = []
        ips = json.dumps([{"ifname": "eth0", "addr_info": [{"family": "inet", "local": "192.168.1.9", "prefixlen": 24}]}])

        def run(c):
            seen.append(c)
            if c[0] == "ip":
                return R(0, ips)
            return real(c) if c[0] == "openssl" else R()
        return applycfg.apply(["tls"], cfg, self.root, run), [" ".join(c) for c in seen]

    def test_the_tls_part_makes_the_ca_and_the_certificate_and_schedules_the_renewal(self):
        cfg = serverconf.validate({"web": {"https_port": 8443}, "tls": {"source": "local-ca"}, "network": {"hostname": "schule"}})
        res, cmds = self.apply(cfg)
        self.assertTrue(res["ok"], res)
        self.assertTrue((self.root / "etc/ssc/ca/ca.crt").exists() and (self.root / "etc/ssc/tls/cert.pem").exists())
        self.assertIn("systemctl enable --now ssc-cert-renew.timer", cmds)                                   # a nightly check re-issues it before it expires
        self.assertIn("systemctl restart ssc-server", cmds)
        self.assertEqual((self.root / "etc/systemd/system/ssc-cert-renew.timer").read_text(), tls.RENEW_UNITS["ssc-cert-renew.timer"])
        self.assertEqual(openssl("verify", "-CAfile", str(self.root / "etc/ssc/ca/ca.crt"), str(self.root / "etc/ssc/tls/cert.pem")).returncode, 0)

    def test_a_flag_file_asks_for_a_new_ca(self):
        cfg = serverconf.validate({"tls": {"source": "local-ca"}, "network": {"hostname": "schule"}})
        self.apply(cfg)
        first = (self.root / "etc/ssc/ca/ca.crt").read_text()
        self.apply(cfg)
        self.assertEqual((self.root / "etc/ssc/ca/ca.crt").read_text(), first)                               # no flag: the CA stays
        flag = serverconf.state_dir() / "apply" / "tls-newca"
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.write_text("1")
        self.apply(cfg)
        self.assertNotEqual((self.root / "etc/ssc/ca/ca.crt").read_text(), first)
        self.assertFalse(flag.exists())                                                                      # asked for once, not on every apply

    def test_the_web_part_issues_a_certificate_for_the_https_port(self):
        cfg = serverconf.validate({"web": {"https_port": 8443}, "tls": {"source": "local-ca"}, "network": {"hostname": "schule"}})
        res = applycfg.apply(["web"], cfg, self.root, lambda c: R(0, json.dumps([])) if c[0] == "ip" else (real(c) if c[0] == "openssl" else R()))
        self.assertTrue(res["ok"], res)
        self.assertEqual(json.loads((self.root / "etc/ssc/tls/meta.json").read_text())["source"], "local-ca")

    def test_leaving_the_local_ca_removes_the_nightly_check(self):
        self.apply(serverconf.validate({"tls": {"source": "local-ca"}}))
        res, cmds = self.apply(serverconf.validate({}))
        self.assertTrue(res["ok"], res)
        self.assertFalse((self.root / "etc/systemd/system/ssc-cert-renew.timer").exists())
        self.assertTrue((self.root / "etc/ssc/ca/ca.key").exists())                                          # the CA itself is kept: switching back must not lose it


class Client:
    def __init__(self, port):
        self.port, self.cookie = port, None

    def req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        h = {"Content-Type": "application/json"}
        if self.cookie:
            h["Cookie"] = self.cookie
        h.update(headers or {})
        c.request(method, path, json.dumps(body) if body is not None else None, h)
        r = c.getresponse()
        data = r.read()
        sc = r.getheader("Set-Cookie")
        if sc and "ssc_sess=" in sc and "ssc_sess=;" not in sc:
            self.cookie = sc.split(";")[0]
        return r.status, data, r

    def js(self, method, path, body=None):
        s, b, _ = self.req(method, path, body)
        try:
            return s, json.loads(b)
        except ValueError:
            return s, b

    def login(self, n, p):
        return self.req("POST", "/api/login", {"name": n, "password": p})[0]


@unittest.skipUnless(OPENSSL, "openssl not installed")
class WebTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = isolate()
        auth.reset_throttle()
        import serverapp
        con = auth.db()
        auth.create("boss", PW, "admin", con)
        auth.create("anna", PW, "user", con)
        core.space_add("alpha", "A")
        auth.create("spacey", PW, "admin", con, space="alpha")
        cls.root = Path(tempfile.mkdtemp(prefix="ssc-root-"))
        os.environ["SSC_ROOT"] = str(cls.root)
        tls.local_ca("schule", ["192.168.1.9"], real, cls.root)
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), serverapp.make_handler())
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.port = cls.srv.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        os.environ.pop("SSC_ROOT", None)

    def setUp(self):
        auth.reset_throttle()
        auth.SESSIONS.clear()
        con = auth.db()
        con.execute("delete from audit")
        con.commit()
        cfg = serverconf.load()
        cfg["web"].update(https=False, https_port=0, redirect_https=False)
        cfg["tls"].update(source="self-signed", ca_public=False)
        serverconf.save(cfg)
        self.c = {n: Client(self.port) for n in ("boss", "anna", "spacey")}
        for n, c in self.c.items():
            self.assertEqual(c.login(n, PW), 200, n)
        self.anon = Client(self.port)
        self.req_file = serverconf.state_dir() / "apply" / "request.json"
        self.req_file.unlink(missing_ok=True)
        (serverconf.state_dir() / "apply" / "tls-newca").unlink(missing_ok=True)

    # ---- downloads
    def test_server_administrators_download_every_format(self):
        for fmt, ctype, name in (("crt", "application/x-x509-ca-cert", "ssc-server-ca.crt"), ("cer", "application/x-x509-ca-cert", "ssc-server-ca.cer"),
                                 ("mobileconfig", "application/x-apple-aspen-config", "ssc-server-ca.mobileconfig")):
            s, body, r = self.c["boss"].req("GET", "/api/admin/tls/ca?format=" + fmt)
            self.assertEqual(s, 200, fmt)
            self.assertEqual(r.getheader("Content-Type").split(";")[0], ctype)
            self.assertIn(f'filename="{name}"', r.getheader("Content-Disposition"))
            self.assertEqual(r.getheader("X-Content-Type-Options"), "nosniff")
            self.assertEqual(body, tls.ca_download(fmt, self.root, "ssc-server")[2], fmt)
            self.assertNotIn(b"PRIVATE KEY", body)

    def test_nobody_else_downloads_it_without_the_switch(self):
        for fmt in ("crt", "cer", "mobileconfig"):
            for who in ("anna", "spacey"):
                self.assertEqual(self.c[who].req("GET", "/api/admin/tls/ca?format=" + fmt)[0], 403, (who, fmt))
            self.assertEqual(self.anon.req("GET", "/api/admin/tls/ca?format=" + fmt)[0], 403)
            self.assertEqual(self.anon.req("GET", f"/ssc-ca/ssc-server-ca.{fmt}")[0], 404)                  # the public link does not exist until it is switched on
        for bad in ("p12", "key", "", "../ca.key"):
            self.assertEqual(self.c["boss"].req("GET", "/api/admin/tls/ca?format=" + bad)[0], 404, bad)

    def test_the_public_link_when_it_is_switched_on(self):
        cfg = serverconf.load()
        cfg["tls"]["ca_public"] = True
        serverconf.save(cfg)
        for fmt, name in (("crt", "ssc-server-ca.crt"), ("cer", "ssc-server-ca.cer"), ("mobileconfig", "ssc-server-ca.mobileconfig")):
            s, body, r = self.anon.req("GET", "/ssc-ca/" + name)
            self.assertEqual(s, 200, name)
            self.assertEqual(body, tls.ca_download(fmt, self.root, "ssc-server")[2])
        for bad in ("ca.key", "../ca.key", "..%2Fca.key", "ssc-server-ca.p12", "ssc-server-ca.pem", "", "ca.crt", "%2e%2e/etc/ssc/ca/ca.key", "ssc-server-ca.crt/../ca.key"):
            s, body, r = self.anon.req("GET", "/ssc-ca/" + bad)
            self.assertNotEqual(s, 200, bad)
            self.assertNotIn(b"PRIVATE KEY", body, bad)
        self.assertNotIn(b"PRIVATE KEY", self.anon.req("GET", "/ssc-ca/ssc-server-ca.crt")[1])

    def test_devices_can_fetch_it_over_http_even_with_the_redirect_on(self):
        cfg = serverconf.load()
        cfg["web"].update(https_port=8443, redirect_https=True)
        cfg["tls"]["ca_public"] = True
        serverconf.save(cfg)
        s, body, r = self.anon.req("GET", "/ssc-ca/ssc-server-ca.mobileconfig")
        self.assertEqual(s, 200)                                                                               # not redirected: the device must trust the CA before HTTPS works
        self.assertEqual(self.anon.req("GET", "/")[0], 307)                                                    # everything else is

    def test_no_ca_no_download(self):
        old = os.environ["SSC_ROOT"]
        os.environ["SSC_ROOT"] = str(Path(tempfile.mkdtemp()))
        try:
            self.assertEqual(self.c["boss"].req("GET", "/api/admin/tls/ca?format=crt")[0], 404)
        finally:
            os.environ["SSC_ROOT"] = old

    # ---- the button
    def test_the_button_needs_a_server_administrator_and_the_password(self):
        for who in ("anna", "spacey"):
            self.assertEqual(self.c[who].req("POST", "/api/admin/tls/localca", {"password": PW})[0], 403)
            self.assertEqual(self.c[who].req("POST", "/api/admin/tls/capublic", {"password": PW, "enabled": True})[0], 403)
        self.assertEqual(self.anon.req("POST", "/api/admin/tls/localca", {"password": PW})[0], 403)
        for pw in ("", "wrong-password", None):
            self.assertEqual(self.c["boss"].req("POST", "/api/admin/tls/localca", {"password": pw})[0], 400, pw)
            self.assertEqual(self.c["boss"].req("POST", "/api/admin/tls/capublic", {"password": pw, "enabled": True})[0], 400, pw)
        self.assertFalse(self.req_file.exists())
        self.assertEqual(serverconf.load()["tls"]["source"], "self-signed")

    def test_generate_certificate(self):
        s, d = self.c["boss"].js("POST", "/api/admin/tls/localca", {"password": PW})
        self.assertEqual((s, d["source"]), (200, "local-ca"))
        self.assertEqual(serverconf.load()["tls"]["source"], "local-ca")
        self.assertIn("tls", json.loads(self.req_file.read_text())["parts"])
        self.assertFalse((serverconf.state_dir() / "apply" / "tls-newca").exists())                            # the CA stays
        self.req_file.unlink()
        s, d = self.c["boss"].js("POST", "/api/admin/tls/localca", {"password": PW, "new_ca": True})
        self.assertEqual(s, 200)
        self.assertTrue((serverconf.state_dir() / "apply" / "tls-newca").exists())                             # the root helper makes a NEW one
        s, d = self.c["boss"].js("POST", "/api/admin/tls/localca", {"password": PW})
        self.assertFalse((serverconf.state_dir() / "apply" / "tls-newca").exists())                            # a plain request cancels a pending one
        events = json.dumps(auth.audit_log(limit=100))
        self.assertIn("tls-localca", events)
        self.assertNotIn(PW, events)

    def test_the_public_switch(self):
        b = self.c["boss"]
        s, d = b.js("POST", "/api/admin/tls/capublic", {"password": PW, "enabled": True})
        self.assertEqual((s, d["ca_public"]), (200, True))
        self.assertTrue(serverconf.load()["tls"]["ca_public"])
        self.assertEqual(self.anon.req("GET", "/ssc-ca/ssc-server-ca.crt")[0], 200)
        s, d = b.js("POST", "/api/admin/tls/capublic", {"password": PW, "enabled": False})
        self.assertFalse(serverconf.load()["tls"]["ca_public"])
        self.assertEqual(self.anon.req("GET", "/ssc-ca/ssc-server-ca.crt")[0], 404)
        self.assertIn("tls-ca-public-on", json.dumps(auth.audit_log(limit=100)))

    def test_status_describes_the_ca(self):
        s, d = self.c["boss"].js("GET", "/api/admin/tls")
        self.assertEqual(s, 200)
        self.assertTrue(d["ca"]["present"])
        self.assertEqual(d["ca"]["fingerprint"], tls.ca_info(self.root)["fingerprint"])
        self.assertIn("SSC Server CA", d["ca"]["subject"])
        self.assertFalse(d["settings"]["ca_public"])
        self.assertNotIn("PRIVATE", json.dumps(d))

    def test_the_generic_routes_cannot_change_any_of_it(self):
        b = self.c["boss"]
        self.assertEqual(b.req("POST", "/api/admin/config", {"tls": {"source": "local-ca", "ca_public": True}})[0], 200)
        t = serverconf.load()["tls"]
        self.assertEqual((t["source"], t["ca_public"]), ("self-signed", False))
        backup = json.loads(b.req("GET", "/api/admin/backup")[1])
        backup["settings"]["tls"] = {"source": "local-ca", "domain": "", "email": "", "staging": False, "ca_public": True}
        self.assertEqual(b.req("POST", "/api/admin/restore", {"settings": backup["settings"]})[0], 200)
        t = serverconf.load()["tls"]
        self.assertEqual((t["source"], t["ca_public"]), ("self-signed", False))


@unittest.skipUnless(OPENSSL, "openssl not installed")
class ConsoleAndPageTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(isolate())
        import ssconfig
        self.sc = ssconfig

    def test_console(self):
        self.assertEqual(self.sc.main(["https", "localca"]), 0)
        self.assertEqual(serverconf.load()["tls"]["source"], "local-ca")
        flag = serverconf.state_dir() / "apply" / "tls-newca"
        self.assertFalse(flag.exists())
        self.assertEqual(self.sc.main(["https", "localca", "--new-ca"]), 0)
        self.assertTrue(flag.exists())
        self.assertEqual(self.sc.main(["https", "localca"]), 0)
        self.assertFalse(flag.exists())
        self.assertEqual(self.sc.main(["https", "capublic", "on"]), 0)
        self.assertTrue(serverconf.load()["tls"]["ca_public"])
        self.assertEqual(self.sc.main(["https", "capublic", "off"]), 0)
        self.assertEqual(self.sc.main(["https", "capublic", "maybe"]), 2)
        self.assertEqual(self.sc.main(["https", "status"]), 0)

    def test_the_renewal_command_reissues_from_the_ca(self):
        root = self.d / "root"
        os.environ["SSC_ROOT"] = str(root)
        try:
            self.sc.main(["https", "localca"])
            # a nearly expired certificate for exactly the names the renewal will see (the machine's own addresses, or none)
            tls.local_ca(serverconf.load()["network"]["hostname"], [], real, root, force=True, server_days=5)
            before = (root / "etc/ssc/tls/cert.pem").read_text()
            if os.geteuid() == 0 or os.environ.get("SSC_ROOT"):
                self.assertEqual(self.sc.main(["https", "renew"]), 0)
                self.assertNotEqual((root / "etc/ssc/tls/cert.pem").read_text(), before)
        finally:
            os.environ.pop("SSC_ROOT", None)

    def test_the_page(self):
        html = (ROOT / "server/admin.html").read_text(encoding="utf-8")
        for needle in ("Generate certificate", "certLocal", "certPublic", "/api/admin/tls/ca?format=mobileconfig", "/api/admin/tls/ca?format=cer", "/api/admin/tls/ca?format=crt",
                       "iPhone / iPad / Mac", "Certificate Trust Settings", "/ssc-ca/ssc-server-ca.mobileconfig", "New CA", "Android", "update-ca-certificates"):
            self.assertIn(needle, html)
        js = html[html.index("<script>") + 8:html.index("</script>")]
        f = Path(tempfile.mkdtemp()) / "a.js"
        f.write_text(js, encoding="utf-8")
        node = shutil.which("node")
        if node:
            self.assertEqual(subprocess.run([node, "--check", str(f)], capture_output=True, text=True).returncode, 0)


if __name__ == "__main__":
    unittest.main()
