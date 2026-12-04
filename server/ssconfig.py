#!/usr/bin/env python3
"""ssconfig - configure an SSC Server from the console.

  ssconfig                      menu (whiptail)
  ssconfig showip               the server's IP addresses and web address
  ssconfig showlink             the secret Parent link (and QR code if `qrencode` exists)
  ssconfig status               summary
  ssconfig get [setting]        show settings          e.g.  ssconfig get network
  ssconfig set <setting> <val>  change one setting     e.g.  ssconfig set links.long true
                                                             ssconfig set network.mode static
  ssconfig ip <addr/len> <gateway> [dns,dns]   fixed IP address       ssconfig dhcp   automatic address
  ssconfig schedule set 22:00 06:00|disable|status   switch off at night, disks to sleep, back on in the morning
  ssconfig system | health | reboot | poweroff [--wake HH:MM]   health of this machine; restart or power it off (and switch it on again)
  ssconfig waketest             does the hardware clock wake this machine? (suspends for 2 minutes)
  ssconfig wol own|list|add|remove|send|on|off   Wake-on-LAN (wake other machines; let this one be woken)
  ssconfig mail status|password|test|digest   e-mail about changes, homework, exams; daily summary; alerts
  ssconfig profile list|add|rename|remove     several children / schools (WebUntis keys): ssconfig untis --profile ID
  ssconfig space list|add|rename|remove|admin|student   separate parts of the server, each with its own administrators and students
  ssconfig terminal on|off|status   a shell in the Admin Panel (server administrators)
  ssconfig files on|off|status      a file manager in the Admin Panel (server administrators; root access asks for the password again)
  ssconfig https status|off|on|both|redirect|cert|letsencrypt|localca|capublic|selfsigned|renew   HTTPS: HTTP and HTTPS together, redirect, certificates
  ssconfig autoupdate on [HH:MM]|off|status   install new releases by itself, with roll-back
  ssconfig account limits NAME [--expires DATE] [--sections ..] [--children ..]
  ssconfig backup [FILE] | restore FILE    save / put back the settings
  ssconfig update [--install|--rollback]   check for / install a newer SSC from GitHub
  ssconfig lid ignore|suspend|poweroff|status   what closing a laptop lid does (ignore = keep running)
  ssconfig sleep block|allow    never (or sometimes) suspend
  ssconfig autologin on [user]|off|status   log in on the console without a password
  ssconfig wifi scan|status|set <name> [--open] [--hidden] [--country=AT]|off   Wi-Fi
  ssconfig account add|list|passwd|role|disable|enable|delete ...
  ssconfig untis                set the WebUntis (Untis Mobile) key from a QR text
  ssconfig untis test|shape [METHOD]   check the login / show the structure of WebUntis's answers (texts hidden)
  ssconfig sync                 fetch data now
  ssconfig rotate-link          make a new Parent link
  ssconfig apply [parts]        write system files (network ssh firewall web)
  ssconfig first-boot           first-run wizard (creates the admin account)
"""
import getpass
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
os.environ.setdefault("SSC_VAULT", "file")
os.environ.setdefault("SSC_DATA_DIR", "/var/lib/ssc")

import auth  # noqa: E402
import core  # noqa: E402
import serverconf  # noqa: E402

PARTS_FOR = {"network": "network", "ssh": "ssh", "firewall": "firewall", "web": "web", "links": "links"}


def addresses():
    try:
        r = subprocess.run(["ip", "-j", "-4", "addr"], capture_output=True, text=True, timeout=5)
        a = serverconf.parse_ip_json(r.stdout) if r.returncode == 0 else []
    except (OSError, ValueError, subprocess.SubprocessError):
        a = []
    return a


def fix_owner():
    """ssconfig runs as root; the service runs as 'ssc' and must still be able to use these files."""
    if os.geteuid() != 0:
        return
    try:
        import pwd
        u = pwd.getpwnam("ssc")
    except (ImportError, KeyError):
        return
    root = serverconf.state_dir()
    for p in [root, *root.rglob("*")]:
        try:
            os.chown(p, u.pw_uid, u.pw_gid)
        except OSError:
            pass


def apply_parts(parts):
    if not parts:
        return
    import applycfg
    if os.geteuid() != 0 and not os.environ.get("SSC_ROOT"):
        import serverapp
        serverapp.request_apply(parts)
        print("Not root: change requested; it is applied in a few seconds.")
        return
    res = applycfg.apply(parts)
    for d in res["done"]:
        print("  ok:", d)
    for f in res["failed"]:
        print("  FAILED:", f)


def changed(old, new):
    parts = [k for k in ("network", "ssh", "firewall", "web", "links", "console", "power", "schedule") if old[k] != new[k]]
    if old["terminal"]["enabled"] != new["terminal"]["enabled"]:
        parts.append("terminal")
    if old["files"]["enabled"] != new["files"]["enabled"]:
        parts.append("files")
    if old["tls"] != new["tls"] and "tls" not in parts:
        parts.append("tls")
    if (old["wifi"] != new["wifi"] or old["power"]["wol"] != new["power"]["wol"]) and "network" not in parts:
        parts.append("network")
    return parts + (["firewall"] if (old["web"]["port"], old["web"]["https_port"], old["links"]) != (new["web"]["port"], new["web"]["https_port"], new["links"]) else [])


def set_setting(path, value):
    old = serverconf.load()
    if value.lower() in ("true", "false"):
        value = value.lower() == "true"
    elif value.isdigit():
        value = int(value)
    elif path in ("network.dns", "ssh.allow_users", "sections.guest", "sections.user"):
        value = [x for x in value.replace(",", " ").split() if x]
    new = serverconf.update(path, value)
    core.save_config({**core.config(), "links_long": new["links"]["long"], "links_expire_days": new["links"]["expire_days"]})
    if new["links"]["long"] != old["links"]["long"]:
        core.parent_token(rotate=True)
        print("Parent link renewed - see `ssconfig showlink`.")
    fix_owner()
    apply_parts(sorted(set(changed(old, new))))
    return new


# ------------------------------------------------------------------ show commands
def cmd_showip(_=None):
    cfg = serverconf.load()
    addrs = addresses()
    if not addrs:
        print("No network address yet. Check the cable, or run:  ssconfig dhcp")
        return 1
    urls = serverconf.server_urls(cfg, addrs)
    for (ifname, a), u in zip(addrs, urls):
        print(f"{ifname:<10} {a:<20} {u}")
    return 0


def qr(text):
    if shutil.which("qrencode"):
        subprocess.run(["qrencode", "-t", "ANSIUTF8", text])


def cmd_showlink(args=None):
    cfg = serverconf.load()
    if not cfg["links"]["enabled"]:
        print("Parent links are switched off.  Turn on:  ssconfig set links.enabled true")
        return 1
    addrs = addresses()
    if not addrs:
        print("No network address yet.")
        return 1
    tok = core.parent_token()
    fix_owner()
    links = serverconf.link_urls(cfg, addrs, tok)
    for l in links:
        print("Browser:      ", l["browser"])
        print("Wall display: ", l["wall"])
    if "--qr" in (args or []) or sys.stdout.isatty():
        qr(links[0]["browser"])
    print("\nThis link is a secret: anyone with it can see the Parent view. `ssconfig rotate-link` replaces it.")
    return 0


def cmd_banner(_=None):
    """Text shown above the login prompt (written at boot by ssc-banner.service)."""
    cfg = serverconf.load()
    urls = serverconf.server_urls(cfg, addresses())
    lines = ["", "  SSC Server  -  " + cfg["network"]["hostname"],
             "  Web:  " + (", ".join(urls) if urls else "(waiting for a network address)"),
             "  Show the Parent link:   ssconfig showlink      Settings:   ssconfig", ""]
    root = serverconf.system_root()
    p = root / "etc/issue.d/20-ssc.issue"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(lines) + "\n")
    return 0


def cmd_status(_=None):
    cfg = serverconf.load()
    print("SSC Server")
    print("  hostname :", cfg["network"]["hostname"])
    print("  network  :", cfg["network"]["mode"], cfg["network"]["address"] or "")
    print("  web      :", ("https" if cfg["web"]["https"] else "http"), "port", cfg["web"]["port"], "| bind", cfg["web"]["bind"])
    print("  links    :", "on" if cfg["links"]["enabled"] else "off", "port", cfg["links"]["port"], "| long links:", "required" if cfg["links"]["long"] else "no")
    print("  ssh      :", "on" if cfg["ssh"]["enabled"] else "off", "port", cfg["ssh"]["port"], "| root login:", "yes" if cfg["ssh"]["permit_root"] else "no",
          "| passwords:", "yes" if cfg["ssh"]["password_auth"] else "keys only")
    print("  firewall :", "on" if cfg["firewall"]["enabled"] else "off")
    acc = auth.accounts()
    print("  accounts :", ", ".join(f"{a['name']} ({a['role']}{', disabled' if a['disabled'] else ''})" for a in acc) or "none - run `ssconfig first-boot`")
    try:
        import untis_direct
        print("  WebUntis :", untis_direct.describe())
    except Exception:
        pass
    cmd_showip()


# ------------------------------------------------------------------ Wi-Fi
def wifi_iface():
    import applycfg
    return applycfg.wifi_interface()


def wifi_scan():
    """-> [{ssid, signal_dbm, secured}] (needs root and a wireless card)."""
    ifc = wifi_iface()
    if not ifc:
        raise ValueError("no Wi-Fi card found in this machine")
    subprocess.run(["ip", "link", "set", ifc, "up"], capture_output=True)
    r = subprocess.run(["iw", "dev", ifc, "scan"], capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        raise ValueError("scan failed: " + (r.stderr or r.stdout).strip()[:150])
    return serverconf.parse_iw_scan(r.stdout)


def wifi_set(ssid, passphrase=None, open_net=False, hidden=False, country=None):
    """Validate, stage the derived key for the root helper, save settings, apply. The passphrase itself is never stored."""
    old = serverconf.load()
    cfg = serverconf.load()
    w = cfg["wifi"]
    w.update(enabled=True, ssid=ssid, open=open_net, hidden=hidden)
    if country:
        w["country"] = country
    if not open_net:
        if not passphrase:
            raise ValueError("a password is needed")
        serverconf.stage_wifi_psk(ssid, serverconf.derive_psk(ssid, passphrase))
    new = serverconf.save(cfg)
    fix_owner()
    apply_parts(sorted(set(changed(old, new) + ["network"])))
    return new


def cmd_schedule(args):
    """ssconfig schedule status
       ssconfig schedule set 22:00 06:00      switch off at 22:00, back on at 06:00 (and turn the schedule on)
       ssconfig schedule enable|disable       turn it on / off without changing the times
       ssconfig schedule down|up              do it right now (down = start the sleep period, up = end it)
       ssconfig schedule check                (used at boot) go back to sleep if the machine was started inside the period
     More: ssconfig set schedule.mode quiet|suspend|poweroff   schedule.days mon,tue,...   schedule.spin_down_disks true|false
                        schedule.screen_off true|false   schedule.stop_ssh true|false"""
    import schedule
    sub = args[0] if args else "status"
    cfg = serverconf.load()
    try:
        if sub == "status":
            print(schedule.describe(cfg))
            print("Hardware clock (RTC) for waking up:", "found" if schedule.has_rtc() else "not found - only 'quiet' mode works")
            return 0
        if sub == "set" and len(args) >= 3:
            c = serverconf.load()
            c["schedule"].update(off=args[1], on=args[2], enabled=True)
            old = serverconf.load()
            new = serverconf.save(c)
            fix_owner()
            apply_parts(sorted(set(changed(old, new) + ["schedule"])))
            print(schedule.describe(new))
            return 0
        if sub in ("enable", "disable"):
            set_setting("schedule.enabled", "true" if sub == "enable" else "false")
            return 0
        if sub in ("down", "up", "check"):
            if os.geteuid() != 0:
                print("this needs root (ssconfig runs it with sudo)")
                return 1
            notes = {"down": schedule.run_down, "up": schedule.run_up}[sub](cfg) if sub != "check" else schedule.check_at_boot(cfg)
            for n in notes or []:
                print(n)
            return 0
    except ValueError as e:
        print("Error:", e)
        return 1
    print(cmd_schedule.__doc__)
    return 2


def cmd_power(action, args):
    """ssconfig reboot | poweroff [--wake HH:MM|MINUTES]   (asks first; --yes skips; --wake: the hardware clock switches it on again)"""
    if os.geteuid() != 0:
        print("this needs root (ssconfig runs it with sudo)")
        return 1
    if "--yes" not in args and input(f"{'Restart' if action == 'reboot' else 'Power off'} this server now? [y/N] ").strip().lower() not in ("y", "yes"):
        print("Cancelled.")
        return 1
    if action == "poweroff" and "--wake" in args:
        spec = args[args.index("--wake") + 1] if args.index("--wake") + 1 < len(args) else ""
        spec = "+" + spec if spec.isdigit() else spec
        import applycfg
        applycfg.wake_epoch(spec)                                  # validates it
        res = applycfg.apply(["poweroff-wake:" + spec])
        for d in res["done"]:
            print(" ", d)
        for f in res["failed"]:
            print("  FAILED:", f)
        return 0 if res["ok"] else 1
    subprocess.run(["systemctl", action])
    return 0


def cmd_system(_=None):
    import sysinfo
    i = sysinfo.info(serverconf.system_root())
    up = int(i["uptime_s"] or 0)
    print(f"{i['os']} - kernel {i['kernel']} ({i['machine']})")
    print(f"Time: {i['time']} ({i['timezone']})   Up: {up // 86400}d {up % 86400 // 3600}h {up % 3600 // 60}m   Load: {i['load']}")
    if i["memory"]:
        print(f"Memory: {i['memory']['used_mb']} / {i['memory']['total_mb']} MB ({i['memory']['percent']}%)")
    if i["disk"]:
        print(f"Disk: {i['disk']['used_gb']} / {i['disk']['total_gb']} GB ({i['disk']['percent']}%)")
    for t in i["temperatures"]:
        print(f"Temperature {t['name']}: {t['celsius']} C")
    if i["battery"]:
        print(f"Battery: {i['battery']['percent']}% {i['battery']['status']}, charger {'connected' if i['battery']['ac_online'] else 'not connected'}")
    for sv in i["services"]:
        print(f"  {sv['state']:<10} {sv['label']}")
    return 0


def cmd_backup(args):
    """ssconfig backup [FILE]   settings only (no passwords, accounts or WebUntis key); to stdout without FILE"""
    import datetime
    from ssc_version import VERSION
    text = json.dumps({"ssc_backup": 1, "version": VERSION, "created": datetime.datetime.now().isoformat(timespec="seconds"), "settings": serverconf.load()}, indent=2)
    if args:
        fd = os.open(args[0], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(text + "\n")
        print("Wrote", args[0])
    else:
        print(text)
    return 0


def cmd_restore(args):
    """ssconfig restore FILE   put the settings of a backup back (checked first; system parts are applied)"""
    if not args:
        print("usage: ssconfig restore FILE")
        return 2
    try:
        data = json.loads(Path(args[0]).read_text())["settings"]
        old = serverconf.load()
        new = serverconf.save(serverconf.merge(json.loads(json.dumps(serverconf.DEFAULTS)), data))
    except (OSError, ValueError, KeyError, TypeError) as e:
        print("Can't restore:", e)
        return 1
    if new["links"]["long"] != old["links"]["long"]:
        core.save_config({**core.config(), "links_long": new["links"]["long"]})
        core.parent_token(rotate=True)
    fix_owner()
    apply_parts(sorted(set(changed(old, new))))
    print("Settings restored.")
    return 0


def cmd_update(args):
    """ssconfig update            check GitHub for a newer release
       ssconfig update --install  install it (needs the network; the web service restarts)
       ssconfig update --rollback go back to the version that was installed before
       ssconfig update --channel commits|releases   follow every new commit (default) or published releases only"""
    import ssc_version
    import updater
    try:
        if "--rollback" in args:
            print("Back to", updater.rollback())
            return 0
        if "--channel" in args:
            set_setting("update.channel", args[args.index("--channel") + 1])
            return 0
        info = updater.check()
        print(f"Following: {'every new commit' if info['channel'] == 'commits' else 'releases'}")
        print(f"Installed: {info['current']}{' (' + info['current_commit'][:7] + ')' if info.get('current_commit') else ''}   Latest on GitHub: {info['latest'] or 'unknown'}")
        if not info["update_available"]:
            print("You're up to date.")
            return 0
        if info["channel"] == "commits":
            print(f"New commit: {info['notes']}   (automatic tests: {info['ci']})")
        print("A newer version is available:", info["url"])
        if "--install" not in args:
            print("Install it with:  ssconfig update --install")
            return 0
        print("Installed:", updater.install_server(log=print))
        return 0
    except updater.UpdateError as e:
        print("Update:", e)
        return 1


def cmd_lid(args):
    """ssconfig lid ignore|suspend|poweroff|status   what closing the laptop lid does (default: nothing - keep running)"""
    cfg = serverconf.load()["power"]
    sub = args[0] if args else "status"
    if sub == "status":
        print("Closing the lid:", {"ignore": "does nothing (the machine keeps running)", "suspend": "suspends", "poweroff": "powers off"}[cfg["lid"]])
        print("Suspend / hibernate:", "blocked" if cfg["block_sleep"] else "allowed")
        return 0
    if sub in serverconf.LID_ACTIONS:
        set_setting("power.lid", sub)
        print("Lid action:", sub)
        if sub == "ignore":
            print("Tip: keep the laptop ventilated with the lid closed, and plug it in.")
        return 0
    print("usage: ssconfig lid ignore|suspend|poweroff|status")
    return 2


def cmd_sleep(args):
    """ssconfig sleep block|allow   block = the machine never suspends or hibernates"""
    if args and args[0] in ("block", "allow"):
        set_setting("power.block_sleep", "true" if args[0] == "block" else "false")
        print("Suspend / hibernate:", "blocked" if args[0] == "block" else "allowed")
        return 0
    print("usage: ssconfig sleep block|allow")
    return 2


def cmd_autologin(args):
    """ssconfig autologin on [user] | off | status  - log in on this machine's screen and keyboard without typing a password."""
    import applycfg
    sub = args[0] if args else "status"
    cur = serverconf.load()["console"]["autologin_user"]
    if sub == "status":
        print("Console auto-login:", f"on, as {cur}" if cur else "off")
        return 0
    if sub == "on":
        user = args[1] if len(args) > 1 else applycfg.default_login_user()
        if not user:
            print("No normal Linux user found. Give one:  ssconfig autologin on <user>")
            return 1
        set_setting("console.autologin_user", user)
        print(f"On: the console logs in as {user} (from the next boot, or: systemctl restart getty@tty1).")
        print("Console only: SSH and the web admin panel still ask for a password.")
        print("Anyone who can use this machine's keyboard then has that account - and sudo.")
        return 0
    if sub == "off":
        set_setting("console.autologin_user", "")
        return 0
    print("usage: ssconfig autologin on [user] | off | status")
    return 2


def cmd_wifi(args):
    sub, rest = (args[0], args[1:]) if args else ("status", [])
    try:
        if sub == "scan":
            nets = wifi_scan()
            for n in nets:
                print(f"{n['signal_dbm']:6.0f} dBm  {'secured' if n['secured'] else 'open   '}  {n['ssid']}")
            return 0 if nets else 1
        if sub == "set" and rest:
            flags = [a for a in rest if a.startswith("--")]
            vals = [a for a in rest if not a.startswith("--")]
            country = next((f.split("=", 1)[1] for f in flags if f.startswith("--country=")), None)
            op = "--open" in flags
            pw = None if op else (os.environ.get("SSC_WIFI_PASSPHRASE") or getpass.getpass("Wi-Fi password: "))
            wifi_set(vals[0], pw, op, "--hidden" in flags, country)
            print("Wi-Fi saved.  Check:  ssconfig showip")
            return 0
        if sub == "off":
            set_setting("wifi.enabled", "false")
            return 0
        if sub == "status":
            w = serverconf.load()["wifi"]
            ifc = wifi_iface()
            print("Wi-Fi card :", ifc or "none found")
            print("Wi-Fi      :", f"on, network '{w['ssid']}'" if w["enabled"] else "off")
            if ifc:
                r = subprocess.run(["iw", "dev", ifc, "link"], capture_output=True, text=True)
                print((r.stdout or "").strip() or "not connected")
            return 0
    except ValueError as e:
        print("Error:", e)
        return 1
    print("usage: ssconfig wifi scan | status | set <name> [--open] [--hidden] [--country=AT] | off")
    return 2


def menu_wifi():
    ifc = wifi_iface()
    if not ifc:
        wt("--msgbox", "No Wi-Fi card was found in this machine.", "8", "54")
        return
    rc, ch = wt("--menu", "Wi-Fi", "13", "64", "4", "scan", "Find networks and connect", "hidden", "Connect to a hidden network", "off", "Turn Wi-Fi off", "status", "Status")
    if rc:
        return
    if ch == "off":
        set_setting("wifi.enabled", "false")
        return
    if ch == "status":
        show("Wi-Fi", capture(cmd_wifi, ["status"]))
        return
    hidden = ch == "hidden"
    if hidden:
        rc, ssid = wt("--inputbox", "Network name (SSID)", "8", "60")
        if rc:
            return
        secured = True
    else:
        wt("--infobox", "Searching...", "5", "30")
        nets = wifi_scan()
        if not nets:
            wt("--msgbox", "No networks found.", "7", "40")
            return
        rows = []
        for n in nets[:20]:
            rows += [n["ssid"], f"{n['signal_dbm']:.0f} dBm {'secured' if n['secured'] else 'open'}"]
        rc, ssid = wt("--menu", "Choose a network", "20", "64", "10", *rows)
        if rc:
            return
        secured = next(n["secured"] for n in nets if n["ssid"] == ssid)
    pw = None
    if secured:
        rc, pw = wt("--passwordbox", f"Password for {ssid}", "8", "60")
        if rc:
            return
    rc, cc = wt("--inputbox", "Country code (two letters, e.g. AT, DE, US) - needed for 5 GHz", "9", "64", serverconf.load()["wifi"]["country"] or "")
    wifi_set(ssid, pw, not secured, hidden, cc or None)
    wt("--msgbox", "Saved. In a few seconds:  ssconfig showip", "8", "50")


# ------------------------------------------------------------------ accounts
def ask_password(prompt="Password: "):
    p1 = getpass.getpass(prompt)
    if p1 != getpass.getpass("Again: "):
        raise auth.AuthError("the two passwords differ")
    return p1


def cmd_account(args):
    if not args:
        print("usage: ssconfig account add <name> <guest|user|admin|student> [--space ID] | list | passwd <name> | role <name> <role> | space <name> <ID|none> | disable|enable|delete <name>")
        return 2
    sub, rest = args[0], args[1:]
    try:
        if sub == "list":
            for a in auth.accounts():
                print(f"{a['name']:<20}{a['role']:<9}{('space ' + a['space']) if a['space'] else '':<20}{'disabled' if a['disabled'] else ''}")
        elif sub == "add" and len(rest) >= 2:
            space = rest[rest.index("--space") + 1] if "--space" in rest else ""
            auth.create(rest[0].lower(), os.environ.get("SSC_NEW_PASSWORD") or ask_password(), rest[1], space=space)
            print("Created.")
        elif sub == "space" and len(rest) == 2:
            auth.set_space(rest[0], "" if rest[1] in ("none", "-") else rest[1])
        elif sub == "passwd" and rest:
            auth.set_password(rest[0], os.environ.get("SSC_NEW_PASSWORD") or ask_password("New password: "))
            print("Changed. That account was signed out.")
        elif sub == "role" and len(rest) == 2:
            auth.set_role(rest[0], rest[1])
        elif sub in ("disable", "enable") and rest:
            auth.set_disabled(rest[0], sub == "disable")
        elif sub == "delete" and rest:
            auth.delete(rest[0])
        else:
            return cmd_account([])
    except auth.AuthError as e:
        print("Error:", e)
        return 1
    fix_owner()
    return 0


def cmd_space(args):
    """ssconfig space list | add ID LABEL | rename ID LABEL | remove ID | admin ID NAME | student ID NAME [LABEL]
       A space is a separate part of the server (a class, a family) with its own administrators, students, WebUntis keys and Parent links."""
    sub, rest = (args[0], args[1:]) if args else ("list", [])
    try:
        if sub == "list":
            for s in core.space_list():
                print(f"{s['id']:<20}{s['label']}")
                for a in auth.accounts_in(s["id"]):
                    print(f"    {a['name']:<18}{'space admin' if a['role'] == 'admin' else a['role']}")
                for p in core.profile_list(s["id"]):
                    print(f"    student profile {p['id']}  {p['label']}")
            return 0
        if sub == "add" and rest:
            core.space_add(rest[0], " ".join(rest[1:]) or rest[0])
        elif sub == "rename" and len(rest) >= 2:
            core.space_rename(rest[0], " ".join(rest[1:]))
        elif sub == "remove" and rest:
            core.space_remove(rest[0], accounts=len(auth.accounts_in(rest[0])))
        elif sub in ("admin", "student") and len(rest) >= 2:
            import serverapp
            pid = serverapp.make_member(rest[0], "admin" if sub == "admin" else "student", rest[1].lower(), os.environ.get("SSC_NEW_PASSWORD") or ask_password(),
                                        " ".join(rest[2:]), (), "console")
            print("Created." + (f" Student profile: {pid}" if pid else ""))
        else:
            print(cmd_space.__doc__)
            return 2
    except (ValueError, auth.AuthError) as e:
        print("Error:", e)
        return 1
    fix_owner()
    return 0


def cmd_terminal(args):
    """ssconfig terminal on [--yes] | off | status   a shell in the Admin Panel's Terminal tab (server administrators; their password each time)"""
    sub = args[0] if args else "status"
    cfg = serverconf.load()
    tm = cfg["terminal"]
    if sub == "on":
        plain = not cfg["web"]["https"] and not cfg["web"]["https_port"]
        warn = ("\nHTTPS is off: the shell and the password would travel unencrypted over this network (ssconfig https both turns HTTPS on without giving up HTTP)." if plain else "")
        if "--yes" not in args and input("Anyone who can sign in to the Admin Panel as a server administrator and knows the password gets a shell on this machine." + warn
                                         + "\nTurn the terminal on? [y/N] ").strip().lower() not in ("y", "yes"):
            print("Cancelled.")
            return 1
        _change(lambda c: c["terminal"].update(enabled=True, allow_http=True if plain or tm["allow_http"] else False))
        return 0
    if sub == "off":
        set_setting("terminal.enabled", "false")
        return 0
    print("Terminal:", "ON" if tm["enabled"] else "off", f"| HTTPS {'on' if cfg['web']['https'] else 'off'} | session ends after {tm['idle_minutes']} idle minutes",
          "| allowed over plain HTTP (!)" if tm["allow_http"] else "")
    print("Change the idle time:  ssconfig set terminal.idle_minutes 30")
    return 0


def cmd_files(args):
    """ssconfig files on [--yes] | off | status   the Admin Panel's file manager (server administrators; password to open it, again for root access)"""
    sub = args[0] if args else "status"
    cfg = serverconf.load()
    fl = cfg["files"]
    if sub == "on":
        plain = not cfg["web"]["https"] and not cfg["web"]["https_port"]
        warn = ("\nHTTPS is off: your password and your files would travel unencrypted over this network (ssconfig https both turns HTTPS on without giving up HTTP)." if plain else "")
        if "--yes" not in args and input("A server administrator who signs in to the Admin Panel and knows the password can then browse and change files on this machine -"
                                         " as their own Linux user, and as root after entering the password again." + warn + "\nTurn the file manager on? [y/N] ").strip().lower() not in ("y", "yes"):
            print("Cancelled.")
            return 1
        _change(lambda c: c["files"].update(enabled=True, allow_http=True if plain or fl["allow_http"] else False))
        return 0
    if sub == "off":
        _change(lambda c: c["files"].update(enabled=False))
        return 0
    print("File manager:", "ON" if fl["enabled"] else "off", f"| session ends after {fl['idle_minutes']} idle minutes | root access lasts {fl['elevate_minutes']} minutes",
          "| allowed over plain HTTP (!)" if fl["allow_http"] else "")
    print("Change the times:  ssconfig set files.idle_minutes 30   /   ssconfig set files.elevate_minutes 10")
    return 0


def cmd_untis(_=None):
    import untis_direct
    print("Paste the Untis Mobile link (untis://setschool?...), or just press Enter to type the four values one by one.")
    text = input("> ").strip()
    if text:
        cfg = untis_direct.parse_qr(text)
        if not cfg:
            print("That link doesn't work:", untis_direct.explain_qr(text))
            return 1
    else:
        try:
            cfg = untis_direct.check_credentials(input("Server (e.g. xyz.webuntis.com): "), input("School login name (?school=... in the WebUntis address): "),
                                                 input("User name: "), getpass.getpass("Key (not shown): "))
        except ValueError as e:
            print("Can't use these values -", e)
            return 1
    untis_direct.save_credentials(cfg)
    core.save_config({**core.config(), "sync_mode": "direct"})
    fix_owner()
    print("Saved for", cfg["user"], "at", cfg["school"], "- testing the login...")
    try:
        untis_direct.call(cfg, "getUserData2017")
        print("Login OK.")
    except untis_direct.UntisError as e:
        print("WebUntis refused it:", e)
        print(untis_direct.login_hint(e))
        return 1
    except OSError as e:
        print("Saved, but this server can't reach", cfg["server"], "right now:", e)
    return 0


def cmd_first_boot(_=None):
    print("SSC Server setup\n")
    if not auth.has_admin():
        print("Create the administrator account.")
        while True:
            try:
                name = input("Admin name [admin]: ").strip().lower() or "admin"
                auth.create(name, ask_password("Admin password (6+ characters): "), "admin")
                break
            except auth.AuthError as e:
                print("  ", e)
    fix_owner()
    host = input(f"Hostname [{serverconf.load()['network']['hostname']}]: ").strip()
    if host:
        set_setting("network.hostname", host)
    if input("Require long Parent links? [y/N] ").strip().lower().startswith("y"):
        set_setting("links.long", "true")
    print("\nDone. Anything else:  ssconfig")
    cmd_showip()
    return 0


# ------------------------------------------------------------------ whiptail menu
def wt(*args):
    r = subprocess.run(["whiptail", *args], stderr=subprocess.PIPE, text=True)
    return r.returncode, r.stderr.strip()


def menu():
    if not shutil.which("whiptail"):
        print(__doc__)
        return 0
    while True:
        rc, ch = wt("--title", "SSC Server", "--menu", "Configure this server", "24", "70", "15",
                    "ip", "Show IP address and web address", "link", "Show the Parent link", "net", "Network (DHCP / fixed IP)", "wifi", "Wi-Fi", "auto", "Console auto-login", "lid", "Laptop lid / sleep", "sched", "Sleep schedule",
                    "web", "Web port, HTTPS, long links", "acc", "Accounts", "ssh", "SSH settings", "untis", "WebUntis key",
                    "sync", "Fetch data now", "rot", "New Parent link", "status", "Status", "quit", "Leave")
        if rc != 0 or ch == "quit":
            return 0
        try:
            if ch == "ip":
                show("IP addresses", capture(cmd_showip))
            elif ch == "link":
                show("Parent link", capture(cmd_showlink, ["--noqr"]))
            elif ch == "status":
                show("Status", capture(cmd_status))
            elif ch == "net":
                menu_net()
            elif ch == "wifi":
                menu_wifi()
            elif ch == "lid":
                cur = serverconf.load()["power"]["lid"]
                rc, v = wt("--menu", "Closing the laptop lid...", "13", "64", "3", "ignore", "does nothing: keep running (server)" + ("  <- now" if cur == "ignore" else ""),
                           "suspend", "suspends" + ("  <- now" if cur == "suspend" else ""), "poweroff", "powers off" + ("  <- now" if cur == "poweroff" else ""))
                if rc == 0:
                    cmd_lid([v])
            elif ch == "sched":
                import schedule
                sc = serverconf.load()["schedule"]
                rc, v = wt("--inputbox", "Switch off at (24-hour, e.g. 22:00) - leave empty to turn the schedule off", "9", "70", sc["off"] if sc["enabled"] else "")
                if rc == 0 and not v.strip():
                    cmd_schedule(["disable"])
                elif rc == 0:
                    rc2, w = wt("--inputbox", "Switch back on at (e.g. 06:00)", "8", "60", sc["on"])
                    if rc2 == 0:
                        cmd_schedule(["set", v.strip(), w.strip()])
                        show("Sleep schedule", capture(cmd_schedule, ["status"]))
            elif ch == "auto":
                cur = serverconf.load()["console"]["autologin_user"]
                if wt("--defaultno", "--yesno", ("Auto-login is ON (" + cur + "). Turn it off?") if cur else
                      "Log in automatically on this machine's own screen and keyboard?\n\nAnyone who can touch the machine then has that account and sudo.", "11", "66")[0] == 0:
                    cmd_autologin(["off" if cur else "on"])
            elif ch == "web":
                menu_web()
            elif ch == "ssh":
                menu_ssh()
            elif ch == "acc":
                menu_acc()
            elif ch == "untis":
                rc, q = wt("--inputbox", "Paste the Untis Mobile QR text", "10", "74")
                if rc == 0:
                    import untis_direct
                    c = untis_direct.parse_qr(q)
                    if c:
                        untis_direct.save_credentials(c)
                        core.save_config({**core.config(), "sync_mode": "direct"})
                        fix_owner()
                        wt("--msgbox", f"Saved for {c['user']} at {c['school']}", "8", "50")
                    else:
                        wt("--msgbox", "That is not an Untis Mobile QR text.", "8", "50")
            elif ch == "sync":
                show("Sync", capture(lambda: subprocess.run([sys.executable, str(HERE.parent / "ssc.py"), "sync", "--direct"])))
            elif ch == "rot":
                core.parent_token(rotate=True)
                fix_owner()
                wt("--msgbox", "New Parent link created. The old one no longer works.", "8", "56")
        except (ValueError, auth.AuthError) as e:
            wt("--msgbox", "Error: " + str(e), "10", "70")


def capture(fn, *a):
    import contextlib
    import io
    b = io.StringIO()
    with contextlib.redirect_stdout(b):
        fn(*a)
    return b.getvalue() or "(nothing)"


def show(title, text):
    wt("--title", title, "--scrolltext", "--msgbox", text, "20", "78")


def menu_net():
    rc, ch = wt("--menu", "Network", "12", "60", "3", "dhcp", "Automatic address (DHCP)", "static", "Fixed IP address", "host", "Hostname")
    if rc != 0:
        return
    if ch == "dhcp":
        set_setting("network.mode", "dhcp")
    elif ch == "host":
        rc, v = wt("--inputbox", "Hostname", "8", "50", serverconf.load()["network"]["hostname"])
        if rc == 0:
            set_setting("network.hostname", v)
    else:
        n = serverconf.load()["network"]
        rc, a = wt("--inputbox", "Address with prefix, e.g. 192.168.1.50/24", "8", "60", n["address"])
        if rc != 0:
            return
        rc, g = wt("--inputbox", "Gateway (router)", "8", "60", n["gateway"])
        if rc != 0:
            return
        rc, d = wt("--inputbox", "DNS servers, separated by comma", "8", "60", ",".join(n["dns"]))
        if rc != 0:
            return
        cfg = serverconf.load()
        cfg["network"].update(mode="static", address=a, gateway=g, dns=d)
        old = serverconf.load()
        new = serverconf.save(cfg)
        fix_owner()
        apply_parts(changed(old, new))


def menu_web():
    cfg = serverconf.load()
    rc, ch = wt("--menu", "Web", "14", "64", "5", "port", f"Web port ({cfg['web']['port']})", "long", f"Require long link ({cfg['links']['long']})",
                "https", f"HTTPS ({cfg['web']['https']})", "lport", f"Link port ({cfg['links']['port']})", "guest", f"Guest without password ({cfg['web']['guest_passwordless']})")
    if rc != 0:
        return
    if ch in ("long", "https", "guest"):
        path = {"long": "links.long", "https": "web.https", "guest": "web.guest_passwordless"}[ch]
        cur = cfg["links"]["long"] if ch == "long" else cfg["web"]["https" if ch == "https" else "guest_passwordless"]
        set_setting(path, "false" if cur else "true")
    else:
        rc, v = wt("--inputbox", "Port number", "8", "40", str(cfg["web"]["port"] if ch == "port" else cfg["links"]["port"]))
        if rc == 0:
            set_setting("web.port" if ch == "port" else "links.port", v)


def menu_ssh():
    s = serverconf.load()["ssh"]
    rc, ch = wt("--menu", "SSH", "14", "64", "5", "on", f"Enabled ({s['enabled']})", "port", f"Port ({s['port']})", "root", f"Root login ({s['permit_root']})",
                "pw", f"Password login ({s['password_auth']})", "users", f"Allowed users ({' '.join(s['allow_users']) or 'everyone'})")
    if rc != 0:
        return
    m = {"on": ("ssh.enabled", s["enabled"]), "root": ("ssh.permit_root", s["permit_root"]), "pw": ("ssh.password_auth", s["password_auth"])}
    if ch in m:
        set_setting(m[ch][0], "false" if m[ch][1] else "true")
    else:
        rc, v = wt("--inputbox", "Value" if ch == "port" else "User names, separated by space (empty = everyone)", "8", "60",
                   str(s["port"]) if ch == "port" else " ".join(s["allow_users"]))
        if rc == 0:
            set_setting("ssh.port" if ch == "port" else "ssh.allow_users", v if ch == "port" else v or "")


def menu_acc():
    rows = []
    for a in auth.accounts():
        rows += [a["name"], a["role"] + (" (disabled)" if a["disabled"] else "")]
    rc, ch = wt("--menu", "Accounts - pick one, or add", "20", "64", "10", "+ add", "Add an account", *rows)
    if rc != 0:
        return
    if ch == "+ add":
        rc, name = wt("--inputbox", "Account name", "8", "50")
        rc2, role = wt("--menu", "Role", "12", "60", "3", "guest", "Parent view", "user", "Parent view (more sections)", "admin", "Full app and admin panel")
        rc3, pw = wt("--passwordbox", "Password", "8", "50")
        if rc == rc2 == rc3 == 0:
            auth.create(name.lower(), pw, role)
    else:
        rc, act = wt("--menu", ch, "14", "50", "4", "pw", "Change password", "role", "Change role", "off", "Disable / enable", "del", "Delete")
        if rc != 0:
            return
        if act == "pw":
            rc, pw = wt("--passwordbox", "New password", "8", "50")
            if rc == 0:
                auth.set_password(ch, pw)
        elif act == "role":
            rc, role = wt("--menu", "Role", "12", "50", "3", "guest", "", "user", "", "admin", "")
            if rc == 0:
                auth.set_role(ch, role)
        elif act == "off":
            cur = next(a for a in auth.accounts() if a["name"] == ch)["disabled"]
            auth.set_disabled(ch, not cur)
        else:
            auth.delete(ch)
    fix_owner()


def cmd_waketest(args, name="waketest"):
    """ssconfig waketest   suspend for 2 minutes and see whether the hardware clock wakes the machine (waketest-run: the root part)"""
    import wake
    if name == "waketest-run" or args[:1] == ["run"]:
        if os.geteuid() != 0:
            print("this needs root")
            return 1
        m = wake.run_test(lambda c: subprocess.run(c, capture_output=True, text=True))
        print(wake.verdict(m)[1])
        return 0 if not m["rc"] else 1
    last = wake.last_test()
    if args[:1] == ["status"]:
        print(last["verdict"][1] if last else "No wake-up test yet.")
        return 0
    print(f"The machine will go to sleep in a few seconds and should wake itself after {wake.TEST_SECONDS} s. Result: ssconfig waketest status")
    apply_parts(["waketest"])
    return 0


def cmd_health(_args=None):
    """ssconfig health   what is wrong with this machine right now"""
    import serverapp
    al = serverapp.collect_alerts(serverconf.load())
    if not al:
        print("Nothing wrong.")
    for a in al:
        print(f"  [{a['level']}] {a['text']}")
    return 0


def cmd_wol(args):
    """ssconfig wol own | list | add NAME MAC | remove NAME | send NAME | on|off   (on/off: let this machine be woken by a magic packet)"""
    import wake
    sub, rest = (args[0], args[1:]) if args else ("list", [])
    cfg = serverconf.load()
    try:
        if sub == "own":
            for m in wake.own_macs(serverconf.system_root()):
                print(f"  {m['interface']}  {m['mac']}")
            print("Wake-on-LAN for this machine:", "on" if cfg["power"]["wol"] else "off")
            return 0
        if sub == "list":
            for d in cfg["wol"]["devices"]:
                print(f"  {d['name']}  {d['mac']}")
            return 0
        if sub in ("on", "off"):
            set_setting("power.wol", "true" if sub == "on" else "false")
            return 0
        if sub == "add" and len(rest) == 2:
            cfg["wol"]["devices"] = [d for d in cfg["wol"]["devices"] if d["name"] != rest[0]] + [{"name": rest[0], "mac": rest[1]}]
            serverconf.save(cfg)
            fix_owner()
            return 0
        if sub == "remove" and rest:
            cfg["wol"]["devices"] = [d for d in cfg["wol"]["devices"] if d["name"] != rest[0]]
            serverconf.save(cfg)
            fix_owner()
            return 0
        if sub == "send" and rest:
            dev = next((d for d in cfg["wol"]["devices"] if d["name"] == rest[0]), None)
            if not dev:
                print("no such device; see: ssconfig wol list")
                return 1
            import serverapp
            print("Magic packet sent." if wake.send(dev["mac"], wake.broadcasts([a for _, a in serverapp.addresses()])) else "Could not send.")
            return 0
    except ValueError as e:
        print("Error:", e)
        return 1
    print(cmd_wol.__doc__)
    return 2


def cmd_mail(args):
    """ssconfig mail status | password | test | digest   (server, sender, recipients: ssconfig set mail.host ... / mail.to a@b.org,c@d.org)"""
    import mailer
    sub = args[0] if args else "status"
    cfg = serverconf.load()
    try:
        if sub == "status":
            m = cfg["mail"]
            print("Mail:", "on" if m["enabled"] else "off", f"| {m['host']}:{m['port']} {m['security']} | user {m['user'] or '-'} | password {'stored' if mailer.has_password() else 'not set'}")
            print("From:", m["sender"] or "-", "| To:", ", ".join(m["to"]) or "-", "| about:", ", ".join(m["kinds"]), "| daily summary:", f"{m['digest_time']}" if m["digest"] else "off", "| alerts:", "on" if m["alerts"] else "off")
            return 0
        if sub == "password":
            pw = getpass.getpass("Mail password (not shown; empty removes it): ")
            mailer.set_password(pw)
            fix_owner()
            print("Stored." if pw else "Removed.")
            return 0
        if sub == "test":
            mailer.send_test(cfg)
            print("Test mail sent.")
            return 0
        if sub == "digest":
            print(f"Summary of {mailer.send_digest(cfg)} profile(s) sent.")
            return 0
    except (mailer.MailError, ValueError) as e:
        print("Error:", e)
        return 1
    print(cmd_mail.__doc__)
    return 2


def cmd_profile(args):
    """ssconfig profile list | add ID LABEL | rename ID LABEL | remove ID   (several children / schools; then: ssconfig untis --profile ID)"""
    sub, rest = (args[0], args[1:]) if args else ("list", [])
    try:
        if sub == "list":
            import untis_direct
            for p in core.profile_list():
                core.set_profile(p["id"])
                print(f"  {p['id']:<12} {p['label']:<24} {untis_direct.describe() or 'no WebUntis key yet'}")
            return 0
        if sub == "add" and rest:
            sp = ""
            if "--space" in rest:
                i = rest.index("--space")
                sp, rest = rest[i + 1], rest[:i] + rest[i + 2:]
            core.profile_add(rest[0], " ".join(rest[1:]) or rest[0], sp)
        elif sub == "rename" and len(rest) >= 2:
            core.profile_rename(rest[0], " ".join(rest[1:]))
        elif sub == "remove" and rest:
            import untis_direct
            core.set_profile(rest[0])
            untis_direct.clear_credentials()
            core.profile_remove(rest[0])
        else:
            print(cmd_profile.__doc__)
            return 2
        fix_owner()
        return 0
    except ValueError as e:
        print("Error:", e)
        return 1


def _change(mutator):
    """Change the settings in one go, save, and apply what needs applying (like set_setting, for several fields)."""
    old = serverconf.load()
    cfg = json.loads(json.dumps(old))
    mutator(cfg)
    new = serverconf.save(cfg)
    fix_owner()
    apply_parts(sorted(set(changed(old, new))))
    return new


def _restart_web():
    try:
        subprocess.run(["systemctl", "restart", "ssc-server"], timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        print("The web service could not be restarted (" + str(e) + "); restart it to use the new certificate.")


def cmd_https(args):
    """ssconfig https status | off | on | both [PORT] | redirect on|off | selfsigned | cert FULLCHAIN KEY | letsencrypt DOMAIN EMAIL [--staging] | renew
       off: HTTP only | on: HTTPS only on the web port | both: HTTP on the web port AND HTTPS on its own port (default 8443)
       redirect: in 'both' mode send HTTP visitors to the HTTPS address
       cert / letsencrypt / localca / selfsigned: which certificate HTTPS uses (browsers trust the first three)
       localca [--new-ca]: your own CA on this server issues it; install the CA once on each device (then no warnings)
       capublic on|off: let devices download the CA certificate (http://server:port/ssc-ca/...) without signing in"""
    import tls
    sub, rest = (args[0], args[1:]) if args else ("status", [])
    try:
        if sub == "off":
            _change(lambda c: c["web"].update(https=False, https_port=0, redirect_https=False))
        elif sub == "on":
            _change(lambda c: c["web"].update(https=True, redirect_https=False))
        elif sub == "both":
            port = int(rest[0]) if rest and rest[0].isdigit() else (serverconf.load()["web"]["https_port"] or 8443)
            _change(lambda c: c["web"].update(https=False, https_port=port))
        elif sub == "redirect" and rest[:1] in (["on"], ["off"]):
            _change(lambda c: c["web"].update(redirect_https=rest[0] == "on"))
        elif sub == "selfsigned":
            _change(lambda c: c["tls"].update(source="self-signed"))
            apply_parts(["tls"])
        elif sub == "localca":
            flag = serverconf.state_dir() / "apply" / "tls-newca"
            flag.parent.mkdir(parents=True, exist_ok=True)
            if "--new-ca" in rest:
                flag.write_text("1")
            else:
                flag.unlink(missing_ok=True)
            fix_owner()
            _change(lambda c: c["tls"].update(source="local-ca"))
            apply_parts(["tls"])
            print("Install the CA certificate on your devices: Admin Panel → Web & links → Certificate (macOS, iOS, Windows, Android, Linux), "
                  "or copy /etc/ssc/ca/ca.crt (public; the key next to it stays on the server).")
        elif sub == "capublic" and rest[:1] in (["on"], ["off"]):
            _change(lambda c: c["tls"].update(ca_public=rest[0] == "on"))
        elif sub == "cert" and len(rest) == 2:
            cert, key = tls.clean_pem(Path(rest[0]).read_text(), Path(rest[1]).read_text())
            import tempfile
            with tempfile.TemporaryDirectory() as d:
                (Path(d) / "c").write_text(cert)
                (Path(d) / "k").write_text(key)
                tls.check_pair(Path(d) / "c", Path(d) / "k")
            tls.stage(cert, key)
            fix_owner()
            _change(lambda c: c["tls"].update(source="custom"))
            apply_parts(["tls"])
        elif sub == "letsencrypt" and len(rest) >= 2:
            _change(lambda c: c["tls"].update(source="letsencrypt", domain=rest[0], email=rest[1], staging="--staging" in rest))
            apply_parts(["tls"])
            print("Let's Encrypt must reach this server: the domain has to point here and port 80 from the internet must reach the web port.")
        elif sub == "renew":
            cfg = serverconf.load()
            if cfg["tls"]["source"] not in ("letsencrypt", "local-ca"):
                print("The certificate does not come from Let's Encrypt or your own CA.")
                return 0
            if os.geteuid() != 0 and not os.environ.get("SSC_ROOT"):
                print("renewing needs root")
                return 1
            if cfg["tls"]["source"] == "local-ca":
                try:
                    ips = [a.split("/")[0] for _, a in serverconf.parse_ip_json(subprocess.run(["ip", "-j", "-4", "addr"], capture_output=True, text=True).stdout or "[]")]
                except (OSError, ValueError):
                    ips = []
                note = tls.local_ca(cfg["network"]["hostname"], ips, lambda c: subprocess.run(c, capture_output=True, text=True))
                print(note)
                if "still good" not in note:
                    _restart_web()
                return 0
            note, did = tls.letsencrypt(cfg["tls"]["domain"], cfg["tls"]["email"], cfg["tls"]["staging"], renew=True)
            print(note)
            if did:
                _restart_web()
            return 0
        elif sub != "status":
            print(cmd_https.__doc__)
            return 2
    except (ValueError, RuntimeError, OSError) as e:
        print("Error:", e)
        return 1
    cfg = serverconf.load()
    d = tls.describe()
    print("HTTPS:", {"off": "off (HTTP only)", "only": "only (HTTP is not served)", "both": f"HTTP and HTTPS (HTTPS on port {cfg['web']['https_port']})"}[serverconf.https_mode(cfg)],
          "| redirect HTTP to HTTPS:", "on" if cfg["web"]["redirect_https"] else "off")
    ca = tls.ca_info()
    if ca["present"]:
        print("Your own CA:", ca["subject"], "| fingerprint (SHA-256):", ca["fingerprint"], "| device downloads without sign-in:", "on" if cfg["tls"]["ca_public"] else "off")
    print("Certificate source:", cfg["tls"]["source"], f"({cfg['tls']['domain']})" if cfg["tls"]["domain"] else "", "| certificate:", "present" if d["present"] else "not made yet")
    info = tls.details()
    if info["subject"]:
        print(f"  for {info['subject']}  from {info['issuer']}  until {info['not_after']}" + (f" ({info['days_left']} days)" if info["days_left"] is not None else ""))
    if d["fingerprint"]:
        print("  fingerprint (SHA-256):", d["fingerprint"])
    return 0


def cmd_autoupdate(args):
    """ssconfig autoupdate on [HH:MM] | off | status   install new releases by itself (the old version comes back if the new one does not start)"""
    import autoupdate
    sub = args[0] if args else "status"
    if sub == "on":
        if len(args) > 1:
            set_setting("autoupdate.time", args[1])
        set_setting("autoupdate.enabled", "true")
        return 0
    if sub == "off":
        set_setting("autoupdate.enabled", "false")
        return 0
    au = serverconf.load()["autoupdate"]
    print("Automatic updates:", f"on, every day at {au['time']}" if au["enabled"] else "off")
    last = autoupdate.last()
    if last:
        print("Last check:", last.get("day"), "-", last.get("result"))
    return 0


def cmd_limits(args):
    """ssconfig account limits NAME [--expires YYYY-MM-DD|none] [--sections a,b|all] [--children id,id|all]"""
    if not args:
        print(cmd_limits.__doc__)
        return 2
    name, opts = args[0], args[1:]
    kw = {}
    try:
        for flag, key in (("--expires", "expires"), ("--sections", "sections"), ("--children", "profiles")):
            if flag in opts:
                v = opts[opts.index(flag) + 1]
                kw[key] = "" if (v in ("none", "all") and key == "expires") else ([] if v in ("none", "all") else v.split(",")) if key != "expires" else v
        auth.set_limits(name, who="console", all_sections=serverconf.SECTIONS, all_profiles=core.profile_ids(), **kw)
        fix_owner()
        print("Saved.")
        return 0
    except (auth.AuthError, IndexError) as e:
        print("Error:", e if isinstance(e, auth.AuthError) else cmd_limits.__doc__)
        return 1


def main(argv=None):
    a = list(sys.argv[1:] if argv is None else argv)
    if not a:
        return menu()
    c, rest = a[0], a[1:]
    try:
        if c == "showip":
            return cmd_showip()
        if c == "showlink":
            return cmd_showlink(rest)
        if c == "status":
            return cmd_status()
        if c == "banner":
            return cmd_banner()
        if c == "get":
            cfg = serverconf.load()
            for k in (rest[0].split(".") if rest else []):
                cfg = cfg[k]
            print(json.dumps(cfg, indent=2))
            return 0
        if c == "set" and len(rest) == 2:
            set_setting(*rest)
            return 0
        if c == "wifi":
            return cmd_wifi(rest)
        if c == "autologin":
            return cmd_autologin(rest)
        if c == "lid":
            return cmd_lid(rest)
        if c == "update":
            return cmd_update(rest)
        if c in ("reboot", "poweroff"):
            return cmd_power(c, rest)
        if c == "system":
            return cmd_system()
        if c in ("waketest", "waketest-run"):
            return cmd_waketest(rest, c)
        if c == "health":
            return cmd_health(rest)
        if c == "health-scan":                      # run by ssc-health.timer as root (smartctl needs it)
            import health
            data = health.write_scan()
            fix_owner()
            print(f"{len(data['disks'])} disk(s) checked")
            return 0
        if c == "wol":
            return cmd_wol(rest)
        if c == "mail":
            return cmd_mail(rest)
        if c == "profile":
            return cmd_profile(rest)
        if c == "space":
            return cmd_space(rest)
        if c == "https":
            return cmd_https(rest)
        if c == "terminal":
            return cmd_terminal(rest)
        if c == "files":
            return cmd_files(rest)
        if c == "autoupdate":
            return cmd_autoupdate(rest)
        if c == "backup":
            return cmd_backup(rest)
        if c == "restore":
            return cmd_restore(rest)
        if c == "schedule":
            return cmd_schedule(rest)
        if c == "sleep":
            return cmd_sleep(rest)
        if c == "dhcp":
            set_setting("network.mode", "dhcp")
            return 0
        if c == "ip" and len(rest) >= 2:
            cfg = serverconf.load()
            old = serverconf.load()
            cfg["network"].update(mode="static", address=rest[0], gateway=rest[1], dns=rest[2] if len(rest) > 2 else "")
            new = serverconf.save(cfg)
            fix_owner()
            apply_parts(changed(old, new) or ["network"])
            return 0
        if c == "account" and rest[:1] == ["limits"]:
            return cmd_limits(rest[1:])
        if c == "account":
            return cmd_account(rest)
        if c in ("untis", "sync") and "--profile" in rest:
            core.set_profile(rest[rest.index("--profile") + 1])
            if core.profile_id() not in core.profile_ids():
                print("no such profile; see: ssconfig profile list")
                return 1
            os.environ["SSC_PROFILE"] = core.profile_id()
        if c == "untis" and rest[:1] in (["shape"], ["raw"], ["test"]):      # what WebUntis answers (shape: with every text hidden, safe to paste)
            args = [x for x in rest if x != "--profile" and (rest.index(x) == 0 or rest[rest.index(x) - 1] != "--profile")]
            return subprocess.call([sys.executable, str(HERE.parent / "ssc.py"), "untis", *args])
        if c == "untis":
            return cmd_untis()
        if c == "sync":
            return subprocess.call([sys.executable, str(HERE.parent / "ssc.py"), "sync", "--direct"])
        if c == "rotate-link":
            core.parent_token(rotate=True)
            fix_owner()
            return cmd_showlink()
        if c == "apply":
            import applycfg
            if os.geteuid() != 0 and not os.environ.get("SSC_ROOT"):
                print("apply needs root")
                return 1
            res = applycfg.apply(rest or list(applycfg.ORDER))
            return 0 if res["ok"] else 1
        if c == "process-request":      # used by ssc-apply.service (root)
            import applycfg
            applycfg.process_request()
            return 0
        if c == "first-boot":
            return cmd_first_boot()
        if c in ("-h", "--help", "help"):
            print(__doc__)
            return 0
    except ValueError as e:
        print("Error:", e)
        return 1
    print("Unknown command. `ssconfig help` lists them.")
    return 2


if __name__ == "__main__":
    sys.exit(main())
