#!/usr/bin/env python3
"""Root helper for the Admin Panel's file manager: ONE request per connection (systemd socket activation: ssc-files.socket ->
ssc-files@.service; stdin/stdout are the connection). The web service (user `ssc`) can reach the socket and nothing else, so this helper
does not trust it:

  * the file manager must be switched on in server.json,
  * an access TICKET is only minted here, after this process has checked the administrator's password itself (server administrator: role
    admin, no space, not disabled; wrong tries are remembered in the audit log and locked after five in ten minutes). The ticket is signed
    with a key in /etc/ssc (a root-only folder: the web service can read neither the key nor forge a ticket),
  * every request carries a ticket; the signature, the expiry, the web session it was made for, and the account (still an administrator? still
    in sudo?) are checked again each time,
  * NORMAL tickets run the operation as the administrator's own Linux user (the process gives up root before it touches a file, so the
    ordinary Linux permissions decide); ELEVATED tickets (the password again, short lived, never extended) run as root,
  * guard rails even for root: protected system folders can't be deleted or moved, nothing is written into /proc /sys /dev, the SSC's own
    folders can't be deleted,
  * what changes something is written to the audit log (never file contents or passwords).

Wire format: frames  <1 byte type><4 bytes big-endian length><payload>  (same as terminal_helper):
  client -> helper   Q  request JSON {op, ticket?, name?, password?, sid, ip, path ... , size?}
                     D  data (upload / write)            Z  end of data
  helper -> client   R  result JSON      E  error JSON {error, code}      H  header JSON of a download, then D data frames, then Z
"""
import base64
import errno
import grp
import hashlib
import hmac
import json
import os
import pwd
import select
import shutil
import stat
import struct
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.dirname(HERE), HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import terminal_helper as th  # noqa: E402  (framing, the Linux account rules)

pack, FrameReader, Refused = th.pack, th.FrameReader, th.Refused
T_Q, T_D, T_Z, T_R, T_E, T_H = b"Q", b"D", b"Z", b"R", b"E", b"H"
FAIL_LIMIT, FAIL_WINDOW = 5, 600
MAX_TEXT = 2 * 1024 * 1024
MAX_UPLOAD = 512 * 1024 * 1024
MAX_ENTRIES = 5000
CHUNK = 48 * 1024
SESSION_CAP = 8 * 3600
IO_WAIT = 30

UNITS = {
    "ssc-files.socket": """[Unit]
Description=SSC Server: socket for the Admin Panel's file manager (nothing runs until a request arrives)

[Socket]
ListenStream=/run/ssc-files.sock
SocketMode=0660
SocketUser=root
SocketGroup=ssc
Accept=yes
MaxConnections=8

[Install]
WantedBy=sockets.target
""",
    "ssc-files@.service": """[Unit]
Description=SSC Server: one file manager request

[Service]
# One process per request, as root only until it has checked the ticket; a normal request gives up root before it touches any file.
# Deliberately not sandboxed: it has to reach whatever the administrator's Linux user (or root, when elevated) can.
Environment=SSC_DATA_DIR=/var/lib/ssc SSC_VAULT=file
ExecStart=/usr/bin/python3 /opt/ssc/server/fm_helper.py
StandardInput=socket
StandardOutput=socket
StandardError=journal
KillMode=control-group
TimeoutStopSec=5
""",
}

# folders that must never be deleted, moved or emptied - even by root, even on purpose, from a web page
PROTECTED = {"/", "/bin", "/boot", "/dev", "/etc", "/home", "/lib", "/lib32", "/lib64", "/libx32", "/media", "/mnt", "/opt", "/proc", "/root",
             "/run", "/sbin", "/srv", "/sys", "/tmp", "/usr", "/var", "/usr/bin", "/usr/lib", "/usr/sbin", "/usr/local", "/var/lib", "/var/log",
             "/etc/ssh", "/etc/ssc", "/opt/ssc", "/var/lib/ssc"}
NO_WRITE_UNDER = ("/proc", "/sys", "/dev")
NAME_RE = __import__("re").compile(r"^[a-z_][a-z0-9_-]{0,31}\$?$")


class FmError(Exception):
    def __init__(self, message, code="EFAIL"):
        super().__init__(message)
        self.code = code


# ------------------------------------------------------------------ tickets
def key_path(root=None):
    return os.path.join(root or os.environ.get("SSC_ROOT") or "/", "etc/ssc/files.key")


def load_key(root=None, create=True):
    """The signing key (root-only, in a folder the web service can't write). Made on first use."""
    p = key_path(root)
    try:
        with open(p, "rb") as f:
            k = f.read()
        if len(k) >= 32:
            return k
    except OSError:
        pass
    if not create:
        raise FmError("the file manager has no key yet", "ENOKEY")
    os.makedirs(os.path.dirname(p), mode=0o755, exist_ok=True)
    k = os.urandom(48)
    fd = os.open(p + ".new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(k)
    os.replace(p + ".new", p)
    return k


def sid_hash(sid):
    return hashlib.sha256(("ssc-files|" + str(sid)).encode()).hexdigest()[:24]


def _b64(b):
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def mint(key, name, sid, elevated, ttl, born=None, now=time.time):
    """A signed ticket: who, for which web session, elevated or not, until when (and when the whole session began, so it can't be extended for ever)."""
    t = now()
    payload = json.dumps({"n": name, "s": sid_hash(sid), "e": 1 if elevated else 0, "x": int(t + ttl), "b": int(born or t)}, separators=(",", ":")).encode()
    return _b64(payload) + "." + _b64(hmac.new(key, payload, hashlib.sha256).digest())


def check_ticket(key, ticket, sid, now=time.time):
    """-> the payload dict, or FmError. Constant-time signature check; expiry; the session it was made for."""
    try:
        p, sig = str(ticket).split(".", 1)
        payload = _unb64(p)
        good = hmac.new(key, payload, hashlib.sha256).digest()
        if not hmac.compare_digest(good, _unb64(sig)):
            raise ValueError
        d = json.loads(payload)
    except (ValueError, TypeError, KeyError, json.JSONDecodeError):
        raise FmError("The access ticket is not valid - open the file manager again.", "ETICKET")
    if d["x"] < now():
        raise FmError("The access has expired - enter your password again.", "EEXPIRED")
    if not hmac.compare_digest(d["s"], sid_hash(sid)):
        raise FmError("The access ticket belongs to another browser session.", "ETICKET")
    return d


# ------------------------------------------------------------------ paths
def clean_path(p):
    p = str(p if p is not None else "")
    if not p.startswith("/") or "\0" in p or len(p) > 4096:
        raise FmError("That is not an absolute path.", "EPATH")
    return os.path.normpath(p) if p != "/" else "/"


def is_protected(path):
    return path in PROTECTED or any(path == q.rstrip("/") for q in PROTECTED)


def check_name(name):
    name = str(name or "")
    if not name or name in (".", "..") or "/" in name or "\0" in name or len(name.encode()) > 255:
        raise FmError("That is not a valid file name.", "ENAME")
    return name


def check_writable_place(path):
    for base in NO_WRITE_UNDER:
        if path == base or path.startswith(base + "/"):
            raise FmError(f"Nothing is written under {base}.", "EPROTECTED")


# ------------------------------------------------------------------ the operations (run as the administrator's user, or as root)
_UID, _GID = {}, {}


def _owner(uid):
    if uid not in _UID:
        try:
            _UID[uid] = pwd.getpwuid(uid).pw_name
        except KeyError:
            _UID[uid] = str(uid)
    return _UID[uid]


def _group(gid):
    if gid not in _GID:
        try:
            _GID[gid] = grp.getgrgid(gid).gr_name
        except KeyError:
            _GID[gid] = str(gid)
    return _GID[gid]


def _kind(mode):
    return ("dir" if stat.S_ISDIR(mode) else "link" if stat.S_ISLNK(mode) else "file" if stat.S_ISREG(mode) else "other")


def _entry(name, st, link=None):
    e = {"name": name, "type": _kind(st.st_mode), "size": st.st_size if stat.S_ISREG(st.st_mode) else None, "mtime": int(st.st_mtime),
         "mode": stat.S_IMODE(st.st_mode), "owner": _owner(st.st_uid), "group": _group(st.st_gid)}
    if link is not None:
        e["link"] = link
    return e


def _wrap(fn):
    """OS errors become answers the page understands (EACCES -> 'ask for the password to use root')."""
    def run(*a, **k):
        try:
            return fn(*a, **k)
        except FmError:
            raise
        except PermissionError as e:
            raise FmError(f"Permission denied: {e.filename or ''}".strip(), "EACCES")
        except FileNotFoundError as e:
            raise FmError(f"Not found: {e.filename or ''}".strip(), "ENOENT")
        except FileExistsError as e:
            raise FmError(f"Already exists: {e.filename or ''}".strip(), "EEXIST")
        except NotADirectoryError as e:
            raise FmError(f"Not a folder: {e.filename or ''}".strip(), "ENOTDIR")
        except IsADirectoryError as e:
            raise FmError(f"Is a folder: {e.filename or ''}".strip(), "EISDIR")
        except OSError as e:
            if e.errno == errno.ENOTEMPTY:
                raise FmError("The folder is not empty.", "ENOTEMPTY")
            if e.errno == errno.ENOSPC:
                raise FmError("No space left on the disk.", "ENOSPC")
            if e.errno == errno.EROFS:
                raise FmError("That place is read-only.", "EROFS")
            raise FmError(f"{e.strerror or e}: {e.filename or ''}".strip(), "EFAIL")
    return run


@_wrap
def op_list(path, **_):
    path = clean_path(path)
    st = os.stat(path)
    if not stat.S_ISDIR(st.st_mode):
        raise FmError("That is not a folder.", "ENOTDIR")
    items, more = [], False
    with os.scandir(path) as it:
        for e in it:
            if len(items) >= MAX_ENTRIES:
                more = True
                break
            try:
                s = e.stat(follow_symlinks=False)
                link = os.readlink(e.path) if stat.S_ISLNK(s.st_mode) else None
                items.append(_entry(e.name, s, link))
            except OSError:
                items.append({"name": e.name, "type": "other", "size": None, "mtime": 0, "mode": 0, "owner": "", "group": ""})
    items.sort(key=lambda x: (x["type"] != "dir", x["name"].lower()))
    return {"path": path, "real": os.path.realpath(path), "entries": items, "truncated": more, "parent": os.path.dirname(path) if path != "/" else None}


@_wrap
def op_stat(path, **_):
    path = clean_path(path)
    return _entry(os.path.basename(path) or "/", os.lstat(path), os.readlink(path) if os.path.islink(path) else None)


def _read_text(path):
    path = clean_path(path)
    st = os.stat(path)
    if not stat.S_ISREG(st.st_mode):
        raise FmError("That is not a regular file.", "ENOTFILE")
    if st.st_size > MAX_TEXT:
        raise FmError(f"The file is larger than {MAX_TEXT // 1024 // 1024} MB - download it instead.", "ETOOBIG")
    with open(path, "rb") as f:
        data = f.read(MAX_TEXT + 1)
    if b"\0" in data[:8192]:
        raise FmError("That looks like a binary file - download it instead.", "EBINARY")
    try:
        return path, st, data.decode("utf-8")
    except UnicodeDecodeError:
        raise FmError("That file is not UTF-8 text - download it instead.", "EBINARY")


@_wrap
def op_read(path, **_):
    path, st, text = _read_text(path)
    return {"path": path, "text": text, "mtime": str(st.st_mtime_ns), "mode": stat.S_IMODE(st.st_mode), "size": st.st_size}     # a string: too big for a JavaScript number


def _atomic_write(path, chunks, elevated, expect_mtime=None, overwrite=True, mode=None, max_bytes=MAX_UPLOAD):
    """Write a file in one go: temp file beside it, fsync, rename. Keeps the mode and owner of the file it replaces."""
    path = clean_path(path)
    check_writable_place(path)
    check_name(os.path.basename(path))
    old = None
    try:
        old = os.stat(path)
    except FileNotFoundError:
        pass
    if old is not None:
        if not overwrite:
            raise FmError("A file with that name exists already.", "EEXIST")
        if stat.S_ISDIR(old.st_mode):
            raise FmError("A folder with that name exists already.", "EISDIR")
        if expect_mtime is not None and old.st_mtime_ns != int(expect_mtime):
            raise FmError("The file was changed by somebody else since you opened it. Reload it and try again.", "ECONFLICT")
    d = os.path.dirname(path)
    tmp = os.path.join(d, f".ssc-upload-{os.getpid()}-{int(time.time() * 1000)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    n = 0
    try:
        with os.fdopen(fd, "wb") as f:
            for c in chunks:
                n += len(c)
                if n > max_bytes:
                    raise FmError("That is larger than the limit.", "ETOOBIG")
                f.write(c)
            f.flush()
            os.fsync(f.fileno())
        if old is not None:
            os.chmod(tmp, stat.S_IMODE(old.st_mode))
            if elevated:
                os.chown(tmp, old.st_uid, old.st_gid)
        else:
            m = 0o644 if mode is None else mode
            os.chmod(tmp, m)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return n


@_wrap
def op_mkdir(path, elevated=False, **_):
    path = clean_path(path)
    check_writable_place(path)
    check_name(os.path.basename(path))
    os.mkdir(path, 0o755)
    return {"path": path}


@_wrap
def op_rename(src, dst, elevated=False, **_):
    src, dst = clean_path(src), clean_path(dst)
    check_writable_place(dst)
    check_name(os.path.basename(dst))
    if is_protected(src) or is_protected(dst):
        raise FmError("That folder is protected: the system needs it where it is.", "EPROTECTED")
    if dst == src or dst.startswith(src + "/"):
        raise FmError("A folder can't be moved into itself.", "EPATH")
    if os.path.lexists(dst):
        raise FmError("Something with that name exists already.", "EEXIST")
    os.rename(src, dst)
    return {"path": dst}


@_wrap
def op_copy(src, dst, elevated=False, **_):
    src, dst = clean_path(src), clean_path(dst)
    check_writable_place(dst)
    check_name(os.path.basename(dst))
    if os.path.lexists(dst):
        raise FmError("Something with that name exists already.", "EEXIST")
    if dst == src or dst.startswith(src + "/"):
        raise FmError("A folder can't be copied into itself.", "EPATH")
    if os.path.islink(src):
        os.symlink(os.readlink(src), dst)
    elif os.path.isdir(src):
        shutil.copytree(src, dst, symlinks=True)
    elif os.path.isfile(src):
        shutil.copy2(src, dst)
    else:
        raise FmError("Only files and folders can be copied.", "ENOTFILE")
    return {"path": dst}


@_wrap
def op_delete(path, recursive=False, elevated=False, **_):
    path = clean_path(path)
    if is_protected(path):
        raise FmError("That folder is protected: the system needs it.", "EPROTECTED")
    st = os.lstat(path)
    if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
        if not recursive:
            os.rmdir(path)                                          # only an empty folder
        else:
            shutil.rmtree(path)                                      # never follows a link out of the folder
    else:
        os.unlink(path)
    return {"path": path}


@_wrap
def op_chmod(path, mode, elevated=False, **_):
    path = clean_path(path)
    try:
        m = int(str(mode), 8)
    except ValueError:
        raise FmError("The mode is an octal number like 644 or 755.", "EMODE")
    if not 0 <= m <= 0o7777:
        raise FmError("The mode is an octal number like 644 or 755.", "EMODE")
    if m & 0o7000 and not elevated:
        raise FmError("setuid / setgid / sticky bits need the elevated (root) access.", "EACCES")
    if os.path.islink(path):
        raise FmError("A link has no mode of its own; change its target.", "ELINK")
    os.chmod(path, m)
    return {"path": path, "mode": m}


@_wrap
def op_chown(path, owner="", group="", elevated=False, **_):
    path = clean_path(path)
    if not elevated:
        raise FmError("Changing the owner needs the elevated (root) access.", "EACCES")
    uid = gid = -1
    if owner:
        if not NAME_RE.match(str(owner)):
            raise FmError("Not a user name.", "ENAME")
        try:
            uid = pwd.getpwnam(owner).pw_uid
        except KeyError:
            raise FmError(f"No user '{owner}'.", "ENAME")
    if group:
        if not NAME_RE.match(str(group)):
            raise FmError("Not a group name.", "ENAME")
        try:
            gid = grp.getgrnam(group).gr_gid
        except KeyError:
            raise FmError(f"No group '{group}'.", "ENAME")
    if uid == -1 and gid == -1:
        raise FmError("Give an owner and/or a group.", "ENAME")
    os.chown(path, uid, gid, follow_symlinks=False)
    return {"path": path}


OPS = {"list": op_list, "stat": op_stat, "read": op_read, "mkdir": op_mkdir, "rename": op_rename, "copy": op_copy, "delete": op_delete,
       "chmod": op_chmod, "chown": op_chown}
CHANGES = {"mkdir", "rename", "copy", "delete", "chmod", "chown", "write", "upload"}


# ------------------------------------------------------------------ the process
def drop_privileges(acc):
    """Give up root for good, as the administrator's Linux user. Raises if that did not work (nothing is then done as root)."""
    os.initgroups(acc["name"], acc["gid"])
    os.setgid(acc["gid"])
    os.setuid(acc["uid"])
    if os.getuid() != acc["uid"] or os.geteuid() != acc["uid"] or os.getgid() != acc["gid"]:
        raise FmError("Could not switch to the administrator's Linux user.", "EDROP")
    try:
        os.setuid(0)
        raise FmError("Could not give up root.", "EDROP")
    except PermissionError:
        pass
    os.umask(0o022)


def _send(fd, kind, obj=b""):
    return th.send(fd, kind, json.dumps(obj).encode() if isinstance(obj, (dict, list)) else obj)


def _read_frames(reader, rfd, until, timeout=IO_WAIT):
    """Frames from the connection until `until(kind)` says stop; each is yielded."""
    end = time.time() + timeout
    while True:
        for kind, payload in reader.frames():
            yield kind, payload
            if until(kind):
                return
            end = time.time() + timeout
        if reader.eof or time.time() > end:
            raise FmError("The connection ended before the data was complete.", "EIO")
        ready, _, _ = select.select([rfd], [], [], 1.0)
        if ready:
            reader.fill()


def serve(rfd, wfd, drop=drop_privileges, db=None, cfg=None, lookup=th.unix_account, key=None, now=time.time, root=None):
    """One request. -> the operation name (for tests and the journal)."""
    import auth
    import serverconf
    reader = FrameReader(rfd)
    first = None
    end = now() + 15
    while first is None:
        if reader.eof or now() > end:
            return "no request"
        ready, _, _ = select.select([rfd], [], [], 1.0)
        if ready:
            reader.fill()
        try:
            for kind, payload in reader.frames():
                first = (kind, payload)
                break
        except Refused as e:
            _send(wfd, T_E, {"error": str(e), "code": "EPROTO"})
            return "refused"
    con = db or auth.db()
    op, ip = "?", ""
    try:
        if first[0] != T_Q:
            raise FmError("The first message must be the request.", "EPROTO")
        try:
            req = json.loads(first[1].decode("utf-8", "replace"))
            op, ip = str(req.get("op", "?")), str(req.get("ip", ""))[:64]
        except ValueError:
            raise FmError("The request is damaged.", "EPROTO")
        cfg = cfg or serverconf.load()
        if not cfg["files"]["enabled"]:
            raise FmError("The file manager is switched off on this server. Turn it on with:  sudo ssconfig files on", "EOFF")
        key = key or load_key(root)
        if op in ("open", "elevate"):
            return _login(op, req, ip, con, cfg, lookup, key, wfd, now)
        ticket = check_ticket(key, req.get("ticket"), req.get("sid"), now)
        name = ticket["n"]
        row = con.execute("select role, disabled, coalesce(space,'') from accounts where name=?", (name,)).fetchone()
        if not row or row[0] != "admin" or row[1] or row[2]:
            raise FmError("This account may not use the file manager any more.", "ETICKET")
        acc = lookup(name)
        elevated = bool(ticket["e"])
        if op == "refresh":                                           # the web service asks for a fresh normal ticket (sliding idle time)
            if elevated or now() - ticket["b"] > SESSION_CAP:
                raise FmError("The session is too old - enter your password again.", "EEXPIRED")
            _send(wfd, T_R, {"ticket": mint(key, name, req.get("sid"), False, cfg["files"]["idle_minutes"] * 60, ticket["b"], now)})
            return op
        if op not in OPS and op not in ("write", "upload", "download"):
            raise FmError("Unknown operation.", "EPROTO")
        if op in CHANGES or (elevated and op in ("read", "download")):                 # changes always; reading as root too
            auth.audit(con, name, "files-" + op, _what(req, elevated), ip)
        if not elevated:
            drop(acc)                                                 # from here on this process is the administrator's Linux user
        _run(op, req, elevated, reader, rfd, wfd, con, name, ip, now)
        return op
    except FmError as e:
        _send(wfd, T_E, {"error": str(e), "code": e.code})
        return "error:" + e.code
    except Refused as e:
        _send(wfd, T_E, {"error": str(e), "code": "EACCOUNT"})
        return "refused"


def _what(req, elevated):
    bits = [str(req.get("path") or req.get("src") or req.get("dir") or "")[:300]]
    if req.get("dst"):
        bits.append("-> " + str(req["dst"])[:300])
    if req.get("mode") not in (None, ""):
        bits.append("mode " + str(req["mode"])[:8])
    if req.get("owner") or req.get("group"):
        bits.append(f"owner {str(req.get('owner', ''))[:32]}:{str(req.get('group', ''))[:32]}")
    return ("[ROOT] " if elevated else "") + " ".join(bits)


def _login(op, req, ip, con, cfg, lookup, key, wfd, now):
    import auth
    name = str(req.get("name", ""))
    if auth.recent_events(name, "files-auth-failed", FAIL_WINDOW, con) >= FAIL_LIMIT:
        raise FmError("Too many wrong passwords. Wait ten minutes.", "ELOCKED")
    try:
        auth.verify_admin(name, str(req.get("password", "")), ip, con, what="files")
    except auth.AuthError as e:
        raise FmError(str(e), "EPASSWORD")
    acc = lookup(name)
    elevated = op == "elevate"
    ttl = (cfg["files"]["elevate_minutes"] if elevated else cfg["files"]["idle_minutes"]) * 60
    ticket = mint(key, name, req.get("sid"), elevated, ttl, None, now)
    auth.audit(con, name, "files-elevated" if elevated else "files-opened", "root access" if elevated else f"as Linux user {acc['name']}", ip)
    _send(wfd, T_R, {"ticket": ticket, "expires": int(now() + ttl), "user": acc["name"], "home": acc["home"], "elevated": elevated})
    return op


def _run(op, req, elevated, reader, rfd, wfd, con, name, ip, now):
    if op in OPS:
        args = {k: v for k, v in req.items() if k in ("path", "src", "dst", "mode", "owner", "group", "recursive")}
        _send(wfd, T_R, OPS[op](elevated=elevated, **args))
        return
    if op == "download":
        path = clean_path(req.get("path"))
        _download(path, wfd)
        return
    # write (text) and upload (any file): data frames follow the request
    size = req.get("size")
    if not isinstance(size, int) or size < 0 or size > (MAX_TEXT if op == "write" else MAX_UPLOAD):
        raise FmError("The size is missing or too large.", "ETOOBIG")
    path = clean_path(req.get("path") if op == "write" else os.path.join(clean_path(req.get("dir")), check_name(req.get("name"))))

    def chunks():
        got = 0
        for kind, payload in _read_frames(reader, rfd, lambda k: k == T_Z):
            if kind == T_D:
                got += len(payload)
                yield payload
        if got != size:
            raise FmError("The upload was cut short.", "EIO")
    if op == "write":
        text = b"".join(chunks())
        if b"\0" in text[:8192]:
            raise FmError("That is binary data, not text.", "EBINARY")
        n = _wrap(_atomic_write)(path, [text], elevated, req.get("expect_mtime"), True)
    else:
        n = _wrap(_atomic_write)(path, chunks(), elevated, None, bool(req.get("overwrite")), max_bytes=MAX_UPLOAD)
    st = os.stat(path)
    _send(wfd, T_R, {"path": path, "size": n, "mtime": str(st.st_mtime_ns)})


@_wrap
def _download(path, wfd):
    st = os.stat(path)
    if not stat.S_ISREG(st.st_mode):
        raise FmError("Only regular files can be downloaded.", "ENOTFILE")
    with open(path, "rb") as f:
        _send(wfd, T_H, {"size": st.st_size, "name": os.path.basename(path), "mtime": int(st.st_mtime)})
        sent = 0
        while True:
            c = f.read(CHUNK)
            if not c:
                break
            sent += len(c)
            if not th.send(wfd, T_D, c):
                return
    th.send(wfd, T_Z, b"")


def main():
    if os.geteuid() != 0 and not os.environ.get("SSC_FILES_TEST"):
        sys.stderr.write("the file manager helper runs as root, started by systemd\n")
        return 1
    os.environ.setdefault("SSC_VAULT", "file")
    serve(0, 1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
