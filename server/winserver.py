#!/usr/bin/env python3
"""SSC Server for Windows: the same web service as the Linux server, run by a small window (Start / Stop, first administrator, ports, HTTPS).

  SSC-Server.exe              the window
  SSC-Server.exe --headless   serve without a window (for Task Scheduler)
  SSC-Server.exe --smoke F    start on a free port, fetch the pages, write OK or the error to file F (used by the build)

Everything is kept in %LOCALAPPDATA%\\SSC Server. The machine itself (network, firewall, sleep, updates) stays Windows' business."""
import os
import shutil
import socket
import ssl
import sys
import time
import traceback
from pathlib import Path

if not getattr(sys, "frozen", False):
    _here = Path(__file__).resolve().parent
    sys.path[:0] = [str(_here.parent), str(_here)]

RUN_KEY, RUN_NAME = r"Software\Microsoft\Windows\CurrentVersion\Run", "SSCServer"


def default_folder():
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "SSC Server"


def setup(folder=None):
    """Point the shared server code at our folder. Must run before the server modules are imported. -> the folder"""
    folder = Path(folder or os.environ.get("SSC_DATA_DIR") or default_folder())
    folder.mkdir(parents=True, exist_ok=True)
    os.environ["SSC_DATA_DIR"] = str(folder)
    os.environ["SSC_ROOT"] = str(folder / "root")          # certificates live in <folder>\root\etc\ssc\tls
    os.environ["SSC_VAULT"] = "file"
    os.environ["SSC_EDITION"] = "windows"
    return folder


def redirect_output(folder):
    """A windowed program has no console: without this, the first print() would crash it."""
    if sys.stdout is None or sys.stderr is None or getattr(sys, "frozen", False):
        log = folder / "server.log"
        if log.exists() and log.stat().st_size > 2_000_000:
            os.replace(log, folder / "server.log.1")
        f = open(log, "a", encoding="utf-8", errors="replace", buffering=1)
        sys.stdout = sys.stderr = f


class Controller:
    """What the window's buttons do. No tkinter in here, so it can be tested anywhere."""

    def __init__(self, folder):
        import auth
        import serverconf
        import serverapp
        self.folder, self.auth, self.conf, self.app = Path(folder), auth, serverconf, serverapp
        self.service = serverapp.Service()

    # -- running
    def start(self):
        if not self.service.running:
            self.service.start()

    def stop(self):
        if self.service.running:
            self.service.stop()

    def restart(self):
        self.stop()
        self.start()

    # -- accounts
    def has_admin(self):
        return self.auth.has_admin()

    def set_admin(self, name, password):
        """Make the first administrator, or give an existing global administrator a new password."""
        name = name.strip().lower()
        found = {a["name"]: a for a in self.auth.accounts()}.get(name)
        if found:
            if found["role"] != "admin" or found.get("space"):
                raise ValueError(f"'{name}' exists and is not a server administrator")
            self.auth.set_password(name, password, who="windows")
            return "password changed"
        self.auth.create(name, password, "admin", who="windows")
        return "administrator created"

    # -- settings
    def settings(self):
        return self.conf.load()

    def save(self, port, https_port, https_only, redirect, links, cert="", key=""):
        """Check everything, then write it. Restarts the server if it was running."""
        cfg = self.conf.load()
        port, https_port = int(port), int(https_port or 0)
        wants_https = https_only or bool(https_port)
        if cert or key:
            self.install_certificate(cert, key)
        if wants_https and not self.has_certificate():
            raise ValueError("HTTPS needs a certificate: choose the certificate file and the key file")
        cfg["web"].update(port=port, https=bool(https_only), https_port=0 if https_only else https_port,
                          redirect_https=bool(redirect) and not https_only and bool(https_port))
        cfg["links"]["enabled"] = bool(links)
        if wants_https:
            cfg["tls"]["source"] = "custom"
        was = self.service.running
        self.stop()
        try:
            self.conf.save(cfg)
        finally:
            if was:
                self.start()

    def tls_folder(self):
        return self.conf.system_root() / "etc" / "ssc" / "tls"

    def has_certificate(self):
        return (self.tls_folder() / "cert.pem").is_file() and (self.tls_folder() / "key.pem").is_file()

    def install_certificate(self, cert, key):
        if not cert or not key:
            raise ValueError("choose both files: the certificate (PEM) and its key")
        try:
            ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert, key, password=lambda: "")
        except (OSError, ssl.SSLError, ValueError) as e:
            raise ValueError(f"these two files can't be used (PEM certificate and its unencrypted key are needed): {e}")
        d = self.tls_folder()
        d.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(cert, d / "cert.pem")
        shutil.copyfile(key, d / "key.pem")

    def urls(self):
        cfg = self.conf.load()
        out = self.conf.server_urls(cfg, self.app.addresses())
        return out or [f"http://localhost:{cfg['web']['port']}/"]

    def local_url(self):
        w = self.conf.load()["web"]
        host = "localhost" if w["bind"] in ("0.0.0.0", "") else w["bind"]
        return f"{'https' if w['https'] else 'http'}://{host}:{w['port']}/admin"


def autostart_command():
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --minimized'
    return f'"{sys.executable}" "{Path(__file__).resolve()}" --minimized'


def autostart(enable=None):
    """Start with Windows (when this user signs in). autostart() -> is it on; autostart(True/False) switches."""
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as k:
        if enable is True:
            winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ, autostart_command())
        elif enable is False:
            try:
                winreg.DeleteValue(k, RUN_NAME)
            except FileNotFoundError:
                pass
        try:
            winreg.QueryValueEx(k, RUN_NAME)
            return True
        except FileNotFoundError:
            return False


def window(ctl, minimized=False):
    import tkinter as tk
    import webbrowser
    from tkinter import filedialog, messagebox, ttk

    root = tk.Tk()
    root.title(f"SSC Server {ctl.app.VERSION}")
    root.minsize(560, 520)
    pad = {"padx": 8, "pady": 4}
    tabs = ttk.Notebook(root)
    tabs.pack(fill="both", expand=True, padx=8, pady=8)
    main, setup_tab, log_tab = ttk.Frame(tabs), ttk.Frame(tabs), ttk.Frame(tabs)
    tabs.add(main, text="Server")
    tabs.add(setup_tab, text="Settings")
    tabs.add(log_tab, text="Log")

    # -- Server
    status = tk.StringVar()
    ttk.Label(main, textvariable=status, font=("Segoe UI", 14, "bold")).pack(anchor="w", **pad)
    addresses = tk.Text(main, height=6, width=60, state="disabled", relief="flat")
    addresses.pack(fill="x", **pad)
    buttons = ttk.Frame(main)
    buttons.pack(anchor="w")
    admin_box = ttk.LabelFrame(main, text="Administrator of this server")
    admin_box.pack(fill="x", **pad)
    name, pw, pw2 = tk.StringVar(value="admin"), tk.StringVar(), tk.StringVar()
    for row, (label, var, hide) in enumerate((("Login name", name, ""), ("Password", pw, "*"), ("Password again", pw2, "*"))):
        ttk.Label(admin_box, text=label).grid(row=row, column=0, sticky="w", **pad)
        ttk.Entry(admin_box, textvariable=var, show=hide, width=30).grid(row=row, column=1, sticky="w", **pad)

    def guarded(fn):
        def go():
            try:
                fn()
            except Exception as e:                  # a button must never kill the window
                traceback.print_exc()
                messagebox.showerror("SSC Server", str(e))
            refresh()
        return go

    def do_admin():
        if pw.get() != pw2.get():
            raise ValueError("the two passwords are not the same")
        messagebox.showinfo("SSC Server", ctl.set_admin(name.get(), pw.get()))
        pw.set("")
        pw2.set("")

    ttk.Button(admin_box, text="Create / change password", command=guarded(do_admin)).grid(row=3, column=1, sticky="w", **pad)

    def do_start():
        if not ctl.has_admin():
            raise ValueError("first create the administrator below")
        ctl.start()

    start_b = ttk.Button(buttons, text="Start", command=guarded(do_start))
    stop_b = ttk.Button(buttons, text="Stop", command=guarded(ctl.stop))
    open_b = ttk.Button(buttons, text="Open admin panel", command=lambda: webbrowser.open(ctl.local_url()))
    for b in (start_b, stop_b, open_b):
        b.pack(side="left", **pad)

    # -- Settings
    cfg = ctl.settings()
    port = tk.StringVar(value=str(cfg["web"]["port"]))
    mode = tk.StringVar(value="only" if cfg["web"]["https"] else ("both" if cfg["web"]["https_port"] else "off"))
    https_port = tk.StringVar(value=str(cfg["web"]["https_port"] or 8443))
    redirect, links = tk.BooleanVar(value=cfg["web"]["redirect_https"]), tk.BooleanVar(value=cfg["links"]["enabled"])
    cert, key = tk.StringVar(), tk.StringVar()

    def field(row, label, widget):
        ttk.Label(setup_tab, text=label).grid(row=row, column=0, sticky="w", **pad)
        widget.grid(row=row, column=1, sticky="w", **pad)

    field(0, "Web port", ttk.Entry(setup_tab, textvariable=port, width=8))
    modes = ttk.Frame(setup_tab)
    for value, text in (("off", "HTTP only"), ("both", "HTTP and HTTPS"), ("only", "HTTPS only")):
        ttk.Radiobutton(modes, text=text, value=value, variable=mode).pack(side="left", padx=(0, 10))
    field(1, "HTTPS", modes)
    field(2, "HTTPS port (for both)", ttk.Entry(setup_tab, textvariable=https_port, width=8))
    field(3, "", ttk.Checkbutton(setup_tab, text="Redirect HTTP to HTTPS", variable=redirect))

    def chooser(var):
        f = ttk.Frame(setup_tab)
        ttk.Entry(f, textvariable=var, width=34).pack(side="left")
        ttk.Button(f, text="Choose…", command=lambda: var.set(filedialog.askopenfilename(filetypes=[("PEM", "*.pem *.crt *.key"), ("All files", "*.*")]) or var.get())).pack(side="left", padx=4)
        return f

    field(4, "Certificate file (PEM)", chooser(cert))
    field(5, "Key file (PEM)", chooser(key))
    field(6, "", ttk.Label(setup_tab, text="Leave empty to keep the certificate already installed."))
    field(7, "", ttk.Checkbutton(setup_tab, text="Allow wall-display links (no sign-in)", variable=links))
    auto = tk.BooleanVar()
    if sys.platform == "win32":
        auto.set(autostart())
        field(8, "", ttk.Checkbutton(setup_tab, text="Start when I sign in to Windows", variable=auto, command=guarded(lambda: autostart(auto.get()))))

    def do_save():
        m = mode.get()
        ctl.save(port.get(), https_port.get() if m == "both" else 0, m == "only", redirect.get(), links.get(), cert.get(), key.get())
        cert.set("")
        key.set("")
        messagebox.showinfo("SSC Server", "Saved.")

    ttk.Button(setup_tab, text="Save", command=guarded(do_save)).grid(row=9, column=1, sticky="w", **pad)
    ttk.Button(setup_tab, text="Open data folder", command=lambda: os.startfile(ctl.folder) if sys.platform == "win32" else None).grid(row=10, column=1, sticky="w", **pad)

    # -- Log
    log = tk.Text(log_tab, wrap="none", state="disabled")
    log.pack(fill="both", expand=True)

    def refresh():
        running = ctl.service.running
        status.set("● Running" if running else "○ Stopped")
        addresses.config(state="normal")
        addresses.delete("1.0", "end")
        addresses.insert("end", "Open on phones and computers in your network:\n" + "\n".join(ctl.urls()) if running else "The server is not running.")
        addresses.config(state="disabled")
        start_b.state(["disabled" if running else "!disabled"])
        stop_b.state(["!disabled" if running else "disabled"])
        open_b.state(["!disabled" if running else "disabled"])

    def tick():
        try:
            with open(ctl.folder / "server.log", "rb") as f:
                f.seek(max(0, f.seek(0, 2) - 20000))
                text = f.read().decode("utf-8", "replace")
        except OSError:
            text = ""
        if text != log.get("1.0", "end-1c"):
            log.config(state="normal")
            log.delete("1.0", "end")
            log.insert("end", text)
            log.see("end")
            log.config(state="disabled")
        root.after(2000, tick)

    # settings changed in the web admin panel: restart from the window's thread, after the answer has gone out
    pending = []
    ctl.app.ON_APPLY = lambda: pending.append(1)

    def apply_pending():
        if pending:
            pending.clear()
            guarded(ctl.restart)()
        root.after(1000, apply_pending)

    def close():
        if not ctl.service.running or messagebox.askyesno("SSC Server", "Closing the window stops the server. Close?"):
            ctl.stop()
            root.destroy()

    root.protocol("WM_DELETE_WINDOW", close)
    if ctl.has_admin():
        guarded(ctl.start)()
    refresh()
    tick()
    apply_pending()
    if minimized:
        root.iconify()
    root.mainloop()


def smoke(ctl):
    """Start on a free port and ask for the pages a browser would. -> nothing, or raises."""
    import urllib.request
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    cfg = ctl.settings()
    cfg["web"].update(port=port, bind="127.0.0.1", https=False, https_port=0, redirect_https=False)
    ctl.conf.save(cfg)
    if not ctl.has_admin():
        ctl.set_admin("admin", "smoke-test-password")
    ctl.start()
    try:
        for path, needle in (("/health", b"ok"), ("/login", b"<html")):
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=15) as r:
                if needle not in r.read().lower():
                    raise RuntimeError(f"{path}: unexpected answer")
        for page in ("admin.html", "space.html", "index.html", "parent.html", "ui.js"):
            if not any((d / page).exists() for d in (ctl.app.HERE, ctl.app.core.APPDIR, ctl.app.HERE.parent)):
                raise RuntimeError(f"{page} is missing from the program")
    finally:
        ctl.stop()


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    result = argv[argv.index("--smoke") + 1] if "--smoke" in argv else None
    folder = setup()
    redirect_output(folder)
    try:
        ctl = Controller(folder)
        if result:
            smoke(ctl)
            if sys.platform == "win32":
                import tkinter
                tkinter.Tk().destroy()                 # the window toolkit is in the program too
            Path(result).write_text("OK")
            return 0
        if "--headless" in argv:
            ctl.app.ON_APPLY = lambda: pending.append(1)
            pending = []
            ctl.start()
            while True:
                time.sleep(1)
                if pending:
                    pending.clear()
                    ctl.restart()
        window(ctl, minimized="--minimized" in argv)
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception as e:
        traceback.print_exc()
        if result:
            Path(result).write_text(traceback.format_exc())
        elif sys.platform == "win32":
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, f"SSC Server could not start:\n{e}\n\nDetails: {folder / 'server.log'}", "SSC Server", 0x10)
        return 1


if __name__ == "__main__":
    sys.exit(main())
