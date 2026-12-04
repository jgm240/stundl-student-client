"""The browser side of the Admin Panel's terminal: a small WebSocket server (RFC 6455, standard library only) and the bridge to the root helper
(terminal_helper.py) over its Unix socket.

Messages between browser and server:
  browser -> server   text   {"t":"auth","password":...,"rows":..,"cols":..}   first message (the password never goes into a URL)
                      text   {"t":"resize","rows":..,"cols":..}
                      binary keyboard input
  server -> browser   text   {"t":"ready","user":...} | {"t":"error","message":...} | {"t":"exit","code":...,"reason":...}
                      binary terminal output
"""
import base64
import hashlib
import json
import os
import socket
import struct
import threading
import time

import terminal_helper as helper

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_MESSAGE = 65536
OP_CONT, OP_TEXT, OP_BIN, OP_CLOSE, OP_PING, OP_PONG = 0, 1, 2, 8, 9, 10
MAX_SESSIONS = 3

_ACTIVE = {"n": 0}
_LOCK = threading.Lock()


class WsError(Exception):
    pass


def socket_path():
    return os.environ.get("SSC_TERMINAL_SOCKET", "/run/ssc-terminal.sock")


def accept_key(key):
    return base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()


def handshake_response(key):
    return ("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept_key(key)}\r\nCache-Control: no-store\r\n\r\n").encode()


def origin_ok(origin, host):
    """A browser tab of another website must not be able to open a shell with the administrator's cookie: the page that opens the
    WebSocket has to be served by this very host (same name and port)."""
    if not origin or not host:
        return False
    for scheme in ("https://", "http://"):
        if origin.lower().startswith(scheme):
            return origin[len(scheme):].rstrip("/").lower() == host.strip().lower()
    return False


# ------------------------------------------------------------------ frames
def encode(opcode, payload=b""):
    """A frame from the server (never masked)."""
    if isinstance(payload, str):
        payload = payload.encode()
    n = len(payload)
    head = bytes([0x80 | opcode])
    if n < 126:
        head += bytes([n])
    elif n < 65536:
        head += bytes([126]) + struct.pack(">H", n)
    else:
        head += bytes([127]) + struct.pack(">Q", n)
    return head + payload


def _read(rfile, n):
    data = rfile.read(n)
    if data is None or len(data) < n:
        raise WsError("connection closed")
    return data


def read_message(rfile, write):
    """The next text/binary message (fragments joined), answering pings on the way. -> (opcode, payload); a close frame -> (OP_CLOSE, payload).
    Client frames must be masked; anything larger than MAX_MESSAGE ends the connection."""
    opcode, buf = None, b""
    while True:
        b1, b2 = _read(rfile, 2)
        fin, op, masked, n = b1 & 0x80, b1 & 0x0F, b2 & 0x80, b2 & 0x7F
        if b1 & 0x70:
            raise WsError("unsupported extension bits")
        if not masked:
            raise WsError("a browser must mask its frames")
        if n == 126:
            n = struct.unpack(">H", _read(rfile, 2))[0]
        elif n == 127:
            n = struct.unpack(">Q", _read(rfile, 8))[0]
        if n > MAX_MESSAGE or len(buf) + n > MAX_MESSAGE:
            raise WsError("message too large")
        mask = _read(rfile, 4)
        data = bytearray(_read(rfile, n)) if n else bytearray()
        for i in range(len(data)):
            data[i] ^= mask[i % 4]
        data = bytes(data)
        if op >= 8:                                                # control frames: never fragmented, at most 125 bytes
            if not fin or n > 125:
                raise WsError("bad control frame")
            if op == OP_PING:
                write(encode(OP_PONG, data))
                continue
            if op == OP_PONG:
                continue
            return OP_CLOSE, data
        if op == OP_CONT:
            if opcode is None:
                raise WsError("unexpected continuation")
        elif opcode is not None:
            raise WsError("a new message started before the last one ended")
        else:
            opcode = op
        buf += data
        if fin:
            return opcode, buf


# ------------------------------------------------------------------ the bridge
def connect_helper(path=None, timeout=5):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(path or socket_path())
    except OSError:
        s.close()
        raise WsError("The terminal helper is not running on this machine (ssc-terminal.socket). It is part of the SSC Server image; "
                      "check:  systemctl status ssc-terminal.socket")
    s.settimeout(None)
    return s


def acquire():
    with _LOCK:
        if _ACTIVE["n"] >= MAX_SESSIONS:
            return False
        _ACTIVE["n"] += 1
        return True


def release():
    with _LOCK:
        _ACTIVE["n"] = max(0, _ACTIVE["n"] - 1)


def active():
    return _ACTIVE["n"]


def run(rfile, wfile, name, ip, helper_path=None, on_auth=None):
    """The whole conversation on an upgraded connection. `on_auth(password)` may raise (wrong password / throttled) before the helper is
    contacted. Returns when either side is done."""
    wlock = threading.Lock()

    def write(data):
        with wlock:
            wfile.write(data)
            wfile.flush()

    def say(obj):
        write(encode(OP_TEXT, json.dumps(obj)))

    op, payload = read_message(rfile, write)
    if op != OP_TEXT:
        raise WsError("the first message must be the login")
    try:
        msg = json.loads(payload.decode("utf-8", "replace"))
    except ValueError:
        raise WsError("the login message is damaged")
    if msg.get("t") != "auth":
        raise WsError("the first message must be the login")
    try:
        if on_auth:
            on_auth(str(msg.get("password", "")))
        hsock = connect_helper(helper_path)
    except Exception as e:
        say({"t": "error", "message": str(e)})
        write(encode(OP_CLOSE, struct.pack(">H", 1000)))
        return
    try:
        hsock.sendall(helper.pack(helper.T_AUTH, json.dumps({"name": name, "password": str(msg.get("password", "")), "rows": msg.get("rows"),
                                                              "cols": msg.get("cols"), "ip": ip})))
    except OSError:
        say({"t": "error", "message": "The terminal helper did not answer."})
        return
    done = threading.Event()

    def pump():                                                      # helper -> browser
        reader = helper.FrameReader(hsock.fileno())
        try:
            while not done.is_set():
                reader.fill()
                for kind, data in reader.frames():
                    if kind == helper.T_DATA:
                        write(encode(OP_BIN, data))
                    elif kind == helper.T_OK:
                        say({"t": "ready", **json.loads(data)})
                    elif kind == helper.T_ERR:
                        say({"t": "error", "message": data.decode("utf-8", "replace")})
                    elif kind == helper.T_EXIT:
                        say({"t": "exit", **json.loads(data)})
                        done.set()
                if reader.eof:
                    break
        except (OSError, WsError, helper.Refused, ValueError):
            pass
        finally:
            done.set()
            try:
                write(encode(OP_CLOSE, struct.pack(">H", 1000)))
            except (OSError, ValueError):
                pass
            try:
                wfile.flush()
            except (OSError, ValueError):
                pass
    t = threading.Thread(target=pump, daemon=True)
    t.start()
    try:
        while not done.is_set():
            try:
                op, data = read_message(rfile, write)
            except (WsError, OSError, ValueError):
                break
            if op == OP_CLOSE:
                break
            if op == OP_BIN:
                hsock.sendall(helper.pack(helper.T_DATA, data))
            elif op == OP_TEXT:
                try:
                    m = json.loads(data.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if m.get("t") == "resize":
                    hsock.sendall(helper.pack(helper.T_RESIZE, json.dumps({"rows": m.get("rows"), "cols": m.get("cols")})))
    except OSError:
        pass
    finally:
        done.set()
        try:
            hsock.shutdown(socket.SHUT_RDWR)                          # the helper hangs the shell up when its connection ends
        except OSError:
            pass
        hsock.close()
        t.join(3)
