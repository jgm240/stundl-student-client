"""HTTPS for the web panel. Three sources for the certificate (settings: tls.source):
  self-signed   made on this machine (browsers warn once, the traffic is encrypted)
  custom        your own certificate + key (from a company CA, mkcert, Let's Encrypt done elsewhere ...) - installed after a check that they belong together
  letsencrypt   a real certificate from Let's Encrypt through certbot (webroot challenge served by this web service), renewed by a daily timer
Files: /etc/ssc/tls/cert.pem (the certificate, with its chain) and key.pem (readable by the web service only)."""
import base64
import hashlib
import ipaddress
import json
import os
import re
import shutil
import ssl
import subprocess
import time
from pathlib import Path

import serverconf

DAYS = 825


def tls_dir(root=None):
    return Path(root or serverconf.system_root()) / "etc/ssc/tls"


def exists(root=None):
    d = tls_dir(root)
    return (d / "cert.pem").exists() and (d / "key.pem").exists()


def fingerprint(pem_text):
    """SHA-256 of the certificate, the way browsers show it (AA:BB:...)."""
    m = re.search(r"-----BEGIN CERTIFICATE-----(.+?)-----END CERTIFICATE-----", pem_text or "", re.S)
    if not m:
        return ""
    h = hashlib.sha256(base64.b64decode("".join(m.group(1).split()))).hexdigest().upper()
    return ":".join(h[i:i + 2] for i in range(0, len(h), 2))


def describe(root=None):
    d = tls_dir(root)
    try:
        meta = json.loads((d / "meta.json").read_text())
    except (OSError, ValueError):
        meta = {}
    try:
        fp = fingerprint((d / "cert.pem").read_text())
    except OSError:
        fp = ""
    return {"present": exists(root), "fingerprint": fp, "hostname": meta.get("hostname", ""), "ips": meta.get("ips", []), "source": meta.get("source", "self-signed")}


def generate(hostname, ips, run, root=None, force=False):
    """Make the certificate unless a fitting one exists (same host name and addresses). -> note."""
    d = tls_dir(root)
    ips = sorted({str(ipaddress.IPv4Address(i)) for i in ips})
    if not serverconf.HOSTNAME_RE.match(hostname):
        raise RuntimeError("https: invalid host name")
    want = {"hostname": hostname, "ips": ips}
    try:
        have = json.loads((d / "meta.json").read_text())
    except (OSError, ValueError):
        have = None
    same = bool(have) and {k: have.get(k) for k in ("hostname", "ips")} == want and have.get("source", "self-signed") == "self-signed"
    if exists(root) and same and not force:
        return "HTTPS certificate is up to date"
    d.mkdir(parents=True, exist_ok=True)
    san = ",".join([f"DNS:{hostname}", f"DNS:{hostname}.local", "DNS:localhost"] + [f"IP:{i}" for i in ips] + ["IP:127.0.0.1"])
    r = run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", str(DAYS),
             "-keyout", str(d / "key.pem.new"), "-out", str(d / "cert.pem.new"), "-subj", f"/CN={hostname}/O=SSC Server", "-addext", f"subjectAltName={san}"])
    if r.returncode != 0:
        for n in ("key.pem.new", "cert.pem.new"):
            (d / n).unlink(missing_ok=True)
        raise RuntimeError("https: could not make a certificate: " + ((r.stderr or r.stdout) or "openssl failed").strip()[:200])
    (d / "key.pem.new").chmod(0o640)
    try:
        shutil.chown(d / "key.pem.new", group="ssc")           # the web service (user ssc) must read it, nobody else
    except (LookupError, OSError):
        pass                                                   # no such group (tests): the file stays root-only
    (d / "cert.pem.new").chmod(0o644)
    (d / "key.pem.new").replace(d / "key.pem")
    (d / "cert.pem.new").replace(d / "cert.pem")
    (d / "meta.json").write_text(json.dumps(dict(want, source="self-signed")))
    return f"HTTPS certificate made for {hostname} ({len(ips)} address(es)), valid {DAYS} days"


# ------------------------------------------------------------------ what the certificate says
def _run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=20)


def details(root=None, run=_run, now=None):
    """Who the certificate is for, who made it, until when. Empty values if it can't be read. (Two plain openssl calls: older builds such as
    LibreSSL have no `-ext`.)"""
    d = tls_dir(root)
    out = {"subject": "", "issuer": "", "not_after": "", "days_left": None, "names": [], "self_signed": None}
    try:
        r = run(["openssl", "x509", "-in", str(d / "cert.pem"), "-noout", "-subject", "-issuer", "-enddate"])
    except (OSError, subprocess.SubprocessError):
        return out
    if r.returncode != 0:
        return out
    for line in r.stdout.splitlines():
        if line.startswith("subject="):
            out["subject"] = line.split("=", 1)[1].strip()
        elif line.startswith("issuer="):
            out["issuer"] = line.split("=", 1)[1].strip()
        elif line.startswith("notAfter="):
            out["not_after"] = line.split("=", 1)[1].strip()
            try:
                out["days_left"] = int((time.mktime(time.strptime(out["not_after"], "%b %d %H:%M:%S %Y %Z")) - (now or time.time())) // 86400)
            except ValueError:
                pass
    try:
        text = run(["openssl", "x509", "-in", str(d / "cert.pem"), "-noout", "-text"])
        if text.returncode == 0:
            for line in text.stdout.splitlines():
                if "DNS:" in line or "IP Address:" in line:
                    out["names"] += [x.strip().split(":", 1)[1] for x in line.split(",") if ":" in x]
    except (OSError, subprocess.SubprocessError):
        pass
    out["self_signed"] = bool(out["subject"]) and out["subject"] == out["issuer"]
    return out


# ------------------------------------------------------------------ your own certificate
PEM_CERT = re.compile(r"-----BEGIN CERTIFICATE-----[A-Za-z0-9+/=\s]+-----END CERTIFICATE-----")
PEM_KEY = re.compile(r"-----BEGIN (?:RSA |EC |ENCRYPTED )?PRIVATE KEY-----[A-Za-z0-9+/=\s]+-----END (?:RSA |EC |ENCRYPTED )?PRIVATE KEY-----")
MAX_PEM = 64 * 1024


def clean_pem(cert_text, key_text):
    """-> (certificate chain PEM, key PEM), tidied, or ValueError saying what is wrong. Only the parts that look like PEM are kept."""
    cert_text, key_text = str(cert_text or ""), str(key_text or "")
    if len(cert_text) > MAX_PEM or len(key_text) > MAX_PEM:
        raise ValueError("that is too large to be a certificate")
    certs = PEM_CERT.findall(cert_text)
    keys = PEM_KEY.findall(key_text)
    if not certs:
        raise ValueError("no certificate found (it starts with -----BEGIN CERTIFICATE-----)")
    if len(keys) != 1:
        raise ValueError("expected exactly one private key (-----BEGIN PRIVATE KEY-----)")
    if "ENCRYPTED" in keys[0]:
        raise ValueError("the key is protected with a passphrase; remove it first (openssl rsa -in key.pem -out key-open.pem)")
    return "\n".join(c.strip() for c in certs) + "\n", keys[0].strip() + "\n"


def check_pair(cert_path, key_path):
    """The certificate and the key belong together and the files load. Raises ValueError with the reason."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    try:
        ctx.load_cert_chain(str(cert_path), str(key_path))
    except ssl.SSLError as e:
        raise ValueError("the certificate and the key do not belong together, or a file is damaged (" + (e.reason or str(e))[:60] + ")")
    except OSError as e:
        raise ValueError("could not read the files: " + str(e))


def install(cert_pem, key_pem, root=None, run=_run, source="custom", info=None):
    """Put a checked certificate and key in place. -> note. Raises ValueError (nothing changed)."""
    d = tls_dir(root)
    d.mkdir(parents=True, exist_ok=True)
    staging = d / ".incoming"
    staging.mkdir(exist_ok=True)
    c, k = staging / "cert.pem", staging / "key.pem"
    try:
        c.write_text(cert_pem)
        k.write_text(key_pem)
        os.chmod(k, 0o600)
        check_pair(c, k)
        r = run(["openssl", "x509", "-in", str(c), "-noout", "-checkend", "0"])
        if r.returncode != 0:
            raise ValueError("that certificate has expired")
        (d / "cert.pem.new").write_text(cert_pem)
        (d / "key.pem.new").write_text(key_pem)
        (d / "cert.pem.new").chmod(0o644)
        (d / "key.pem.new").chmod(0o640)
        try:
            shutil.chown(d / "key.pem.new", group="ssc")
        except (LookupError, OSError):
            pass
        (d / "key.pem.new").replace(d / "key.pem")
        (d / "cert.pem.new").replace(d / "cert.pem")
        (d / "meta.json").write_text(json.dumps(dict(info or {}, source=source)))
    finally:
        for f in (c, k):
            _wipe(f)
        shutil.rmtree(staging, ignore_errors=True)
    return "certificate installed (" + source + ")"


def _wipe(path):
    try:
        size = os.path.getsize(path)
        with open(path, "r+b") as f:
            f.write(b"\0" * size)
    except OSError:
        pass
    try:
        os.unlink(path)
    except OSError:
        pass


def staged_paths():
    d = serverconf.state_dir() / "apply"
    return d / "tls-cert.pem", d / "tls-key.pem"


def stage(cert_pem, key_pem):
    """The web service (no root) leaves the checked-by-form certificate for the root helper to validate and install."""
    c, k = staged_paths()
    c.parent.mkdir(parents=True, exist_ok=True)
    c.write_text(cert_pem)
    k.write_text(key_pem)
    os.chmod(c, 0o600)
    os.chmod(k, 0o600)


def install_staged(root=None, run=_run):
    c, k = staged_paths()
    try:
        cert, key = c.read_text(), k.read_text()
    except OSError:
        raise ValueError("there is no uploaded certificate waiting (upload it again)")
    try:
        cert, key = clean_pem(cert, key)
        return install(cert, key, root, run)
    finally:
        _wipe(c)
        _wipe(k)


# ------------------------------------------------------------------ Let's Encrypt (certbot)
CERT_NAME = "ssc"
RENEW_UNITS = {
    "ssc-cert-renew.service": """[Unit]
Description=SSC Server: renew the Let's Encrypt certificate if it is due

[Service]
Type=oneshot
Environment=SSC_DATA_DIR=/var/lib/ssc SSC_VAULT=file
ExecStart=/usr/bin/python3 /opt/ssc/server/ssconfig.py https renew
""",
    "ssc-cert-renew.timer": """[Unit]
Description=Check the Let's Encrypt certificate every day

[Timer]
OnCalendar=*-*-* 03:30:00
RandomizedDelaySec=1h
Persistent=true

[Install]
WantedBy=timers.target
""",
}


def acme_dir():
    return serverconf.state_dir() / "acme"


def challenge_file(token):
    """The file that proves to Let's Encrypt that this web service answers for the domain. Only plain token names, only that folder."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", str(token)):
        return None
    p = acme_dir() / ".well-known" / "acme-challenge" / token
    return p if p.is_file() else None


def certbot_command(domain, email, staging=False, renew=False):
    if not serverconf.DOMAIN_RE.match(domain):
        raise ValueError("not a domain name")
    if renew:
        return ["certbot", "renew", "--cert-name", CERT_NAME, "--non-interactive", "--quiet"]
    cmd = ["certbot", "certonly", "--webroot", "-w", str(acme_dir()), "-d", domain, "-m", email, "--agree-tos", "--no-eff-email",
           "--non-interactive", "--cert-name", CERT_NAME, "--keep-until-expiring"]
    return cmd + (["--staging"] if staging else [])


def letsencrypt(domain, email, staging=False, root=None, run=_run, renew=False, live="/etc/letsencrypt/live"):
    """Get (or renew) the certificate with certbot and install it. -> (note, changed). Raises RuntimeError with certbot's own words."""
    (acme_dir() / ".well-known" / "acme-challenge").mkdir(parents=True, exist_ok=True)
    os.chmod(acme_dir(), 0o755)
    os.chmod(acme_dir() / ".well-known", 0o755)
    os.chmod(acme_dir() / ".well-known" / "acme-challenge", 0o755)
    before = ""
    try:
        before = fingerprint((tls_dir(root) / "cert.pem").read_text())
    except OSError:
        pass
    try:
        r = run(certbot_command(domain, email, staging, renew))
    except (OSError, subprocess.SubprocessError) as e:
        raise RuntimeError("certbot is not available: " + str(e))
    if r.returncode != 0:
        raise RuntimeError("Let's Encrypt did not issue the certificate: " + ((r.stderr or r.stdout) or "certbot failed").strip()[-400:] +
                           "  (The domain must point to this server and port 80 from the internet must reach this web service.)")
    folder = Path(live) / CERT_NAME
    try:
        cert, key = clean_pem((folder / "fullchain.pem").read_text(), (folder / "privkey.pem").read_text())
    except (OSError, ValueError) as e:
        raise RuntimeError("certbot finished but its files can't be used: " + str(e))
    after = fingerprint(cert)
    if after == before and renew:
        return "the certificate is still valid; nothing to renew", False
    note = install(cert, key, root, run, source="letsencrypt", info={"domain": domain, "staging": bool(staging)})
    return note + (" (from the Let's Encrypt STAGING server: browsers do not trust it)" if staging else ""), True
