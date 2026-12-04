#!/usr/bin/env python3
"""Root helper for the Admin Panel's terminal: starts ONE shell session and relays it. Runs as root, one process per connection
(systemd socket activation: ssc-terminal.socket -> ssc-terminal@.service, stdin/stdout are the connection).

The web service (user `ssc`) can reach the socket, and that is all it can do - so this helper does not trust what it is told:
  * the terminal must be switched on in server.json,
  * the account must be a SERVER administrator (role admin, no space, not disabled) and its password must be right - checked here again,
    with failures remembered in the audit log (this process has no memory of its own) and refused after five in ten minutes,
  * there must be a Linux account of the same name that is allowed to sudo (group sudo / admin / wheel, not root, a normal uid, a real shell),
  * the shell runs as THAT Linux user (never as root, never as `ssc`); sudo inside it asks for that user's Linux password as usual,
  * an idle session ends, every session has a maximum length, and open / close are written to the audit log.

Wire format on the connection: frames of  <1 byte type><4 bytes big-endian length><payload>.
  client -> helper   A  auth   JSON {name, password, rows, cols, ip}
                     D  data   keyboard input
                     R  resize JSON {rows, cols}
  helper -> client   O  ok     JSON {user}
                     E  error  text (the session did not start)
                     D  data   terminal output
                     X  exit   JSON {code, reason}
"""
import fcntl
import grp
import json
import os
import pwd
import select
import signal
import struct
import sys
import termios
import time

HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.dirname(HERE), HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

FRAME_MAX = 65536
T_AUTH, T_DATA, T_RESIZE, T_OK, T_ERR, T_EXIT = b"A", b"D", b"R", b"O", b"E", b"X"
SUDO_GROUPS = {"sudo", "admin", "wheel"}
MAX_SESSION_SECONDS = 8 * 3600
AUTH_WAIT_SECONDS = 15
FAIL_LIMIT, FAIL_WINDOW = 5, 600
PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


# The systemd units are written by the root helper (applycfg part "terminal") when the terminal is switched ON and the socket is closed again
# when it is switched off - so nothing listens while the feature is off, and an update needs no new image.
UNITS = {
    "ssc-terminal.socket": """[Unit]
Description=SSC Server: socket for the Admin Panel's terminal (nothing runs until somebody opens a shell)

[Socket]
ListenStream=/run/ssc-terminal.sock
SocketMode=0660
SocketUser=root
SocketGroup=ssc
Accept=yes
MaxConnections=4

[Install]
WantedBy=sockets.target
""",
    "ssc-terminal@.service": """[Unit]
Description=SSC Server: one terminal session of a server administrator

[Service]
# One process per session, as root only until it has checked the login and dropped to the administrator's own Linux user.
# Deliberately not sandboxed: the shell must be able to do whatever that user may do (sudo).
Environment=SSC_DATA_DIR=/var/lib/ssc SSC_VAULT=file
ExecStart=/usr/bin/python3 /opt/ssc/server/terminal_helper.py
StandardInput=socket
StandardOutput=socket
StandardError=journal
KillMode=control-group
""",
}


class Refused(Exception):
    """The session may not start. The message is shown to the administrator."""


# ------------------------------------------------------------------ framing
def pack(kind, payload=b""):
    if isinstance(payload, str):
        payload = payload.encode()
    if len(payload) > FRAME_MAX:
        raise ValueError("frame too large")
    return kind + struct.pack(">I", len(payload)) + payload


class FrameReader:
    """Collects bytes from a file descriptor and hands out whole frames."""

    def __init__(self, fd):
        self.fd, self.buf, self.eof = fd, b"", False

    def fill(self):
        try:
            data = os.read(self.fd, 65536)
        except OSError:
            data = b""
        if not data:
            self.eof = True
        self.buf += data

    def frames(self):
        while len(self.buf) >= 5:
            n = struct.unpack(">I", self.buf[1:5])[0]
            if n > FRAME_MAX:
                raise Refused("the connection sent something too large")
            if len(self.buf) < 5 + n:
                return
            kind, payload, self.buf = self.buf[:1], self.buf[5:5 + n], self.buf[5 + n:]
            yield kind, payload


def send(fd, kind, payload=b""):
    data = pack(kind, payload)
    while data:
        try:
            n = os.write(fd, data)
        except (BrokenPipeError, OSError):
            return False
        data = data[n:]
    return True


# ------------------------------------------------------------------ who may open a shell
def unix_account(name, getpwnam=pwd.getpwnam, grouplist=os.getgrouplist, getgrgid=grp.getgrgid, exists=os.path.exists):
    """The Linux account that belongs to this administrator name, or Refused with the reason."""
    if name == "root":
        raise Refused("The terminal never opens a root login. Use a normal administrator account and sudo.")
    try:
        pw = getpwnam(name)
    except KeyError:
        raise Refused(f"There is no Linux account called '{name}' on this machine, so there is no shell to open. "
                      "The administrator name has to be the same as a Linux user (the installer makes them the same).")
    if not 1000 <= pw.pw_uid < 60000:
        raise Refused(f"The Linux account '{name}' is a system account.")
    try:
        names = {getgrgid(g).gr_name for g in grouplist(name, pw.pw_gid)}
    except (KeyError, OSError):
        names = set()
    if not names & SUDO_GROUPS:
        raise Refused(f"The Linux account '{name}' is not allowed to use sudo (it is not in the group 'sudo'), so a shell there would be no use here.")
    shell = pw.pw_shell or "/bin/sh"
    if shell.endswith(("nologin", "/false")) or not exists(shell):
        shell = "/bin/bash" if exists("/bin/bash") else "/bin/sh"
    return {"name": name, "uid": pw.pw_uid, "gid": pw.pw_gid, "home": pw.pw_dir if exists(pw.pw_dir) else "/", "shell": shell}


def set_winsize(fd, rows, cols):
    try:
        rows, cols = max(2, min(500, int(rows))), max(2, min(1000, int(cols)))
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    except (OSError, ValueError, TypeError):
        pass


def spawn_as(acc, rows=24, cols=80):
    """Start the login shell of `acc` on a new terminal. -> (pid, master fd). The child gives up root before it runs anything."""
    import pty
    pid, fd = pty.fork()
    if pid == 0:                                                      # the child: never returns
        try:
            os.initgroups(acc["name"], acc["gid"])
            os.setgid(acc["gid"])
            os.setuid(acc["uid"])
            if os.getuid() != acc["uid"] or os.geteuid() != acc["uid"] or os.getgid() != acc["gid"] or _can_regain_root():
                os._exit(126)                                         # the drop did not work: never run a shell as root
            try:
                os.chdir(acc["home"])
            except OSError:
                os.chdir("/")
            env = {"HOME": acc["home"], "USER": acc["name"], "LOGNAME": acc["name"], "SHELL": acc["shell"], "PATH": PATH, "TERM": "xterm-256color",
                   "LANG": os.environ.get("LANG", "C.UTF-8")}
            os.execve(acc["shell"], ["-" + os.path.basename(acc["shell"])], env)
        except BaseException:
            os._exit(127)
    set_winsize(fd, rows, cols)
    return pid, fd


def _can_regain_root():
    """After dropping privileges root must not be recoverable (a failed drop would leave a root shell)."""
    try:
        os.setuid(0)
        return True
    except OSError:
        return False


# ------------------------------------------------------------------ one session
def authenticate(msg, ip, db_con, cfg, lookup=unix_account):
    """-> the Linux account to run the shell as. Raises Refused."""
    import auth
    if not cfg["terminal"]["enabled"]:
        raise Refused("The terminal is switched off on this server. Turn it on with:  sudo ssconfig terminal on")
    name = str(msg.get("name", ""))
    if auth.recent_events(name, "terminal-auth-failed", FAIL_WINDOW, db_con) >= FAIL_LIMIT:
        raise Refused("Too many wrong passwords. Wait ten minutes.")
    try:
        auth.verify_admin(name, str(msg.get("password", "")), ip, db_con, what="terminal")
    except auth.AuthError as e:
        raise Refused(str(e))
    return lookup(name)


def serve(rfd, wfd, spawn=spawn_as, now=time.monotonic, db=None, cfg=None, lookup=unix_account):
    """Handle one connection. -> exit reason (also sent to the client)."""
    import auth
    import serverconf
    reader = FrameReader(rfd)
    first = None
    deadline = now() + AUTH_WAIT_SECONDS
    while first is None:
        left = deadline - now()
        if left <= 0 or reader.eof:
            return "no login"
        ready, _, _ = select.select([rfd], [], [], min(left, 1.0))
        if ready:
            reader.fill()
        try:
            for kind, payload in reader.frames():
                first = (kind, payload)
                break
        except Refused as e:
            send(wfd, T_ERR, str(e))
            return "refused"
    kind, payload = first
    con = db or auth.db()
    ip = ""
    try:
        if kind != T_AUTH:
            raise Refused("The first message must be the login.")
        try:
            msg = json.loads(payload.decode("utf-8", "replace"))
        except ValueError:
            raise Refused("The login message is damaged.")
        ip = str(msg.get("ip", ""))[:64]
        cfg = cfg or serverconf.load()
        acc = authenticate(msg, ip, con, cfg, lookup)
    except Refused as e:
        send(wfd, T_ERR, str(e))
        return "refused"
    idle = cfg["terminal"]["idle_minutes"] * 60
    try:
        pid, master = spawn(acc, int(msg.get("rows") or 24), int(msg.get("cols") or 80))
    except OSError as e:
        send(wfd, T_ERR, f"The shell could not be started: {e}")
        return "no shell"
    auth.audit(con, acc["name"], "terminal-open", f"as Linux user {acc['name']}", ip)
    send(wfd, T_OK, json.dumps({"user": acc["name"]}))
    started = last = now()
    reason, code = "closed", None
    try:
        while True:
            t = now()
            if t - last > idle:
                reason = f"idle for {cfg['terminal']['idle_minutes']} minutes"
                break
            if t - started > MAX_SESSION_SECONDS:
                reason = "maximum session length reached"
                break
            try:
                ready, _, _ = select.select([rfd, master], [], [], 1.0)
            except (OSError, ValueError):
                break
            if master in ready:
                try:
                    out = os.read(master, 16384)
                except OSError:
                    out = b""
                if not out:
                    reason = "shell ended"
                    break
                last = t
                if not send(wfd, T_DATA, out):
                    reason = "connection lost"
                    break
            if rfd in ready:
                reader.fill()
                if reader.eof:
                    reason = "connection closed"
                    break
                try:
                    for kind, payload in reader.frames():
                        if kind == T_DATA:
                            last = t
                            os.write(master, payload)
                        elif kind == T_RESIZE:
                            try:
                                m = json.loads(payload)
                                set_winsize(master, m.get("rows"), m.get("cols"))
                            except ValueError:
                                pass
                except Refused:
                    reason = "protocol error"
                    break
    finally:
        code = _finish(pid, master)
        auth.audit(con, acc["name"], "terminal-closed", f"{reason}; {int(now() - started)} s", ip)
    send(wfd, T_EXIT, json.dumps({"code": code, "reason": reason}))
    return reason


def _finish(pid, master, wait=2.0):
    """Hang up the shell (and everything it started in the foreground), wait a moment, then make sure it is gone. -> exit code."""
    try:
        os.close(master)
    except OSError:
        pass
    for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                os.kill(pid, sig)
            except (ProcessLookupError, OSError):
                pass
        end = time.monotonic() + (wait if sig != signal.SIGKILL else 1.0)
        while time.monotonic() < end:
            try:
                done, status = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                return None
            if done:
                return os.WEXITSTATUS(status) if os.WIFEXITED(status) else -os.WTERMSIG(status)
            time.sleep(0.05)
    return None


def main():
    if os.geteuid() != 0 and not os.environ.get("SSC_TERMINAL_TEST"):
        sys.stderr.write("the terminal helper runs as root, started by systemd\n")
        return 1
    os.environ.setdefault("SSC_VAULT", "file")
    serve(0, 1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
