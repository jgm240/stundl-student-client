"""SSC Server: the web service. Accounts with roles, the Parent view for guest/user, the full app + admin panel for admin."""
import json
import os
import re
import secrets
import ssl
import subprocess
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import auth
import core
import serverconf
import ssc

from ssc_version import VERSION
HERE = Path(__file__).resolve().parent
START = time.time()
ON_APPLY = None                      # Windows edition: called when the web server has to restart for new settings
WINDOWS_MISSING = ("/api/admin/terminal", "/api/admin/files", "/api/terminal", "/api/files", "/api/admin/power", "/api/admin/service", "/api/admin/wifi",
                   "/api/admin/wol", "/api/admin/waketest", "/api/admin/logs", "/api/admin/github", "/api/update/", "/api/admin/tls/letsencrypt",
                   "/api/admin/tls/localca", "/api/admin/tls/selfsigned", "/api/admin/tls/custom")
TLS = {"on": False}                  # is this process serving HTTPS on any port (it falls back to HTTP if there is no usable certificate)


def _page(name, prefs_api=True, classic=False):
    for d in (HERE, core.APPDIR, HERE.parent):
        f = d / name
        if f.exists():
            return core.load_page(f, prefs_api=prefs_api, classic=classic)
    raise FileNotFoundError(name)


def addresses():
    """[(interface, 'a.b.c.d/p')] from `ip`, with a socket fallback."""
    try:
        r = subprocess.run(["ip", "-j", "-4", "addr"], capture_output=True, text=True, timeout=5)
        a = serverconf.parse_ip_json(r.stdout) if r.returncode == 0 else []
    except (OSError, ValueError, subprocess.SubprocessError):
        a = []
    if not a:
        a = [("net", h + "/24") for h in ssc.lan_hosts() if h[:1].isdigit()]
    return a


def request_apply(parts):
    """Ask the root helper to apply system settings (network, ssh, firewall, web restart)."""
    if serverconf.windows_edition():                       # no root helper: only the web server itself has something to redo
        if ON_APPLY and {"web", "links", "tls"} & set(parts):
            ON_APPLY()
        return
    d = serverconf.state_dir() / "apply"
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / ".request.tmp"
    tmp.write_text(json.dumps({"parts": sorted(set(parts)), "at": time.time()}))
    os.replace(tmp, d / "request.json")


def apply_result():
    try:
        return json.loads((serverconf.state_dir() / "apply" / "result.json").read_text())
    except (OSError, ValueError):
        return None


def is_global(s):
    """A server administrator: not tied to any space. Only these may touch settings, the machine and other spaces."""
    return bool(s) and s["role"] == "admin" and not s.get("space")


def is_scoped(s):
    """An account that lives inside one space (its administrator, a student, or that space's parents)."""
    return bool(s) and bool(s.get("space")) and not s.get("anon")


def allowed_profiles(s):
    """The profile ids this session may look at - the single place that decides, for every route.
    server administrator: all | space administrator: every profile of the space | student: exactly its own profile |
    guest/user inside a space: the profiles of that space it was given | guest/user outside spaces: only profiles outside spaces |
    the shared passwordless guest: the first profile outside spaces."""
    if not s or s.get("anon"):
        return core.profile_ids("")[:1]
    if is_global(s):
        return core.profile_ids()
    space = s.get("space") or ""
    pool = core.profile_ids(space)
    if s["role"] == "admin":
        return pool
    own = auth.limits_for(s["name"])["profiles"]
    if s["role"] == "student":
        return [p for p in pool if p in own][:1]
    return [p for p in pool if p in own] if own else pool


WEBUNTIS_HOST = re.compile(r"^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+webuntis\.com$")
SCOPED_GET = ("/api/state", "/api/search", "/api/config")                 # what a space administrator / student may use of the full app's API
SCOPED_POST = ("/api/done", "/api/seen", "/api/homework/dismiss", "/api/homework/restore", "/api/plan", "/api/plan/delete")
SCOPED_EXPORT = re.compile(r"^/export/(ics|homework|exams|grades|absences)$")
NO_PROFILE_OK = ("/health", "/login", "/api/login", "/api/login-info", "/api/logout", "/api/me", "/api/prefs", "/api/password", "/space")


def member_labels(space):
    return {p["id"]: p["label"] for p in core.profile_list(space)}


def make_member(space, role, name, password, label="", profiles=(), who="console"):
    """Create an account inside a space. A student gets a profile of its own (data, WebUntis key and Parent link are separate);
    a guest/user must be given at least one profile of this space; an admin here administers this space only."""
    all_ids = core.profile_ids(space)
    if role == "student":
        pid = core.profile_add("p" + secrets.token_hex(4), label or name, space)
        try:
            auth.create(name, password, "student", who=who, space=space)
            auth.set_limits(name, profiles=[pid], who=who, all_sections=serverconf.SECTIONS, all_profiles=core.profile_ids(space))
        except Exception:
            core.profile_remove(pid)
            raise
        return pid
    if role in ("guest", "user"):
        ids = [x for x in profiles if x]
        if not ids or any(x not in all_ids for x in ids):
            raise auth.AuthError("choose which student(s) of this space the account may see")
        auth.create(name, password, role, who=who, space=space)
        auth.set_limits(name, profiles=ids, who=who, all_sections=serverconf.SECTIONS, all_profiles=all_ids)
        return None
    if role == "admin":
        auth.create(name, password, "admin", who=who, space=space)
        return None
    raise auth.AuthError("role must be admin, student, user or guest")


def collect_alerts(cfg):
    """Everything wrong with the machine right now (see health.py)."""
    if serverconf.windows_edition():          # these are checks of the Linux machine
        return []
    import health
    import sysinfo
    info = sysinfo.info(serverconf.system_root())
    import untis_direct
    keep = getattr(core._PROFILE, "id", None)
    lasts, has_key = [], False
    try:
        for pid in core.profile_ids():
            core.set_profile(pid)
            if untis_direct.load_credentials():
                has_key = True
                lasts.append(max((t for t, _ in core.load().values()), default=0))
    finally:
        core._PROFILE.id = keep
    cert_days = None
    if cfg["web"]["https"] or cfg["web"]["https_port"]:
        try:
            import tls
            cert_days = tls.details(serverconf.system_root())["days_left"]
        except Exception:
            cert_days = None
    return health.alerts(info, health.read_scan(), cfg["health"], synced_at=min(lasts) if lasts else 0, sync_minutes=cfg["sync"]["minutes"], has_key=has_key, cert_days=cert_days,
                         dns_ok=health.dns_ok() if (has_key or cfg["autoupdate"]["enabled"] or cfg["mail"]["enabled"]) else None)


def sync_core_settings(cfg):
    """Settings the shared app code reads from config.json."""
    core.save_config({**core.config(), "sync_mode": "direct", "links_long": cfg["links"]["long"], "links_expire_days": cfg["links"]["expire_days"]})


def parse_who(text):
    """`who` output -> [{user, tty}] (who is logged in on which terminal)."""
    out = []
    for line in str(text).splitlines():
        parts = line.split()
        if len(parts) >= 2:
            out.append({"user": parts[0], "tty": parts[1]})
    return out


def _getty_from_proc(proc="/proc"):
    """No system bus for this user (minimal image): look for the login program on tty1 directly."""
    try:
        for d in os.listdir(proc):
            if d.isdigit():
                with open(f"{proc}/{d}/cmdline", "rb") as f:
                    parts = f.read().split(b"\0")
                if parts and (parts[0].endswith(b"agetty") or parts[0].endswith(b"login")) and b"tty1" in parts:
                    return "active"
    except OSError:
        pass
    return "unknown"


def console_info():
    """Is there a login on the machine's own screen (tty1), and who is logged in there? (Shown in the admin panel; the install tests check it.)"""
    info = {"getty": "unknown", "logged_in": []}
    try:
        info["getty"] = subprocess.run(["systemctl", "is-active", "getty@tty1.service"], capture_output=True, text=True, timeout=5).stdout.strip() or _getty_from_proc()
        info["logged_in"] = parse_who(subprocess.run(["who"], capture_output=True, text=True, timeout=5).stdout)
    except (OSError, subprocess.SubprocessError):
        pass
    return info


def _wifi_card():
    try:
        import applycfg
        return applycfg.wifi_interface()
    except Exception:
        return None


PARTS = {"network": ("network",), "ssh": ("ssh",), "firewall": ("firewall",), "web": ("web",), "links": ("links",)}


def changed_parts(old, new):
    parts = []
    for k in ("network", "ssh", "firewall", "web", "links", "console", "power", "schedule"):
        if old[k] != new[k]:
            parts.append(k)
    if old["terminal"]["enabled"] != new["terminal"]["enabled"]:
        parts.append("terminal")
    if old["files"]["enabled"] != new["files"]["enabled"]:
        parts.append("files")
    if old["tls"] != new["tls"]:
        parts.append("tls")
    if old["wifi"] != new["wifi"] and "network" not in parts:
        parts.append("network")
    if old["power"]["wol"] != new["power"]["wol"] and "network" not in parts:
        parts.append("network")
    if old["web"]["port"] != new["web"]["port"] or old["web"]["https_port"] != new["web"]["https_port"] or old["links"] != new["links"]:
        parts.append("firewall")
    return parts


def make_handler():
    Base = ssc.make_handler()

    class SH(Base):
        server_version, sys_version = "SSC-Server", ""

        # ---- auth plumbing
        def guard(self):
            return True   # reachable by IP or name; protection is the login + same-site cookie

        def sess(self):
            m = re.search(r"(?:^|;\s*)ssc_sess=([A-Za-z0-9_-]+)", self.headers.get("Cookie", ""))
            return auth.session(m.group(1)) if m else None

        def authed(self):
            """Used by the inherited full-app API. Server administrators: everything. A space administrator or student: only the
            routes on the allow-list (the gate below sets the flag per request) - every other route is refused."""
            s = self.sess()
            if is_global(s):
                return True
            return bool(is_scoped(s) and s["role"] in ("admin", "student") and getattr(self, "_scoped_ok", False))

        def gate(self, method, path, s):
            """Per request: choose the profile, and decide whether a scoped account may use this path of the inherited API."""
            allowed = self.enter(s)
            self._scoped_ok = False
            if s and not allowed and not path.startswith("/api/space/") and path not in NO_PROFILE_OK:
                return self.j(403, {"error": "no student profile is assigned to this account yet - ask your administrator"})
            if is_scoped(s) and s["role"] in ("admin", "student"):
                self._scoped_ok = (path in SCOPED_GET or bool(SCOPED_EXPORT.match(path))) if method == "GET" else path in SCOPED_POST
            return None

        def ip(self):
            return self.client_address[0]

        def is_tls(self):
            """Did THIS request arrive over HTTPS? (HTTP and HTTPS can be served at the same time, on two ports.)"""
            return isinstance(self.connection, ssl.SSLSocket)

        def maybe_redirect(self, path):
            """'Redirect HTTP to HTTPS': a plain-HTTP request gets sent to the HTTPS port. Not for /health (checks after an update use HTTP) and
            not for Let's Encrypt's challenge (it must be answered over HTTP). 307: temporary, so a browser does not remember it forever."""
            w = self.cfg()["web"]
            if self.is_tls() or not (w["redirect_https"] and w["https_port"] and not w["https"]):
                return False
            if path == "/health" or path.startswith(("/.well-known/acme-challenge/", "/ssc-ca/")):         # a device must be able to fetch the CA over HTTP before it trusts HTTPS
                return False
            m = re.fullmatch(r"(\[[0-9a-fA-F:.]+\]|[A-Za-z0-9.-]+)(:\d+)?", self.headers.get("Host", ""))
            if not m:
                self.j(400, {"error": "bad Host header"})
                return True
            port = "" if w["https_port"] == 443 else f":{w['https_port']}"
            self.send(307, "", "text/plain", {"Location": f"https://{m.group(1)}{port}{self.path}"})
            return True

        def enter(self, s):
            """Point this request at the child/profile the account has chosen (and may see)."""
            allowed = allowed_profiles(s)
            m = re.search(r"(?:^|;\s*)ssc_profile=([a-z0-9-]{1,20})", self.headers.get("Cookie", ""))
            want = m.group(1) if m else core.MAIN
            core.set_profile(want if want in allowed else (allowed[0] if allowed else core.MAIN))
            return allowed

        def cfg(self):
            return serverconf.load()

        def cookie(self, sid, cfg, clear=False):
            age = 0 if clear else cfg["web"]["session_hours"] * 3600
            return {"Set-Cookie": f"ssc_sess={'' if clear else sid}; HttpOnly; SameSite=Strict; Path=/; Max-Age={age}" + ("; Secure" if self.is_tls() else "")}

        def j(self, code, obj, extra=None):
            return self.send(code, json.dumps(obj), "application/json", extra)

        def html(self, code, page, extra=None):
            return self.send(code, page, "text/html; charset=utf-8", extra)

        def redirect(self, to):
            return self.send(302, "", "text/plain", {"Location": to})

        # ---- GET
        def not_on_windows(self, path):
            """Windows edition: answer (and -> True) for what only the Linux server can do."""
            if serverconf.windows_edition() and path.startswith(WINDOWS_MISSING):
                self.j(404, {"error": "not available in the Windows edition"})
                return True
            return False

        def do_GET(self):
            u = urlparse(self.path)
            if self.maybe_redirect(u.path):
                return
            if self.not_on_windows(u.path):
                return
            if u.path.startswith("/.well-known/acme-challenge/"):
                import tls
                f = tls.challenge_file(u.path.rsplit("/", 1)[1])
                return self.send(200, f.read_bytes(), "text/plain") if f else self.j(404, {"error": "not found"})
            if u.path.startswith("/ssc-ca/"):                                                           # the CA's PUBLIC certificate, for devices - only if switched on
                return self.ca_file(u.path[len("/ssc-ca/"):], public=True)
            s = self.sess()
            denied = self.gate("GET", u.path, s)
            if denied is not None:
                return denied
            if u.path == "/health":
                import updater
                return self.j(200, {"ok": True, "service": "ssc-server", "version": VERSION, "commit": updater.installed_commit()[:7]})
            if u.path == "/api/login-info":
                return self.j(200, {"guest": self.cfg()["web"]["guest_passwordless"], "setup_needed": not auth.has_admin()})
            if u.path == "/login":
                return self.html(200, _page("login.html", prefs_api=False))
            if u.path == "/":
                if not s:
                    return self.html(200, _page("login.html", prefs_api=False))
                classic = self.ui_for(s) == "classic"
                if s["role"] in ("admin", "student") and not s.get("anon"):                      # the full app (a space administrator / student: for their own profiles)
                    return self.html(200, self.chrome(_page("index.html", classic=classic), s, True))
                return self.html(200, self.chrome(_page("parent.html", classic=classic), s, False))
            if u.path == "/admin":
                if not is_global(s):
                    return self.redirect("/space" if is_scoped(s) and s["role"] in ("admin", "student") else "/")
                return self.html(200, _page("admin.html"))
            if u.path == "/space":
                if not (is_scoped(s) and s["role"] in ("admin", "student")):
                    return self.redirect("/admin" if is_global(s) else "/")
                return self.html(200, _page("space.html"))
            if u.path.startswith("/api/space/"):
                return self.space_get(u, s)
            if u.path == "/data.json":
                if not s:
                    return self.j(401, {"error": "sign in first"})
                cfg = self.cfg()
                full = s["role"] in ("admin", "student") and not s.get("anon")
                secs = list(serverconf.SECTIONS) if full else cfg["sections"]["user" if s["role"] != "guest" else "guest"]
                own = [] if s.get("anon") or is_global(s) else auth.limits_for(s["name"])["sections"]
                if own:                                            # this account's own list (never more than the settings allow for its role)
                    secs = [x for x in secs if x in own] or secs[:1]
                out = core.parent_state(sections=secs)
                allowed = allowed_profiles(s)
                labels = {p["id"]: p["label"] for p in core.profile_list()}
                out["profile"] = core.profile_id()
                out["profiles"] = [{"id": p, "label": labels.get(p, p)} for p in allowed]
                return self.send(200, json.dumps(out), "application/json")
            if u.path == "/api/profiles":
                if not s:
                    return self.j(401, {"error": "not signed in"})
                labels = {p["id"]: p["label"] for p in core.profile_list()}
                return self.j(200, {"current": core.profile_id(), "profiles": [{"id": p, "label": labels.get(p, p)} for p in allowed_profiles(s)]})
            if u.path == "/api/prefs":
                if not s:
                    return self.j(401, {"error": "not signed in"})
                return self.j(200, {} if s.get("anon") else auth.get_prefs(s["name"]))
            if u.path == "/api/sync" and is_scoped(s):                          # the shared sync log lists other students' changes: never theirs
                return self.j(200, {"running": ssc.SYNC["running"], "ok": ssc.SYNC["ok"], "log": ""})
            if u.path == "/api/update/check":
                if not is_global(s):
                    return self.j(403, {"error": "admin only"})
                import updater
                try:
                    return self.j(200, dict(updater.check(), flavor="server", apply=apply_result()))
                except updater.UpdateError as e:
                    return self.j(502, {"error": str(e), "current": VERSION, "flavor": "server"})
            if u.path == "/api/me":
                return self.j(200, {"name": s["name"], "role": s["role"], "space": s.get("space", "")}) if s else self.j(401, {"error": "not signed in"})
            if u.path == "/api/admin/files/download":
                return self.files_download(u, s)
            if u.path == "/api/admin/files/status":
                return self.files_status(s)
            if u.path == "/api/admin/terminal":
                return self.terminal_ws(s)
            if u.path.startswith("/vendor/"):
                return self.vendor_file(u.path[len("/vendor/"):], s)
            if u.path.startswith("/api/admin/"):
                return self.admin_get(u, s)
            return super().do_GET()

        def ui_for(self, s):
            """Beta or Classic for this request. A signed-in account's saved choice decides (it follows the person to every browser, and a cookie that
            a script could not set - or Safari dropped - can't disagree with it); everybody else gets what the cookie says."""
            if s and not s.get("anon"):
                saved = auth.get_prefs(s["name"]).get("ui")
                if saved in core.PREF_UIS:
                    return saved
            return core.ui_choice(self.headers.get("Cookie", ""))

        def chrome(self, page, s, admin):
            import html as _html
            allowed = allowed_profiles(s)
            labels = {p["id"]: p["label"] for p in core.profile_list()}
            pick = ""
            if len(allowed) > 1:                                     # several children: a switcher (the choice is a cookie, checked on every request)
                opts = "".join(f"<option value='{_html.escape(p)}'{' selected' if p == core.profile_id() else ''}>{_html.escape(labels.get(p, p))}</option>" for p in allowed)
                pick = ("<select aria-label='Child' translate='no' style='font:13px system-ui;border-radius:99px;border:0;padding:3px 8px' "
                        "onchange=\"document.cookie='ssc_profile='+this.value+'; Path=/; SameSite=Strict';location.reload()\">" + opts + "</select>")
            bar = ("<style>@media(max-width:900px){#sscbar{bottom:calc(78px + env(safe-area-inset-bottom)) !important;right:8px !important;font-size:12px !important;"
                   "padding:5px 11px !important;gap:9px !important;max-width:calc(100vw - 16px)}#sscbar span.nm{display:none}}</style>"
                   "<div id='sscbar' style='position:fixed;z-index:99;right:12px;bottom:12px;font:13px system-ui;background:rgba(20,24,38,.88);color:#fff;"
                   "padding:7px 12px;border-radius:99px;display:flex;gap:12px;align-items:center'>" + pick +
                   f"<span class='nm'>{'Admin' if is_global(s) else s['role'].title()}: {re.sub('[<>&]', '', s['name'])}</span>"
                   + ("<a style='color:#9db4ff' href='/admin'>Admin panel</a>" if is_global(s) else "")
                   + ("<a style='color:#9db4ff' href='/space'>My space</a>" if is_scoped(s) and s["role"] in ("admin", "student") else "")
                   + "<a style='color:#9db4ff' href='#' onclick=\"fetch('/api/logout',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).then(()=>location.href='/')\">Log out</a></div>")
            return page.replace("</body>", bar + "</body>", 1)

        # ---- POST
        def do_POST(self):
            u = urlparse(self.path)
            if self.maybe_redirect(u.path):
                return
            if self.not_on_windows(u.path):
                return
            s0 = self.sess()
            denied = self.gate("POST", u.path, s0)
            if denied is not None:
                return denied
            if u.path == "/api/login":
                return self.login()
            if u.path == "/api/update/install":
                s = self.sess()
                if not is_global(s):
                    return self.j(403, {"error": "admin only"})
                import updater
                try:                                     # re-checked here; the root helper downloads and verifies it again by itself
                    info = updater.check()
                except updater.UpdateError as e:
                    return self.j(502, {"error": str(e)})
                if not info["update_available"]:
                    return self.j(409, {"error": "already up to date", "current": VERSION})
                if info.get("ci") == "failed":
                    return self.j(409, {"error": "the automatic tests of the newest commit failed - not installing it"})
                request_apply(["update"])
                auth.audit(auth.db(), s["name"], "update-requested", info["latest"], self.ip())
                return self.j(200, {"requested": True, "from": VERSION, "from_commit": updater.installed_commit()[:7], "to": info["latest"]})
            if u.path == "/api/sync" and is_scoped(s0):                         # only the student(s) this account may see, never everybody's
                ssc.run_sync_bg(core.profile_id())
                return self.j(200, {})
            if u.path == "/api/admin/files/upload":
                return self.files_upload(u, s0)
            if u.path.startswith("/api/space/") or u.path == "/api/password":
                return self.space_post(u, s0)
            if u.path == "/api/prefs":
                s = self.sess()
                b = self.body()
                if not s:
                    return self.j(401, {"error": "not signed in"})
                if b is None:
                    return self.j(415, {"error": "json only"})
                if s.get("anon"):                      # the shared passwordless guest has nobody's settings to keep
                    return self.j(200, {"saved": False})
                saved = auth.set_prefs(s["name"], b)
                extra = {"Set-Cookie": f"ssc_ui={saved['ui']}; Path=/; Max-Age=31536000; SameSite=Lax"} if saved.get("ui") in core.PREF_UIS else None
                return self.j(200, {"saved": True, "prefs": saved}, extra)
            if u.path == "/api/logout":
                import webfiles
                webfiles.forget(self.sid())
                m = re.search(r"ssc_sess=([A-Za-z0-9_-]+)", self.headers.get("Cookie", ""))
                auth.logout(m.group(1) if m else None)
                return self.j(200, {}, self.cookie("", self.cfg(), clear=True))
            if u.path.startswith("/api/admin/"):
                return self.admin_post(u)
            return super().do_POST()

        def body(self):
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                return None
            n = min(int(self.headers.get("Content-Length") or 0), 1_000_000)
            try:
                return json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return None

        def login(self):
            b = self.body()
            if b is None:
                return self.j(415, {"error": "json only"})
            cfg = self.cfg()
            try:
                if b.get("guest") and cfg["web"]["guest_passwordless"]:
                    sid, role = auth.guest_session(self.ip(), cfg["web"]["session_hours"]), "guest"
                else:
                    sid = auth.login(str(b.get("name", "")).strip().lower(), str(b.get("password", "")), self.ip(), hours=cfg["web"]["session_hours"])
                    role = auth.session(sid)["role"]
            except auth.AuthError as e:
                return self.j(429 if "Too many" in str(e) else 401, {"error": str(e)})
            return self.j(200, {"role": role, "space": auth.session(sid).get("space", "")}, self.cookie(sid, cfg))

        # ---- the terminal (a shell for a server administrator; see webterm.py and terminal_helper.py)
        VENDOR_FILES = {"xterm.js": "application/javascript", "xterm.css": "text/css", "addon-fit.js": "application/javascript"}

        def vendor_file(self, name, s):
            if not is_global(s):
                return self.j(403, {"error": "admin only"})
            if name not in self.VENDOR_FILES:
                return self.j(404, {"error": "not found"})
            import xterm_assets                                          # a Python module, so every updater delivers it (see vendor/pack.py)
            data = xterm_assets.get(name)
            if data is None:
                return self.j(404, {"error": "not found"})
            return self.send(200, data, self.VENDOR_FILES[name] + "; charset=utf-8")

        def ca_file(self, name, public, s=None):
            """Download the local CA's public certificate (crt / cer / mobileconfig). Never the key. Public downloads only when the setting is on."""
            import tls
            if public:
                if not self.cfg()["tls"]["ca_public"]:
                    return self.j(404, {"error": "not found"})
            elif not is_global(s):
                return self.j(403, {"error": "admin only"})
            fmt = {v[1]: k for k, v in tls.FORMATS.items()}.get(name)
            try:
                ctype, fname, data = tls.ca_download(fmt, serverconf.system_root(), self.cfg()["network"]["hostname"])
            except ValueError:
                return self.j(404, {"error": "there is no certificate authority yet"})
            return self.send(200, data, ctype, {"Content-Disposition": f'attachment; filename="{fname}"'})

        def terminal_ws(self, s):
            import webterm
            if not is_global(s):
                return self.j(403, {"error": "admin only"})
            tm = self.cfg()["terminal"]
            who, ip = s["name"], self.ip()
            if self.headers.get("Upgrade", "").lower() != "websocket":
                return self.j(400, {"error": "this address is for the terminal page (WebSocket)"})
            why = None
            if not tm["enabled"]:
                why = "The terminal is switched off. Turn it on with:  sudo ssconfig terminal on"
            elif not self.is_tls() and not tm["allow_http"]:
                why = ("This page was opened over plain HTTP, and the terminal is not allowed over HTTP. Open it over HTTPS (Web & links → HTTPS), "
                       "or allow HTTP in the Terminal tab.")
            elif not webterm.origin_ok(self.headers.get("Origin", ""), self.headers.get("Host", "")):
                why = "This page was not opened from this server."
            elif self.headers.get("Sec-WebSocket-Version", "") != "13" or not self.headers.get("Sec-WebSocket-Key"):
                why = "Not a WebSocket request."
            if why:
                auth.audit(auth.db(), who, "terminal-denied", why[:120], ip)
                return self.j(403, {"error": why})
            if not webterm.acquire():
                return self.j(429, {"error": "Too many terminals are open."})
            try:
                self.wfile.write(webterm.handshake_response(self.headers["Sec-WebSocket-Key"]))
                self.wfile.flush()
                try:
                    self.connection.setsockopt(__import__("socket").SOL_SOCKET, __import__("socket").SO_KEEPALIVE, 1)
                    self.connection.settimeout(None)
                except OSError:
                    pass
                webterm.run(self.rfile, self.wfile, who, ip, on_auth=lambda pw: auth.verify_admin(who, pw, ip, what="terminal"))
            except Exception:
                pass
            finally:
                webterm.release()
                self.close_connection = True

        # ---- the file manager (see fm_helper.py, webfiles.py)
        def sid(self):
            m = re.search(r"(?:^|;\s*)ssc_sess=([A-Za-z0-9_-]+)", self.headers.get("Cookie", ""))
            return m.group(1) if m else ""

        def files_gate(self, s, need_open=True):
            """-> the files settings, or None after answering. Same rules as the terminal: server administrators, switched on, plain HTTP only on purpose."""
            if not is_global(s):
                self.j(403, {"error": "admin only"})
                return None
            fl = self.cfg()["files"]
            if not fl["enabled"]:
                self.j(400, {"error": "The file manager is switched off. Turn it on in the Files tab or with:  sudo ssconfig files on", "code": "EOFF"})
                return None
            if not self.is_tls() and not fl["allow_http"]:
                self.j(400, {"error": "This page is on plain HTTP and the file manager is not allowed over HTTP. Open it over https://, or allow HTTP in the Files tab.", "code": "EHTTP"})
                return None
            return fl

        def files_status(self, s):
            import webfiles
            if not is_global(s):
                return self.j(403, {"error": "admin only"})
            fl = self.cfg()["files"]
            return self.j(200, dict(webfiles.status(self.sid()), enabled=fl["enabled"], secure=self.is_tls(), allow_http=fl["allow_http"], idle_minutes=fl["idle_minutes"],
                                    elevate_minutes=fl["elevate_minutes"], name=s["name"], helper=os.path.exists(webfiles.socket_path()),
                                    max_upload=webfiles.LIMITS["upload"], max_text=webfiles.LIMITS["text"]))

        def files_post(self, name, b, s):
            import webfiles
            import fm_helper
            who, ip, sid = s["name"], self.ip(), self.sid()
            if name == "enable":
                on = bool(b.get("enabled"))
                auth.verify_admin(who, str(b.get("password", "")), ip, what="files-setting")
                cfg2 = json.loads(json.dumps(self.cfg()))
                if b.get("allow_http") is not None:
                    cfg2["files"]["allow_http"] = bool(b["allow_http"])
                if on and not self.is_tls() and not cfg2["files"]["allow_http"]:
                    raise ValueError("You are on plain HTTP: your password and your files would travel unencrypted. Tick the box to accept that, or open this page over HTTPS.")
                cfg2["files"]["enabled"] = on
                serverconf.save(cfg2)
                request_apply(["files"])
                if not on:
                    webfiles.forget(sid)
                auth.audit(auth.db(), who, "files-" + ("enabled" if on else "disabled"), "", ip)
                return self.j(200, {"enabled": on})
            if self.files_gate(s) is None:
                return
            try:
                if name in ("open", "elevate"):
                    pw = str(b.get("password", ""))
                    auth.verify_admin(who, pw, ip, what="files-web")                       # rate limit by address and name before the helper is asked
                    return self.j(200, (webfiles.open_session if name == "open" else webfiles.elevate)(sid, who, pw, ip))
                if name == "drop":
                    webfiles.drop_elevation(sid)
                    return self.j(200, webfiles.status(sid))
                if name == "close":
                    webfiles.forget(sid)
                    return self.j(200, {"open": False})
                if name in fm_helper.OPS or name == "write":
                    params = {k: b[k] for k in ("path", "src", "dst", "mode", "owner", "group", "recursive", "expect_mtime") if k in b}
                    body = None
                    if name == "write":
                        if not isinstance(b.get("text"), str):
                            raise ValueError("text is missing")
                        data = b["text"].encode("utf-8")
                        params["size"], body = len(data), [data]
                    return self.j(200, webfiles.op(sid, who, name, params, bool(b.get("elevated")), ip, body))
                return self.j(404, {"error": "not found"})
            except webfiles.FilesError as e:
                return self.j(e.status if e.status in (502, 503) else 400, {"error": str(e), "code": e.code})

        def files_download(self, u, s):
            import webfiles
            if self.files_gate(s) is None:
                return
            q = parse_qs(u.query)
            try:
                tkt = webfiles.ticket_for(self.sid(), q.get("elevated", ["0"])[0] == "1", self.ip())
                header, chunks = webfiles.download({"op": "download", "path": q.get("path", [""])[0], "ticket": tkt, "sid": self.sid(), "ip": self.ip()})
            except webfiles.FilesError as e:
                return self.j(e.status if e.status in (502, 503) else 400, {"error": str(e), "code": e.code})
            fname = re.sub(r"[^A-Za-z0-9._ -]", "_", header["name"])[:100] or "download"
            from urllib.parse import quote
            self.send_response(200)
            for k, v in (("Content-Type", "application/octet-stream"), ("Content-Length", str(header["size"])), ("Cache-Control", "no-store"),
                         ("X-Content-Type-Options", "nosniff"), ("Content-Disposition", f"attachment; filename=\"{fname}\"; filename*=UTF-8''{quote(header['name'])}")):
                self.send_header(k, v)
            self.end_headers()
            try:
                for c in chunks:
                    self.wfile.write(c)
            except (OSError, webfiles.FilesError):
                self.close_connection = True

        def files_upload(self, u, s):
            import webfiles
            if self.files_gate(s) is None:
                return
            if self.headers.get("X-SSC-File") != "1":                         # a custom header: a web page of another site can't send it
                return self.j(400, {"error": "not an upload from the file manager"})
            q = parse_qs(u.query)
            try:
                n = int(self.headers.get("Content-Length", ""))
            except ValueError:
                return self.j(400, {"error": "Content-Length is missing"})
            if not 0 <= n <= webfiles.LIMITS["upload"]:
                return self.j(400, {"error": "That file is too large to upload here.", "code": "ETOOBIG"})

            def body():
                left = n
                while left > 0:
                    c = self.rfile.read(min(48 * 1024, left))
                    if not c:
                        raise webfiles.FilesError("The upload was cut short.", "EIO")
                    left -= len(c)
                    yield c
            try:
                res = webfiles.op(self.sid(), s["name"], "upload", {"dir": q.get("dir", [""])[0], "name": q.get("name", [""])[0], "size": n,
                                                                   "overwrite": q.get("overwrite", ["0"])[0] == "1"}, q.get("elevated", ["0"])[0] == "1", self.ip(), body())
                return self.j(200, res)
            except webfiles.FilesError as e:
                return self.j(e.status if e.status in (502, 503) else 400, {"error": str(e), "code": e.code})

        def terminal_status(self, who):
            import terminal_helper
            import webterm
            tm = self.cfg()["terminal"]
            try:
                terminal_helper.unix_account(who)
                unix = {"ok": True, "reason": ""}
            except terminal_helper.Refused as e:
                unix = {"ok": False, "reason": str(e)}
            return {"enabled": tm["enabled"], "https": TLS["on"], "secure": self.is_tls(), "allow_http": tm["allow_http"], "idle_minutes": tm["idle_minutes"], "name": who,
                    "unix": unix, "helper": os.path.exists(webterm.socket_path()), "active": webterm.active()}

        # ---- a space: its administrators and students (everything here is scoped by allowed_profiles / the account's own space)
        def space_scope(self, s, admin_only=False):
            """-> (space id, visible profile ids) or None after answering 403."""
            if not s:
                self.j(401, {"error": "not signed in"})
                return None
            if not (is_scoped(s) and s["role"] in ("admin", "student")) or (admin_only and s["role"] != "admin"):
                self.j(403, {"error": "not allowed"})
                return None
            return s["space"], allowed_profiles(s)

        def space_get(self, u, s):
            scope = self.space_scope(s)
            if scope is None:
                return
            space, visible = scope
            cfg = self.cfg()
            if u.path != "/api/space/overview":
                return self.j(404, {"error": "not found"})
            addrs = addresses()
            labels = member_labels(space)
            pm = core.config().get("profile_mail") or {}
            profs, keep = [], getattr(core._PROFILE, "id", None)
            import untis_direct
            try:
                for pid in visible:
                    core.set_profile(pid)
                    expired, ends = core.parent_link_expiry()
                    profs.append({"id": pid, "label": labels.get(pid, pid), "untis": untis_direct.describe(),
                                  "synced_at": max((t for t, _ in core.load().values()), default=0),
                                  "links": serverconf.link_urls(cfg, addrs, core.parent_token()) if cfg["links"]["enabled"] else [],
                                  "expired": expired, "expires_at": ends, "mail_to": list(pm.get(pid) or [])})
            finally:
                core._PROFILE.id = keep
            people = []
            if s["role"] == "admin":
                people = [dict(name=a["name"], role=a["role"], disabled=a["disabled"], expires=a["expires"], profiles=a["profiles"], last_login=a["last_login"])
                          for a in auth.accounts_in(space)]
            lab = next((x["label"] for x in core.space_list() if x["id"] == space), space)
            return self.j(200, {"role": s["role"], "name": s["name"], "space": {"id": space, "label": lab}, "profiles": profs, "people": people,
                                "links_enabled": cfg["links"]["enabled"], "mail_enabled": cfg["mail"]["enabled"]})

        def untis_save(self, b, who, ip, strict=False):
            """Save a WebUntis key for the current profile and (optionally) test it -> response dict.
            strict (space accounts): the server must be a WebUntis cloud address - otherwise a student could make this machine contact any host."""
            import untis_direct
            if b.get("qr"):
                cfg = untis_direct.parse_qr(str(b["qr"]))
                if not cfg:
                    raise ValueError("That link doesn't work: " + untis_direct.explain_qr(str(b["qr"])))
            else:
                cfg = untis_direct.check_credentials(b.get("server"), b.get("school"), b.get("user"), b.get("key"))
            if strict and not WEBUNTIS_HOST.match(cfg["server"].lower()):
                raise ValueError("The WebUntis address must end in .webuntis.com (like xyz.webuntis.com). Another address has to be set by the server administrator.")
            untis_direct.save_credentials(cfg)
            core.save_config({**core.config(), "sync_mode": "direct"})
            auth.audit(auth.db(), who, "untis-key-set", f"{core.profile_id()}: {cfg['user']} @ {cfg['school']}", ip)
            if b.get("test"):
                try:
                    untis_direct.call(cfg, "getUserData2017")
                    return {"ok": True, "tested": True, "message": "Saved. WebUntis accepted the key."}
                except untis_direct.UntisError as e:
                    return {"ok": True, "tested": False, "message": f"Saved, but WebUntis refused it: {e}. " + untis_direct.login_hint(e)}
                except OSError as e:
                    return {"ok": True, "tested": False, "message": f"Saved, but this server can't reach {cfg['server']}: {e}"}
            return {"ok": True}

        def space_post(self, u, s):
            if u.path == "/api/password":                                       # everybody who signed in with a name may change their own password
                b = self.body()
                if not s or s.get("anon"):
                    return self.j(401, {"error": "not signed in"})
                if b is None:
                    return self.j(415, {"error": "json only"})
                try:
                    auth.change_own_password(s["name"], str(b.get("current", "")), str(b.get("new", "")), ip=self.ip())
                except auth.AuthError as e:
                    return self.j(400, {"error": str(e)})
                return self.j(200, {"changed": True}, self.cookie("", self.cfg(), clear=True))
            scope = self.space_scope(s)
            if scope is None:
                return
            space, visible = scope
            b = self.body()
            if b is None:
                return self.j(415, {"error": "json only"})
            who, cfg = s["name"], self.cfg()
            path = u.path[len("/api/space/"):]
            is_admin = s["role"] == "admin"
            keep = getattr(core._PROFILE, "id", None)
            try:
                if path in ("untis", "untis/clear", "sync", "link/rotate", "mail"):
                    pid = str(b.get("profile", ""))
                    if pid not in visible:                                       # a student's own profile, or one of the space's: never anyone else's
                        return self.j(403, {"error": "not your profile"})
                    core.set_profile(pid)
                    if path == "untis":
                        return self.j(200, self.untis_save(b, who, self.ip(), strict=True))
                    if path == "untis/clear":
                        import untis_direct
                        untis_direct.clear_credentials()
                        auth.audit(auth.db(), who, "untis-key-cleared", pid, self.ip())
                    elif path == "sync":
                        ssc.run_sync_bg(pid)
                    elif path == "link/rotate":
                        core.parent_token(rotate=True)
                        ssc.pcache_reset()
                        auth.audit(auth.db(), who, "link-rotated", pid, self.ip())
                    else:                                                        # mail: who gets this student's change mails (through the server's mail account)
                        to = b.get("to", [])
                        to = to if isinstance(to, list) else [x for x in re.split(r"[,;\s]+", str(to)) if x]
                        if len(to) > 5 or any(not serverconf.ADDR_RE.match(str(a)) or len(str(a)) > 254 for a in to):
                            raise ValueError("up to 5 valid e-mail addresses")
                        pm = dict(core.config().get("profile_mail") or {})
                        pm[pid] = [str(a).strip() for a in to]
                        core.save_config({**core.config(), "profile_mail": pm})
                        auth.audit(auth.db(), who, "profile-mail-set", pid, self.ip())
                    return self.j(200, {})
                if not is_admin:
                    return self.j(403, {"error": "your space administrator does that"})
                if path == "profiles":
                    act = str(b.get("action", ""))
                    if act == "add":
                        pid = core.profile_add("p" + secrets.token_hex(4), b.get("label"), space)
                    else:
                        pid = str(b.get("id", ""))
                        if pid not in core.profile_ids(space):
                            return self.j(403, {"error": "not in your space"})
                        if act == "rename":
                            core.profile_rename(pid, b.get("label"))
                        elif act == "remove":
                            import untis_direct
                            core.set_profile(pid)
                            untis_direct.clear_credentials()
                            core.profile_remove(pid)
                        else:
                            raise ValueError("unknown action")
                    auth.audit(auth.db(), who, "profile-" + act, pid, self.ip())
                    return self.j(200, {"id": pid})
                if path == "accounts":
                    pid = make_member(space, str(b.get("role", "")), str(b.get("name", "")).strip().lower(), str(b.get("password", "")), str(b.get("label", "")),
                                      b.get("profiles") or [], who)
                    return self.j(200, {"profile": pid})
                if path in ("accounts/delete", "accounts/password", "accounts/disable", "accounts/limits"):
                    name = str(b.get("name", ""))
                    target = next((a for a in auth.accounts_in(space) if a["name"] == name), None)
                    if not target:
                        return self.j(403, {"error": "not an account of your space"})
                    if name == who and path in ("accounts/delete", "accounts/disable"):
                        raise auth.AuthError("you can't do that to the account you are using")
                    if path == "accounts/delete":
                        auth.delete(name, who=who)
                        if target["role"] == "student" and b.get("delete_profile"):
                            import untis_direct
                            for pid in target["profiles"]:
                                if pid in core.profile_ids(space):
                                    core.set_profile(pid)
                                    untis_direct.clear_credentials()
                                    core.profile_remove(pid)
                    elif path == "accounts/password":
                        auth.set_password(name, str(b.get("password", "")), who=who)
                    elif path == "accounts/disable":
                        auth.set_disabled(name, bool(b.get("disabled")), who=who)
                    else:
                        if target["role"] == "student" and b.get("profiles") is not None:
                            raise auth.AuthError("a student always has exactly its own profile")
                        auth.set_limits(name, expires=b.get("expires"), sections=b.get("sections"), profiles=b.get("profiles"), who=who,
                                        all_sections=serverconf.SECTIONS, all_profiles=core.profile_ids(space))
                    return self.j(200, {})
                return self.j(404, {"error": "not found"})
            except (auth.AuthError, ValueError) as e:
                return self.j(400, {"error": str(e)})
            finally:
                core._PROFILE.id = keep

        # ---- admin API
        def admin_get(self, u, s):
            if not is_global(s):
                return self.j(403, {"error": "admin only"})
            cfg = self.cfg()
            if u.path == "/api/admin/status":
                addrs = addresses()
                state = core.state()
                links = {"enabled": cfg["links"]["enabled"], "long": cfg["links"]["long"],
                         "urls": serverconf.link_urls(cfg, addrs, core.parent_token()) if cfg["links"]["enabled"] else []}
                import untis_direct
                import autoupdate
                keep = core.profile_id()
                kids = []
                for p in core.profile_list():
                    core.set_profile(p["id"])
                    kids.append({"id": p["id"], "label": p["label"], "space": p["space"], "untis": untis_direct.describe()})
                core.set_profile(keep)
                expired, ends = core.parent_link_expiry()
                links["expires_at"], links["expired"] = ends, expired
                spaces = [dict(s_, profiles=len(core.profile_ids(s_["id"])), accounts=len(auth.accounts_in(s_["id"]))) for s_ in core.space_list()]
                return self.j(200, {"edition": "windows" if serverconf.windows_edition() else "linux", "profiles": kids, "spaces": spaces, "autoupdate": autoupdate.last(), "version": VERSION, "uptime": int(time.time() - START), "addresses": addrs,
                                    "urls": serverconf.server_urls(cfg, addrs), "hostname": cfg["network"]["hostname"], "links": links,
                                    "accounts": auth.accounts(), "untis": untis_direct.describe(), "synced_at": state["synced_at"],
                                    "apply": apply_result(), "sync": ssc.SYNC,
                                    "wifi_card": _wifi_card(), "console": console_info()})
            if u.path == "/api/admin/config":
                return self.j(200, cfg)
            if u.path == "/api/admin/audit":
                return self.j(200, auth.audit_log())
            if u.path == "/api/admin/system":
                import sysinfo
                import schedule
                import tls
                import wake
                root = serverconf.system_root()
                return self.j(200, dict(sysinfo.info(root), tls=dict(tls.describe(root), serving=TLS["on"]), rtc=schedule.has_rtc(root), can_suspend=wake.can_suspend(root),
                                        wol={"enabled": cfg["power"]["wol"], "own": wake.own_macs(root), "devices": cfg["wol"]["devices"]}, waketest=wake.last_test()))
            if u.path == "/api/admin/health":
                import health
                return self.j(200, {"alerts": collect_alerts(cfg), "scan": health.read_scan(), "enabled": cfg["health"]["enabled"]})
            if u.path == "/api/admin/tls/ca":
                return self.ca_file({"crt": "ssc-server-ca.crt", "cer": "ssc-server-ca.cer", "mobileconfig": "ssc-server-ca.mobileconfig"}.get(parse_qs(u.query).get("format", [""])[0], ""), public=False, s=s)
            if u.path == "/api/admin/tls":
                import tls
                root = serverconf.system_root()
                return self.j(200, dict(tls.describe(root), **tls.details(root), ca=tls.ca_info(root), settings=cfg["tls"], mode=serverconf.https_mode(cfg), serving=TLS["on"],
                                        secure_request=self.is_tls(), redirect=cfg["web"]["redirect_https"], https_port=cfg["web"]["https_port"],
                                        certbot=bool(__import__("shutil").which("certbot"))))
            if u.path == "/api/admin/terminal/status":
                return self.j(200, self.terminal_status(s["name"]))
            if u.path == "/api/admin/github":
                import updater
                return self.j(200, updater.github_status())
            if u.path == "/api/admin/mail":
                import mailer
                return self.j(200, {"password_set": mailer.has_password(), "mail": cfg["mail"]})
            if u.path == "/api/admin/logs":
                import sysinfo
                q = parse_qs(u.query)
                try:
                    return self.j(200, {"unit": q.get("unit", ["web"])[0], "text": sysinfo.journal(q.get("unit", ["web"])[0], int(q.get("n", ["100"])[0]))})
                except ValueError:
                    return self.j(400, {"error": "unknown log"})
            if u.path == "/api/admin/sessions":
                return self.j(200, auth.list_sessions())
            if u.path == "/api/admin/backup":
                import datetime
                return self.j(200, {"ssc_backup": 1, "version": VERSION, "created": datetime.datetime.now().isoformat(timespec="seconds"),
                                    "note": "Settings only: no passwords, no accounts, no WebUntis key.", "settings": cfg})
            return self.j(404, {"error": "not found"})

        def admin_post(self, u):
            s = self.sess()
            if not is_global(s):
                return self.j(403, {"error": "admin only"})
            b = self.body()
            if b is None:
                return self.j(415, {"error": "json only"})
            who = s["name"]
            cfg_now = self.cfg
            if b.get("profile") in core.profile_ids():           # the WebUntis key / sync of one child
                core.set_profile(b["profile"])
            try:
                if u.path == "/api/admin/config":
                    old = self.cfg()
                    b = {k: v for k, v in b.items() if k not in ("terminal", "tls", "files")}              # the terminal is switched only with the password (its own call) or on the console
                    new = serverconf.save(serverconf.merge(json.loads(json.dumps(old)), b))
                    parts = changed_parts(old, new)
                    sync_core_settings(new)
                    if new["links"]["long"] != old["links"]["long"]:
                        core.parent_token(rotate=True)       # a new, long link replaces the short one
                    if parts:
                        request_apply(parts)
                    auth.audit(auth.db(), who, "settings-changed", ",".join(parts) or "no system change", self.ip())
                    return self.j(200, {"config": new, "apply": parts})
                if u.path == "/api/admin/tls/capublic":
                    auth.verify_admin(who, str(b.get("password", "")), self.ip(), what="tls-setting")
                    cfg2 = json.loads(json.dumps(self.cfg()))
                    cfg2["tls"]["ca_public"] = bool(b.get("enabled"))
                    serverconf.save(cfg2)
                    auth.audit(auth.db(), who, "tls-ca-public-" + ("on" if cfg2["tls"]["ca_public"] else "off"), "", self.ip())
                    return self.j(200, {"ca_public": cfg2["tls"]["ca_public"]})
                if u.path in ("/api/admin/tls/custom", "/api/admin/tls/letsencrypt", "/api/admin/tls/selfsigned", "/api/admin/tls/localca"):
                    import tempfile
                    import tls
                    auth.verify_admin(who, str(b.get("password", "")), self.ip(), what="tls-setting")            # certificates are as sensitive as the password itself
                    cfg2 = json.loads(json.dumps(self.cfg()))
                    if u.path.endswith("custom"):
                        cert_pem, key_pem = tls.clean_pem(b.get("cert"), b.get("key"))
                        fd, tmp_c = tempfile.mkstemp(prefix=".chk-", dir=str(serverconf.state_dir()))
                        fd2, tmp_k = tempfile.mkstemp(prefix=".chk-", dir=str(serverconf.state_dir()))
                        try:
                            with os.fdopen(fd, "w") as f1, os.fdopen(fd2, "w") as f2:
                                f1.write(cert_pem)
                                f2.write(key_pem)
                            tls.check_pair(tmp_c, tmp_k)                                                           # an answer now, not after the root helper ran
                        finally:
                            tls._wipe(tmp_c)
                            tls._wipe(tmp_k)
                        tls.stage(cert_pem, key_pem)
                        cfg2["tls"].update(source="custom")
                    elif u.path.endswith("letsencrypt"):
                        cfg2["tls"].update(source="letsencrypt", domain=str(b.get("domain", "")), email=str(b.get("email", "")), staging=bool(b.get("staging")))
                    elif u.path.endswith("localca"):
                        cfg2["tls"].update(source="local-ca")
                        flag = serverconf.state_dir() / "apply" / "tls-newca"
                        flag.parent.mkdir(parents=True, exist_ok=True)
                        if b.get("new_ca"):
                            flag.write_text("1")                                                             # the root helper makes a NEW certificate authority
                        else:
                            flag.unlink(missing_ok=True)
                    else:
                        cfg2["tls"].update(source="self-signed")
                    serverconf.save(cfg2)
                    request_apply(["tls"])
                    auth.audit(auth.db(), who, "tls-" + u.path.rsplit("/", 1)[1], cfg2["tls"]["domain"] if u.path.endswith("letsencrypt") else "", self.ip())
                    return self.j(200, {"requested": True, "source": cfg2["tls"]["source"]})
                if u.path.startswith("/api/admin/files/"):
                    return self.files_post(u.path.rsplit("/", 1)[1], b, s)
                if u.path == "/api/admin/terminal/enable":
                    on = bool(b.get("enabled"))
                    auth.verify_admin(who, str(b.get("password", "")), self.ip(), what="terminal-setting")       # a stolen session alone must not switch it on
                    cfg2 = json.loads(json.dumps(self.cfg()))
                    if b.get("allow_http") is not None:
                        cfg2["terminal"]["allow_http"] = bool(b["allow_http"])
                    if on and not self.is_tls() and not cfg2["terminal"]["allow_http"]:
                        raise ValueError("You are on plain HTTP: the shell and your password would travel unencrypted. Tick the box to accept that, or open this page over HTTPS.")
                    cfg2["terminal"]["enabled"] = on
                    serverconf.save(cfg2)
                    request_apply(["terminal"])                                                                   # opens / closes the helper's socket
                    auth.audit(auth.db(), who, "terminal-" + ("enabled" if on else "disabled"), "", self.ip())
                    return self.j(200, self.terminal_status(who))
                if u.path == "/api/admin/waketest":
                    import schedule
                    import wake
                    root = serverconf.system_root()
                    if not schedule.has_rtc(root):
                        raise ValueError("this machine has no hardware clock (RTC) to wake it up")
                    if not wake.can_suspend(root):
                        raise ValueError("this machine can't suspend to memory - use the 'quiet' sleep mode")
                    request_apply(["waketest"])
                    auth.audit(auth.db(), who, "wake-test", "", self.ip())
                    return self.j(200, {"requested": "waketest", "seconds": wake.TEST_SECONDS})
                if u.path == "/api/admin/wol":
                    import wake
                    dev = next((d for d in cfg_now()["wol"]["devices"] if d["name"] == str(b.get("name", ""))), None)
                    if not dev:
                        raise ValueError("choose one of the saved devices")
                    sent = wake.send(dev["mac"], wake.broadcasts([a for _, a in addresses()]))
                    auth.audit(auth.db(), who, "wake-on-lan", dev["name"], self.ip())
                    return self.j(200, {"sent": sent, "device": dev["name"]})
                if u.path.startswith("/api/admin/github/"):
                    import updater
                    act = u.path.rsplit("/", 1)[1]
                    try:
                        if act == "start":
                            return self.j(200, updater.device_start())
                        if act == "poll":
                            r = updater.device_poll()
                            if r["done"]:
                                auth.audit(auth.db(), who, "github-signed-in", "device", self.ip())
                            return self.j(200, r)
                        if act in ("token", "forget"):
                            auth.verify_admin(who, str(b.get("password", "")), self.ip(), what="github-token")     # a token is a secret: like the mail password
                            if act == "token":
                                updater.save_token(b.get("token"))
                            else:
                                updater.forget_token()
                            auth.audit(auth.db(), who, "github-token-" + ("saved" if act == "token" else "removed"), "", self.ip())
                            return self.j(200, updater.github_status())
                    except updater.UpdateError as e:
                        raise ValueError(str(e))
                if u.path == "/api/admin/mail/password":
                    import mailer
                    mailer.set_password(str(b.get("password", "")))
                    auth.audit(auth.db(), who, "mail-password-" + ("set" if b.get("password") else "cleared"), "", self.ip())
                    return self.j(200, {"password_set": mailer.has_password()})
                if u.path == "/api/admin/mail/test":
                    import mailer
                    try:
                        mailer.send_test(cfg_now())
                    except mailer.MailError as e:
                        raise ValueError(str(e))
                    auth.audit(auth.db(), who, "mail-test", "", self.ip())
                    return self.j(200, {"sent": True})
                if u.path == "/api/admin/accounts/limits":
                    auth.set_limits(str(b.get("name", "")), expires=b.get("expires"), sections=b.get("sections"), profiles=b.get("profiles"), who=who,
                                    all_sections=serverconf.SECTIONS, all_profiles=core.profile_ids())
                    return self.j(200, {})
                if u.path == "/api/admin/profiles":
                    act = str(b.get("action", ""))
                    if act == "add":
                        pid = core.profile_add(b.get("id"), b.get("label"), str(b.get("space", "")))
                    elif act == "rename":
                        core.profile_rename(str(b.get("id", "")), b.get("label")); pid = b.get("id")
                    elif act == "space":
                        core.profile_set_space(str(b.get("id", "")), str(b.get("space", "")))
                        pid = b.get("id")
                    elif act == "remove":
                        pid = str(b.get("id", ""))
                        import untis_direct
                        core.set_profile(pid)
                        untis_direct.clear_credentials()
                        core.profile_remove(pid)
                    else:
                        raise ValueError("unknown action")
                    auth.audit(auth.db(), who, "profile-" + act, str(pid), self.ip())
                    return self.j(200, {"profiles": core.profile_list()})
                if u.path in ("/api/admin/power", "/api/admin/service"):
                    import sysinfo
                    if u.path.endswith("power"):
                        action = str(b.get("action", ""))
                        if action == "poweroff_wake":
                            import applycfg
                            import schedule
                            spec = str(b.get("wake", "")).strip()
                            spec = "+" + spec if spec.isdigit() else spec
                            if not schedule.has_rtc(serverconf.system_root()):
                                raise ValueError("this machine has no hardware clock (RTC) to switch it on again")
                            applycfg.wake_epoch(spec)                      # validates the time
                            part = "poweroff-wake:" + spec
                            request_apply([part])
                            auth.audit(auth.db(), who, "power-off-and-wake", spec, self.ip())
                            return self.j(200, {"requested": part})
                        if action not in ("reboot", "poweroff"):
                            raise ValueError("action must be reboot, poweroff or poweroff_wake")
                        request_apply([action])
                        auth.audit(auth.db(), who, "power-" + action, "", self.ip())
                        return self.j(200, {"requested": action})
                    name = str(b.get("name", ""))
                    if name not in sysinfo.RESTARTABLE or b.get("action") != "restart":
                        raise ValueError("only these can be restarted: " + ", ".join(sysinfo.RESTARTABLE))
                    request_apply(["restart:" + name])
                    auth.audit(auth.db(), who, "service-restart", name, self.ip())
                    return self.j(200, {"requested": name})
                if u.path == "/api/admin/restore":
                    old = self.cfg()
                    data = b.get("settings")
                    if not isinstance(data, dict):
                        raise ValueError("that is not a settings backup")
                    data = dict(data, terminal=old["terminal"], tls=old["tls"], files=old["files"])                      # a backup never switches the terminal on (or off) by itself
                    new = serverconf.save(serverconf.merge(json.loads(json.dumps(serverconf.DEFAULTS)), data))
                    parts = changed_parts(old, new)
                    sync_core_settings(new)
                    if new["links"]["long"] != old["links"]["long"]:
                        core.parent_token(rotate=True)
                    if parts:
                        request_apply(parts)
                    auth.audit(auth.db(), who, "settings-restored", ",".join(parts) or "no system change", self.ip())
                    return self.j(200, {"config": new, "apply": parts})
                if u.path == "/api/admin/spaces":
                    act = str(b.get("action", ""))
                    sid = str(b.get("id", "")).strip().lower()
                    if act == "add":
                        sid = core.space_add(sid, b.get("label"))
                    elif act == "rename":
                        core.space_rename(sid, b.get("label"))
                    elif act == "remove":
                        core.space_remove(sid, accounts=len(auth.accounts_in(sid)))
                    else:
                        raise ValueError("unknown action")
                    auth.audit(auth.db(), who, "space-" + act, sid, self.ip())
                    return self.j(200, {"spaces": core.space_list()})
                if u.path == "/api/admin/spaces/member":
                    space = str(b.get("space", ""))
                    if space not in core.space_ids():
                        raise ValueError("no such space")
                    pid = make_member(space, str(b.get("role", "")), str(b.get("name", "")).strip().lower(), str(b.get("password", "")), str(b.get("label", "")),
                                      b.get("profiles") or [], who)
                    return self.j(200, {"profile": pid})
                if u.path == "/api/admin/accounts/space":
                    if b.get("name") == who and b.get("space"):
                        raise auth.AuthError("you can't move the account you are using into a space")
                    auth.set_space(str(b.get("name", "")), str(b.get("space", "")), who=who)
                    return self.j(200, {})
                if u.path == "/api/admin/accounts/signout":
                    name = str(b.get("name", ""))
                    n = len([1 for v in auth.list_sessions() if v["name"] == name])
                    auth.drop_sessions(name)
                    auth.audit(auth.db(), who, "signed-out", f"{name} ({n} session(s))", self.ip())
                    return self.j(200, {"closed": n})
                if u.path == "/api/admin/wifi":
                    old = self.cfg()
                    cfg = json.loads(json.dumps(old))
                    w = cfg["wifi"]
                    w["enabled"] = bool(b.get("enabled", True))
                    if w["enabled"]:
                        ssid = str(b.get("ssid", w["ssid"]))
                        w.update(ssid=ssid, open=bool(b.get("open")), hidden=bool(b.get("hidden")))
                        if b.get("country") is not None:
                            w["country"] = str(b.get("country", ""))
                        pw = str(b.get("passphrase", ""))
                        if not w["open"]:
                            if pw:
                                serverconf.stage_wifi_psk(ssid, serverconf.derive_psk(ssid, pw))
                            elif old["wifi"]["ssid"] != ssid or old["wifi"]["open"]:
                                raise ValueError("enter the Wi-Fi password for this network")
                    new = serverconf.save(cfg)
                    request_apply(["network"])
                    auth.audit(auth.db(), who, "wifi-changed", new["wifi"]["ssid"] if new["wifi"]["enabled"] else "off", self.ip())
                    return self.j(200, {"config": new, "apply": ["network"]})
                if u.path == "/api/admin/accounts":
                    auth.create(str(b.get("name", "")).strip().lower(), str(b.get("password", "")), str(b.get("role", "")), who=who)
                elif u.path == "/api/admin/accounts/delete":
                    if b.get("name") == who:
                        raise auth.AuthError("you can't delete the account you are using")
                    auth.delete(str(b.get("name", "")), who=who)
                elif u.path == "/api/admin/accounts/password":
                    auth.set_password(str(b.get("name", "")), str(b.get("password", "")), who=who)
                elif u.path == "/api/admin/accounts/role":
                    auth.set_role(str(b.get("name", "")), str(b.get("role", "")), who=who)
                elif u.path == "/api/admin/accounts/disable":
                    if b.get("name") == who and b.get("disabled"):
                        raise auth.AuthError("you can't disable the account you are using")
                    auth.set_disabled(str(b.get("name", "")), bool(b.get("disabled")), who=who)
                elif u.path == "/api/admin/untis":
                    import untis_direct
                    if b.get("qr"):
                        cfg = untis_direct.parse_qr(str(b["qr"]))
                        if not cfg:
                            raise ValueError("That link doesn't work: " + untis_direct.explain_qr(str(b["qr"])))
                    else:
                        cfg = untis_direct.check_credentials(b.get("server"), b.get("school"), b.get("user"), b.get("key"))
                    untis_direct.save_credentials(cfg)
                    core.save_config({**core.config(), "sync_mode": "direct"})
                    auth.audit(auth.db(), who, "untis-key-set", cfg["user"] + " @ " + cfg["school"], self.ip())
                    if b.get("test"):                          # "save and test": say right away whether WebUntis accepts it
                        try:
                            untis_direct.call(cfg, "getUserData2017")
                            return self.j(200, {"ok": True, "tested": True, "message": "Saved. WebUntis accepted the key."})
                        except untis_direct.UntisError as e:
                            return self.j(200, {"ok": True, "tested": False, "message": f"Saved, but WebUntis refused it: {e}. " + untis_direct.login_hint(e)})
                        except OSError as e:
                            return self.j(200, {"ok": True, "tested": False, "message": f"Saved, but this server can't reach {cfg['server']}: {e}"})
                elif u.path == "/api/admin/untis/clear":
                    import untis_direct
                    untis_direct.clear_credentials()
                elif u.path == "/api/admin/sync":
                    ssc.run_sync_bg(b.get("profile") if b.get("profile") in core.profile_ids() else None)
                elif u.path == "/api/admin/links/rotate":
                    core.parent_token(rotate=True)
                    auth.audit(auth.db(), who, "link-rotated", "", self.ip())
                else:
                    return self.j(404, {"error": "not found"})
            except (auth.AuthError, ValueError) as e:
                return self.j(400, {"error": str(e)})
            return self.j(200, {})
    return SH


def _log(msg):
    print(msg, flush=True)


def _stale_profiles(cfg, now):
    import untis_direct
    keep = getattr(core._PROFILE, "id", None)
    due = []
    try:
        for pid in core.profile_ids():
            core.set_profile(pid)
            if untis_direct.load_credentials():
                last = max((t for t, _ in core.load().values()), default=0)
                if now - last > cfg["sync"]["minutes"] * 60:
                    due.append(pid)
    finally:
        core._PROFILE.id = keep
    return due


def tick(state, now=None, wall=None):
    """One pass of the background work (every 30 s): sync, daily mail, health alerts, automatic update. `state` keeps
    when things were last tried. Every part is on its own: one failing must not stop the others."""
    import autoupdate
    import mailer
    now = now or time.time()
    wall = wall or __import__("datetime").datetime.now()
    cfg = serverconf.load()
    try:
        if not ssc.SYNC["running"] and _stale_profiles(cfg, now):
            ssc.run_sync_bg()
    except Exception as e:
        _log("sync check failed: " + str(e))
    try:
        if mailer.digest_due(cfg, wall) and now - state.get("digest_try", 0) > 1800:
            state["digest_try"] = now
            mailer.send_digest(cfg, wall)
    except Exception as e:
        _log("daily mail failed: " + str(e))
    try:
        if cfg["health"]["enabled"] and now - state.get("health", 0) > 600:
            state["health"] = now
            fresh = __import__("health").new_alerts(collect_alerts(cfg), now)
            if fresh:
                _log("health: " + "; ".join(a["text"] for a in fresh))
                mailer.send_alerts(cfg, fresh)
    except Exception as e:
        _log("health check failed: " + str(e))
    try:
        if not serverconf.windows_edition() and autoupdate.due(cfg, wall):
            import updater
            _log("automatic update: " + autoupdate.run(cfg, updater.check, request_apply, wall))
    except Exception as e:
        _log("automatic update failed: " + str(e))


def _sync_loop(stop):
    state = {}
    while not stop.wait(30):
        tick(state)


def _tls_context():
    tls_dir = serverconf.system_root() / "etc/ssc/tls"
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(tls_dir / "cert.pem", tls_dir / "key.pem")
    return ctx


def build(cfg=None):
    """The web port: plain HTTP, or HTTPS-only if the settings say so."""
    cfg = cfg or serverconf.load()
    srv = Server((cfg["web"]["bind"], cfg["web"]["port"]), make_handler())
    TLS["on"] = False
    if cfg["web"]["https"]:
        try:
            srv.socket = _tls_context().wrap_socket(srv.socket, server_side=True)
            TLS["on"] = True
        except (OSError, ssl.SSLError) as e:        # no certificate yet: plain HTTP is better than no server at all (the admin can fix it)
            print("HTTPS is on in the settings, but the certificate can't be used (" + str(e) + ") - serving plain HTTP", flush=True)
    return srv


def build_tls(cfg=None):
    """HTTPS on its own port while HTTP stays on the web port ('HTTP and HTTPS'). -> the server, or None if that mode is not set / not possible."""
    cfg = cfg or serverconf.load()
    w = cfg["web"]
    if w["https"] or not w["https_port"]:
        return None
    srv = None
    try:
        srv = Server((w["bind"], w["https_port"]), make_handler())
        srv.socket = _tls_context().wrap_socket(srv.socket, server_side=True)
        TLS["on"] = True
        return srv
    except (OSError, ssl.SSLError) as e:
        print(f"HTTPS on port {w['https_port']} could not be started ({e}) - only HTTP is served", flush=True)
        if srv is not None:
            srv.server_close()
        return None


class Server(ThreadingHTTPServer):
    # On Windows SO_REUSEADDR would let a second program take over a port that is already in use
    allow_reuse_address = os.name != "nt"


class Service:
    """The running web servers and the background sync, with start() and stop()."""

    def __init__(self):
        self.servers, self.stopping, self.info = [], None, ""

    @property
    def running(self):
        return bool(self.servers)

    def start(self):
        cfg = serverconf.load()
        sync_core_settings(cfg)
        core.db()
        servers = [build(cfg)]
        try:
            tls_srv = build_tls(cfg)
            if tls_srv:
                servers.append(tls_srv)
            if cfg["links"]["enabled"]:
                try:
                    servers.append(Server((cfg["web"]["bind"], cfg["links"]["port"]), ssc.make_parent_handler()))
                except OSError as e:
                    print("Parent link server not started:", e, flush=True)
        except Exception:
            for s in servers:
                s.server_close()
            raise
        for s in servers:
            threading.Thread(target=s.serve_forever, daemon=True).start()
        self.servers, self.stopping = servers, threading.Event()
        threading.Thread(target=_sync_loop, args=(self.stopping,), daemon=True).start()
        self.info = (f"SSC Server {VERSION} on {cfg['web']['bind']}:{cfg['web']['port']} ({'https' if cfg['web']['https'] and TLS['on'] else 'http'})"
                     + (f" and HTTPS on :{cfg['web']['https_port']}" if tls_srv else ""))
        print(self.info, flush=True)

    def stop(self):
        if self.stopping:
            self.stopping.set()
        for s in self.servers:
            s.shutdown()
            s.server_close()
        self.servers = []


def run():
    os.environ.setdefault("SSC_VAULT", "file")
    Service().start()
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass


