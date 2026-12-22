#!/usr/bin/env python3
"""Builds SSC-Server.exe (one file, windowed) with PyInstaller. Run on Windows; the Python used (64 or 32 bit) decides the EXE's.

    pip install pyinstaller pillow segno
    python build_winserver.py
"""
import struct
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
NAME = "SSC-Server-" + ("x64" if struct.calcsize("P") == 8 else "x86")
DATA = ["index.html", "parent.html", "classic/index.html", "classic/parent.html", "ui.js", "server/admin.html", "server/login.html", "server/space.html"]


def main():
    if not sys.platform.startswith("win"):
        sys.exit("Build this on Windows (PyInstaller does not cross-build).")
    from PIL import Image
    build = ROOT / "build" / "winserver"
    build.mkdir(parents=True, exist_ok=True)
    Image.open(ROOT / "assets" / "icon.png").save(build / "icon.ico", sizes=[(256, 256), (64, 64), (48, 48), (32, 32), (16, 16)])
    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--onefile", "--windowed", "--name", NAME, "--icon", str(build / "icon.ico"),
           "--distpath", str(ROOT / "dist"), "--workpath", str(build), "--specpath", str(build), "--paths", str(ROOT), "--paths", str(ROOT / "server")]
    for d in DATA:
        dest = "classic" if d.startswith("classic/") else "."
        cmd += ["--add-data", f"{ROOT / d};{dest}"]
    # modules the server imports only when a page or setting needs them
    for f in sorted((ROOT / "server").glob("*.py")):
        if f.stem not in ("winserver", "ssc_install", "terminal_helper", "fm_helper"):
            cmd += ["--hidden-import", f.stem]
    for m in ("jobs", "vault", "updater", "untis_direct", "segno"):
        cmd += ["--hidden-import", m]
    cmd.append(str(ROOT / "server" / "winserver.py"))
    subprocess.run(cmd, check=True, cwd=ROOT)


if __name__ == "__main__":
    main()
