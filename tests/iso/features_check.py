#!/usr/bin/env python3
"""Run against the INSTALLED image in the VM (HTTPS on port 18443): the certificate generator and the file manager, with the real root helpers,
systemd sockets and privilege switching doing real work.  usage: features_check.py ADMIN_PASSWORD WORKDIR"""
import http.cookiejar
import json
import plistlib
import ssl
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE, PW, OUT = "https://127.0.0.1:18443", sys.argv[1], Path(sys.argv[2])


def fail(msg):
    print("FAILED:", msg, flush=True)
    sys.exit(1)


class Sess:
    def __init__(self, ctx):
        self.cj = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cj), urllib.request.HTTPSHandler(context=ctx))

    def req(self, method, path, body=None, raw=None, headers=None, timeout=60):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        h = {} if raw is not None else {"Content-Type": "application/json"}
        h.update(headers or {})
        try:
            with self.op.open(urllib.request.Request(BASE + path, data=data, method=method, headers=h), timeout=timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def js(self, method, path, body=None):
        s, b = self.req(method, path, body)
        try:
            return s, json.loads(b)
        except ValueError:
            return s, b

    def login(self):
        s, b = self.req("POST", "/api/login", {"name": "admin", "password": PW})
        if s != 200:
            raise RuntimeError(f"login {s}")


def wait(what, fn, seconds=300, step=4):
    end, last = time.time() + seconds, None
    while time.time() < end:
        try:
            v = fn()
            if v:
                return v
        except (urllib.error.URLError, ConnectionError, ssl.SSLError, OSError, RuntimeError, ValueError, KeyError) as e:
            last = e
        time.sleep(step)
    fail(f"{what} (waited {seconds}s; last problem: {last})")


# ------------------------------------------------------------------ 1. generate a certificate, trust it, and prove the whole chain
raw = Sess(ssl._create_unverified_context())            # the self-signed certificate of the earlier steps: not trusted yet
raw.login()
s, d = raw.js("POST", "/api/admin/tls/localca", {"password": PW})
if s != 200:
    fail(f"the Generate certificate button answered {s}: {d}")
print("asked for a certificate from our own CA ...", flush=True)


def ca_ready():
    r = Sess(ssl._create_unverified_context())
    r.login()
    s, d = r.js("GET", "/api/admin/tls")
    return d if s == 200 and d.get("source") == "local-ca" and d["ca"].get("present") and d["ca"].get("fingerprint") else None


info = wait("the CA and the certificate were not made", ca_ready)
print("CA:", info["ca"]["subject"], info["ca"]["fingerprint"], flush=True)
dl = Sess(ssl._create_unverified_context())
dl.login()
files = {}
for fmt, ctype in (("crt", "application/x-x509-ca-cert"), ("cer", "application/x-x509-ca-cert"), ("mobileconfig", "application/x-apple-aspen-config")):
    s, b = dl.req("GET", "/api/admin/tls/ca?format=" + fmt)
    if s != 200:
        fail(f"download of the CA as {fmt} answered {s}")
    if b"PRIVATE KEY" in b:
        fail(f"the {fmt} download contains a private key")
    files[fmt] = b
(OUT / "ca.crt").write_bytes(files["crt"])
profile = plistlib.loads(files["mobileconfig"])
if profile["PayloadContent"][0]["PayloadType"] != "com.apple.security.root" or profile["PayloadContent"][0]["PayloadContent"] != files["cer"]:
    fail("the Apple profile does not carry the CA certificate")
print("downloads OK (crt, cer, mobileconfig)", flush=True)
trusted = ssl.create_default_context(cafile=str(OUT / "ca.crt"))        # a client that trusts ONLY our CA (and checks the address)


def verified_health():
    with urllib.request.urlopen(urllib.request.Request(BASE + "/health"), context=trusted, timeout=20) as r:
        return b'"ok": true' in r.read()


wait("HTTPS with the new certificate is not trusted by the downloaded CA", verified_health, 240)
print("HTTPS verified against the downloaded CA certificate (name checked too)", flush=True)

# ------------------------------------------------------------------ 2. the file manager, with the real root helper
S = Sess(trusted)
S.login()
s, d = S.js("POST", "/api/admin/files/enable", {"enabled": True, "password": PW})
if s != 200:
    fail(f"switching the file manager on answered {s}: {d}")
wait("the file manager's helper socket did not open", lambda: S.js("GET", "/api/admin/files/status")[1].get("helper"), 180)
s, d = S.js("POST", "/api/admin/files/open", {"password": PW})
if s != 200 or d.get("user") != "admin":
    fail(f"opening the file manager answered {s}: {d}")
s, d = S.js("POST", "/api/admin/files/open", {"password": "definitely-wrong"})
if s != 400:
    fail("a wrong password opened (or did not clearly refuse) the file manager")
s, d = S.js("POST", "/api/admin/files/list", {"path": "/etc"})
if s != 200 or "hosts" not in [e["name"] for e in d["entries"]]:
    fail(f"listing /etc: {s} {d}")
print("opened and listed /etc as the administrator's Linux user", flush=True)

# normal access is the Linux user, not root: /etc/shadow is closed to it ...
s, d = S.js("POST", "/api/admin/files/read", {"path": "/etc/shadow"})
if not (s == 400 and d.get("code") == "EACCES"):
    fail(f"/etc/shadow should be denied to the administrator's own Linux user, got {s} {d}")
# ... and root access needs the password again
s, d = S.js("POST", "/api/admin/files/read", {"path": "/etc/shadow", "elevated": True})
if not (s == 400 and d.get("code") == "ENEEDROOT"):
    fail(f"root access was used without asking for the password: {s} {d}")
s, d = S.js("POST", "/api/admin/files/elevate", {"password": "definitely-wrong"})
if s != 400:
    fail("a wrong password gave root access")
s, d = S.js("POST", "/api/admin/files/elevate", {"password": PW})
if s != 200:
    fail(f"root access with the right password answered {s}: {d}")
s, d = S.js("POST", "/api/admin/files/read", {"path": "/etc/shadow", "elevated": True})
if s != 200 or "root:" not in d.get("text", ""):
    fail(f"root access could not read /etc/shadow: {s} {d}")
print("/etc/shadow: denied as the user, readable only after the password was given again", flush=True)
S.js("POST", "/api/admin/files/drop", {})
s, d = S.js("POST", "/api/admin/files/read", {"path": "/etc/shadow", "elevated": True})
if d.get("code") != "ENEEDROOT":
    fail("dropping root access did not take root away")

# files created in normal mode belong to the administrator (not to root) - the process really switched user
home = "/home/admin"
s, d = S.js("POST", "/api/admin/files/write", {"path": home + "/ssc-qemu.txt", "text": "hello from the file manager\n"})
if s != 200:
    fail(f"writing a file in {home}: {s} {d}")
s, d = S.js("POST", "/api/admin/files/list", {"path": home})
me = {e["name"]: e for e in d["entries"]}.get("ssc-qemu.txt")
if not me or me["owner"] != "admin":
    fail(f"the new file should belong to admin (a normal request must not run as root): {me}")
s, d = S.js("POST", "/api/admin/files/read", {"path": home + "/ssc-qemu.txt"})
if d.get("text") != "hello from the file manager\n":
    fail(f"reading back: {d}")
s, d = S.js("POST", "/api/admin/files/chmod", {"path": home + "/ssc-qemu.txt", "mode": "600"})
payload = bytes(range(256)) * 400
s, d = S.js("POST", "/api/admin/files/delete", {"path": home + "/ssc-qemu.txt"})
if s != 200:
    fail(f"deleting: {s} {d}")
s, b = S.req("POST", f"/api/admin/files/upload?dir={home}&name=ssc-qemu.bin", raw=payload, headers={"X-SSC-File": "1"})
if s != 200:
    fail(f"upload: {s} {b}")
s, b = S.req("GET", f"/api/admin/files/download?path={home}/ssc-qemu.bin")
if s != 200 or b != payload:
    fail("the downloaded file is not what was uploaded")
S.js("POST", "/api/admin/files/delete", {"path": home + "/ssc-qemu.bin"})
print("write, ownership, chmod, delete, upload and download OK", flush=True)

# the guard rails hold even for root
S.js("POST", "/api/admin/files/elevate", {"password": PW})
s, d = S.js("POST", "/api/admin/files/delete", {"path": "/etc", "recursive": True, "elevated": True})
if not (s == 400 and d.get("code") == "EPROTECTED"):
    fail(f"/etc must be protected from deletion, even for root: {s} {d}")
print("guard rails OK", flush=True)

# switched off again: the socket closes
s, d = S.js("POST", "/api/admin/files/enable", {"enabled": False, "password": PW})
if s != 200:
    fail(f"switching off: {s} {d}")
wait("the helper socket stayed open after switching the file manager off", lambda: not Sess(trusted).js("GET", "/api/admin/files/status")[1].get("helper") if (lambda r: (r.login(), True)[1])(S) else False, 90)
print("FEATURES OK", flush=True)
