"""HTTP and HTTPS together, redirect to HTTPS, and real certificates: your own, or from Let's Encrypt (through certbot)."""
import os as _os, tempfile as _tf
_os.environ.setdefault("SSC_DATA_DIR", _tf.mkdtemp(prefix="ssc-test-"))      # before core is imported: the tests must never touch the real ~/.ssc
import http.client
import json
import os
import shutil
import socket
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

_SAVED = {}
OPENSSL = shutil.which("openssl")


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
    d = tempfile.mkdtemp(prefix="ssc-https-")
    os.environ["SSC_DATA_DIR"], os.environ["SSC_VAULT"] = d, "file"
    os.environ.pop("SSC_PROFILE", None)
    os.environ.pop("SSC_ROOT", None)
    core.HOME, core.DB = Path(d), Path(d) / "data.db"
    core.set_profile(None)
    return d


import applycfg  # noqa: E402
import auth  # noqa: E402
import serverconf  # noqa: E402
import tls  # noqa: E402

PW = "longenough1"


class R:
    def __init__(self, rc=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


def make_cert(folder, cn="localhost", days=30, names=("localhost", "127.0.0.1"), name="c"):
    """A real certificate and key (self-made) in `folder`. -> (cert path, key path)."""
    cert, key = Path(folder) / f"{name}.pem", Path(folder) / f"{name}.key"
    san = ",".join(("IP:" if n[0].isdigit() else "DNS:") + n for n in names)
    r = subprocess.run([OPENSSL, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", str(days), "-keyout", str(key),                                  # RSA: every TLS stack handshakes it
                        "-out", str(cert), "-subj", f"/CN={cn}", "-addext", f"subjectAltName={san}"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return cert, key


# ------------------------------------------------------------------ settings
class SettingsTests(unittest.TestCase):
    def test_defaults(self):
        c = serverconf.validate({})
        self.assertEqual((c["web"]["https"], c["web"]["https_port"], c["web"]["redirect_https"]), (False, 0, False))
        self.assertEqual(c["tls"], {"source": "self-signed", "domain": "", "email": "", "staging": False, "ca_public": False})
        self.assertEqual(serverconf.https_mode(c), "off")

    def test_the_three_modes(self):
        self.assertEqual(serverconf.https_mode(serverconf.validate({"web": {"https": True}})), "only")
        self.assertEqual(serverconf.https_mode(serverconf.validate({"web": {"https_port": 8443}})), "both")

    def test_ports(self):
        for bad in ({"web": {"https_port": 8080}}, {"web": {"https_port": "x"}}, {"web": {"https_port": 70000}}, {"web": {"https_port": -1}},
                    {"links": {"port": 8443}, "web": {"https_port": 8443}}, {"ssh": {"port": 8443}, "web": {"https_port": 8443}}):
            with self.assertRaises(ValueError, msg=bad):
                serverconf.validate(bad)

    def test_redirect_needs_both_listeners(self):
        self.assertTrue(serverconf.validate({"web": {"https_port": 8443, "redirect_https": True}})["web"]["redirect_https"])
        for bad in ({"redirect_https": True}, {"https": True, "https_port": 8443, "redirect_https": True}):
            with self.assertRaises(ValueError, msg=bad):
                serverconf.validate({"web": bad})

    def test_certificate_source(self):
        for bad in ({"source": "magic"}, {"source": "letsencrypt"}, {"source": "letsencrypt", "domain": "1.2.3.4", "email": "a@b.org"},
                    {"source": "letsencrypt", "domain": "-d evil.example.org", "email": "a@b.org"}, {"source": "letsencrypt", "domain": "a;b.example.org", "email": "a@b.org"},
                    {"source": "letsencrypt", "domain": "school.example.org", "email": "nope"}, {"source": "letsencrypt", "domain": "localhost", "email": "a@b.org"}):
            with self.assertRaises(ValueError, msg=bad):
                serverconf.validate({"tls": bad})
        ok = serverconf.validate({"tls": {"source": "letsencrypt", "domain": " School.Example.ORG ", "email": "a@b.org", "staging": "yes"}})["tls"]
        self.assertEqual((ok["domain"], ok["staging"]), ("school.example.org", True))

    def test_firewall_and_addresses(self):
        c = serverconf.validate({"web": {"https_port": 8443}})
        self.assertIn("8443", serverconf.render_nftables(c))
        self.assertNotIn("8443", serverconf.render_nftables(serverconf.validate({})))
        addrs = [("eth0", "192.168.1.5/24")]
        self.assertEqual(serverconf.server_urls(c, addrs), ["http://192.168.1.5:8080/", "https://192.168.1.5:8443/"])
        self.assertEqual(serverconf.server_urls(serverconf.validate({"web": {"https": True}}), addrs), ["https://192.168.1.5:8080/"])
        self.assertEqual(serverconf.server_urls(serverconf.validate({"web": {"https_port": 443}}), addrs)[1], "https://192.168.1.5/")

    def test_changes_are_noticed(self):
        import serverapp
        import ssconfig
        a, b = serverconf.validate({}), serverconf.validate({"web": {"https_port": 8443}})
        self.assertIn("firewall", serverapp.changed_parts(a, b))
        self.assertIn("web", serverapp.changed_parts(a, b))
        self.assertIn("firewall", ssconfig.changed(a, b))
        c = serverconf.validate({"tls": {"source": "custom"}})
        self.assertIn("tls", serverapp.changed_parts(a, c))
        self.assertIn("tls", ssconfig.changed(a, c))


# ------------------------------------------------------------------ certificates
@unittest.skipUnless(OPENSSL, "openssl not installed")
class CertificateTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(isolate())
        self.root = self.d / "root"
        self.pems = self.d / "pems"
        self.pems.mkdir()

    def read(self, path):
        return Path(path).read_text()

    def test_clean_pem_keeps_the_parts_that_look_like_pem(self):
        c, k = make_cert(self.pems)
        cert, key = tls.clean_pem("junk before\n" + self.read(c) + "\n\ntrailing junk", "# my key\n" + self.read(k))
        self.assertTrue(cert.startswith("-----BEGIN CERTIFICATE-----") and cert.endswith("-----END CERTIFICATE-----\n"))
        self.assertNotIn("junk", cert + key)
        c2, _ = make_cert(self.pems, name="chain")
        chain, _ = tls.clean_pem(self.read(c) + self.read(c2), self.read(k))
        self.assertEqual(chain.count("BEGIN CERTIFICATE"), 2)                                 # a chain stays a chain

    def test_clean_pem_refuses_what_is_not_usable(self):
        c, k = make_cert(self.pems)
        for label, cert, key in (("no certificate", "hello", self.read(k)), ("no key", self.read(c), "hello"), ("two keys", self.read(c), self.read(k) * 2),
                                 ("empty", "", ""), ("too large", "x" * 70000, self.read(k)),
                                 ("passphrase", self.read(c), "-----BEGIN ENCRYPTED PRIVATE KEY-----\nAAAA\n-----END ENCRYPTED PRIVATE KEY-----")):
            with self.assertRaises(ValueError, msg=label):
                tls.clean_pem(cert, key)

    def test_a_key_that_does_not_belong_is_refused(self):
        c1, k1 = make_cert(self.pems, name="one")
        c2, k2 = make_cert(self.pems, name="two")
        tls.check_pair(c1, k1)
        with self.assertRaisesRegex(ValueError, "do not belong together"):
            tls.check_pair(c1, k2)
        with self.assertRaisesRegex(ValueError, "do not belong together|could not read"):
            tls.check_pair(c1, self.d / "missing.key")

    def test_install_puts_the_files_in_place_and_leaves_no_copy(self):
        c, k = make_cert(self.pems)
        cert, key = tls.clean_pem(self.read(c), self.read(k))
        note = tls.install(cert, key, self.root)
        d = self.root / "etc/ssc/tls"
        self.assertEqual((d / "cert.pem").read_text(), cert)
        self.assertEqual((d / "key.pem").read_text(), key)
        self.assertEqual(oct((d / "key.pem").stat().st_mode & 0o777), "0o640")               # not world-readable
        self.assertEqual(oct((d / "cert.pem").stat().st_mode & 0o777), "0o644")
        self.assertEqual(json.loads((d / "meta.json").read_text())["source"], "custom")
        self.assertFalse((d / ".incoming").exists())                                          # the staging copy of the key is gone
        self.assertEqual(sorted(p.name for p in d.iterdir()), ["cert.pem", "key.pem", "meta.json"])
        self.assertIn("installed", note)
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(d / "cert.pem", d / "key.pem")

    def test_an_expired_certificate_is_refused_and_nothing_changes(self):
        c, k = make_cert(self.pems)
        tls.install(*tls.clean_pem(self.read(c), self.read(k)), self.root)
        before = (self.root / "etc/ssc/tls/cert.pem").read_text()
        c2, k2 = make_cert(self.pems, name="new")
        with self.assertRaisesRegex(ValueError, "expired"):
            tls.install(*tls.clean_pem(self.read(c2), self.read(k2)), self.root, run=lambda cmd: R(1) if "-checkend" in cmd else R(0))
        self.assertEqual((self.root / "etc/ssc/tls/cert.pem").read_text(), before)
        self.assertFalse((self.root / "etc/ssc/tls/.incoming").exists())

    def test_install_of_a_bad_pair_changes_nothing(self):
        c1, k1 = make_cert(self.pems, name="one")
        c2, k2 = make_cert(self.pems, name="two")
        tls.install(*tls.clean_pem(self.read(c1), self.read(k1)), self.root)
        before = (self.root / "etc/ssc/tls/key.pem").read_text()
        with self.assertRaises(ValueError):
            tls.install(*tls.clean_pem(self.read(c2), self.read(k1)), self.root)
        self.assertEqual((self.root / "etc/ssc/tls/key.pem").read_text(), before)

    def test_details_of_a_real_certificate(self):
        c, k = make_cert(self.pems, cn="school.example.org", days=90, names=("school.example.org", "10.1.2.3"))
        tls.install(*tls.clean_pem(self.read(c), self.read(k)), self.root)
        info = tls.details(self.root)
        self.assertIn("school.example.org", info["subject"])
        self.assertTrue(info["self_signed"])                                                  # issuer == subject
        self.assertIn(info["days_left"], (89, 90))
        self.assertIn("school.example.org", info["names"])
        self.assertIn("10.1.2.3", info["names"])
        self.assertEqual(tls.describe(self.root)["source"], "custom")
        self.assertEqual(tls.details(self.d / "nowhere")["subject"], "")                      # no certificate: empty, no error

    def test_staged_upload_is_installed_and_wiped(self):
        c, k = make_cert(self.pems)
        tls.stage(*tls.clean_pem(self.read(c), self.read(k)))
        sc, sk = tls.staged_paths()
        self.assertEqual(oct(sk.stat().st_mode & 0o777), "0o600")
        tls.install_staged(self.root)
        self.assertFalse(sc.exists() or sk.exists())
        self.assertTrue((self.root / "etc/ssc/tls/cert.pem").exists())
        with self.assertRaisesRegex(ValueError, "no uploaded certificate"):
            tls.install_staged(self.root)

    def test_staged_files_are_wiped_even_when_they_are_refused(self):
        c1, k1 = make_cert(self.pems, name="one")
        c2, k2 = make_cert(self.pems, name="two")
        c, _ = tls.staged_paths()
        c.parent.mkdir(parents=True, exist_ok=True)
        c.write_text(self.read(c1))
        tls.staged_paths()[1].write_text(self.read(k2))
        with self.assertRaises(ValueError):
            tls.install_staged(self.root)
        self.assertFalse(tls.staged_paths()[0].exists() or tls.staged_paths()[1].exists())


class LetsEncryptTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(isolate())
        self.root = self.d / "root"
        self.live = self.d / "live"
        self.calls = []

    def fake_live(self, cn="school.example.org"):
        folder = self.live / "ssc"
        folder.mkdir(parents=True, exist_ok=True)
        if OPENSSL:
            c, k = make_cert(folder, cn=cn, names=(cn,), name="x")
            (folder / "fullchain.pem").write_text(c.read_text())
            (folder / "privkey.pem").write_text(k.read_text())
        return folder

    def certbot(self, rc=0, err=""):
        def run(cmd):
            self.calls.append(cmd)
            if cmd[0] == "certbot":
                return R(rc, "", err)
            return R(0, "", "")                                                       # openssl x509 -checkend and friends
        return run

    def test_the_command(self):
        cmd = tls.certbot_command("school.example.org", "me@example.org")
        self.assertEqual(cmd[:2], ["certbot", "certonly"])
        for part in ("--webroot", "--agree-tos", "--non-interactive", "--cert-name", "ssc", "--keep-until-expiring", "school.example.org", "me@example.org"):
            self.assertIn(part, cmd)
        self.assertEqual(cmd[cmd.index("-w") + 1], str(tls.acme_dir()))
        self.assertNotIn("--staging", cmd)
        self.assertIn("--staging", tls.certbot_command("school.example.org", "me@example.org", staging=True))
        self.assertEqual(tls.certbot_command("school.example.org", "m@e.org", renew=True)[:2], ["certbot", "renew"])
        for bad in ("-d evil.example.org", "a b.example.org", "x;y.org", "1.2.3.4", "localhost", ""):
            with self.assertRaises(ValueError, msg=bad):
                tls.certbot_command(bad, "me@example.org")

    @unittest.skipUnless(OPENSSL, "openssl not installed")
    def test_issuing_installs_the_certificate(self):
        self.fake_live()
        note, changed = tls.letsencrypt("school.example.org", "me@example.org", False, self.root, self.certbot(), live=str(self.live))
        self.assertTrue(changed)
        self.assertIn("installed", note)
        self.assertEqual(json.loads((self.root / "etc/ssc/tls/meta.json").read_text())["source"], "letsencrypt")
        self.assertTrue((tls.acme_dir() / ".well-known/acme-challenge").is_dir())            # the folder certbot writes the proof into
        self.assertIn("certbot", [c[0] for c in self.calls])

    @unittest.skipUnless(OPENSSL, "openssl not installed")
    def test_a_staging_certificate_says_so(self):
        self.fake_live()
        note, _ = tls.letsencrypt("school.example.org", "me@example.org", True, self.root, self.certbot(), live=str(self.live))
        self.assertIn("STAGING", note)
        self.assertIn("--staging", self.calls[0])

    @unittest.skipUnless(OPENSSL, "openssl not installed")
    def test_renewing_an_unchanged_certificate_does_nothing(self):
        self.fake_live()
        tls.letsencrypt("school.example.org", "me@example.org", False, self.root, self.certbot(), live=str(self.live))
        note, changed = tls.letsencrypt("school.example.org", "me@example.org", False, self.root, self.certbot(), renew=True, live=str(self.live))
        self.assertFalse(changed)
        self.assertIn("nothing to renew", note)
        self.assertEqual(self.calls[-1][:2], ["certbot", "renew"])

    def test_a_refusal_is_explained(self):
        with self.assertRaises(RuntimeError) as e:
            tls.letsencrypt("school.example.org", "me@example.org", False, self.root, self.certbot(1, "Challenge failed for domain school.example.org"), live=str(self.live))
        self.assertIn("Challenge failed", str(e.exception))
        self.assertIn("port 80", str(e.exception))
        self.assertFalse((self.root / "etc/ssc/tls/cert.pem").exists())

    def test_certbot_missing(self):
        def run(cmd):
            raise FileNotFoundError("certbot")
        with self.assertRaisesRegex(RuntimeError, "certbot is not available"):
            tls.letsencrypt("school.example.org", "me@example.org", False, self.root, run, live=str(self.live))

    def test_unusable_files_from_certbot(self):
        (self.live / "ssc").mkdir(parents=True)
        (self.live / "ssc/fullchain.pem").write_text("junk")
        (self.live / "ssc/privkey.pem").write_text("junk")
        with self.assertRaisesRegex(RuntimeError, "can't be used"):
            tls.letsencrypt("school.example.org", "me@example.org", False, self.root, self.certbot(), live=str(self.live))

    def test_challenge_files_are_only_plain_tokens_from_one_folder(self):
        d = tls.acme_dir() / ".well-known" / "acme-challenge"
        d.mkdir(parents=True)
        (d / "abcdefghij0123456789_-ABCD").write_text("proof")
        (tls.acme_dir() / "secret.txt").write_text("secret")
        self.assertEqual(tls.challenge_file("abcdefghij0123456789_-ABCD").read_text(), "proof")
        for bad in ("../secret.txt", "..%2fsecret.txt", "abc", "a" * 200, "", "tok/en0123456789abcd", "tok.en0123456789abcd", "abcdefghij0123456789\\x00"):
            self.assertIsNone(tls.challenge_file(bad), bad)
        self.assertIsNone(tls.challenge_file("abcdefghij0123456789zzz"))                      # not there


# ------------------------------------------------------------------ the root helper
class ApplyTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(isolate())
        self.root = self.d / "root"

    def apply(self, parts, cfg, run=None):
        seen = []
        ips = json.dumps([{"ifname": "eth0", "addr_info": [{"family": "inet", "local": "192.168.1.9", "prefixlen": 24}]}])

        def default(c):
            seen.append(c)
            if c[0] == "ip":
                return R(0, ips)
            if c[0] == "openssl" and "-keyout" in c:                                  # make a certificate: write something that is at least a file
                Path(c[c.index("-keyout") + 1]).write_text("KEY")
                Path(c[c.index("-out") + 1]).write_text("CERT")
            return R()
        res = applycfg.apply(parts, cfg, self.root, run or default)
        return res, [" ".join(c) for c in seen]

    def test_the_part_exists(self):
        self.assertIn("tls", applycfg.ORDER)
        self.assertLess(applycfg.ORDER.index("tls"), applycfg.ORDER.index("web"))

    def test_self_signed_is_made_again(self):
        cfg = serverconf.validate({"web": {"https_port": 8443}})
        res, cmds = self.apply(["tls"], cfg)
        self.assertTrue(res["ok"], res)
        self.assertTrue(any(c.startswith("openssl req") for c in cmds))
        self.assertIn("systemctl restart ssc-server", cmds)                              # HTTPS is on: the service takes the new certificate
        self.assertIn("systemctl disable --now ssc-cert-renew.timer", cmds)

    def test_no_restart_when_https_is_off(self):
        res, cmds = self.apply(["tls"], serverconf.validate({}))
        self.assertTrue(res["ok"], res)
        self.assertNotIn("systemctl restart ssc-server", cmds)

    @unittest.skipUnless(OPENSSL, "openssl not installed")
    def test_a_custom_certificate_comes_from_the_staged_files(self):
        pems = self.d / "p"
        pems.mkdir()
        c, k = make_cert(pems)
        tls.stage(*tls.clean_pem(c.read_text(), k.read_text()))
        cfg = serverconf.validate({"web": {"https": True}, "tls": {"source": "custom"}})
        res, cmds = self.apply(["tls"], cfg, run=lambda cmd: subprocess.run(cmd, capture_output=True, text=True) if cmd[0] == "openssl" else R())
        self.assertTrue(res["ok"], res)
        self.assertTrue((self.root / "etc/ssc/tls/cert.pem").exists())
        self.assertFalse(tls.staged_paths()[1].exists())
        self.assertIn("installed", " ".join(res["done"]))

    def test_a_custom_certificate_without_an_upload_is_reported(self):
        res, _ = self.apply(["tls"], serverconf.validate({"tls": {"source": "custom"}}))
        self.assertFalse(res["ok"])
        self.assertIn("no uploaded certificate", res["failed"][0])

    @unittest.skipUnless(OPENSSL, "openssl not installed")
    def test_letsencrypt_installs_units_and_the_nightly_check(self):
        live = self.d / "live" / "ssc"
        live.mkdir(parents=True)
        c, k = make_cert(live, cn="school.example.org", names=("school.example.org",), name="x")
        (live / "fullchain.pem").write_text(c.read_text())
        (live / "privkey.pem").write_text(k.read_text())
        old = tls.letsencrypt.__defaults__
        cfg = serverconf.validate({"web": {"https_port": 8443}, "tls": {"source": "letsencrypt", "domain": "school.example.org", "email": "me@example.org"}})
        seen = []

        def run(cmd):
            seen.append(cmd)
            return subprocess.run(cmd, capture_output=True, text=True) if cmd[0] == "openssl" else R()
        orig = tls.letsencrypt

        def patched(domain, email, staging=False, root=None, run=None, renew=False, live_dir=None):
            return orig(domain, email, staging, root, run, renew, live=str(self.d / "live"))
        tls.letsencrypt = patched
        try:
            res = applycfg.apply(["tls"], cfg, self.root, run)
        finally:
            tls.letsencrypt = orig
        self.assertTrue(res["ok"], res)
        unit = self.root / "etc/systemd/system"
        self.assertEqual((unit / "ssc-cert-renew.timer").read_text(), tls.RENEW_UNITS["ssc-cert-renew.timer"])
        self.assertIn("ssconfig.py https renew", (unit / "ssc-cert-renew.service").read_text())
        flat = [" ".join(c) for c in seen]
        self.assertIn("systemctl enable --now ssc-cert-renew.timer", flat)
        self.assertIn("systemctl restart ssc-server", flat)
        res2, cmds2 = self.apply(["tls"], serverconf.validate({}))                                   # back to self-signed: the nightly check goes away
        self.assertTrue(res2["ok"], res2)
        self.assertFalse((unit / "ssc-cert-renew.timer").exists())
        self.assertIn("systemctl disable --now ssc-cert-renew.timer", cmds2)

    def test_a_refusal_from_letsencrypt_fails_the_part_with_its_words(self):
        cfg = serverconf.validate({"tls": {"source": "letsencrypt", "domain": "school.example.org", "email": "me@example.org"}})
        res, _ = self.apply(["tls"], cfg, run=lambda c: R(1, "", "Timeout during connect") if c[0] == "certbot" else R())
        self.assertFalse(res["ok"])
        self.assertIn("Timeout during connect", res["failed"][0])

    def test_the_web_part_needs_a_certificate_when_it_is_not_self_signed(self):
        cfg = serverconf.validate({"web": {"https": True}, "tls": {"source": "custom"}})
        res, _ = self.apply(["web"], cfg)
        self.assertFalse(res["ok"])
        self.assertIn("no certificate yet", res["failed"][0])
        res, cmds = self.apply(["web"], serverconf.validate({"web": {"https": True}}))          # self-signed: made on the spot, as before
        self.assertTrue(res["ok"], res)
        self.assertTrue(any(c.startswith("openssl req") for c in cmds))

    def test_the_web_part_makes_a_certificate_for_the_extra_https_port_too(self):
        res, cmds = self.apply(["web"], serverconf.validate({"web": {"https_port": 8443}}))
        self.assertTrue(res["ok"], res)
        self.assertTrue(any(c.startswith("openssl req") for c in cmds))


# ------------------------------------------------------------------ the web service
class Client:
    def __init__(self, port, tls_on=False):
        self.port, self.cookie, self.tls_on = port, None, tls_on

    def conn(self):
        if self.tls_on:
            ctx = ssl._create_unverified_context()
            return http.client.HTTPSConnection("127.0.0.1", self.port, timeout=10, context=ctx)
        return http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)

    def req(self, method, path, body=None, headers=None):
        c = self.conn()
        h = {"Content-Type": "application/json"}
        if self.cookie:
            h["Cookie"] = self.cookie
        h.update(headers or {})
        c.request(method, path, json.dumps(body) if body is not None else None, h)
        r = c.getresponse()
        data = r.read().decode("utf-8", "replace")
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


class WebTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        d = isolate()
        auth.reset_throttle()
        import serverapp
        cls.sa = serverapp
        con = auth.db()
        auth.create("boss", PW, "admin", con)
        auth.create("anna", PW, "user", con)
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), serverapp.make_handler())
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.port = cls.srv.server_address[1]
        cls.tls_srv = None
        if OPENSSL:
            c, k = make_cert(d)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(c, k)
            cls.tls_srv = ThreadingHTTPServer(("127.0.0.1", 0), serverapp.make_handler())
            cls.tls_srv.socket = ctx.wrap_socket(cls.tls_srv.socket, server_side=True)
            threading.Thread(target=cls.tls_srv.serve_forever, daemon=True).start()
            cls.tls_port = cls.tls_srv.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        if cls.tls_srv:
            cls.tls_srv.shutdown()

    def setUp(self):
        auth.reset_throttle()
        auth.SESSIONS.clear()
        con = auth.db()
        con.execute("delete from audit")
        con.commit()
        self.set_web()
        cfg = serverconf.load()
        cfg["tls"].update(source="self-signed", domain="", email="", staging=False)
        cfg["terminal"].update(enabled=False, allow_http=False)
        serverconf.save(cfg)
        self.http = Client(self.port)
        self.req_file = serverconf.state_dir() / "apply" / "request.json"
        self.req_file.unlink(missing_ok=True)
        for f in tls.staged_paths():
            f.unlink(missing_ok=True)

    def set_web(self, **web):
        cfg = serverconf.load()
        cfg["web"].update(https=False, https_port=0, redirect_https=False)
        cfg["web"].update(web)
        serverconf.save(cfg)

    def login(self, who="boss", tls_on=False):
        c = Client(self.tls_port if tls_on else self.port, tls_on)
        s, b, r = c.req("POST", "/api/login", {"name": who, "password": PW})
        self.assertEqual(s, 200, b)
        return c, r

    # ---- redirect
    def test_redirect_sends_http_to_the_https_port(self):
        self.set_web(https_port=8443, redirect_https=True)
        s, b, r = self.http.req("GET", "/")
        self.assertEqual((s, r.getheader("Location")), (307, "https://127.0.0.1:8443/"))
        s, b, r = self.http.req("GET", "/admin?tab=x", headers={"Host": "school.local:8080"})
        self.assertEqual(r.getheader("Location"), "https://school.local:8443/admin?tab=x")          # same host, new port, path and query kept
        s, b, r = self.http.req("POST", "/api/login", {"name": "boss", "password": PW})
        self.assertEqual((s, r.getheader("Location")), (307, "https://127.0.0.1:8443/api/login"))   # 307: the method is kept
        self.assertEqual(r.getheader("Cache-Control"), "no-store")                                   # temporary: a browser must not remember it forever
        self.set_web(https_port=443, redirect_https=True)
        self.assertEqual(self.http.req("GET", "/", headers={"Host": "school.local"})[2].getheader("Location"), "https://school.local/")

    def test_health_and_the_letsencrypt_challenge_are_never_redirected(self):
        self.set_web(https_port=8443, redirect_https=True)
        self.assertEqual(self.http.req("GET", "/health")[0], 200)                                    # checks after an update use plain HTTP
        d = tls.acme_dir() / ".well-known" / "acme-challenge"
        d.mkdir(parents=True, exist_ok=True)
        (d / "abcdefghij0123456789_-ABCD").write_text("proof.thumbprint")
        s, b, r = self.http.req("GET", "/.well-known/acme-challenge/abcdefghij0123456789_-ABCD")
        self.assertEqual((s, b), (200, "proof.thumbprint"))
        self.assertEqual(self.http.req("GET", "/.well-known/acme-challenge/nonexistenttoken0123456")[0], 404)
        self.assertEqual(self.http.req("GET", "/.well-known/acme-challenge/../../etc/passwd")[0], 404)

    def test_no_redirect_unless_asked_and_never_over_https(self):
        self.assertEqual(self.http.req("GET", "/")[0], 200)                                          # off by default
        self.set_web(https_port=8443)
        self.assertEqual(self.http.req("GET", "/")[0], 200)                                          # both listeners, no redirect: HTTP keeps working
        if OPENSSL:
            self.set_web(https_port=8443, redirect_https=True)
            self.assertEqual(Client(self.tls_port, True).req("GET", "/")[0], 200)                    # an HTTPS request is never sent anywhere

    def test_a_strange_host_header_is_refused_not_followed(self):
        self.set_web(https_port=8443, redirect_https=True)
        for host in ("evil.example/../x", "a b", "x\\@y", "http://evil", ""):
            s, b, r = self.http.req("GET", "/", headers={"Host": host})
            self.assertNotEqual(s, 307, host)

    # ---- per request
    @unittest.skipUnless(OPENSSL, "openssl not installed")
    def test_the_session_cookie_is_secure_only_over_https(self):
        _, r = self.login("boss")
        self.assertNotIn("Secure", r.getheader("Set-Cookie"))                                        # HTTP must keep working
        _, r = self.login("boss", tls_on=True)
        self.assertIn("Secure", r.getheader("Set-Cookie"))

    @unittest.skipUnless(OPENSSL, "openssl not installed")
    def test_the_same_account_works_on_both(self):
        a, _ = self.login("boss")
        b, _ = self.login("boss", tls_on=True)
        self.assertEqual(a.req("GET", "/api/me")[0], 200)
        self.assertEqual(b.req("GET", "/api/me")[0], 200)

    # ---- servers
    def test_build_tls_only_in_the_both_mode(self):
        self.assertIsNone(self.sa.build_tls(serverconf.validate({})))
        self.assertIsNone(self.sa.build_tls(serverconf.validate({"web": {"https": True}})))

    @unittest.skipUnless(OPENSSL, "openssl not installed")
    def test_both_servers_start_with_a_certificate_and_fall_back_without(self):
        root = Path(tempfile.mkdtemp())
        os.environ["SSC_ROOT"] = str(root)
        try:
            cfg = serverconf.validate({"web": {"https_port": 18443, "bind": "127.0.0.1", "port": 18080}})
            self.assertIsNone(self.sa.build_tls(cfg))                                                # no certificate yet: HTTP only, no crash
            (root / "etc/ssc/tls").mkdir(parents=True)
            c, k = make_cert(root / "etc/ssc/tls", name="x")
            shutil.copy(c, root / "etc/ssc/tls/cert.pem")
            shutil.copy(k, root / "etc/ssc/tls/key.pem")
            cfg["web"]["https_port"] = 0
            cfg["web"]["https_port"] = self.free_port()
            srv = self.sa.build_tls(cfg)
            self.assertIsNotNone(srv)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                self.assertEqual(Client(srv.server_address[1], True).req("GET", "/health")[0], 200)
            finally:
                srv.shutdown()
                srv.server_close()
            self.assertTrue(self.sa.TLS["on"])
        finally:
            os.environ.pop("SSC_ROOT", None)
            self.sa.TLS["on"] = False

    @staticmethod
    def free_port():
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        p = s.getsockname()[1]
        s.close()
        return p

    # ---- the certificate calls
    def test_certificate_calls_are_for_server_administrators_with_their_password(self):
        anon = Client(self.port)
        user, _ = self.login("anna")
        boss, _ = self.login("boss")
        for method, path, body in (("GET", "/api/admin/tls", None), ("POST", "/api/admin/tls/custom", {"cert": "x", "key": "y", "password": PW}),
                                   ("POST", "/api/admin/tls/letsencrypt", {"domain": "a.example.org", "email": "a@b.org", "password": PW}),
                                   ("POST", "/api/admin/tls/selfsigned", {"password": PW})):
            for who in (anon, user):
                self.assertEqual(who.req(method, path, body)[0], 403, (method, path))
        for path in ("custom", "letsencrypt", "selfsigned"):
            s, b, _ = boss.req("POST", "/api/admin/tls/" + path, {"cert": "x", "key": "y", "domain": "a.example.org", "email": "a@b.org", "password": "wrong-password"})
            self.assertEqual(s, 400, path)
        self.assertFalse(self.req_file.exists())
        self.assertEqual(serverconf.load()["tls"]["source"], "self-signed")

    def test_status(self):
        boss, _ = self.login("boss")
        s, d = boss.js("GET", "/api/admin/tls")
        self.assertEqual(s, 200)
        for k in ("source", "present", "fingerprint", "subject", "issuer", "not_after", "days_left", "settings", "mode", "secure_request", "redirect", "https_port"):
            self.assertIn(k, d)
        self.assertEqual((d["mode"], d["secure_request"]), ("off", False))

    @unittest.skipUnless(OPENSSL, "openssl not installed")
    def test_uploading_your_own_certificate(self):
        d = Path(tempfile.mkdtemp())
        c, k = make_cert(d)
        boss, _ = self.login("boss")
        s, r = boss.js("POST", "/api/admin/tls/custom", {"cert": c.read_text(), "key": k.read_text(), "password": PW})
        self.assertEqual((s, r["source"]), (200, "custom"))
        sc, sk = tls.staged_paths()
        self.assertEqual(oct(sk.stat().st_mode & 0o777), "0o600")                                    # waiting for the root helper, readable by nobody else
        self.assertEqual(serverconf.load()["tls"]["source"], "custom")
        self.assertIn("tls", json.loads(self.req_file.read_text())["parts"])
        log = json.dumps(auth.audit_log(limit=300))
        self.assertNotIn("PRIVATE KEY", log)
        self.assertNotIn(PW, log)
        self.assertIn("tls-custom", log)

    @unittest.skipUnless(OPENSSL, "openssl not installed")
    def test_a_bad_upload_is_refused_at_once_and_nothing_is_left_behind(self):
        d = Path(tempfile.mkdtemp())
        c1, k1 = make_cert(d, name="one")
        c2, k2 = make_cert(d, name="two")
        boss, _ = self.login("boss")
        for label, body in (("mismatch", {"cert": c1.read_text(), "key": k2.read_text()}), ("no key", {"cert": c1.read_text(), "key": ""}),
                            ("no cert", {"cert": "", "key": k1.read_text()}), ("rubbish", {"cert": "hello", "key": "world"}),
                            ("passphrase", {"cert": c1.read_text(), "key": "-----BEGIN ENCRYPTED PRIVATE KEY-----\nAAAA\n-----END ENCRYPTED PRIVATE KEY-----"})):
            s, r = boss.js("POST", "/api/admin/tls/custom", dict(body, password=PW))
            self.assertEqual(s, 400, label)
            self.assertTrue(r["error"], label)
        self.assertFalse(self.req_file.exists())
        self.assertFalse(any(tls.staged_paths()[i].exists() for i in (0, 1)))
        self.assertEqual(serverconf.load()["tls"]["source"], "self-signed")
        self.assertEqual([p for p in serverconf.state_dir().glob(".chk-*")], [])                    # the check's temporary files are gone

    def test_letsencrypt_and_self_signed_requests(self):
        boss, _ = self.login("boss")
        for bad in ({"domain": "1.2.3.4", "email": "a@b.org"}, {"domain": "school.example.org", "email": "no"}, {"domain": "-d x.org", "email": "a@b.org"}, {}):
            self.assertEqual(boss.req("POST", "/api/admin/tls/letsencrypt", dict(bad, password=PW))[0], 400, bad)
        self.assertEqual(serverconf.load()["tls"]["source"], "self-signed")
        s, r = boss.js("POST", "/api/admin/tls/letsencrypt", {"domain": "School.Example.org", "email": "me@example.org", "staging": True, "password": PW})
        self.assertEqual((s, r["source"]), (200, "letsencrypt"))
        t = serverconf.load()["tls"]
        self.assertEqual((t["domain"], t["email"], t["staging"]), ("school.example.org", "me@example.org", True))
        self.assertIn("tls", json.loads(self.req_file.read_text())["parts"])
        self.req_file.unlink()
        s, r = boss.js("POST", "/api/admin/tls/selfsigned", {"password": PW})
        self.assertEqual((s, r["source"]), (200, "self-signed"))
        self.assertIn("tls", json.loads(self.req_file.read_text())["parts"])

    def test_the_generic_routes_cannot_change_the_certificate(self):
        boss, _ = self.login("boss")
        self.assertEqual(boss.req("POST", "/api/admin/config", {"tls": {"source": "letsencrypt", "domain": "evil.example.org", "email": "a@b.org"}})[0], 200)
        self.assertEqual(serverconf.load()["tls"]["source"], "self-signed")
        backup = json.loads(boss.req("GET", "/api/admin/backup")[1])
        backup["settings"]["tls"] = {"source": "custom", "domain": "", "email": "", "staging": False}
        self.assertEqual(boss.req("POST", "/api/admin/restore", {"settings": backup["settings"]})[0], 200)
        self.assertEqual(serverconf.load()["tls"]["source"], "self-signed")

    def test_saving_the_https_mode_through_the_settings(self):
        boss, _ = self.login("boss")
        s, r = boss.js("POST", "/api/admin/config", {"web": {"https": False, "https_port": 8443, "redirect_https": True}})
        self.assertEqual(s, 200)
        w = serverconf.load()["web"]
        self.assertEqual((w["https"], w["https_port"], w["redirect_https"]), (False, 8443, True))
        parts = json.loads(self.req_file.read_text())["parts"]
        self.assertIn("web", parts)
        self.assertIn("firewall", parts)                                                              # the new port must be opened
        self.set_web()                                                                                # (with the redirect on, plain-HTTP calls like these are redirected)
        self.assertEqual(boss.req("POST", "/api/admin/config", {"web": {"https": True, "redirect_https": True}})[0], 400)       # redirect needs both listeners


# ------------------------------------------------------------------ the console
class ConsoleTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(isolate())
        import ssconfig
        self.sc = ssconfig

    def test_modes_and_redirect(self):
        sc = self.sc
        self.assertEqual(sc.main(["https", "both"]), 0)
        w = serverconf.load()["web"]
        self.assertEqual((w["https"], w["https_port"]), (False, 8443))
        self.assertEqual(sc.main(["https", "both", "9443"]), 0)
        self.assertEqual(serverconf.load()["web"]["https_port"], 9443)
        self.assertEqual(sc.main(["https", "redirect", "on"]), 0)
        self.assertTrue(serverconf.load()["web"]["redirect_https"])
        self.assertEqual(sc.main(["https", "on"]), 0)
        w = serverconf.load()["web"]
        self.assertEqual((w["https"], w["redirect_https"]), (True, False))                           # HTTPS only: no redirect to talk about
        self.assertEqual(sc.main(["https", "redirect", "on"]), 1)
        self.assertEqual(sc.main(["https", "off"]), 0)
        w = serverconf.load()["web"]
        self.assertEqual((w["https"], w["https_port"], w["redirect_https"]), (False, 0, False))
        self.assertEqual(sc.main(["https", "status"]), 0)
        self.assertEqual(sc.main(["https", "nonsense"]), 2)

    def test_letsencrypt_settings(self):
        self.assertEqual(self.sc.main(["https", "letsencrypt", "School.Example.org", "me@example.org", "--staging"]), 0)
        t = serverconf.load()["tls"]
        self.assertEqual((t["source"], t["domain"], t["staging"]), ("letsencrypt", "school.example.org", True))
        self.assertEqual(self.sc.main(["https", "letsencrypt", "1.2.3.4", "me@example.org"]), 1)
        self.assertEqual(self.sc.main(["https", "selfsigned"]), 0)
        self.assertEqual(serverconf.load()["tls"]["source"], "self-signed")

    @unittest.skipUnless(OPENSSL, "openssl not installed")
    def test_installing_your_own_files(self):
        pems = self.d / "p"
        pems.mkdir()
        c1, k1 = make_cert(pems, name="one")
        c2, k2 = make_cert(pems, name="two")
        self.assertEqual(self.sc.main(["https", "cert", str(c1), str(k2)]), 1)                       # not a pair
        self.assertEqual(serverconf.load()["tls"]["source"], "self-signed")
        self.assertFalse(any(tls.staged_paths()[i].exists() for i in (0, 1)))
        self.assertEqual(self.sc.main(["https", "cert", str(c1), str(self.d / "missing.key")]), 1)
        self.assertEqual(self.sc.main(["https", "cert", str(c1), str(k1)]), 0)
        self.assertEqual(serverconf.load()["tls"]["source"], "custom")
        self.assertTrue(tls.staged_paths()[0].exists() or (serverconf.state_dir() / "apply" / "request.json").exists())

    def test_renew_needs_a_letsencrypt_certificate_and_root(self):
        self.assertEqual(self.sc.main(["https", "renew"]), 0)                                         # not from Let's Encrypt: nothing to do
        self.sc.main(["https", "letsencrypt", "school.example.org", "me@example.org"])
        if os.geteuid() != 0:
            self.assertEqual(self.sc.main(["https", "renew"]), 1)

    def test_the_terminal_asks_instead_of_refusing_without_https(self):
        self.assertEqual(self.sc.main(["terminal", "on", "--yes"]), 0)
        t = serverconf.load()["terminal"]
        self.assertEqual((t["enabled"], t["allow_http"]), (True, True))                              # plain HTTP: accepted on purpose (--yes)
        self.assertEqual(self.sc.main(["terminal", "off"]), 0)
        self.sc.main(["https", "both"])
        self.assertEqual(self.sc.main(["terminal", "on", "--yes"]), 0)
        self.assertTrue(serverconf.load()["terminal"]["enabled"])


class PageTests(unittest.TestCase):
    def test_the_page_has_the_controls(self):
        html = (ROOT / "server/admin.html").read_text(encoding="utf-8")
        for needle in ('id="hm"', "HTTP and HTTPS together", "Redirect HTTP to HTTPS", "redirect_https", "https_port", "Let's Encrypt", "certCustom", "certLe", "certSelf",
                       "/api/admin/tls/", "Your own certificate", "allow it over plain HTTP"):
            self.assertIn(needle, html)
        self.assertIn("textarea", html)

    def test_certbot_is_in_the_image(self):
        self.assertIn("certbot", (ROOT / "server/iso/package-lists/ssc.list.chroot").read_text().split())


if __name__ == "__main__":
    unittest.main()
