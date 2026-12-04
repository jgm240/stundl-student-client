"""The Admin Panel's file manager: a ticket system minted by a root helper, normal access as the administrator's own Linux user, elevated (root)
access only after the password again, guard rails, and a web layer that never shows a ticket to the browser."""
import os as _os, tempfile as _tf
_os.environ.setdefault("SSC_DATA_DIR", _tf.mkdtemp(prefix="ssc-test-"))      # before core is imported: the tests must never touch the real ~/.ssc
import hashlib
import json
import os
import select
import socket
import stat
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
    _SAVED.update(env={k: os.environ.get(k) for k in ("SSC_DATA_DIR", "SSC_VAULT", "SSC_PROFILE", "SSC_FILES_SOCKET", "SSC_ROOT")}, home=core.HOME, db=core.DB)


def tearDownModule():
    for k, v in _SAVED["env"].items():
        os.environ.pop(k, None)
        if v is not None:
            os.environ[k] = v
    core.HOME, core.DB = _SAVED["home"], _SAVED["db"]
    core.set_profile(None)


def isolate():
    d = tempfile.mkdtemp(prefix="ssc-files-")
    os.environ["SSC_DATA_DIR"], os.environ["SSC_VAULT"] = d, "file"
    os.environ.pop("SSC_PROFILE", None)
    os.environ.pop("SSC_ROOT", None)
    core.HOME, core.DB = Path(d), Path(d) / "data.db"
    core.set_profile(None)
    return d


import auth  # noqa: E402
import fm_helper as fm  # noqa: E402
import serverconf  # noqa: E402
import terminal_helper as th  # noqa: E402
import webfiles  # noqa: E402

PW = "longenough1"


def fake_lookup(name):
    return {"name": name, "uid": os.getuid(), "gid": os.getgid(), "home": str(Path.home()), "shell": "/bin/sh"}


# ------------------------------------------------------------------ tickets
class TicketTests(unittest.TestCase):
    KEY = b"k" * 48

    def test_valid_ticket(self):
        t = fm.mint(self.KEY, "boss", "sid-1", False, 600)
        d = fm.check_ticket(self.KEY, t, "sid-1")
        self.assertEqual((d["n"], d["e"]), ("boss", 0))
        self.assertEqual(fm.check_ticket(self.KEY, fm.mint(self.KEY, "boss", "sid-1", True, 60), "sid-1")["e"], 1)

    def test_every_kind_of_wrong_ticket(self):
        t = fm.mint(self.KEY, "boss", "sid-1", False, 600)
        payload, sig = t.split(".")
        forged = fm._b64(json.dumps({"n": "boss", "s": fm.sid_hash("sid-1"), "e": 1, "x": int(time.time() + 600), "b": int(time.time())}).encode()) + "." + sig
        for label, ticket, key, sid in (("tampered payload (made elevated)", forged, self.KEY, "sid-1"), ("another key", t, b"x" * 48, "sid-1"), ("another session", t, self.KEY, "sid-2"),
                                        ("empty", "", self.KEY, "sid-1"), ("no dot", payload, self.KEY, "sid-1"), ("garbage", "a.b", self.KEY, "sid-1"), (None, None, self.KEY, "sid-1"),
                                        ("not base64", "###.###", self.KEY, "sid-1")):
            with self.assertRaises(fm.FmError, msg=label) as e:
                fm.check_ticket(key, ticket, sid)
            self.assertIn(e.exception.code, ("ETICKET", "EEXPIRED"), label)

    def test_expiry(self):
        t = fm.mint(self.KEY, "boss", "s", False, 60, now=lambda: 1000.0)
        self.assertEqual(fm.check_ticket(self.KEY, t, "s", now=lambda: 1059.0)["n"], "boss")
        with self.assertRaises(fm.FmError) as e:
            fm.check_ticket(self.KEY, t, "s", now=lambda: 1061.0)
        self.assertEqual(e.exception.code, "EEXPIRED")

    def test_the_key_lives_in_a_root_only_folder_with_a_private_file(self):
        root = Path(tempfile.mkdtemp())
        k = fm.load_key(root)
        self.assertEqual(len(k), 48)
        p = Path(fm.key_path(root))
        self.assertEqual(oct(p.stat().st_mode & 0o777), "0o600")
        self.assertEqual(fm.load_key(root), k)                                           # made once, then reused
        with self.assertRaises(fm.FmError):
            fm.load_key(Path(tempfile.mkdtemp()), create=False)


# ------------------------------------------------------------------ paths and guard rails
class PathTests(unittest.TestCase):
    def test_paths(self):
        self.assertEqual(fm.clean_path("/a/b/../c//d/"), "/a/c/d")
        self.assertEqual(fm.clean_path("/"), "/")
        for bad in ("relative", "", None, "a/b", "/a\0b", "/" + "x" * 5000):
            with self.assertRaises(fm.FmError, msg=repr(bad)):
                fm.clean_path(bad)

    def test_names(self):
        self.assertEqual(fm.check_name("report 1.txt"), "report 1.txt")
        for bad in ("", ".", "..", "a/b", "a\0b", "x" * 300, None):
            with self.assertRaises(fm.FmError, msg=repr(bad)):
                fm.check_name(bad)

    def test_protected_places(self):
        for p in ("/", "/etc", "/usr", "/var", "/opt/ssc", "/var/lib/ssc", "/etc/ssc", "/home", "/root"):
            self.assertTrue(fm.is_protected(p), p)
        for p in ("/etc/hosts", "/home/boss", "/var/log/syslog", "/opt/ssc/core.py", "/tmp/x"):
            self.assertFalse(fm.is_protected(p), p)
        for p in ("/proc/sys/kernel/x", "/sys/power/state", "/dev/null", "/proc"):
            with self.assertRaises(fm.FmError):
                fm.check_writable_place(p)
        fm.check_writable_place("/etc/hosts")


# ------------------------------------------------------------------ the operations, on real files
class OpTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="fm-")).resolve()

    def p(self, *parts):
        return str(self.d.joinpath(*parts))

    def code(self, fn, *a, **k):
        with self.assertRaises(fm.FmError) as e:
            fn(*a, **k)
        return e.exception.code

    def test_list(self):
        (self.d / "b.txt").write_text("hello")
        (self.d / "A").mkdir()
        (self.d / "z").mkdir()
        os.symlink("b.txt", self.d / "link")
        r = fm.op_list(self.p())
        names = [e["name"] for e in r["entries"]]
        self.assertEqual(names, ["A", "z", "b.txt", "link"])                              # folders first, then by name
        by = {e["name"]: e for e in r["entries"]}
        self.assertEqual((by["b.txt"]["type"], by["b.txt"]["size"]), ("file", 5))
        self.assertEqual((by["A"]["type"], by["A"]["size"]), ("dir", None))
        self.assertEqual((by["link"]["type"], by["link"]["link"]), ("link", "b.txt"))
        self.assertEqual(r["parent"], str(self.d.parent))
        self.assertIsNone(fm.op_list("/")["parent"])
        self.assertEqual(self.code(fm.op_list, self.p("b.txt")), "ENOTDIR")
        self.assertEqual(self.code(fm.op_list, self.p("nope")), "ENOENT")

    def test_list_is_limited(self):
        old = fm.MAX_ENTRIES
        fm.MAX_ENTRIES = 5
        try:
            for i in range(9):
                (self.d / f"f{i}").write_text("x")
            r = fm.op_list(self.p())
        finally:
            fm.MAX_ENTRIES = old
        self.assertEqual((len(r["entries"]), r["truncated"]), (5, True))

    @unittest.skipIf(os.geteuid() == 0, "root can open anything")
    def test_a_folder_that_may_not_be_opened_says_so_for_the_page(self):
        (self.d / "locked").mkdir()
        os.chmod(self.d / "locked", 0)
        try:
            self.assertEqual(self.code(fm.op_list, self.p("locked")), "EACCES")             # the page answers this with "enter your password for root"
        finally:
            os.chmod(self.d / "locked", 0o755)

    def test_read(self):
        (self.d / "t.txt").write_text("héllo\nwörld\n")
        r = fm.op_read(self.p("t.txt"))
        self.assertEqual((r["text"], r["size"]), ("héllo\nwörld\n", 14))
        self.assertIsInstance(r["mtime"], str)                                              # too big for a JavaScript number
        (self.d / "bin").write_bytes(b"\x00\x01\x02binary")
        (self.d / "latin").write_bytes("caf\xe9".encode("latin-1"))
        (self.d / "big").write_bytes(b"x" * (fm.MAX_TEXT + 1))
        self.assertEqual(self.code(fm.op_read, self.p("bin")), "EBINARY")
        self.assertEqual(self.code(fm.op_read, self.p("latin")), "EBINARY")
        self.assertEqual(self.code(fm.op_read, self.p("big")), "ETOOBIG")
        self.assertEqual(self.code(fm.op_read, self.p()), "ENOTFILE")
        self.assertEqual(self.code(fm.op_read, self.p("missing")), "ENOENT")

    def test_write_is_atomic_keeps_the_mode_and_detects_conflicts(self):
        f = self.d / "conf"
        f.write_text("one")
        os.chmod(f, 0o640)
        m1 = str(f.stat().st_mtime_ns)
        n = fm._atomic_write(str(f), [b"two"], False, m1)
        self.assertEqual((f.read_text(), n), ("two", 3))
        self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o640)                              # the mode survives
        self.assertEqual([p.name for p in self.d.iterdir()], ["conf"])                        # no temp file left
        self.assertEqual(self.code(fm._atomic_write, str(f), [b"three"], False, m1), "ECONFLICT")   # somebody changed it since m1
        self.assertEqual(f.read_text(), "two")
        self.assertEqual(self.code(fm._atomic_write, str(f), [b"x"], False, None, False), "EEXIST")  # no overwrite
        self.assertEqual(self.code(fm._atomic_write, str(self.d), [b"x"], False), "EISDIR")
        fm._atomic_write(self.p("new.txt"), [b"fresh"], False)
        self.assertEqual((self.d / "new.txt").read_text(), "fresh")
        self.assertEqual(self.code(fm._wrap(fm._atomic_write), self.p("sub", "x"), [b"x"], False), "ENOENT")
        self.assertEqual(self.code(fm._atomic_write, "/proc/x", [b"x"], False), "EPROTECTED")
        self.assertEqual([p.name for p in self.d.iterdir() if p.name.startswith(".ssc-")], [])

    def test_a_failed_write_leaves_the_old_file_and_no_temp_file(self):
        f = self.d / "keep"
        f.write_text("original")

        def chunks():
            yield b"partial"
            raise fm.FmError("boom", "EIO")
        with self.assertRaises(fm.FmError):
            fm._atomic_write(str(f), chunks(), False)
        self.assertEqual(f.read_text(), "original")
        self.assertEqual(sorted(p.name for p in self.d.iterdir()), ["keep"])
        self.assertEqual(self.code(fm._atomic_write, str(f), [b"x" * 11], False, None, True, None, 10), "ETOOBIG")
        self.assertEqual(f.read_text(), "original")

    def test_mkdir(self):
        fm.op_mkdir(self.p("new"))
        self.assertTrue((self.d / "new").is_dir())
        self.assertEqual(self.code(fm.op_mkdir, self.p("new")), "EEXIST")
        self.assertEqual(self.code(fm.op_mkdir, self.p("a", "b")), "ENOENT")
        self.assertEqual(self.code(fm.op_mkdir, "/proc/x"), "EPROTECTED")

    def test_rename(self):
        (self.d / "a").write_text("x")
        fm.op_rename(self.p("a"), self.p("b"))
        self.assertTrue((self.d / "b").exists() and not (self.d / "a").exists())
        (self.d / "c").write_text("y")
        self.assertEqual(self.code(fm.op_rename, self.p("b"), self.p("c")), "EEXIST")          # never silently replaces
        self.assertEqual(self.code(fm.op_rename, "/etc", self.p("etc2")), "EPROTECTED")
        self.assertEqual(self.code(fm.op_rename, self.p("b"), "/var"), "EPROTECTED")
        (self.d / "dir").mkdir()
        self.assertEqual(self.code(fm.op_rename, self.p("dir"), self.p("dir", "inner")), "EPATH")  # not into itself
        self.assertEqual(self.code(fm.op_rename, self.p("b"), self.p("x", "y")), "ENOENT")
        self.assertEqual(self.code(fm.op_rename, self.p("b"), self.p("c", "y")), "ENOTDIR")         # 'c' is a file

    def test_copy(self):
        (self.d / "f").write_text("data")
        (self.d / "tree" / "sub").mkdir(parents=True)
        (self.d / "tree" / "sub" / "g").write_text("deep")
        os.symlink("/etc/hosts", self.d / "tree" / "lnk")
        fm.op_copy(self.p("f"), self.p("f2"))
        self.assertEqual((self.d / "f2").read_text(), "data")
        fm.op_copy(self.p("tree"), self.p("tree2"))
        self.assertEqual((self.d / "tree2" / "sub" / "g").read_text(), "deep")
        self.assertTrue((self.d / "tree2" / "lnk").is_symlink())                                  # a link stays a link: nothing outside gets copied
        self.assertEqual(self.code(fm.op_copy, self.p("f"), self.p("f2")), "EEXIST")
        self.assertEqual(self.code(fm.op_copy, self.p("tree"), self.p("tree", "again")), "EPATH")
        self.assertEqual(self.code(fm.op_copy, self.p("nope"), self.p("z")), "ENOTFILE")

    def test_delete(self):
        (self.d / "f").write_text("x")
        fm.op_delete(self.p("f"))
        self.assertFalse((self.d / "f").exists())
        (self.d / "empty").mkdir()
        fm.op_delete(self.p("empty"))
        (self.d / "full").mkdir()
        (self.d / "full" / "x").write_text("1")
        self.assertEqual(self.code(fm.op_delete, self.p("full")), "ENOTEMPTY")                   # a folder with things in it needs 'recursive'
        fm.op_delete(self.p("full"), recursive=True)
        self.assertFalse((self.d / "full").exists())
        self.assertEqual(self.code(fm.op_delete, self.p("gone")), "ENOENT")

    def test_delete_never_follows_a_link_out_of_the_folder(self):
        outside = Path(tempfile.mkdtemp(prefix="outside-"))
        (outside / "precious").write_text("keep me")
        (self.d / "folder").mkdir()
        os.symlink(outside, self.d / "folder" / "escape")
        fm.op_delete(self.p("folder"), recursive=True)
        self.assertEqual((outside / "precious").read_text(), "keep me")                           # only the link was removed
        os.symlink(outside, self.d / "toplink")
        fm.op_delete(self.p("toplink"), recursive=True)
        self.assertEqual((outside / "precious").read_text(), "keep me")

    def test_delete_refuses_the_system(self):
        for p in ("/", "/etc", "/usr", "/var", "/opt/ssc", "/var/lib/ssc", "/home", "/root", "/etc/ssc", "/etc//", "/etc/../etc", "/usr/./"):
            self.assertEqual(self.code(fm.op_delete, p, recursive=True, elevated=True), "EPROTECTED", p)

    def test_chmod(self):
        (self.d / "f").write_text("x")
        fm.op_chmod(self.p("f"), "600")
        self.assertEqual(stat.S_IMODE((self.d / "f").stat().st_mode), 0o600)
        fm.op_chmod(self.p("f"), 755)                                                             # digits are always octal, as typed
        for bad in ("999", "abc", "", "12345", "-1", "8"):
            self.assertEqual(self.code(fm.op_chmod, self.p("f"), bad), "EMODE", bad)
        self.assertEqual(self.code(fm.op_chmod, self.p("f"), "4755"), "EACCES")                    # setuid needs root access
        fm.op_chmod(self.p("f"), "1777", elevated=True)
        os.symlink("f", self.d / "ln")
        self.assertEqual(self.code(fm.op_chmod, self.p("ln"), "644"), "ELINK")
        self.assertEqual(self.code(fm.op_chmod, self.p("missing"), "644"), "ENOENT")

    def test_chown_needs_root_access_and_valid_names(self):
        (self.d / "f").write_text("x")
        me = fm._owner(os.getuid())
        self.assertEqual(self.code(fm.op_chown, self.p("f"), me), "EACCES")                        # not elevated
        for bad in ("root; rm -rf /", "../x", "A B", "-n", "x" * 40):
            self.assertEqual(self.code(fm.op_chown, self.p("f"), bad, "", elevated=True), "ENAME", bad)
        self.assertEqual(self.code(fm.op_chown, self.p("f"), "no-such-user-xyz", "", elevated=True), "ENAME")
        self.assertEqual(self.code(fm.op_chown, self.p("f"), "", "", elevated=True), "ENAME")
        fm.op_chown(self.p("f"), me, "", elevated=True)                                            # to yourself is always allowed

    def test_stat(self):
        (self.d / "f").write_text("12345")
        s = fm.op_stat(self.p("f"))
        self.assertEqual((s["name"], s["type"], s["size"]), ("f", "file", 5))
        self.assertEqual(self.code(fm.op_stat, self.p("nope")), "ENOENT")


# ------------------------------------------------------------------ the helper process
class Harness:
    """One request to the helper, with pipes standing in for the socket."""

    def __init__(self, cfg, key, drop=None, lookup=fake_lookup, now=time.time, root=None):
        self.a_r, self.a_w = os.pipe()
        self.b_r, self.b_w = os.pipe()
        self.reader = th.FrameReader(self.b_r)
        self.dropped = []
        self.result = []
        drop = drop or (lambda acc: self.dropped.append(acc["name"]))
        self.thread = threading.Thread(target=lambda: self.result.append(fm.serve(self.a_r, self.b_w, drop=drop, cfg=cfg, lookup=lookup, key=key, now=now, root=root)), daemon=True)
        self.thread.start()

    def send(self, kind, payload=b""):
        os.write(self.a_w, th.pack(kind, payload))

    def request(self, **req):
        self.send(fm.T_Q, json.dumps(dict({"ip": "10.0.0.9"}, **req)))

    def frames(self, until=None, timeout=10):
        out, end = [], time.time() + timeout
        while time.time() < end:
            ready, _, _ = select.select([self.b_r], [], [], 0.2)
            if ready:
                self.reader.fill()
            for kind, payload in self.reader.frames():
                out.append((kind, payload))
                if until and until(kind):
                    return out
            if self.reader.eof:
                break
        return out

    def answer(self):
        fr = self.frames(lambda k: k in (fm.T_R, fm.T_E))
        self.close()
        kind, payload = fr[-1]
        return kind, json.loads(payload)

    def close(self):
        try:
            os.close(self.a_w)
        except OSError:
            pass
        self.thread.join(10)
        for fd in (self.a_r, self.b_r, self.b_w):
            try:
                os.close(fd)
            except OSError:
                pass


class HelperTests(unittest.TestCase):
    KEY = b"h" * 48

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
        self.cfg = serverconf.validate({"files": {"enabled": True}})
        self.d = Path(tempfile.mkdtemp(prefix="fm-")).resolve()

    def call(self, op, ticket=None, sid="sid-1", cfg=None, lookup=fake_lookup, drop=None, data=None, **req):
        h = Harness(cfg or self.cfg, self.KEY, drop, lookup)
        h.request(op=op, ticket=ticket, sid=sid, **req)
        for chunk in data or []:
            h.send(fm.T_D, chunk)
        if data is not None:
            h.send(fm.T_Z)
        self.h = h
        return h.answer()

    def ticket(self, elevated=False, name="boss", sid="sid-1", ttl=600):
        return fm.mint(self.KEY, name, sid, elevated, ttl)

    def events(self, name, event):
        return auth.recent_events(name, event, 3600)

    # ---- logging in
    def test_the_file_manager_is_off_by_default(self):
        k, r = self.call("open", cfg=serverconf.validate({}), name="boss", password=PW)
        self.assertEqual((k, r["code"]), (fm.T_E, "EOFF"))
        k, r = self.call("list", ticket=self.ticket(), path=str(self.d), cfg=serverconf.validate({}))
        self.assertEqual(r["code"], "EOFF")

    def test_open_gives_a_ticket_and_elevate_a_short_one(self):
        k, r = self.call("open", name="boss", password=PW)
        self.assertEqual(k, fm.T_R)
        d = fm.check_ticket(self.KEY, r["ticket"], "sid-1")
        self.assertEqual((d["n"], d["e"]), ("boss", 0))
        self.assertEqual((r["user"], r["elevated"]), ("boss", False))
        self.assertAlmostEqual(r["expires"], time.time() + 15 * 60, delta=10)
        k, r = self.call("elevate", name="boss", password=PW)
        d = fm.check_ticket(self.KEY, r["ticket"], "sid-1")
        self.assertEqual(d["e"], 1)
        self.assertAlmostEqual(r["expires"], time.time() + 5 * 60, delta=10)                   # root access is short
        self.assertEqual((self.events("boss", "files-opened"), self.events("boss", "files-elevated")), (1, 1))

    def test_only_server_administrators_with_the_right_password(self):
        for name, pw in (("boss", "wrong-password"), ("anna", PW), ("spacey", PW), ("sleepy", PW), ("nobody", PW)):
            for op in ("open", "elevate"):
                auth.reset_throttle()                                                                  # (the address-wide throttle is tested elsewhere)
                k, r = self.call(op, name=name, password=pw)
                self.assertEqual((k, r["code"], r["error"]), (fm.T_E, "EPASSWORD", "Wrong password."), (name, op))            # the same answer for every reason
        self.assertEqual(self.events("boss", "files-opened"), 0)

    def test_five_wrong_passwords_lock_the_account(self):
        for i in range(5):
            self.call("open", name="boss", password=f"guess-{i}")
        k, r = self.call("open", name="boss", password=PW)
        self.assertEqual(r["code"], "ELOCKED")
        self.assertEqual(self.events("boss", "files-opened"), 0)

    def test_no_linux_account_no_ticket(self):
        def none(name):
            raise th.Refused("There is no Linux account called 'boss'")
        k, r = self.call("open", name="boss", password=PW, lookup=none)
        self.assertEqual(k, fm.T_E)
        self.assertIn("no Linux account", r["error"])

    # ---- tickets
    def test_requests_need_a_good_ticket(self):
        for label, ticket, sid in (("none", None, "sid-1"), ("garbage", "x.y", "sid-1"), ("other session", self.ticket(sid="sid-2"), "sid-1"),
                                   ("expired", fm.mint(self.KEY, "boss", "sid-1", False, 60, now=lambda: 1.0), "sid-1")):
            k, r = self.call("list", ticket=ticket, sid=sid, path=str(self.d))
            self.assertEqual(k, fm.T_E, label)
            self.assertIn(r["code"], ("ETICKET", "EEXPIRED"), label)

    def test_a_ticket_stops_working_when_the_account_changes(self):
        t = self.ticket()
        self.assertEqual(self.call("list", ticket=t, path=str(self.d))[0], fm.T_R)
        auth.set_disabled("boss", True) if False else None
        for name, change in (("sleepy", None),):
            pass
        con = auth.db()
        con.execute("update accounts set disabled=1 where name='boss'")
        con.commit()
        self.assertEqual(self.call("list", ticket=t, path=str(self.d))[1]["code"], "ETICKET")
        con.execute("update accounts set disabled=0, space='alpha' where name='boss'")
        con.commit()
        self.assertEqual(self.call("list", ticket=t, path=str(self.d))[1]["code"], "ETICKET")                   # moved into a space: no longer a server administrator
        con.execute("update accounts set role='user', space='' where name='boss'")
        con.commit()
        self.assertEqual(self.call("list", ticket=t, path=str(self.d))[1]["code"], "ETICKET")
        con.execute("delete from accounts where name='boss'")
        con.commit()
        self.assertEqual(self.call("list", ticket=self.ticket(), path=str(self.d))[1]["code"], "ETICKET")

    def test_refresh_slides_the_normal_ticket_but_never_the_root_one(self):
        k, r = self.call("refresh", ticket=self.ticket())
        self.assertEqual(k, fm.T_R)
        self.assertEqual(fm.check_ticket(self.KEY, r["ticket"], "sid-1")["e"], 0)
        k, r = self.call("refresh", ticket=self.ticket(elevated=True))
        self.assertEqual(r["code"], "EEXPIRED")                                                      # root access has to be asked for again
        old = fm.mint(self.KEY, "boss", "sid-1", False, 600, born=time.time() - fm.SESSION_CAP - 10)
        self.assertEqual(self.call("refresh", ticket=old)[1]["code"], "EEXPIRED")                     # and a session has an end

    # ---- who runs the operation
    def test_normal_requests_give_up_root_first_and_elevated_ones_do_not(self):
        self.call("list", ticket=self.ticket(), path=str(self.d))
        self.assertEqual(self.h.dropped, ["boss"])
        self.call("list", ticket=self.ticket(elevated=True), path=str(self.d))
        self.assertEqual(self.h.dropped, [])

    def test_when_giving_up_root_fails_nothing_is_done(self):
        def broken(acc):
            raise fm.FmError("Could not switch to the administrator's Linux user.", "EDROP")
        k, r = self.call("mkdir", ticket=self.ticket(), drop=broken, path=str(self.d / "should-not-exist"))
        self.assertEqual((k, r["code"]), (fm.T_E, "EDROP"))
        self.assertFalse((self.d / "should-not-exist").exists())
        k, r = self.call("delete", ticket=self.ticket(), drop=broken, path=str(self.d))
        self.assertTrue(self.d.exists())

    # ---- operations through the protocol
    def test_list_read_and_friends(self):
        (self.d / "a.txt").write_text("hi")
        k, r = self.call("list", ticket=self.ticket(), path=str(self.d))
        self.assertEqual([e["name"] for e in r["entries"]], ["a.txt"])
        k, r = self.call("read", ticket=self.ticket(), path=str(self.d / "a.txt"))
        self.assertEqual(r["text"], "hi")
        k, r = self.call("mkdir", ticket=self.ticket(), path=str(self.d / "n"))
        self.assertEqual(k, fm.T_R)
        k, r = self.call("rename", ticket=self.ticket(), src=str(self.d / "n"), dst=str(self.d / "m"))
        self.assertTrue((self.d / "m").is_dir())
        k, r = self.call("nonsense", ticket=self.ticket())
        self.assertEqual((k, r["code"]), (fm.T_E, "EPROTO"))
        k, r = self.call("list", ticket=self.ticket(), path="relative/path")
        self.assertEqual(r["code"], "EPATH")

    def test_upload_write_and_download(self):
        k, r = self.call("upload", ticket=self.ticket(), dir=str(self.d), name="up.bin", size=11, data=[b"hello ", b"world"])
        self.assertEqual((k, r["size"]), (fm.T_R, 11))
        self.assertEqual((self.d / "up.bin").read_bytes(), b"hello world")
        k, r = self.call("upload", ticket=self.ticket(), dir=str(self.d), name="up.bin", size=3, data=[b"new"])
        self.assertEqual(r["code"], "EEXIST")                                                         # no overwrite unless asked
        k, r = self.call("upload", ticket=self.ticket(), dir=str(self.d), name="up.bin", size=3, overwrite=True, data=[b"new"])
        self.assertEqual((self.d / "up.bin").read_bytes(), b"new")
        for bad in ("../escape", "a/b", "", ".."):
            k, r = self.call("upload", ticket=self.ticket(), dir=str(self.d), name=bad, size=1, data=[b"x"])
            self.assertEqual((k, r["code"]), (fm.T_E, "ENAME"), bad)
        self.assertFalse((self.d.parent / "escape").exists())
        k, r = self.call("upload", ticket=self.ticket(), dir=str(self.d), name="short", size=10, data=[b"abc"])
        self.assertEqual(r["code"], "EIO")                                                            # cut short: nothing is kept
        self.assertFalse((self.d / "short").exists())
        k, r = self.call("upload", ticket=self.ticket(), dir=str(self.d), name="big", size=fm.MAX_UPLOAD + 1, data=[])
        self.assertEqual(r["code"], "ETOOBIG")
        self.assertEqual(self.call("upload", ticket=self.ticket(), dir=str(self.d), name="neg", size=-1, data=[])[1]["code"], "ETOOBIG")
        self.assertEqual(self.call("upload", ticket=self.ticket(), dir=str(self.d), name="str", size="3", data=[b"abc"])[1]["code"], "ETOOBIG")
        k, r = self.call("write", ticket=self.ticket(), path=str(self.d / "t.txt"), size=4, data=["abcd".encode()])
        self.assertEqual((self.d / "t.txt").read_text(), "abcd")
        k, r = self.call("write", ticket=self.ticket(), path=str(self.d / "b"), size=3, data=[b"\0ab"])
        self.assertEqual(r["code"], "EBINARY")
        k, r = self.call("write", ticket=self.ticket(), path=str(self.d / "t.txt"), size=1, expect_mtime="1", data=[b"x"])
        self.assertEqual(r["code"], "ECONFLICT")

    def test_download_streams_header_data_and_end(self):
        data = os.urandom(150_000)
        (self.d / "d.bin").write_bytes(data)
        h = Harness(self.cfg, self.KEY)
        h.request(op="download", ticket=self.ticket(), sid="sid-1", path=str(self.d / "d.bin"))
        fr = h.frames(lambda k: k in (fm.T_Z, fm.T_E))
        h.close()
        self.assertEqual(fr[0][0], fm.T_H)
        self.assertEqual(json.loads(fr[0][1])["size"], 150_000)
        self.assertEqual(b"".join(p for k, p in fr if k == fm.T_D), data)
        self.assertEqual(fr[-1][0], fm.T_Z)
        k, r = self.call("download", ticket=self.ticket(), path=str(self.d))
        self.assertEqual((k, r["code"]), (fm.T_E, "ENOTFILE"))

    # ---- the audit log
    def test_changes_are_logged_with_what_and_who_but_never_contents(self):
        (self.d / "f").write_text("SECRET CONTENT")
        self.call("list", ticket=self.ticket(), path=str(self.d))
        self.call("read", ticket=self.ticket(), path=str(self.d / "f"))
        self.assertEqual(auth.recent_events("boss", "files-list", 3600) + auth.recent_events("boss", "files-read", 3600), 0)       # looking is not logged
        self.call("write", ticket=self.ticket(), path=str(self.d / "f"), size=3, data=[b"new"])
        self.call("rename", ticket=self.ticket(), src=str(self.d / "f"), dst=str(self.d / "g"))
        self.call("chmod", ticket=self.ticket(), path=str(self.d / "g"), mode="600")
        self.call("delete", ticket=self.ticket(), path=str(self.d / "g"))
        log = auth.audit_log(limit=100)
        by = {e["event"]: e["detail"] for e in log}
        self.assertIn(str(self.d / "f"), by["files-write"])
        self.assertIn("-> " + str(self.d / "g"), by["files-rename"])
        self.assertIn("mode 600", by["files-chmod"])
        self.assertIn(str(self.d / "g"), by["files-delete"])
        self.assertEqual({e["ip"] for e in log if e["event"].startswith("files-")}, {"10.0.0.9"})
        self.assertNotIn("SECRET CONTENT", json.dumps(log))
        self.assertNotIn(PW, json.dumps(log))

    def test_root_access_is_marked_and_even_reading_is_logged(self):
        (self.d / "f").write_text("x")
        self.call("read", ticket=self.ticket(elevated=True), path=str(self.d / "f"))
        self.call("delete", ticket=self.ticket(elevated=True), path=str(self.d / "f"))
        by = {e["event"]: e["detail"] for e in auth.audit_log(limit=50)}
        self.assertTrue(by["files-read"].startswith("[ROOT] "))
        self.assertTrue(by["files-delete"].startswith("[ROOT] "))

    def test_refused_changes_are_logged_too(self):
        self.call("delete", ticket=self.ticket(), path="/etc")
        self.assertEqual(self.events("boss", "files-delete"), 1)                                      # the attempt is on record
        self.assertTrue((Path("/etc")).exists())


# ------------------------------------------------------------------ through the web service
class Client:
    def __init__(self, port):
        self.port, self.cookie = port, None

    def req(self, method, path, body=None, headers=None, raw=None):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        h = {} if raw is not None else {"Content-Type": "application/json"}
        if self.cookie:
            h["Cookie"] = self.cookie
        h.update(headers or {})
        c.request(method, path, raw if raw is not None else (json.dumps(body) if body is not None else None), h)
        r = c.getresponse()
        data = r.read()
        sc = r.getheader("Set-Cookie")
        if sc and "ssc_sess=" in sc and "ssc_sess=;" not in sc:
            self.cookie = sc.split(";")[0]
        return r.status, data, r

    def js(self, method, path, body=None, **kw):
        s, b, _ = self.req(method, path, body, **kw)
        try:
            return s, json.loads(b)
        except ValueError:
            return s, b

    def login(self, n, p):
        return self.req("POST", "/api/login", {"name": n, "password": p})[0]


class WebTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = isolate()
        auth.reset_throttle()
        import serverapp
        cls.sa = serverapp
        con = auth.db()
        auth.create("boss", PW, "admin", con)
        auth.create("anna", PW, "user", con)
        core.space_add("alpha", "A")
        auth.create("spacey", PW, "admin", con, space="alpha")
        cls.sock_path = str(Path(cls.dir) / "files.sock")
        os.environ["SSC_FILES_SOCKET"] = cls.sock_path
        cls.key_root = Path(tempfile.mkdtemp())
        cls.stop = threading.Event()
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(cls.sock_path)
        srv.listen(8)
        srv.settimeout(0.3)
        cls.hsrv = srv

        def loop():
            while not cls.stop.is_set():
                try:
                    c, _ = srv.accept()
                except OSError:
                    continue
                threading.Thread(target=lambda c=c: (fm.serve(c.fileno(), c.fileno(), drop=lambda acc: None, lookup=fake_lookup, root=cls.key_root), c.close()), daemon=True).start()
        threading.Thread(target=loop, daemon=True).start()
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
        webfiles.SESSIONS.clear()
        con = auth.db()
        con.execute("delete from audit")
        con.commit()
        cfg = serverconf.load()
        cfg["files"].update(enabled=True, allow_http=True, idle_minutes=15, elevate_minutes=5)
        serverconf.save(cfg)
        self.c = {n: Client(self.port) for n in ("boss", "anna", "spacey")}
        for n, c in self.c.items():
            self.assertEqual(c.login(n, PW), 200, n)
        self.work = Path(tempfile.mkdtemp(prefix="fmweb-")).resolve()
        self.req = serverconf.state_dir() / "apply" / "request.json"
        self.req.unlink(missing_ok=True)

    def open(self, who="boss"):
        s, d = self.c[who].js("POST", "/api/admin/files/open", {"password": PW})
        self.assertEqual(s, 200, d)
        return d

    # ---- who and when
    def test_server_administrators_only(self):
        for who in ("anna", "spacey"):
            for method, path, body in (("GET", "/api/admin/files/status", None), ("POST", "/api/admin/files/open", {"password": PW}), ("POST", "/api/admin/files/list", {"path": "/"}),
                                       ("POST", "/api/admin/files/enable", {"enabled": True, "password": PW}), ("GET", "/api/admin/files/download?path=/etc/hosts", None)):
                self.assertEqual(self.c[who].req(method, path, body)[0], 403, (who, path))
        anon = Client(self.port)
        self.assertEqual(anon.req("GET", "/api/admin/files/status")[0], 403)
        self.assertEqual(anon.req("POST", "/api/admin/files/upload?dir=/tmp&name=x", headers={"X-SSC-File": "1"}, raw=b"x")[0], 403)

    def test_off_by_default_and_plain_http_only_on_purpose(self):
        cfg = serverconf.load()
        cfg["files"].update(enabled=False)
        serverconf.save(cfg)
        s, d = self.c["boss"].js("POST", "/api/admin/files/open", {"password": PW})
        self.assertEqual((s, d["code"]), (400, "EOFF"))
        cfg["files"].update(enabled=True, allow_http=False)
        serverconf.save(cfg)
        s, d = self.c["boss"].js("POST", "/api/admin/files/open", {"password": PW})
        self.assertEqual((s, d["code"]), (400, "EHTTP"))                                              # these tests are on plain HTTP
        self.assertEqual(self.c["boss"].req("GET", "/api/admin/files/download?path=/etc/hosts")[0], 400)

    def test_opening_needs_the_password(self):
        for pw in ("", "wrong-password", None):
            s, d = self.c["boss"].js("POST", "/api/admin/files/open", {"password": pw})
            self.assertEqual(s, 400, pw)
        s, d = self.c["boss"].js("GET", "/api/admin/files/status")
        self.assertFalse(d["open"])
        s, d = self.c["boss"].js("POST", "/api/admin/files/list", {"path": str(self.work)})
        self.assertEqual((s, d["code"]), (400, "EEXPIRED"))                                            # nothing works without opening it first
        d = self.open()
        self.assertEqual(d["user"], "boss")
        s, d = self.c["boss"].js("GET", "/api/admin/files/status")
        self.assertEqual((d["open"], d["elevated"], d["name"]), (True, False, "boss"))

    def test_a_ticket_never_reaches_the_browser(self):
        seen = [self.open()]
        s, d = self.c["boss"].js("POST", "/api/admin/files/elevate", {"password": PW})
        seen.append(d)
        seen.append(self.c["boss"].js("GET", "/api/admin/files/status")[1])
        (self.work / "f").write_text("x")
        seen.append(self.c["boss"].js("POST", "/api/admin/files/list", {"path": str(self.work)})[1])
        raw = json.dumps(seen)
        self.assertNotIn("ticket", raw)
        self.assertNotIn(".", "".join(v for v in re_findall_tokens(raw)))                            # nothing that looks like payload.signature
        for sess in webfiles.SESSIONS.values():
            self.assertNotIn(sess["ticket"], raw)

    def test_another_browser_session_cannot_use_my_access(self):
        self.open()
        other = Client(self.port)
        other.login("boss", PW)                                                                       # the same administrator, signed in elsewhere
        s, d = other.js("POST", "/api/admin/files/list", {"path": str(self.work)})
        self.assertEqual((s, d["code"]), (400, "EEXPIRED"))
        self.assertFalse(other.js("GET", "/api/admin/files/status")[1]["open"])

    def test_signing_out_closes_it(self):
        self.open()
        self.c["boss"].req("POST", "/api/logout", {})
        self.assertEqual(webfiles.SESSIONS, {})

    # ---- working with files
    def test_browse_edit_and_change(self):
        self.open()
        b = self.c["boss"]
        (self.work / "notes.txt").write_text("one\n")
        s, d = b.js("POST", "/api/admin/files/list", {"path": str(self.work)})
        self.assertEqual([e["name"] for e in d["entries"]], ["notes.txt"])
        s, d = b.js("POST", "/api/admin/files/read", {"path": str(self.work / "notes.txt")})
        self.assertEqual(d["text"], "one\n")
        mt = d["mtime"]
        s, d = b.js("POST", "/api/admin/files/write", {"path": str(self.work / "notes.txt"), "text": "two\nüber\n", "expect_mtime": mt})
        self.assertEqual(s, 200, d)
        self.assertEqual((self.work / "notes.txt").read_text(), "two\nüber\n")
        s, d = b.js("POST", "/api/admin/files/write", {"path": str(self.work / "notes.txt"), "text": "late", "expect_mtime": mt})
        self.assertEqual((s, d["code"]), (400, "ECONFLICT"))                                          # somebody (here: the first save) changed it
        for op, body in (("mkdir", {"path": str(self.work / "d")}), ("copy", {"src": str(self.work / "notes.txt"), "dst": str(self.work / "d" / "copy.txt")}),
                         ("rename", {"src": str(self.work / "d" / "copy.txt"), "dst": str(self.work / "d" / "moved.txt")}), ("chmod", {"path": str(self.work / "d" / "moved.txt"), "mode": "600"})):
            self.assertEqual(b.req("POST", "/api/admin/files/" + op, body)[0], 200, op)
        self.assertEqual(stat.S_IMODE((self.work / "d" / "moved.txt").stat().st_mode), 0o600)
        self.assertEqual(b.req("POST", "/api/admin/files/delete", {"path": str(self.work / "d")})[0], 400)          # not empty: needs 'recursive'
        self.assertEqual(b.req("POST", "/api/admin/files/delete", {"path": str(self.work / "d"), "recursive": True})[0], 200)
        self.assertFalse((self.work / "d").exists())
        events = [e["event"] for e in auth.audit_log(limit=200)]
        for ev in ("files-opened", "files-write", "files-mkdir", "files-copy", "files-rename", "files-chmod", "files-delete"):
            self.assertIn(ev, events)

    def test_the_guard_rails_hold_through_the_web_too(self):
        self.open()
        self.c["boss"].js("POST", "/api/admin/files/elevate", {"password": PW})
        for path in ("/", "/etc", "/usr", "/opt/ssc", "/var/lib/ssc"):
            s, d = self.c["boss"].js("POST", "/api/admin/files/delete", {"path": path, "recursive": True, "elevated": True})
            self.assertEqual((s, d["code"]), (400, "EPROTECTED"), path)

    def test_a_text_that_is_not_text_is_refused(self):
        self.open()
        s, d = self.c["boss"].js("POST", "/api/admin/files/write", {"path": str(self.work / "x"), "text": 5})
        self.assertEqual(s, 400)
        s, d = self.c["boss"].js("POST", "/api/admin/files/write", {"path": str(self.work / "x"), "text": "a\u0000b"})
        self.assertEqual((s, d["code"]), (400, "EBINARY"))
        self.assertFalse((self.work / "x").exists())

    # ---- root access
    def test_root_access_needs_the_password_again_and_the_page_is_told_when_it_is_needed(self):
        self.open()
        b = self.c["boss"]
        s, d = b.js("POST", "/api/admin/files/list", {"path": str(self.work), "elevated": True})
        self.assertEqual((s, d["code"]), (400, "ENEEDROOT"))                                           # asking for root without having it
        s, d = b.js("POST", "/api/admin/files/elevate", {"password": "wrong-password"})
        self.assertEqual(s, 400)
        self.assertFalse(b.js("GET", "/api/admin/files/status")[1]["elevated"])
        s, d = b.js("POST", "/api/admin/files/elevate", {"password": PW})
        self.assertEqual(s, 200, d)
        self.assertAlmostEqual(d["elevated_until"], time.time() + 300, delta=15)
        st = b.js("GET", "/api/admin/files/status")[1]
        self.assertTrue(st["elevated"])
        self.assertEqual(b.req("POST", "/api/admin/files/list", {"path": str(self.work), "elevated": True})[0], 200)
        s, d = b.js("POST", "/api/admin/files/drop", {})
        self.assertFalse(d["elevated"])
        self.assertEqual(b.js("POST", "/api/admin/files/list", {"path": str(self.work), "elevated": True})[1]["code"], "ENEEDROOT")

    def test_elevating_without_opening_first_is_refused(self):
        s, d = self.c["boss"].js("POST", "/api/admin/files/elevate", {"password": PW})
        self.assertEqual((s, d["code"]), (400, "ETICKET"))

    def test_root_logins_are_throttled_and_the_password_is_never_logged(self):
        self.open()
        for i in range(8):
            self.c["boss"].req("POST", "/api/admin/files/elevate", {"password": f"guess-{i}"})
        s, d = self.c["boss"].js("POST", "/api/admin/files/elevate", {"password": PW})
        self.assertEqual(s, 400)                                                                       # even the right one waits
        self.assertIn("Too many", d["error"])
        self.assertNotIn(PW, json.dumps(auth.audit_log(limit=500)))

    # ---- download and upload
    def test_download(self):
        data = os.urandom(200_000)
        (self.work / "blob.bin").write_bytes(data)
        self.open()
        s, body, r = self.c["boss"].req("GET", "/api/admin/files/download?path=" + str(self.work / "blob.bin"))
        self.assertEqual((s, body), (200, data))
        self.assertEqual(r.getheader("Content-Type"), "application/octet-stream")                      # never shown in the browser: no stored XSS from a file
        self.assertEqual(r.getheader("X-Content-Type-Options"), "nosniff")
        self.assertIn('attachment; filename="blob.bin"', r.getheader("Content-Disposition"))
        (self.work / 'we"ird\r\nname.txt').write_text("x")
        s, body, r = self.c["boss"].req("GET", "/api/admin/files/download?path=" + str(self.work / 'we"ird\r\nname.txt').replace("\r\n", "%0D%0A").replace('"', "%22"))
        self.assertEqual(s, 200)
        self.assertNotIn("\r\n", r.getheader("Content-Disposition"))
        self.assertEqual(self.c["boss"].req("GET", "/api/admin/files/download?path=" + str(self.work))[0], 400)       # a folder
        self.assertEqual(self.c["boss"].req("GET", "/api/admin/files/download?path=/nope/x")[0], 400)

    def test_upload(self):
        self.open()
        b = self.c["boss"]
        data = os.urandom(150_000)
        url = f"/api/admin/files/upload?dir={self.work}&name=up.bin"
        s, d = b.js("POST", url, headers={"X-SSC-File": "1"}, raw=data)
        self.assertEqual((s, d["size"]), (200, 150_000))
        self.assertEqual((self.work / "up.bin").read_bytes(), data)
        s, d = b.js("POST", url, headers={"X-SSC-File": "1"}, raw=b"again")
        self.assertEqual((s, d["code"]), (400, "EEXIST"))
        self.assertEqual(b.req("POST", url + "&overwrite=1", headers={"X-SSC-File": "1"}, raw=b"again")[0], 200)
        self.assertEqual((self.work / "up.bin").read_bytes(), b"again")
        self.assertEqual(b.req("POST", url, raw=b"x")[0], 400)                                         # without the header a page of another site could send it
        for name in ("../up2", "a%2Fb", ".."):
            s, d = b.js("POST", f"/api/admin/files/upload?dir={self.work}&name={name}", headers={"X-SSC-File": "1"}, raw=b"x")
            self.assertEqual(s, 400, name)
        self.assertEqual([p.name for p in self.work.iterdir()], ["up.bin"])
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("POST", url + "2", b"x", {"X-SSC-File": "1", "Cookie": b.cookie, "Content-Length": str(fm.MAX_UPLOAD + 1)})
        self.assertEqual(c.getresponse().status, 400)                                                  # refused from the header: the data is never read

    # ---- switching it on
    def test_switching_it_on_asks_for_the_password_and_for_consent_on_plain_http(self):
        cfg = serverconf.load()
        cfg["files"].update(enabled=False, allow_http=False)
        serverconf.save(cfg)
        b = self.c["boss"]
        self.assertEqual(b.req("POST", "/api/admin/files/enable", {"enabled": True})[0], 400)
        self.assertEqual(b.req("POST", "/api/admin/files/enable", {"enabled": True, "password": "wrong-password"})[0], 400)
        s, d = b.js("POST", "/api/admin/files/enable", {"enabled": True, "password": PW})
        self.assertEqual(s, 400)
        self.assertIn("plain HTTP", d["error"])
        self.assertFalse(serverconf.load()["files"]["enabled"])
        s, d = b.js("POST", "/api/admin/files/enable", {"enabled": True, "password": PW, "allow_http": True})
        self.assertEqual((s, d["enabled"]), (200, True))
        self.assertIn("files", json.loads(self.req.read_text())["parts"])                              # the root helper opens the socket
        self.assertEqual(b.req("POST", "/api/admin/files/enable", {"enabled": False, "password": PW})[0], 200)
        self.assertFalse(serverconf.load()["files"]["enabled"])

    def test_the_generic_settings_and_backups_cannot_switch_it_on(self):
        cfg = serverconf.load()
        cfg["files"].update(enabled=False, allow_http=False)
        serverconf.save(cfg)
        b = self.c["boss"]
        self.assertEqual(b.req("POST", "/api/admin/config", {"files": {"enabled": True, "allow_http": True}})[0], 200)
        self.assertFalse(serverconf.load()["files"]["enabled"])
        backup = json.loads(b.req("GET", "/api/admin/backup")[1])
        backup["settings"]["files"] = {"enabled": True, "allow_http": True, "idle_minutes": 240, "elevate_minutes": 30}
        self.assertEqual(b.req("POST", "/api/admin/restore", {"settings": backup["settings"]})[0], 200)
        self.assertFalse(serverconf.load()["files"]["enabled"])
        self.assertEqual(serverconf.load()["files"]["elevate_minutes"], 5)

    def test_no_helper_is_explained(self):
        old = os.environ["SSC_FILES_SOCKET"]
        os.environ["SSC_FILES_SOCKET"] = "/nonexistent/ssc-files.sock"
        try:
            s, d = self.c["boss"].js("POST", "/api/admin/files/open", {"password": PW})
            self.assertEqual((s, d["code"]), (503, "EHELPER"))
            self.assertIn("helper is not running", d["error"])
        finally:
            os.environ["SSC_FILES_SOCKET"] = old


def re_findall_tokens(raw):
    import re
    return re.findall(r"[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}", raw)


# ------------------------------------------------------------------ settings, apply, console, page
class SettingsTests(unittest.TestCase):
    def test_settings(self):
        self.assertEqual(serverconf.validate({})["files"], {"enabled": False, "allow_http": False, "idle_minutes": 15, "elevate_minutes": 5})
        for bad in ({"idle_minutes": 0}, {"idle_minutes": 241}, {"elevate_minutes": 0}, {"elevate_minutes": 31}, {"idle_minutes": "x"}, {"elevate_minutes": None}):
            with self.assertRaises(ValueError, msg=bad):
                serverconf.validate({"files": bad})
        self.assertEqual(serverconf.validate({"files": {"enabled": "yes", "elevate_minutes": "10"}})["files"]["elevate_minutes"], 10)

    def test_changes_are_noticed(self):
        import serverapp
        import ssconfig
        off, on = serverconf.validate({}), serverconf.validate({"files": {"enabled": True}})
        self.assertEqual(serverapp.changed_parts(off, on), ["files"])
        self.assertEqual(serverapp.changed_parts(on, off), ["files"])
        self.assertEqual(serverapp.changed_parts(off, serverconf.validate({"files": {"idle_minutes": 30}})), [])
        self.assertIn("files", ssconfig.changed(off, on))


class R:
    def __init__(self, rc=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


class ApplyTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(isolate())
        self.root = self.d / "root"

    def apply(self, enabled, rc=0):
        import applycfg
        seen = []
        res = applycfg.apply(["files"], serverconf.validate({"files": {"enabled": enabled}}), self.root, lambda c: seen.append(c) or R(rc if c[:2] == ["systemctl", "enable"] else 0))
        return res, [" ".join(c) for c in seen]

    def test_on_writes_units_makes_the_key_and_opens_the_socket(self):
        res, cmds = self.apply(True)
        self.assertTrue(res["ok"], res)
        unit = self.root / "etc/systemd/system"
        self.assertEqual((unit / "ssc-files.socket").read_text(), fm.UNITS["ssc-files.socket"])
        self.assertTrue((unit / "ssc-files@.service").exists())
        key = self.root / "etc/ssc/files.key"
        self.assertEqual(oct(key.stat().st_mode & 0o777), "0o600")
        self.assertLess(cmds.index("systemctl daemon-reload"), cmds.index("systemctl enable --now ssc-files.socket"))

    def test_off_closes_it(self):
        self.apply(True)
        res, cmds = self.apply(False)
        self.assertTrue(res["ok"], res)
        self.assertIn("systemctl disable --now ssc-files.socket", cmds)
        self.assertIn("systemctl stop ssc-files@*.service", cmds)
        self.assertFalse(list((self.root / "etc/systemd/system").glob("ssc-files*")))

    def test_a_socket_that_cannot_open_is_reported(self):
        res, _ = self.apply(True, rc=1)
        self.assertFalse(res["ok"])
        self.assertIn("could not open the helper socket", res["failed"][0])

    def test_the_units(self):
        sock, svc = fm.UNITS["ssc-files.socket"], fm.UNITS["ssc-files@.service"]
        for line in ("ListenStream=/run/ssc-files.sock", "SocketMode=0660", "SocketUser=root", "SocketGroup=ssc", "Accept=yes"):
            self.assertIn(line, sock)
        for line in ("fm_helper.py", "StandardInput=socket", "KillMode=control-group"):
            self.assertIn(line, svc)
        import applycfg
        self.assertIn("files", applycfg.ORDER)


class ConsoleAndPageTests(unittest.TestCase):
    def setUp(self):
        isolate()

    def test_console(self):
        import ssconfig
        self.assertEqual(ssconfig.main(["files", "on", "--yes"]), 0)
        f = serverconf.load()["files"]
        self.assertEqual((f["enabled"], f["allow_http"]), (True, True))                              # no HTTPS: accepted on purpose (--yes)
        self.assertEqual(ssconfig.main(["files", "status"]), 0)
        self.assertEqual(ssconfig.main(["files", "off"]), 0)
        self.assertFalse(serverconf.load()["files"]["enabled"])
        self.assertEqual(ssconfig.main(["set", "files.elevate_minutes", "99"]), 1)

    def test_nothing_listens_while_it_is_off(self):
        self.assertNotIn("ssc-files", (ROOT / "server/iso/hooks/0100-ssc.hook.chroot").read_text())
        self.assertFalse(list((ROOT / "server/iso/overlay/etc/systemd/system").glob("ssc-files*")))

    def test_the_page(self):
        html = (ROOT / "server/admin.html").read_text(encoding="utf-8")
        for needle in ('"Files"', "fmOpen", "fmRoot", "fmGuard", "askPassword", "/api/admin/files/", "EACCES", "X-SSC-File", "Use root access", "Drop root", "fmUploadFiles"):
            self.assertIn(needle, html)
        self.assertIn("type=\"password\"", html)

    def test_the_new_files_ship_with_the_updater(self):
        import updater
        for f in ("server/fm_helper.py", "server/webfiles.py"):
            self.assertTrue(updater.allowed(f), f)


if __name__ == "__main__":
    unittest.main()
