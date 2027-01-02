#!/bin/bash
# Puts this version's system pieces in place. Run by setup.sh and by every update. Safe to repeat.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
chmod 755 board.py install.sh system/three-times system/autodarts-update system/firstboot system/dartcraft-update system/dartcraft-image system/system-update system/card-safe system/two-copies
# put <file>: writes what comes in to that file, whole or not at all. It is on the card before it takes the old one's place, so
# pulling the plug can't leave an empty file: with an empty service file the board would never start again
put() {
  local new="$1.dartcraft-new"
  cat >"$new"; chmod 644 "$new"
  if cmp -s "$new" "$1"; then rm -f "$new"; else sync "$new"; mv -f "$new" "$1"; fi
}
for f in system/*.service system/*.timer; do put "/etc/systemd/system/$(basename "$f")" <"$f"; done
ln -sfn /opt/dartcraft/current/system/dartcraft-image /usr/local/sbin/dartcraft-image

# While on the hotspot every address leads to the setup page, so phones open it by themselves
install -d /etc/NetworkManager/dnsmasq-shared.d
echo "address=/#/192.168.4.1" | put /etc/NetworkManager/dnsmasq-shared.d/dartcraft.conf

# Logs stay in memory: less wear on the SD card
install -d /etc/systemd/journald.conf.d /etc/systemd/system.conf.d
printf '[Journal]\nStorage=volatile\nRuntimeMaxUse=24M\n' | put /etc/systemd/journald.conf.d/dartcraft.conf
# If the whole board ever freezes, the chip restarts it
printf '[Manager]\nRuntimeWatchdogSec=14\n' | put /etc/systemd/system.conf.d/dartcraft.conf

# Not needed for darts. Masked, so a system update can't switch them on again: a second copy of the log, a helper for
# automatic updates that never run here, and on a BTT Pi its start script for 3D printers and the one that puts the lights back
# as they were: two of those "lights" are the power of the Wi-Fi chip, which can lock up from it (armbian/build#10241)
for u in rsyslog.service syslog.socket unattended-upgrades.service $([ ! -f /boot/scripts/btt_init.sh ] || echo rc-local.service armbian-led-state.service); do
  systemctl disable --now "$u" >/dev/null 2>&1 || true
  systemctl mask "$u" >/dev/null 2>&1 || true
done
systemctl reset-failed rc-local.service 2>/dev/null || true
# The cameras' microphones are never switched on: nothing here listens
echo 'ACTION=="add", SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_interface", ATTR{bInterfaceClass}=="01", ATTR{authorized}="0"' |
  put /etc/udev/rules.d/90-dartcraft-no-microphones.rules
udevadm control --reload 2>/dev/null || true

# The parts the board needs to start are never changed by a system update
system/system-update hold || echo "could not lock the start-up files"

# A card with two system copies: a system that can't finish starting tries again by itself instead of waiting for a keyboard, and
# after a few tries the other copy takes over
[ ! -e /etc/dartcraft/two-copies ] || system/two-copies restarts || echo "the restart rules could not be set"

# Ready for being switched off at the wall, at any moment
system/card-safe || echo "the memory card could not be fully protected"

python3 -m compileall -q . || true
systemctl daemon-reload || true
systemctl enable dartcraft-board.service dartcraft-three-times.service dartcraft-firstboot.service dartcraft-update-check.timer \
  dartcraft-data.service dartcraft-copies.service
systemctl try-restart dartcraft-update-check.timer dartcraft-autodarts-update.timer || true     # picks up a changed schedule, leaves a switched off one alone
sync
