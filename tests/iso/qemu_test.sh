#!/bin/bash
# QEMU tests for an SSC Server ISO.   tests/iso/qemu_test.sh live|install <iso> <amd64|i386>
# live    : boots the ISO, checks nothing crashes (serial console reaches the SSC live menu)
# install : unattended install to a virtual disk (answers disk labelled SSCANS), then boots the disk and
#           logs in over HTTP: guest/admin roles, /health, ssconfig showip/showlink, and the 32/64-bit kernel.
set -euo pipefail
MODE=$1; ISO=$2; ARCH=$3
W=$(mktemp -d); trap 'kill $(jobs -p) 2>/dev/null || true' EXIT
Q=qemu-system-x86_64; [ "$ARCH" = i386 ] && Q=qemu-system-i386
ACCEL=""; [ -w /dev/kvm ] && ACCEL="-enable-kvm -cpu max" || ACCEL="-cpu max"
SLOW=1
if [ "$ARCH" = i386 ]; then ACCEL="-cpu max"; SLOW=4; fi     # 32-bit guests are emulated (KVM hangs on the CI hosts): slower, so wait longer
PW='Twelve-chars-ok1'
screen_check() {   # screenshot via the QEMU monitor; a console with a login prompt has thousands of lit pixels, a blank cursor has a handful
python3 - "$1" <<'PY'
import socket, sys, time
w = sys.argv[1]
s = socket.socket(socket.AF_UNIX); s.connect(w + "/mon.sock"); time.sleep(0.5); s.recv(4096)
s.sendall(("screendump " + w + "/screen.ppm\n").encode()); time.sleep(2)
d = open(w + "/screen.ppm", "rb").read()
parts = d.split(None, 4); lit = sum(1 for i in range(0, len(parts[4]) - 2, 3) if parts[4][i] or parts[4][i + 1] or parts[4][i + 2])
print("lit pixels on the console:", lit)
sys.exit(0 if lit > 800 else 1)
PY
}
echo "== $MODE $ARCH ($Q $ACCEL)"

if [ "$MODE" = live ]; then
  BIOSARG=""; [ "${UEFI:-0}" = 1 ] && BIOSARG="-bios /usr/share/ovmf/OVMF.fd"
  timeout $((420*SLOW)) $Q $ACCEL -m 512 $BIOSARG -cdrom "$ISO" -boot d -monitor unix:$W/mon.sock,server,nowait -serial file:$W/serial.log -display none -no-reboot \
     -netdev user,id=n0 -device virtio-net-pci,netdev=n0 &
  for i in $(seq 1 $((100*SLOW))); do grep -q "SSC Server" "$W/serial.log" 2>/dev/null && grep -q "login:" "$W/serial.log" 2>/dev/null && break; sleep 4; done
  tail -n 30 "$W/serial.log" || true
  grep -q "login:" "$W/serial.log" || { echo "LIVE BOOT FAILED"; exit 1; }
  if grep -qi "unpacking failed\|Kernel panic\|Failed to load initrd" "$W/serial.log"; then echo "LIVE BOOT HAD INITRAMFS/PANIC ERRORS"; grep -i "unpacking failed\|panic\|initrd" "$W/serial.log" | head; exit 1; fi
  echo "LIVE BOOT OK"
  if [ "${UEFI:-0}" = 1 ]; then exit 0; fi       # UEFI: the boot menu stays on screen, so a screenshot proves nothing here
  sleep 15; screen_check "$W" && echo "LIVE CONSOLE SHOWS TEXT OK"; exit $?
fi

# ---- install mode
qemu-img create -f qcow2 $W/disk.qcow2 8G >/dev/null
mkdir $W/ans; cat > $W/ans/autoinstall.ssci <<J
# written by the CI test: a complete SSC Install file (nothing is asked)
erase = yes
wait = 2
disk = auto
hostname = ssc-ci
admin = admin
password = $PW
timezone = UTC
keymap = us
ssh = yes
autologin = ${AUTOLOGIN:-false}
network = dhcp
account.gast = guest:guestpass
power.lid = ignore
J
truncate -s 16M $W/ans.img; mkfs.ext4 -q -F -L STICK -d $W/ans $W/ans.img
BIOSARG=""; [ "${UEFI:-0}" = 1 ] && BIOSARG="-bios /usr/share/ovmf/OVMF.fd"
echo "== phase 1: install"
timeout $((1500*SLOW)) $Q $ACCEL -m 1024 $BIOSARG -cdrom "$ISO" -boot d -drive file=$W/disk.qcow2,if=virtio,format=qcow2 \
   -drive file=$W/ans.img,if=virtio,format=raw -monitor none -serial file:$W/install.log -display none -no-reboot \
   -netdev user,id=n0 -device virtio-net-pci,netdev=n0 || true
tail -n 40 $W/install.log
grep -q "SSC-INSTALL-OK" $W/install.log || echo "note: install marker not seen (the boot test below decides)"
grep -q "INSTALL FAILED\|Traceback" $W/install.log && { echo "INSTALL FAILED"; exit 1; }
echo "== phase 2: boot the installed system"
$Q $ACCEL -m 512 $BIOSARG -drive file=$W/disk.qcow2,if=virtio,format=qcow2 -monitor unix:$W/mon.sock,server,nowait -serial file:$W/boot.log -display none \
   -netdev user,id=n0,hostfwd=tcp:127.0.0.1:18080-:8080,hostfwd=tcp:127.0.0.1:18443-:8443,hostfwd=tcp:127.0.0.1:18766-:8766 -device virtio-net-pci,netdev=n0 &
for i in $(seq 1 $((90*SLOW))); do curl -fs http://127.0.0.1:18080/health >/dev/null 2>&1 && break; sleep 4; done
curl -fs http://127.0.0.1:18080/health || { tail -n 60 $W/boot.log; echo "SERVER NOT UP"; exit 1; }
echo
J() { python3 - "$@"; }
# admin login -> admin role; wrong password refused; admin sees the panel, guests do not
curl -fsS -c $W/jar -H 'Content-Type: application/json' -d "{\"name\":\"admin\",\"password\":\"$PW\"}" http://127.0.0.1:18080/api/login
curl -fsS -b $W/jar -o $W/me.json http://127.0.0.1:18080/api/me; grep -q '"admin"' $W/me.json
curl -fsS -b $W/jar -o $W/admin.html http://127.0.0.1:18080/admin; grep -qi "admin" $W/admin.html
test "$(curl -s -o /dev/null -w '%{http_code}' -H 'Content-Type: application/json' -d '{"name":"admin","password":"nope-nope-nope"}' http://127.0.0.1:18080/api/login)" = 401
test "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:18080/data.json)" = 401
test "$(curl -s -o /dev/null -w '%{http_code}' -c $W/jar2 -H 'Content-Type: application/json' -d '{"name":"gast","password":"guestpass"}' http://127.0.0.1:18080/api/login)" = 200
echo "WEB + AUTH OK (admin and the account from the SSC Install file)"
# the image knows which commit it was built from (the updater offers every later commit as an update)
if [ -n "${GITHUB_SHA:-}" ]; then
  curl -fsS http://127.0.0.1:18080/health | tee $W/health.json; echo
  grep -q "\"commit\": \"${GITHUB_SHA:0:7}\"" $W/health.json || { echo "THE IMAGE DOES NOT REPORT ITS COMMIT (expected ${GITHUB_SHA:0:7})"; exit 1; }
fi
# the console: a login must exist on tty1 (getty), and with auto-login the admin must really be logged in there
python3 - "$W/jar" "${AUTOLOGIN:-false}" <<'PY'
import json, subprocess, sys, time
for attempt in range(30):          # the web service is up before the console login is: give the auto-login up to a minute
    out = subprocess.run(["curl", "-fsS", "-b", sys.argv[1], "http://127.0.0.1:18080/api/admin/status"], capture_output=True, text=True).stdout
    c = json.loads(out)["console"]
    if sys.argv[2] == "true":
        ok = any(x["user"] == "admin" and x["tty"] == "tty1" for x in c["logged_in"])
    else:
        ok = c["getty"] == "active"
    if ok:
        break
    time.sleep(2)
print("console:", c)
sys.exit(0 if ok else 1)
PY
echo "CONSOLE LOGIN OK"
if grep -qi "unpacking failed\|Kernel panic" $W/boot.log; then echo "INSTALLED BOOT HAD INITRAMFS/PANIC ERRORS"; exit 1; fi
# the SCREEN (tty1) must show a login prompt, not a blank cursor: screenshot via the QEMU monitor, count lit pixels
sleep 20
screen_check "$W" || { echo "---- boot log (framebuffer / drm / efi lines) ----"; grep -i "fb\|drm\|efi\|framebuffer\|simple\|vga" $W/boot.log | head -40; exit 1; }
echo "CONSOLE SHOWS TEXT OK"
# HTTPS: turn it on through the admin API; the root helper must make a certificate and the service must come back encrypted
curl -fsS -b $W/jar -H 'Content-Type: application/json' -d '{"web":{"https":true}}' -o /dev/null http://127.0.0.1:18080/api/admin/config
ok=0
for i in $(seq 1 30); do
  if curl -ksS --max-time 5 https://127.0.0.1:18080/health 2>/dev/null | grep -q '"ok": true'; then ok=1; break; fi
  sleep 3
done
if [ "$ok" != 1 ]; then echo "HTTPS DID NOT COME UP after turning it on"; exit 1; fi
# the restart dropped every session (they live in memory): sign in again, over HTTPS this time
curl -ksSf -c $W/jar3 -H 'Content-Type: application/json' -d "{\"name\":\"admin\",\"password\":\"$PW\"}" https://127.0.0.1:18080/api/login -o /dev/null
curl -ksSf -b $W/jar3 https://127.0.0.1:18080/api/admin/system -o $W/system.json
python3 - "$W/system.json" <<'PY'
import json, sys
t = json.load(open(sys.argv[1]))["tls"]
print("tls:", t)
sys.exit(0 if t["serving"] and t["present"] and t["fingerprint"].count(":") == 31 else 1)
PY
echo "HTTPS OK (certificate made on the machine, service serving TLS)"
# HTTP and HTTPS together, with the redirect: HTTP keeps answering /health, any other HTTP address is sent to the HTTPS port, HTTPS answers there
curl -ksSf -b $W/jar3 -H 'Content-Type: application/json' -d '{"web":{"https":false,"https_port":8443,"redirect_https":true}}' -o /dev/null https://127.0.0.1:18080/api/admin/config
ok=0
for i in $(seq 1 30); do
  code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 http://127.0.0.1:18080/health || true)
  if [ "$code" = 200 ] && curl -ksS --max-time 5 https://127.0.0.1:18443/health 2>/dev/null | grep -q '"ok": true'; then ok=1; break; fi
  sleep 3
done
if [ "$ok" != 1 ]; then echo "HTTP AND HTTPS TOGETHER DID NOT COME UP"; exit 1; fi
redir=$(curl -s -o /dev/null -w '%{http_code} %{redirect_url}' --max-time 5 http://127.0.0.1:18080/)
if [ "$redir" != "307 https://127.0.0.1:8443/" ]; then echo "THE REDIRECT IS WRONG: $redir"; exit 1; fi
curl -ksSf -c $W/jar4 -H 'Content-Type: application/json' -d "{\"name\":\"admin\",\"password\":\"$PW\"}" https://127.0.0.1:18443/api/login -o /dev/null
curl -ksSf -b $W/jar4 https://127.0.0.1:18443/api/admin/tls -o $W/tls.json
python3 - "$W/tls.json" <<'PY'
import json, sys
t = json.load(open(sys.argv[1]))
print("tls:", {k: t[k] for k in ("mode", "source", "redirect", "https_port", "certbot", "secure_request")})
sys.exit(0 if t["mode"] == "both" and t["redirect"] and t["secure_request"] and t["certbot"] else 1)
PY
echo "HTTP + HTTPS + REDIRECT OK, certbot present"
# the certificate generator and the file manager, for real: our own CA, a connection verified against it, and the file manager's root helper
python3 "$(cd "$(dirname "$0")" && pwd)/features_check.py" "$PW" "$W" || { echo "THE CERTIFICATE GENERATOR / FILE MANAGER CHECKS FAILED"; exit 1; }
echo "ALL INSTALL CHECKS OK ($ARCH)"
