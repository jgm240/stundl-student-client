"""The web service's side of the file manager: talks to the root helper (fm_helper.py) over its Unix socket and keeps, per signed-in browser
session, the access tickets the helper handed out. The tickets never go to the browser: they live here, tied to the session cookie, so a
page script (or a copied address) can't use them. The helper mints them - only after it checked the password itself."""
import json
import os
import select
import socket
import threading
import time

import fm_helper as fm

T_Q, T_D, T_Z, T_R, T_E, T_H = fm.T_Q, fm.T_D, fm.T_Z, fm.T_R, fm.T_E, fm.T_H
SESSIONS = {}                                                        # session id -> {"ticket", "exp", "born", "user", "home", "el_ticket", "el_exp"}
_LOCK = threading.Lock()
LIMITS = {"upload": fm.MAX_UPLOAD, "text": fm.MAX_TEXT}


class FilesError(Exception):
    def __init__(self, message, code="EFAIL", status=400):
        super().__init__(message)
        self.code, self.status = code, status


def socket_path():
    return os.environ.get("SSC_FILES_SOCKET", "/run/ssc-files.sock")


def _connect(path=None, timeout=30):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(path or socket_path())
    except OSError:
        s.close()
        raise FilesError("The file manager helper is not running on this machine (ssc-files.socket). Turn the file manager off and on again.", "EHELPER", 503)
    s.settimeout(None)                                    # blocking: the frame reader uses plain reads (a timeout makes the fd non-blocking); waiting is done with select
    return s


def _read_until(sock, reader, want, wait=60):
    """The next frame whose type is in `want`; an 'E' frame becomes FilesError. Gives up when nothing arrives for `wait` seconds."""
    while True:
        for kind, payload in reader.frames():
            if kind == T_E:
                try:
                    d = json.loads(payload)
                except ValueError:
                    d = {}
                raise FilesError(d.get("error", "The file manager failed."), d.get("code", "EFAIL"))
            if kind in want:
                return kind, payload
        if reader.eof:
            raise FilesError("The file manager helper closed the connection.", "EIO", 502)
        ready, _, _ = select.select([sock], [], [], wait)
        if not ready:
            raise FilesError("The file manager helper did not answer in time.", "EIO", 502)
        reader.fill()


def call(request, body=None, path=None):
    """One request to the helper. `body`: bytes chunks for a write/upload. -> the result dict."""
    sock = _connect(path)
    try:
        sock.sendall(fm.pack(T_Q, json.dumps(request)))
        if body is not None:
            try:
                for c in body:
                    for i in range(0, len(c), fm.CHUNK):
                        sock.sendall(fm.pack(T_D, c[i:i + fm.CHUNK]))
                sock.sendall(fm.pack(T_Z, b""))
            except (BrokenPipeError, ConnectionResetError):
                pass                                                  # the helper refused before reading the data: its reason is in the answer
        reader = fm.FrameReader(sock.fileno())
        _, payload = _read_until(sock, reader, (T_R,))
        return json.loads(payload)
    except (BrokenPipeError, ConnectionResetError, socket.timeout, OSError) as e:
        if isinstance(e, FilesError):
            raise
        raise FilesError(f"The file manager helper did not answer ({e}).", "EIO", 502)
    finally:
        sock.close()


def download(request, path=None):
    """-> (header dict, an iterator over the data chunks). The header (or an error) comes first."""
    sock = _connect(path, timeout=60)
    try:
        sock.sendall(fm.pack(T_Q, json.dumps(request)))
    except OSError:
        sock.close()
        raise FilesError("The file manager helper did not answer.", "EIO", 502)
    reader = fm.FrameReader(sock.fileno())
    try:
        _, payload = _read_until(sock, reader, (T_H,))
    except Exception:
        sock.close()
        raise
    header = json.loads(payload)

    def chunks():
        try:
            while True:
                kind, data = _read_until(sock, reader, (T_D, T_Z))
                if kind == T_Z:
                    return
                yield data
        finally:
            sock.close()
    return header, chunks()


# ------------------------------------------------------------------ tickets per browser session
def _put(sid, **kw):
    with _LOCK:
        s = SESSIONS.setdefault(sid, {})
        s.update(kw)
        if len(SESSIONS) > 200:                                      # old sessions that never logged out
            for k in sorted(SESSIONS, key=lambda k: SESSIONS[k].get("last", 0))[:50]:
                SESSIONS.pop(k, None)
        return s


def forget(sid):
    with _LOCK:
        SESSIONS.pop(sid, None)


def open_session(sid, name, password, ip, path=None, now=time.time):
    r = call({"op": "open", "name": name, "password": password, "sid": sid, "ip": ip}, path=path)
    _put(sid, ticket=r["ticket"], exp=r["expires"], idle=max(60, int(r["expires"] - now())), born=now(), user=r["user"], home=r["home"], last=now(), el_ticket=None, el_exp=0)
    return {"user": r["user"], "home": r["home"], "expires": r["expires"]}


def elevate(sid, name, password, ip, path=None, now=time.time):
    if sid not in SESSIONS:
        raise FilesError("Open the file manager first.", "ETICKET")
    r = call({"op": "elevate", "name": name, "password": password, "sid": sid, "ip": ip}, path=path)
    _put(sid, el_ticket=r["ticket"], el_exp=r["expires"], last=now())
    return {"elevated_until": r["expires"]}


def drop_elevation(sid):
    with _LOCK:
        if sid in SESSIONS:
            SESSIONS[sid].update(el_ticket=None, el_exp=0)


def status(sid, now=time.time):
    s = SESSIONS.get(sid)
    t = now()
    if not s or s.get("exp", 0) < t:
        return {"open": False, "elevated": False}
    return {"open": True, "expires": s["exp"], "user": s["user"], "home": s["home"], "elevated": bool(s.get("el_ticket") and s["el_exp"] > t), "elevated_until": s["el_exp"] if s.get("el_ticket") and s["el_exp"] > t else 0}


def ticket_for(sid, elevated, ip="", path=None, now=time.time):
    """The ticket to use for one operation. A normal one is renewed (sliding idle time, but never past the session cap) once a third of it is used."""
    s = SESSIONS.get(sid)
    t = now()
    if not s or s.get("exp", 0) < t:
        raise FilesError("The file manager is not open (or has timed out): enter your password.", "EEXPIRED")
    if elevated:
        if not s.get("el_ticket") or s["el_exp"] < t:
            raise FilesError("This needs administrator (root) access: enter your password.", "ENEEDROOT")
        return s["el_ticket"]
    idle = s.get("idle") or 900
    if s["exp"] - t < idle * 0.66 and t - s["born"] < fm.SESSION_CAP:
        try:
            r = call({"op": "refresh", "ticket": s["ticket"], "sid": sid, "ip": ip}, path=path)
            _put(sid, ticket=r["ticket"], exp=t + idle)
        except FilesError:
            pass                                                   # the old ticket still works until it expires
    return SESSIONS[sid]["ticket"]


def op(sid, name, operation, params, elevated=False, ip="", body=None, path=None):
    """One file operation for a browser session. -> result dict. FilesError for everything that went wrong."""
    ticket = ticket_for(sid, elevated, ip, path)
    req = dict(params, op=operation, ticket=ticket, sid=sid, ip=ip)
    return call(req, body, path)
