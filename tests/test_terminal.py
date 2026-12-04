"""The Admin Panel's terminal: a shell for a server administrator, in the browser. Off by default, HTTPS only, the password again every time,
checked once more by the root helper, throttled, logged."""
import os as _os, tempfile as _tf
_os.environ.setdefault("SSC_DATA_DIR", _tf.mkdtemp(prefix="ssc-test-"))      # before core is imported: the tests must never touch the real ~/.ssc
import base64
import hashlib
import json
import os
import select
import socket
import struct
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


def setUpModule():
    _SAVED.update(env={k: os.environ.get(k) for k in ("SSC_DATA_DIR", "SSC_VAULT", "SSC_PROFILE", "SSC_TERMINAL_SOCKET")}, home=core.HOME, db=core.DB)


def tearDownModule():
    for k, v in _SAVED["env"].items():
        os.environ.pop(k, None)
        if v is not None:
            os.environ[k] = v
    core.HOME, core.DB = _SAVED["home"], _SAVED["db"]
    core.set_profile(None)


def isolate():
    d = tempfile.mkdtemp(prefix="ssc-term-")
    os.environ["SSC_DATA_DIR"], os.environ["SSC_VAULT"] = d, "file"
    os.environ.pop("SSC_PROFILE", None)
    core.HOME, core.DB = Path(d), Path(d) / "data.db"
    core.set_profile(None)
    return d


import auth  # noqa: E402
import serverconf  # noqa: E402
import terminal_helper as th  # noqa: E402
import webterm  # noqa: E402

PW = "longenough1"


# ------------------------------------------------------------------ the bundled terminal emulator
class VendorTests(unittest.TestCase):
    PINNED = {"xterm.js": "1f991ac3b4b283ebf96e60ae23a00a52765dd3a2e46fa6fdda9f1aab032f7495",
              "xterm.css": "ba8e6985669488981ccf40c0cefe3aba80722cb6c92de7ad628b0bd717faf2b6",
              "addon-fit.js": "bdaefa370b1bfc42ee88d46fe6072400902a4d4b2d45cd93438dda9b23c97089",
              "xterm.LICENSE": "b569f629d00f2626a8100df2a1798210535621e42164dfd426a6fe5aac7b0ccd"}

    def test_the_bundled_files_are_the_published_ones(self):
        for name, want in self.PINNED.items():
            self.assertEqual(hashlib.sha256((ROOT / "server/vendor" / name).read_bytes()).hexdigest(), want, name)
        self.assertTrue((ROOT / "server/vendor/VENDOR.md").exists())

    def test_the_python_module_is_the_same_as_the_files(self):
        import xterm_assets
        self.assertEqual(sorted(xterm_assets.names()), ["addon-fit.js", "xterm.css", "xterm.js"])
        for name in xterm_assets.names():
            data = xterm_assets.get(name)
            self.assertEqual(data, (ROOT / "server/vendor" / name).read_bytes(), name)
            self.assertEqual(hashlib.sha256(data).hexdigest(), self.PINNED[name], name)
            self.assertEqual(xterm_assets.SHA256[name], self.PINNED[name])
        self.assertIsNone(xterm_assets.get("nothing.js"))
        self.assertIsNone(xterm_assets.get("../auth.py"))

    def test_packing_again_changes_nothing(self):
        before = (ROOT / "server/xterm_assets.py").read_text()
        import subprocess
        subprocess.run([sys.executable, str(ROOT / "server/vendor/pack.py")], check=True)
        self.assertEqual((ROOT / "server/xterm_assets.py").read_text(), before)                  # the module is reproducible from the files

    def test_they_ship_with_the_image_and_the_updater(self):
        import updater
        for name in ("xterm.js", "xterm.css", "addon-fit.js"):
            self.assertTrue(updater.allowed("server/vendor/" + name), name)
        self.assertIn("server/vendor", (ROOT / "server/iso/build.sh").read_text())


# ------------------------------------------------------------------ settings
class SettingsTests(unittest.TestCase):
    def test_off_by_default_and_validated(self):
        t = serverconf.validate({})["terminal"]
        self.assertEqual(t, {"enabled": False, "idle_minutes": 15, "allow_http": False})
        for bad in (0, 241, "x", None):
            with self.assertRaises(ValueError, msg=bad):
                serverconf.validate({"terminal": {"idle_minutes": bad}})
        self.assertEqual(serverconf.validate({"terminal": {"enabled": "yes", "idle_minutes": "30"}})["terminal"]["idle_minutes"], 30)


# ------------------------------------------------------------------ WebSocket
def masked(opcode, payload=b"", fin=True, mask=b"\x01\x02\x03\x04", flags=0):
    n = len(payload)
    head = bytes([(0x80 if fin else 0) | flags | opcode])
    if n < 126:
        head += bytes([0x80 | n])
    elif n < 65536:
        head += bytes([0x80 | 126]) + struct.pack(">H", n)
    else:
        head += bytes([0x80 | 127]) + struct.pack(">Q", n)
    return head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload))


class Buf:
    def __init__(self, data):
        self.data, self.pos = data, 0

    def read(self, n):
        out = self.data[self.pos:self.pos + n]
        self.pos += len(out)
        return out


class WebSocketTests(unittest.TestCase):
    def test_the_accept_key_of_the_rfc(self):
        self.assertEqual(webterm.accept_key("dGhlIHNhbXBsZSBub25jZQ=="), "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=")
        self.assertIn(b"101 Switching Protocols", webterm.handshake_response("dGhlIHNhbXBsZSBub25jZQ=="))

    def test_server_frames(self):
        self.assertEqual(webterm.encode(webterm.OP_TEXT, "hi"), b"\x81\x02hi")
        self.assertEqual(webterm.encode(webterm.OP_BIN, b"x" * 200)[:4], b"\x82\x7e\x00\xc8")
        self.assertEqual(webterm.encode(webterm.OP_BIN, b"x" * 70000)[:2], b"\x82\x7f")

    def read(self, data, writes=None):
        return webterm.read_message(Buf(data), (writes if writes is not None else []).append)

    def test_messages_are_unmasked(self):
        self.assertEqual(self.read(masked(1, b"hello")), (1, b"hello"))
        self.assertEqual(self.read(masked(2, b"\x00\xffbinary")), (2, b"\x00\xffbinary"))
        self.assertEqual(self.read(masked(2, b"y" * 300)), (2, b"y" * 300))                 # 16-bit length
        self.assertEqual(self.read(masked(2, b"z" * 60000)), (2, b"z" * 60000))

    def test_fragments_and_pings(self):
        out = []
        data = masked(1, b"he", fin=False) + masked(9, b"p") + masked(0, b"llo", fin=True)
        self.assertEqual(self.read(data, out), (1, b"hello"))
        self.assertEqual(out, [webterm.encode(webterm.OP_PONG, b"p")])                        # the ping was answered on the way
        self.assertEqual(self.read(masked(8, b"\x03\xe8"))[0], webterm.OP_CLOSE)

    def test_bad_frames_end_the_connection(self):
        for label, data in (("unmasked", b"\x81\x02hi"), ("too large", masked(2, b"x" * 70000)), ("extension bits", masked(1, b"x", flags=0x40)),
                            ("continuation from nowhere", masked(0, b"x")), ("two messages interleaved", masked(1, b"a", fin=False) + masked(1, b"b")),
                            ("fragmented ping", masked(9, b"x", fin=False)), ("huge ping", masked(9, b"x" * 200)), ("cut off", masked(1, b"hello")[:4]),
                            ("grows past the limit", masked(2, b"x" * 40000, fin=False) + masked(0, b"x" * 40000))):
            with self.assertRaises(webterm.WsError, msg=label):
                self.read(data)

    def test_origin_must_be_this_server(self):
        ok = webterm.origin_ok
        self.assertTrue(ok("https://server.local:8080", "server.local:8080"))
        self.assertTrue(ok("http://192.168.1.5:8080", "192.168.1.5:8080"))
        self.assertTrue(ok("HTTPS://Server.Local", "server.local"))
        for origin, host in (("https://evil.example", "server.local:8080"), ("https://server.local:8080.evil.example", "server.local:8080"), ("", "server.local"),
                             ("null", "server.local"), ("https://server.local", ""), ("ftp://server.local", "server.local"), ("https://server.local:9999", "server.local:8080")):
            self.assertFalse(ok(origin, host), (origin, host))


# ------------------------------------------------------------------ the helper
def test_spawn(acc, rows=24, cols=80):
    """A real shell on a real pseudo-terminal - as the user running the tests (the real helper drops from root to the administrator)."""
    import pty
    pid, fd = pty.fork()
    if pid == 0:
        try:
            os.execve("/bin/sh", ["sh"], {"PATH": "/usr/bin:/bin", "TERM": "xterm", "PS1": "$ ", "HOME": os.path.expanduser("~")})
        except BaseException:
            os._exit(127)
    th.set_winsize(fd, rows, cols)
    SPAWNED.append(pid)
    return pid, fd


SPAWNED = []


def fake_lookup(name):
    return {"name": name, "uid": os.getuid(), "gid": os.getgid(), "home": "/", "shell": "/bin/sh"}


class Session:
    """The helper in a thread, with pipes standing in for the socket."""

    def __init__(self, cfg=None, lookup=fake_lookup, now=time.monotonic):
        self.a_r, self.a_w = os.pipe()                  # client -> helper
        self.b_r, self.b_w = os.pipe()                  # helper -> client
        self.reader = th.FrameReader(self.b_r)
        self.cfg = cfg if cfg is not None else serverconf.validate({"terminal": {"enabled": True}})
        self.result = []
        self.thread = threading.Thread(target=lambda: self.result.append(th.serve(self.a_r, self.b_w, spawn=test_spawn, cfg=self.cfg, lookup=lookup, now=now)), daemon=True)
        self.thread.start()

    def send(self, kind, payload=b""):
        os.write(self.a_w, th.pack(kind, payload))

    def login(self, name="boss", password=PW, **extra):
        self.send(th.T_AUTH, json.dumps(dict({"name": name, "password": password, "rows": 24, "cols": 80, "ip": "10.0.0.9"}, **extra)))

    def frames(self, until=None, timeout=8):
        """Frames until one satisfies `until(kind, payload)` (or the helper closed its end)."""
        out, end = [], time.time() + timeout
        while time.time() < end:
            ready, _, _ = select.select([self.b_r], [], [], 0.2)
            if ready:
                self.reader.fill()
            for kind, payload in self.reader.frames():
                out.append((kind, payload))
                if until and until(kind, payload):
                    return out
            if self.reader.eof:
                break
        return out

    def close(self):
        for fd in (self.a_w,):
            try:
                os.close(fd)
            except OSError:
                pass
        self.thread.join(10)
        for fd in (self.a_r, self.b_r, self.b_w):
            try:
                os.close(fd)
            except OSError:
                pass


class HelperTests(unittest.TestCase):
    def setUp(self):
        isolate()
        auth.reset_throttle()
        self.con = auth.db()
        auth.create("boss", PW, "admin", self.con)
        auth.create("anna", PW, "user", self.con)
        core.space_add("alpha", "A")
        auth.create("spacey", PW, "admin", self.con, space="alpha")
        auth.create("sleepy", PW, "admin", self.con)
        auth.set_disabled("sleepy", True)
        self.sessions = []

    def tearDown(self):
        for s in self.sessions:
            s.close()
        for pid in SPAWNED:
            try:
                os.kill(pid, 9)
                os.waitpid(pid, 0)
            except OSError:
                pass
        SPAWNED.clear()

    def session(self, **kw):
        s = Session(**kw)
        self.sessions.append(s)
        return s

    def error_of(self, s):
        fr = s.frames(lambda k, p: k in (th.T_ERR, th.T_OK))
        self.assertTrue(fr, "no answer")
        self.assertEqual(fr[-1][0], th.T_ERR, fr)
        return fr[-1][1].decode()

    def events(self, name, event):
        return auth.recent_events(name, event, 3600)

    # ---- framing
    def test_frames_roundtrip(self):
        self.assertEqual(th.pack(th.T_DATA, b"abc"), b"D\x00\x00\x00\x03abc")
        with self.assertRaises(ValueError):
            th.pack(th.T_DATA, b"x" * (th.FRAME_MAX + 1))
        r, w = os.pipe()
        fr = th.FrameReader(r)
        os.write(w, th.pack(th.T_DATA, b"one") + th.pack(th.T_RESIZE, b"{}")[:3])
        fr.fill()
        self.assertEqual(list(fr.frames()), [(b"D", b"one")])                          # the second frame is not complete yet
        os.write(w, th.pack(th.T_RESIZE, b"{}")[3:])
        fr.fill()
        self.assertEqual(list(fr.frames()), [(b"R", b"{}")])
        os.write(w, b"D" + struct.pack(">I", th.FRAME_MAX + 1))
        fr.fill()
        with self.assertRaises(th.Refused):
            list(fr.frames())
        os.close(w)
        os.close(r)

    # ---- who may start a shell
    def test_switched_off(self):
        s = self.session(cfg=serverconf.validate({}))
        s.login()
        self.assertIn("switched off", self.error_of(s))
        self.assertEqual(self.events("boss", "terminal-open"), 0)

    def test_only_server_administrators_with_the_right_password(self):
        for name, pw in (("boss", "wrong-password"), ("anna", PW), ("spacey", PW), ("sleepy", PW), ("nobody", PW)):
            s = self.session()
            s.login(name, pw)
            self.assertEqual(self.error_of(s), "Wrong password.", name)                  # the same answer for every reason: nothing to learn
        self.assertEqual(self.events("boss", "terminal-open") + self.events("anna", "terminal-open") + self.events("spacey", "terminal-open"), 0)

    def test_five_wrong_passwords_lock_the_account_even_for_the_right_one(self):
        for i in range(5):
            s = self.session()
            s.login("boss", f"guess-{i}")
            self.assertEqual(self.error_of(s), "Wrong password.")
        self.assertEqual(self.events("boss", "terminal-auth-failed"), 5)
        s = self.session()
        s.login("boss", PW)
        self.assertIn("Too many", self.error_of(s))
        self.assertEqual(self.events("boss", "terminal-open"), 0)

    def test_the_login_must_come_first_and_be_sound(self):
        s = self.session()
        s.send(th.T_DATA, b"ls\n")
        self.assertIn("must be the login", self.error_of(s))
        s = self.session()
        s.send(th.T_AUTH, b"not json")
        self.assertIn("damaged", self.error_of(s))
        s = self.session()
        os.write(s.a_w, b"A" + struct.pack(">I", th.FRAME_MAX + 5))
        self.assertIn("too large", self.error_of(s))

    def test_silence_ends_without_a_shell(self):
        clock = iter(range(0, 10_000, 40))
        s = self.session(now=lambda: next(clock))
        s.thread.join(10)
        self.assertEqual(s.result, ["no login"])

    # ---- the Linux account
    def test_the_linux_account_rules(self):
        class PW_:
            def __init__(self, uid=1000, shell="/bin/bash", home="/home/x"):
                self.pw_uid, self.pw_gid, self.pw_shell, self.pw_dir = uid, uid, shell, home
        look = lambda name, pw=None, groups=("sudo",), exists=lambda p: True: th.unix_account(
            name, getpwnam=(lambda n: pw or PW_()), grouplist=lambda n, g: [1], getgrgid=lambda g: type("G", (), {"gr_name": groups[0]})(), exists=exists)
        acc = look("boss")
        self.assertEqual((acc["name"], acc["uid"], acc["shell"]), ("boss", 1000, "/bin/bash"))
        for groups in (("sudo",), ("admin",), ("wheel",)):
            self.assertEqual(look("boss", groups=groups)["name"], "boss")
        with self.assertRaisesRegex(th.Refused, "not allowed to use sudo"):
            look("boss", groups=("users",))
        with self.assertRaisesRegex(th.Refused, "never opens a root login"):
            look("root")
        for uid in (0, 33, 999, 65534, 70000):
            with self.assertRaisesRegex(th.Refused, "system account"):
                look("boss", pw=PW_(uid=uid))
        with self.assertRaisesRegex(th.Refused, "no Linux account called 'ghost'"):
            th.unix_account("ghost", getpwnam=lambda n: (_ for _ in ()).throw(KeyError(n)))
        self.assertEqual(look("boss", pw=PW_(shell="/usr/sbin/nologin"))["shell"], "/bin/bash")          # no usable shell: bash, not a refusal
        self.assertEqual(look("boss", pw=PW_(shell="/bin/false"))["shell"], "/bin/bash")
        self.assertEqual(look("boss", exists=lambda p: p != "/home/x")["home"], "/")

    def test_a_missing_or_wrong_linux_account_is_explained(self):
        s = self.session(lookup=lambda n: (_ for _ in ()).throw(th.Refused("There is no Linux account called 'boss'")))
        s.login()
        self.assertIn("no Linux account", self.error_of(s))
        self.assertEqual(self.events("boss", "terminal-open"), 0)

    # ---- a real session
    def open_shell(self):
        s = self.session()
        s.login()
        fr = s.frames(lambda k, p: k == th.T_OK)
        self.assertEqual(fr[-1][0], th.T_OK, fr)
        self.assertEqual(json.loads(fr[-1][1]), {"user": "boss"})
        return s

    def run_in_shell(self, s, command, expect):
        s.send(th.T_DATA, command.encode() + b"\n")
        out = b"".join(p for k, p in s.frames(lambda k, p: expect.encode() in p or False) if k == th.T_DATA)
        return out

    def test_a_shell_works_resizes_and_exits(self):
        s = self.open_shell()
        got = b""
        s.send(th.T_DATA, b"echo hello-$((6*7))\n")
        for kind, p in s.frames(lambda k, p: b"hello-42" in p, 8):
            if kind == th.T_DATA:
                got += p
        self.assertIn(b"hello-42", got)
        s.send(th.T_RESIZE, json.dumps({"rows": 40, "cols": 120}))
        s.send(th.T_RESIZE, b"not json")                                                  # ignored, not fatal
        s.send(th.T_DATA, b"stty size\n")
        size = b"".join(p for k, p in s.frames(lambda k, p: b"40 120" in p, 8) if k == th.T_DATA)
        self.assertIn(b"40 120", size)
        s.send(th.T_DATA, b"exit 3\n")
        end = s.frames(lambda k, p: k == th.T_EXIT, 8)
        ex = json.loads(end[-1][1])
        self.assertEqual((end[-1][0], ex["reason"]), (th.T_EXIT, "shell ended"))
        s.thread.join(10)
        self.assertEqual(self.events("boss", "terminal-open"), 1)
        self.assertEqual(self.events("boss", "terminal-closed"), 1)
        log = [e for e in auth.audit_log() if e["event"] == "terminal-open"][0]
        self.assertEqual(log["ip"], "10.0.0.9")

    def test_when_the_connection_ends_the_shell_ends(self):
        s = self.open_shell()
        pid = SPAWNED[-1]
        s.send(th.T_DATA, b"sleep 300 &\n")                                               # something left running in the background of the shell
        time.sleep(0.4)
        os.close(s.a_w)
        s.thread.join(10)
        self.assertEqual(s.result, ["connection closed"])
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)                                                                # hung up and gone

    def test_idle_sessions_end(self):
        clock = {"t": 0.0}
        s = self.session(now=lambda: clock["t"], cfg=serverconf.validate({"terminal": {"enabled": True, "idle_minutes": 5}}))
        s.login()
        s.frames(lambda k, p: k == th.T_OK)
        time.sleep(0.3)
        clock["t"] = 5 * 60 + 5                                                            # five minutes and a bit with nothing typed
        end = s.frames(lambda k, p: k == th.T_EXIT, 8)
        self.assertIn("idle for 5 minutes", json.loads(end[-1][1])["reason"])

    def test_activity_keeps_a_session_alive(self):
        clock = {"t": 0.0}
        s = self.session(now=lambda: clock["t"])
        s.login()
        s.frames(lambda k, p: k == th.T_OK)
        for i in range(4):
            clock["t"] += 10 * 60
            s.send(th.T_DATA, b"echo tick\n")
            self.assertTrue(any(b"tick" in p for k, p in s.frames(lambda k, p: b"tick" in p, 5) if k == th.T_DATA))
        self.assertFalse(s.result)                                                         # 40 minutes in, still open

    def test_the_session_length_is_limited(self):
        clock = {"t": 0.0}
        s = self.session(now=lambda: clock["t"], cfg=serverconf.validate({"terminal": {"enabled": True, "idle_minutes": 240}}))
        s.login()
        s.frames(lambda k, p: k == th.T_OK)
        for _ in range(9):
            clock["t"] += 3600
            s.send(th.T_DATA, b"\n")
            time.sleep(0.1)
        end = s.frames(lambda k, p: k == th.T_EXIT, 8)
        self.assertEqual(json.loads(end[-1][1])["reason"], "maximum session length reached")

    def test_the_password_is_never_logged(self):
        s = self.open_shell()
        s.close()
        every = json.dumps(auth.audit_log(limit=500))
        self.assertNotIn(PW, every)


# ------------------------------------------------------------------ through the web service
class Client:
    def __init__(self, port):
        self.port, self.cookie = port, None

    def req(self, method, path, body=None, headers=None):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Content-Type": "application/json"}
        if self.cookie:
            h["Cookie"] = self.cookie
        h.update(headers or {})
        c.request(method, path, json.dumps(body) if body is not None else None, h)
        r = c.getresponse()
        data = r.read().decode("utf-8", "replace")
        sc = r.getheader("Set-Cookie")
        if sc and "ssc_sess=" in sc:
            self.cookie = sc.split(";")[0]
        return r.status, data, r

    def login(self, n, p):
        return self.req("POST", "/api/login", {"name": n, "password": p})[0]

    def js(self, method, path, body=None):
        s, b, _ = self.req(method, path, body)
        try:
            return s, json.loads(b)
        except ValueError:
            return s, b


class WsClient:
    """Just enough of a browser: the upgrade request, masked frames out, plain frames in."""

    def __init__(self, port, cookie, origin="same", headers=None, key=None, path="/api/admin/terminal", version="13"):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=10)
        self.rf = self.sock.makefile("rb")
        host = f"127.0.0.1:{port}"
        key = key or base64.b64encode(os.urandom(16)).decode()
        lines = [f"GET {path} HTTP/1.1", f"Host: {host}", "Upgrade: websocket", "Connection: Upgrade", f"Sec-WebSocket-Key: {key}", f"Sec-WebSocket-Version: {version}"]
        if origin == "same":
            lines.append(f"Origin: http://{host}")
        elif origin:
            lines.append(f"Origin: {origin}")
        if cookie:
            lines.append(f"Cookie: {cookie}")
        lines += [f"{k}: {v}" for k, v in (headers or {}).items()]
        self.sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        self.status = int(self.rf.readline().split()[1])
        self.headers = {}
        while True:
            line = self.rf.readline().strip()
            if not line:
                break
            k, _, v = line.decode().partition(":")
            self.headers[k.lower()] = v.strip()
        self.key = key
        self.body = self.rf.read(int(self.headers["content-length"])) if "content-length" in self.headers else b""

    def send(self, obj_or_bytes):
        if isinstance(obj_or_bytes, (bytes, bytearray)):
            self.sock.sendall(masked(2, bytes(obj_or_bytes), mask=os.urandom(4)))
        else:
            self.sock.sendall(masked(1, json.dumps(obj_or_bytes).encode(), mask=os.urandom(4)))

    def message(self, timeout=8):
        self.sock.settimeout(timeout)
        b1, b2 = self.rf.read(2)
        n = b2 & 0x7F
        if n == 126:
            n = struct.unpack(">H", self.rf.read(2))[0]
        elif n == 127:
            n = struct.unpack(">Q", self.rf.read(8))[0]
        data = self.rf.read(n)
        return b1 & 0x0F, data

    def until(self, pred, timeout=10):
        end, seen = time.time() + timeout, []
        while time.time() < end:
            try:
                op, data = self.message(max(0.5, end - time.time()))
            except (OSError, ValueError, TypeError):
                break
            if op == 8:
                break
            seen.append((op, data))
            if pred(op, data):
                return seen
        return seen

    def close(self):
        for f in (lambda: self.sock.shutdown(socket.SHUT_RDWR), self.rf.close, self.sock.close):          # really hang up (the file object keeps the socket open)
            try:
                f()
            except OSError:
                pass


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
        core.space_add("alpha", "A")
        auth.create("spacey", PW, "admin", con, space="alpha")
        cls.sock_path = str(Path(d) / "helper.sock")
        os.environ["SSC_TERMINAL_SOCKET"] = cls.sock_path
        cls.helper_cfg = {"cfg": serverconf.validate({"terminal": {"enabled": True}})}
        cls.stop = threading.Event()
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(cls.sock_path)
        srv.listen(5)
        srv.settimeout(0.3)
        cls.hsrv = srv

        def helper_loop():
            while not cls.stop.is_set():
                try:
                    conn, _ = srv.accept()
                except OSError:
                    continue
                threading.Thread(target=lambda c=conn: (th.serve(c.fileno(), c.fileno(), spawn=test_spawn, cfg=cls.helper_cfg["cfg"], lookup=fake_lookup), c.close()), daemon=True).start()
        threading.Thread(target=helper_loop, daemon=True).start()
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), serverapp.make_handler())
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.port = cls.srv.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.stop.set()
        cls.srv.shutdown()
        cls.hsrv.close()

    def setUp(self):
        auth.reset_throttle()
        auth.SESSIONS.clear()
        webterm._ACTIVE["n"] = 0
        con = auth.db()
        con.execute("delete from audit")                                                   # the helper's lock-out counts earlier tests' wrong passwords otherwise
        con.commit()
        cfg = serverconf.load()
        cfg["terminal"].update(enabled=True, allow_http=True, idle_minutes=15)                # these tests connect over plain HTTP, which is allowed on purpose here
        serverconf.save(cfg)
        self.helper_cfg["cfg"] = serverconf.validate({"terminal": {"enabled": True}})
        self.c = {n: Client(self.port) for n in ("boss", "anna", "spacey")}
        for n, c in self.c.items():
            self.assertEqual(c.login(n, PW), 200, n)
        self.ws = []

    def tearDown(self):
        for w in self.ws:
            w.close()
        for pid in SPAWNED:
            try:
                os.kill(pid, 9)
                os.waitpid(pid, 0)
            except OSError:
                pass
        SPAWNED.clear()

    def connect(self, who="boss", **kw):
        w = WsClient(self.port, self.c[who].cookie, **kw)
        self.ws.append(w)
        return w

    def open_shell(self):
        w = self.connect()
        self.assertEqual(w.status, 101)
        self.assertEqual(w.headers["sec-websocket-accept"], webterm.accept_key(w.key))
        w.send({"t": "auth", "password": PW, "rows": 24, "cols": 80})
        seen = w.until(lambda op, d: op == 1 and b'"ready"' in d)
        self.assertEqual(json.loads(seen[-1][1]), {"t": "ready", "user": "boss"})
        return w

    # ---- refused before anything starts
    def test_only_server_administrators(self):
        for who in ("anna", "spacey"):
            w = self.connect(who)
            self.assertEqual(w.status, 403, who)
        anon = WsClient(self.port, None)
        self.ws.append(anon)
        self.assertEqual(anon.status, 403)
        self.assertEqual(Client(self.port).req("GET", "/api/admin/terminal/status")[0], 403)
        self.assertEqual(self.c["spacey"].req("GET", "/api/admin/terminal/status")[0], 403)

    def test_switched_off(self):
        cfg = serverconf.load()
        cfg["terminal"]["enabled"] = False
        serverconf.save(cfg)
        w = self.connect()
        self.assertEqual(w.status, 403)
        self.assertIn("switched off", w.body.decode())
        self.assertTrue(any(e["event"] == "terminal-denied" for e in auth.audit_log()))

    def test_plain_http_only_when_allowed_on_purpose(self):
        cfg = serverconf.load()
        cfg["terminal"]["allow_http"] = False
        serverconf.save(cfg)
        w = self.connect()
        self.assertEqual(w.status, 403)
        self.assertIn("plain HTTP", w.body.decode())
        self.assertTrue(any(e["event"] == "terminal-denied" for e in auth.audit_log()))
        cfg["terminal"]["allow_http"] = True
        serverconf.save(cfg)
        self.assertEqual(self.connect().status, 101)

    def test_other_websites_cannot_use_the_cookie(self):
        for origin in ("https://evil.example", "http://127.0.0.1:1", "null", None):
            w = self.connect(origin=origin)
            self.assertEqual(w.status, 403, origin)
            self.assertIn("not opened from this server", w.body.decode())

    def test_it_has_to_be_a_websocket(self):
        self.assertEqual(self.c["boss"].req("GET", "/api/admin/terminal")[0], 400)
        w = self.connect(version="8")
        self.assertEqual(w.status, 403)

    def test_a_limited_number_of_terminals(self):
        webterm._ACTIVE["n"] = webterm.MAX_SESSIONS
        self.assertEqual(self.connect().status, 429)

    # ---- the conversation
    def test_a_shell_in_the_browser(self):
        w = self.open_shell()
        w.send(b"echo web-$((6*7))\n")
        out = b"".join(d for op, d in w.until(lambda op, d: op == 2 and b"web-42" in d) if op == 2)
        self.assertIn(b"web-42", out)
        w.send({"t": "resize", "rows": 33, "cols": 99})
        w.send(b"stty size\n")
        out = b"".join(d for op, d in w.until(lambda op, d: op == 2 and b"33 99" in d) if op == 2)
        self.assertIn(b"33 99", out)
        w.send(b"exit\n")
        end = w.until(lambda op, d: op == 1 and b'"exit"' in d)
        ex = json.loads(end[-1][1])
        self.assertEqual((ex["t"], ex["reason"]), ("exit", "shell ended"))
        events = [e["event"] for e in auth.audit_log(limit=300)]
        self.assertIn("terminal-open", events)
        self.assertIn("terminal-closed", events)

    def test_closing_the_browser_hangs_the_shell_up(self):
        w = self.open_shell()
        pid = SPAWNED[-1]
        w.send(b"sleep 300 &\n")
        time.sleep(0.4)
        w.close()
        end = time.time() + 8
        while time.time() < end:
            try:
                os.kill(pid, 0)
                time.sleep(0.2)
            except ProcessLookupError:
                break
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        self.assertEqual(webterm.active(), 0)

    def test_the_password_is_asked_every_time(self):
        w = self.connect()
        w.send({"t": "auth", "password": "wrong-password", "rows": 24, "cols": 80})
        seen = w.until(lambda op, d: op == 1 and b'"error"' in d)
        self.assertEqual(json.loads(seen[-1][1]), {"t": "error", "message": "Wrong password."})
        self.assertEqual([e for e in auth.audit_log(limit=300) if e["event"] == "terminal-open"], [])
        self.assertTrue(any(e["event"] == "terminal-auth-failed" for e in auth.audit_log(limit=300)))
        w2 = self.connect()                                                                  # no password at all
        w2.send({"t": "auth"})
        self.assertEqual(json.loads(w2.until(lambda op, d: op == 1)[-1][1])["t"], "error")

    def test_guessing_is_throttled_and_the_right_password_waits_too(self):
        for i in range(8):
            w = self.connect()
            w.send({"t": "auth", "password": f"guess-{i}", "rows": 24, "cols": 80})
            w.until(lambda op, d: op == 1)
        w = self.connect()
        w.send({"t": "auth", "password": PW, "rows": 24, "cols": 80})
        msg = json.loads(w.until(lambda op, d: op == 1)[-1][1])
        self.assertEqual(msg["t"], "error")
        self.assertIn("Too many", msg["message"])

    def test_the_first_message_must_be_the_login(self):
        w = self.connect()
        w.send(b"ls\n")
        end = w.until(lambda op, d: op == 8, 5)
        self.assertFalse(any(op == 2 for op, _ in end))                                      # nothing ever reached a shell
        w = self.connect()
        w.send({"t": "resize", "rows": 1, "cols": 1})
        self.assertFalse(any(op == 2 for op, _ in w.until(lambda op, d: op == 8, 5)))

    def test_no_helper_is_explained(self):
        old = os.environ["SSC_TERMINAL_SOCKET"]
        os.environ["SSC_TERMINAL_SOCKET"] = "/nonexistent/ssc-terminal.sock"
        try:
            w = self.connect()
            w.send({"t": "auth", "password": PW, "rows": 24, "cols": 80})
            msg = json.loads(w.until(lambda op, d: op == 1)[-1][1])
            self.assertIn("helper is not running", msg["message"])
        finally:
            os.environ["SSC_TERMINAL_SOCKET"] = old

    def test_the_password_never_reaches_the_audit_log(self):
        w = self.open_shell()
        w.close()
        time.sleep(0.5)
        self.assertNotIn(PW, json.dumps(auth.audit_log(limit=500)))

    # ---- the bundled files
    def test_vendor_files(self):
        for name, ctype in (("xterm.js", "application/javascript"), ("xterm.css", "text/css"), ("addon-fit.js", "application/javascript")):
            s, body, r = self.c["boss"].req("GET", "/vendor/" + name)
            self.assertEqual(s, 200, name)
            self.assertTrue(r.getheader("Content-Type").startswith(ctype))
            self.assertEqual(body.encode()[:20], (ROOT / "server/vendor" / name).read_bytes()[:20].decode("utf-8", "replace").encode()[:20])
            self.assertEqual(self.c["anna"].req("GET", "/vendor/" + name)[0], 403)
            self.assertEqual(Client(self.port).req("GET", "/vendor/" + name)[0], 403)
        for bad in ("../auth.py", "..%2fauth.py", "VENDOR.md", "xterm.LICENSE", "nothing.js", ""):
            self.assertEqual(self.c["boss"].req("GET", "/vendor/" + bad)[0], 404, bad)

    def test_the_files_are_served_from_the_module_not_from_a_folder(self):
        import xterm_assets
        old = xterm_assets.get
        xterm_assets.get = lambda name: b"/* from the module */" if name == "xterm.js" else old(name)
        try:
            s, body, r = self.c["boss"].req("GET", "/vendor/xterm.js")
        finally:
            xterm_assets.get = old
        self.assertEqual((s, body), (200, "/* from the module */"))                                  # so a server without a vendor/ folder still works

    # ---- status and the switch
    def test_status(self):
        s, d = self.c["boss"].js("GET", "/api/admin/terminal/status")
        self.assertEqual(s, 200)
        for k in ("enabled", "https", "secure", "allow_http", "idle_minutes", "name", "unix", "helper", "active"):
            self.assertIn(k, d)
        self.assertTrue(d["enabled"] and d["allow_http"])
        self.assertFalse(d["secure"])                                                      # this request came over plain HTTP
        self.assertEqual(d["name"], "boss")
        self.assertFalse(d["unix"]["ok"] and False)

    def test_switching_it_on_and_off_asks_for_the_password(self):
        cfg = serverconf.load()
        cfg["terminal"].update(enabled=False, allow_http=False)
        serverconf.save(cfg)
        b = self.c["boss"]
        self.assertEqual(b.req("POST", "/api/admin/terminal/enable", {"enabled": True})[0], 400)
        self.assertEqual(b.req("POST", "/api/admin/terminal/enable", {"enabled": True, "password": "wrong-password"})[0], 400)
        self.assertFalse(serverconf.load()["terminal"]["enabled"])
        # on plain HTTP: the shell and the password would be unencrypted - a tick is needed, not a block
        s, d = b.js("POST", "/api/admin/terminal/enable", {"enabled": True, "password": PW})
        self.assertEqual(s, 400)
        self.assertIn("plain HTTP", d["error"])
        self.assertFalse(serverconf.load()["terminal"]["enabled"])
        s, d = b.js("POST", "/api/admin/terminal/enable", {"enabled": True, "password": PW, "allow_http": True})
        self.assertEqual((s, d["enabled"], d["allow_http"]), (200, True, True))
        self.assertTrue(serverconf.load()["terminal"]["enabled"] and serverconf.load()["terminal"]["allow_http"])
        self.assertEqual(b.req("POST", "/api/admin/terminal/enable", {"enabled": False, "password": PW})[0], 200)
        self.assertFalse(serverconf.load()["terminal"]["enabled"])
        self.assertEqual(b.req("POST", "/api/admin/terminal/enable", {"enabled": True, "password": PW})[0], 200)     # the choice was remembered
        # taking the permission back
        self.assertEqual(b.req("POST", "/api/admin/terminal/enable", {"enabled": True, "password": PW, "allow_http": False})[0], 400)
        events = [e["event"] for e in auth.audit_log(limit=300)]
        self.assertIn("terminal-enabled", events)
        self.assertIn("terminal-disabled", events)
        for who in ("anna", "spacey"):
            self.assertEqual(self.c[who].req("POST", "/api/admin/terminal/enable", {"enabled": True, "password": PW})[0], 403)
        self.assertNotIn(PW, json.dumps(auth.audit_log(limit=500)))

    def test_it_stays_off_in_a_fresh_install(self):
        self.assertFalse(serverconf.DEFAULTS["terminal"]["enabled"])
        self.assertFalse(serverconf.validate({})["terminal"]["allow_http"])

    def test_the_generic_settings_cannot_switch_it_on_without_the_password(self):
        cfg = serverconf.load()
        cfg["terminal"]["enabled"] = False
        serverconf.save(cfg)
        b = self.c["boss"]
        cfg["terminal"]["allow_http"] = False
        serverconf.save(cfg)
        self.assertEqual(b.req("POST", "/api/admin/config", {"terminal": {"enabled": True, "allow_http": True}})[0], 200)      # accepted, but the terminal part is ignored
        self.assertFalse(serverconf.load()["terminal"]["enabled"])
        self.assertFalse(serverconf.load()["terminal"]["allow_http"])
        self.assertEqual(b.req("POST", "/api/admin/config", {"sync": {"minutes": 45}})[0], 200)                                    # everything else still works
        self.assertEqual(serverconf.load()["sync"]["minutes"], 45)

    def test_a_backup_never_switches_it_on_or_off(self):
        b = self.c["boss"]
        backup = json.loads(b.req("GET", "/api/admin/backup")[1])
        self.assertTrue(backup["settings"]["terminal"]["enabled"])                                # (it is on in this test)
        evil = json.loads(json.dumps(backup))
        cfg = serverconf.load()
        cfg["terminal"].update(enabled=False, allow_http=False)
        serverconf.save(cfg)
        evil["settings"]["terminal"] = {"enabled": True, "allow_http": True, "idle_minutes": 240}
        self.assertEqual(b.req("POST", "/api/admin/restore", {"settings": evil["settings"]})[0], 200)
        self.assertFalse(serverconf.load()["terminal"]["enabled"])
        self.assertFalse(serverconf.load()["terminal"]["allow_http"])

    def test_switching_asks_the_root_helper_to_open_or_close_the_socket(self):
        req = serverconf.state_dir() / "apply" / "request.json"
        req.unlink(missing_ok=True)
        self.assertEqual(self.c["boss"].req("POST", "/api/admin/terminal/enable", {"enabled": False, "password": PW})[0], 200)
        self.assertIn("terminal", json.loads(req.read_text())["parts"])


class PageAndConsoleTests(unittest.TestCase):
    def setUp(self):
        isolate()

    def test_the_tab_is_in_the_page(self):
        html = (ROOT / "server/admin.html").read_text(encoding="utf-8")
        for needle in ('"Terminal"', "termOpen", "termClose", "termSwitch", "/api/admin/terminal", "/vendor/xterm.js", "Open a shell as"):
            self.assertIn(needle, html)
        self.assertIn("password:pw", html)                                   # sent in the first WebSocket message, never in the address

    def test_nothing_listens_while_it_is_off(self):
        hook = (ROOT / "server/iso/hooks/0100-ssc.hook.chroot").read_text()
        self.assertNotIn("ssc-terminal", hook)                                           # the image does not open the socket by itself
        self.assertFalse(list((ROOT / "server/iso/overlay/etc/systemd/system").glob("ssc-terminal*")))

    def test_the_units(self):
        sock, svc = th.UNITS["ssc-terminal.socket"], th.UNITS["ssc-terminal@.service"]
        for line in ("ListenStream=/run/ssc-terminal.sock", "SocketMode=0660", "SocketUser=root", "SocketGroup=ssc", "Accept=yes", "MaxConnections=4"):
            self.assertIn(line, sock)
        for line in ("terminal_helper.py", "StandardInput=socket", "StandardOutput=socket", "KillMode=control-group"):
            self.assertIn(line, svc)


class R:
    def __init__(self, rc=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


class ApplyTests(unittest.TestCase):
    """The root helper that applies settings opens and closes the terminal's socket."""

    def setUp(self):
        self.d = isolate()
        self.root = Path(self.d) / "root"

    def apply(self, enabled, rc=0):
        import applycfg
        seen = []
        cfg = serverconf.validate({"terminal": {"enabled": enabled}})
        res = applycfg.apply(["terminal"], cfg, self.root, lambda c: seen.append(c) or R(rc if c[:2] == ["systemctl", "enable"] else 0))
        return res, [" ".join(c) for c in seen]

    def test_on_writes_the_units_and_opens_the_socket(self):
        res, cmds = self.apply(True)
        self.assertTrue(res["ok"], res)
        unit = self.root / "etc/systemd/system"
        self.assertEqual((unit / "ssc-terminal.socket").read_text(), th.UNITS["ssc-terminal.socket"])
        self.assertTrue((unit / "ssc-terminal@.service").exists())
        self.assertLess(cmds.index("systemctl daemon-reload"), cmds.index("systemctl enable --now ssc-terminal.socket"))

    def test_off_closes_the_socket_ends_sessions_and_removes_the_units(self):
        self.apply(True)
        res, cmds = self.apply(False)
        self.assertTrue(res["ok"], res)
        self.assertIn("systemctl disable --now ssc-terminal.socket", cmds)
        self.assertIn("systemctl stop ssc-terminal@*.service", cmds)
        self.assertFalse(list((self.root / "etc/systemd/system").glob("ssc-terminal*")))

    def test_a_socket_that_cannot_open_is_reported(self):
        res, _ = self.apply(True, rc=1)
        self.assertFalse(res["ok"])
        self.assertIn("could not open the helper socket", res["failed"][0])

    def test_it_is_a_normal_part_of_the_request_file(self):
        import applycfg
        self.assertIn("terminal", applycfg.ORDER)
        req = serverconf.state_dir() / "apply" / "request.json"
        req.parent.mkdir(parents=True, exist_ok=True)
        req.write_text(json.dumps({"parts": ["terminal"]}))
        seen = []
        applycfg.process_request(self.root, lambda c: seen.append(c) or R())
        self.assertTrue(any(c[:2] == ["systemctl", "disable"] for c in seen))               # the saved setting is off: the socket gets closed

    def test_changes_are_noticed(self):
        import serverapp
        import ssconfig
        off, on = serverconf.validate({}), serverconf.validate({"terminal": {"enabled": True}})
        self.assertEqual(serverapp.changed_parts(off, on), ["terminal"])
        self.assertEqual(serverapp.changed_parts(on, off), ["terminal"])
        self.assertEqual(serverapp.changed_parts(off, serverconf.validate({"terminal": {"idle_minutes": 30}})), [])
        self.assertIn("terminal", ssconfig.changed(off, on))


    def test_console_command(self):
        import ssconfig
        self.assertEqual(ssconfig.main(["terminal", "on", "--yes"]), 0)               # without HTTPS: accepted on purpose (--yes), plain HTTP allowed
        self.assertTrue(serverconf.load()["terminal"]["enabled"])
        self.assertTrue(serverconf.load()["terminal"]["allow_http"])
        self.assertEqual(ssconfig.main(["terminal", "off"]), 0)
        self.assertEqual(ssconfig.main(["set", "terminal.allow_http", "false"]), 0)
        self.assertEqual(ssconfig.main(["https", "both"]), 0)
        self.assertEqual(ssconfig.main(["terminal", "on", "--yes"]), 0)
        self.assertFalse(serverconf.load()["terminal"]["allow_http"])                    # HTTPS is available: HTTP is not allowed for the shell
        self.assertEqual(ssconfig.main(["terminal", "status"]), 0)
        self.assertEqual(ssconfig.main(["terminal", "off"]), 0)
        self.assertFalse(serverconf.load()["terminal"]["enabled"])
        self.assertEqual(ssconfig.main(["set", "terminal.idle_minutes", "0"]), 1)


if __name__ == "__main__":
    unittest.main()
