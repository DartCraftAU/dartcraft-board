#!/bin/bash
# DartCraft board setup. Turns a fresh SD card into a DartCraft Autodarts board.
#
# For a Raspberry Pi 3B, 3B+, 4 or 5 (Raspberry Pi OS Lite, 64-bit) or a BTT Pi (its Debian "minimal" image).
# On the board, with a network cable plugged in:
#   curl -fsSL https://raw.githubusercontent.com/DartCraftAU/dartcraft-board/main/setup.sh | sudo bash
# It installs the latest version released to everyone. Safe to run again.

main() {
set -uo pipefail

# ---- things you may want to change -----------------------------------------------------------
SERVER="${DC_SERVER:-https://github.com/DartCraftAU/dartcraft-board/releases/latest/download}"   # where the software comes from
UPDATE_URL="https://updates.dartcraft.com.au"   # where boards look for updates. It forwards to the address above
HOTSPOT="DartCraft-Setup"         # the same on every board, so one printed card fits all
HOTSPOT_PASSWORD="darts1234"
HOSTNAME_="dartcraft"             # http://dartcraft.local
AD_USER="autodarts"
WIFI_COUNTRY="AU"
TIMEZONE="Australia/Perth"        # the customer's phone corrects this by itself
# ----------------------------------------------------------------------------------------------

[ "$(id -u)" -eq 0 ] || { echo "Please run it with sudo."; exit 1; }
case "$(uname -m)" in aarch64|x86_64) ;; *) echo "This needs a 64-bit system. In Raspberry Pi Imager choose Raspberry Pi OS Lite (64-bit)."; exit 1 ;; esac
command -v apt-get >/dev/null || { echo "This needs a Debian based system."; exit 1; }
mkdir -p /var/lib/dartcraft /etc/dartcraft
exec > >(tee /var/lib/dartcraft/setup.log) 2>&1
export DEBIAN_FRONTEND=noninteractive
PROBLEMS=()
problem() { echo "PROBLEM: $*"; PROBLEMS+=("$*"); }
step() { printf '\n== %s\n' "$*"; }
APT=(apt-get -y -q -o DPkg::Lock::Timeout=300 -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold)

step "1 of 6  Updating the system (the slowest part)"
timedatectl set-timezone "$TIMEZONE" || true
"${APT[@]}" update || problem "could not get the package list"
# BTT boards only: keep BTT's own kernel and boot loader. A system update could swap them for ones that don't
# start on this board. New ones come with a new card image instead. A Raspberry Pi skips this.
if [ -f /boot/armbianEnv.txt ]; then
  KERNEL=$(dpkg-query -W -f '${db:Status-Abbrev} ${Package}\n' 'linux-image-*' 'linux-dtb-*' 'linux-u-boot-*' 'armbian-bsp-*' 2>/dev/null |
    awk '$1 ~ /^.i/ {print $2}')
  # shellcheck disable=SC2086
  if [ -n "$KERNEL" ] && apt-mark hold $KERNEL; then echo "  kernel locked"; else problem "could not lock the BTT kernel"; fi
fi
"${APT[@]}" upgrade || problem "system update failed"
"${APT[@]}" install network-manager dnsmasq-base avahi-daemon nftables iw rfkill wireless-regdb python3 curl ca-certificates \
  usbutils rsync dosfstools mtools xz-utils fdisk cloud-guest-utils e2fsprogs openssh-server || problem "packages failed to install"

step "2 of 6  Switching off what a dartboard doesn't need"
for u in bluetooth hciuart ModemManager triggerhappy cups cups-browsed rpcbind rpcbind.socket nfs-client.target bluealsa openvpn vnstat \
         man-db.timer apt-daily.timer apt-daily-upgrade.timer e2scrub_all.timer NetworkManager-wait-online; do
  systemctl disable --now "$u" >/dev/null 2>&1 && echo "  off: $u"
done
[ -d /etc/cloud ] && touch /etc/cloud/cloud-init.disabled     # its job was done on the first start
# BTT's own start script connects to an empty Wi-Fi name and disturbs ours: only when a name is set
if [ -f /boot/scripts/btt_init.sh ]; then
  sed -i 's|^\./connect_wifi\.sh &|grep -qE "^WIFI_SSID=.?[A-Za-z0-9]" /boot/system.cfg \&\& ./connect_wifi.sh \&|' /boot/scripts/btt_init.sh
fi

step "3 of 6  Name and Wi-Fi country"
hostnamectl set-hostname "$HOSTNAME_" || echo "$HOSTNAME_" >/etc/hostname
sed -i '/^127\.0\.1\.1/d' /etc/hosts; echo "127.0.1.1 $HOSTNAME_" >>/etc/hosts
if command -v raspi-config >/dev/null; then raspi-config nonint do_wifi_country "$WIFI_COUNTRY" || problem "could not set the Wi-Fi country"; fi
echo "options cfg80211 ieee80211_regdom=$WIFI_COUNTRY" >/etc/modprobe.d/dartcraft-wifi.conf
rfkill unblock wifi 2>/dev/null || true
sed -i 's/^#\?publish-aaaa-on-ipv4=.*/publish-aaaa-on-ipv4=no/' /etc/avahi/avahi-daemon.conf || true
systemctl enable --now avahi-daemon >/dev/null 2>&1; systemctl restart avahi-daemon || true

step "4 of 6  Installing Autodarts"
id "$AD_USER" >/dev/null 2>&1 || useradd -m -s /bin/bash "$AD_USER"
usermod -aG video "$AD_USER"
AD_HOME=$(getent passwd "$AD_USER" | cut -d: -f6); AD_UID=$(id -u "$AD_USER")
loginctl enable-linger "$AD_USER" || problem "Autodarts may not start by itself"
for _ in $(seq 30); do [ -S "/run/user/$AD_UID/bus" ] && break; sleep 1; done
as_user() { runuser -u "$AD_USER" -- env HOME="$AD_HOME" USER="$AD_USER" LOGNAME="$AD_USER" XDG_RUNTIME_DIR="/run/user/$AD_UID" PATH="$AD_HOME/.local/bin:/usr/local/bin:/usr/bin:/bin" NO_COLOR=1 "$@"; }
if [ ! -x "$AD_HOME/.local/share/autodarts/autodarts" ]; then
  for n in 1 2 3; do
    as_user bash -c 'cd ~ && set -o pipefail; curl -fsSL https://autodarts.sh | bash -s -- --headless' </dev/null && break
    echo "Try $n did not work"; sleep 10
  done
fi
if [ -x "$AD_HOME/.local/share/autodarts/autodarts" ]; then
  as_user systemctl --user is-enabled -q autodarts.service 2>/dev/null || as_user "$AD_HOME/.local/bin/autodarts" service install </dev/null || true
  as_user systemctl --user enable --now autodarts.service || problem "the Autodarts service did not start"
else
  problem "Autodarts did not install"
fi

step "5 of 6  Installing the DartCraft software"
python3 - "$UPDATE_URL" "$HOTSPOT" "$HOTSPOT_PASSWORD" "$HOSTNAME_" "$AD_USER" <<'PY'
import json, sys
a = sys.argv[1:]
keys = ("update_url", "hotspot", "hotspot_password", "hostname", "user")
json.dump(dict(zip(keys, a)), open("/etc/dartcraft/board.json", "w"), indent=1)
PY
chmod 600 /etc/dartcraft/board.json
T=$(mktemp -d)
if curl -fsSL "$SERVER/release.json" -o "$T/r.json"; then
  read -r VER FILE SUM < <(python3 -c 'import json,sys;r=json.load(open(sys.argv[1]));print(r["version"],r["file"],r["sha256"])' "$T/r.json")
  if curl -fsSL "$SERVER/$FILE" -o "$T/p.tar.gz" && echo "$SUM  $T/p.tar.gz" | sha256sum -c --quiet; then
    D=/opt/dartcraft/releases/$VER
    rm -rf "$D.new"; mkdir -p "$D.new"
    tar -xzf "$T/p.tar.gz" -C "$D.new" --no-same-owner && rm -rf "$D" && mv "$D.new" "$D"
    ln -sfn "$D" /opt/dartcraft/.current.new && mv -Tf /opt/dartcraft/.current.new /opt/dartcraft/current
    bash "$D/install.sh" || problem "the DartCraft software did not install"
    systemctl enable --now dartcraft-autodarts-update.timer
    systemctl restart dartcraft-board.service
  else problem "the DartCraft download was damaged"; fi
else problem "could not reach $SERVER"; fi
rm -rf "$T"

step "6 of 6  Checking"
ok=no; for _ in $(seq 30); do curl -fs -o /dev/null http://127.0.0.1/api/hello && { ok=yes; break; }; sleep 2; done
[ $ok = yes ] || problem "the setup page does not answer"
ok=no; for _ in $(seq 45); do curl -fs -o /dev/null http://127.0.0.1:3180/api/system && { ok=yes; break; }; sleep 2; done
[ $ok = yes ] || problem "Autodarts does not answer"
nmcli -t -f TYPE device | grep -qx wifi || problem "no Wi-Fi adapter found"
sync
if [ ${#PROBLEMS[@]} -gt 0 ]; then
  printf '\nFINISHED WITH PROBLEMS:\n'; printf '  %s\n' "${PROBLEMS[@]}"
  echo "The full log is in /var/lib/dartcraft/setup.log"; exit 1
fi
cat <<DONE

ALL GOOD. DartCraft board software $VER is running.
Try it the way a customer would:
  1. sudo poweroff, unplug the network cable, then plug the power back in
  2. On your phone, join the Wi-Fi $HOTSPOT (password $HOTSPOT_PASSWORD) and follow the page
With the cable plugged in, it's also at http://$HOSTNAME_.local
When you're happy with it:  sudo dartcraft-image   makes the card image for all your boards
DONE
}
main "$@"
