"""Wi-Fi: joins the customer's network, or opens the setup hotspot when there is none.

One thread (loop) owns the radio. The web page only leaves requests for it, so two
phones can never pull the Wi-Fi in different directions.
"""
import os, re, threading, time

from common import CFG, STATE, log, nap, run

AP, NEW, AP_IP = "dartcraft-hotspot", "dartcraft-new-wifi", "192.168.4.1"
GRACE_NEW, GRACE_BOOT, GRACE_RUNNING = 20, 60, 150   # seconds offline before the hotspot opens
RETRY_SAVED, FORCED_FOR = 180, 900


def nm(*a, timeout=60):
    return run("nmcli", *a, timeout=timeout)


def unescape(s):
    return re.sub(r"\\(.)", r"\1", s)


def rows(text):
    """nmcli -t output, where ':' and '\\' inside values are escaped."""
    for line in text.splitlines():
        if line:
            yield [unescape(x) for x in re.findall(r"(?:^|(?<=:))((?:\\.|[^:\\])*)", line)]


def devices():
    return [{"dev": r[0], "type": r[1], "up": r[2].startswith("connected"), "con": r[3]}
            for r in rows(nm("-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device")[1])
            if len(r) >= 4 and r[1] in ("wifi", "ethernet")]


def links():
    return [d for d in devices() if d["up"] and d["con"] != AP]


def wifi_dev():
    return next((d["dev"] for d in devices() if d["type"] == "wifi"), None)


def ip_of(dev):
    m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)", run("ip", "-4", "addr", "show", "dev", dev)[1])
    return m.group(1) if m else ""


def own_name():
    """The name this board really has on the network: with cable and Wi-Fi both in, it can take itself for a second board."""
    m = re.search(r'"([^"]+)"', run("busctl", "--timeout=3", "call", "org.freedesktop.Avahi", "/", "org.freedesktop.Avahi.Server", "GetHostName", timeout=6)[1])
    return m.group(1) if m else ""


def answer_for_itself():
    """Each connection answers only for its own address, so the Wi-Fi address keeps working once the cable is pulled out."""
    for name, value in (("arp_ignore", "1"), ("arp_announce", "2")):
        try:
            with open("/proc/sys/net/ipv4/conf/all/" + name, "w") as f:
                f.write(value)
        except OSError as e:
            log("network:", repr(e))


def security_kind(s):
    if not s or s == "--":
        return "open"
    for mark, kind in (("802.1X", "enterprise"), ("WPA2", "psk"), ("WPA1", "psk"), ("WPA3", "sae"), ("OWE", "owe")):
        if mark in s:
            return kind
    return "unsupported"


def hotspot_args(dev):
    sec = "802-11-wireless-security."
    return ["connection", "add", "type", "wifi", "ifname", dev, "con-name", AP, "autoconnect", "no",
            "ssid", CFG["hotspot"], "802-11-wireless.mode", "ap", "802-11-wireless.band", "bg",
            "802-11-wireless.channel", "6", "802-11-wireless.powersave", "2",
            sec + "key-mgmt", "wpa-psk", sec + "proto", "rsn", sec + "pairwise", "ccmp", sec + "group", "ccmp",
            sec + "pmf", "1", sec + "psk", CFG["hotspot_password"],
            "ipv4.method", "shared", "ipv4.addresses", AP_IP + "/24", "ipv6.method", "disabled"]


def join_args(dev, ssid, password, kind, hidden):
    a = ["connection", "add", "type", "wifi", "ifname", dev, "con-name", NEW, "autoconnect", "yes", "ssid", ssid,
         "connection.autoconnect-retries", "0", "802-11-wireless.powersave", "2",
         "802-11-wireless.hidden", "yes" if hidden else "no"]
    sec = "802-11-wireless-security."
    if kind in ("psk", "sae"):
        a += [sec + "key-mgmt", "wpa-psk" if kind == "psk" else "sae", sec + "psk", password]
    elif kind == "owe":
        a += [sec + "key-mgmt", "owe"]
    return a


class Network:
    def __init__(self):
        self.mode = "starting"      # starting, online, offline, hotspot, connecting
        self.forced = False
        self.networks, self.error, self.target = [], None, None
        self.request = None
        self.open_now = threading.Event()
        self.last_use = self.opened = self.retry_at = 0.0
        self.cable_seen = -1e9      # when a page was last open over the cable while the hotspot was up
        self.name, self.name_at, self.name_of, self.name_fixed = CFG["hostname"], 0.0, None, False
        self.tick = time.monotonic()
        self.offline_since, self.was_online = time.monotonic(), False
        self.radio = threading.Lock()
        self.scanned = 0.0

    # ---- saved networks
    def saved(self):
        return [{"uuid": r[1], "name": r[0], "active": r[3] == "yes"}
                for r in rows(nm("-t", "-f", "NAME,UUID,TYPE,ACTIVE", "connection", "show")[1])
                if len(r) >= 4 and r[2] == "802-11-wireless" and r[0] not in (AP, NEW)]

    def field(self, uuid, name):
        return unescape(nm("-g", name, "connection", "show", uuid)[1].rstrip("\n"))

    def forget(self, uuid):
        return any(s["uuid"] == uuid for s in self.saved()) and nm("connection", "delete", uuid)[0] == 0

    def scan(self, dev, want=None, tries=3):
        best = {}
        for _ in range(tries):
            out = nm("-t", "-f", "SSID,SIGNAL,SECURITY", "device", "wifi", "list", "ifname", dev, "--rescan", "yes", timeout=30)[1]
            for r in rows(out):
                if len(r) < 3 or not r[0] or r[0] == CFG["hotspot"] or r[0].startswith("DIRECT-"):
                    continue
                sig = int(r[1]) if r[1].isdigit() else 0
                if r[0] not in best or sig > best[r[0]]["signal"]:
                    best[r[0]] = {"ssid": r[0], "signal": sig, "security": security_kind(r[2])}
            if (want in best) if want else best:
                break
            nap(3)
        if best:
            self.scanned = time.monotonic()
            known = {self.field(s["uuid"], "802-11-wireless.ssid") for s in self.saved()}
            for n in best.values():
                n["known"] = n["ssid"] in known
            self.networks = sorted(best.values(), key=lambda n: (not n["known"], -n["signal"]))[:30]
        return best

    # ---- hotspot
    def open_hotspot(self, forced):
        dev = wifi_dev()
        if not dev:
            self.retry_at = time.monotonic() + 30
            return False
        run("rfkill", "unblock", "wifi")
        nm("radio", "wifi", "on")
        if not self.networks or time.monotonic() - self.scanned > 45:
            self.scan(dev)          # a single radio cannot search while it is a hotspot
        nm("connection", "delete", AP)
        rc, _, err = nm(*hotspot_args(dev))
        if rc == 0:
            rc, _, err = nm("-w", "30", "connection", "up", AP)
        if rc:
            log("hotspot failed:", err)
            nm("connection", "delete", AP)
            self.retry_at = time.monotonic() + 30
            return False
        self.mode, self.forced, self.opened = "hotspot", forced, time.monotonic()
        self.name, self.name_of = CFG["hostname"], None
        log("hotspot open", "(asked for)" if forced else "(no network)")
        return True

    def close_hotspot(self):
        nm("connection", "down", AP)
        nm("connection", "delete", AP)
        self.mode, self.forced, self.offline_since = "offline", False, time.monotonic()
        nap(2)

    def join_saved(self):
        dev, saved = wifi_dev(), self.saved()
        if dev and saved:
            seen = self.scan(dev)
            for s in saved:
                if any(d["type"] == "wifi" for d in links()):
                    return True
                if self.field(s["uuid"], "802-11-wireless.ssid") in seen or \
                        self.field(s["uuid"], "802-11-wireless.hidden") == "yes":
                    if nm("-w", "30", "connection", "up", s["uuid"], "ifname", dev)[0] == 0:
                        return True
        return bool(links())

    def join(self, req):
        ssid, password = req["ssid"], req["password"]
        from_hotspot, forced = self.mode == "hotspot", self.forced
        self.mode, self.target, self.error = "connecting", ssid, None
        nap(2)                      # the phone gets its "what happens next" page first
        if from_hotspot:
            self.close_hotspot()
            self.mode = "connecting"
        dev, err = wifi_dev(), "No Wi-Fi was found on the board."
        if dev:
            seen = self.scan(dev, want=ssid, tries=4)
            old = [s for s in self.saved() if self.field(s["uuid"], "802-11-wireless.ssid") == ssid]
            if old and not password:
                if any(nm("-w", "45", "connection", "up", s["uuid"], "ifname", dev)[0] == 0 for s in old):
                    return self.joined(ssid)
            kind = seen.get(ssid, {}).get("security")
            hidden = kind is None
            if hidden:
                kind = "psk" if password else "open"
            nm("connection", "delete", NEW)
            e = "password needed"
            if password or kind in ("open", "owe"):
                rc, _, e = nm(*join_args(dev, ssid, password, kind, hidden))
                if rc == 0:
                    rc, _, e = nm("-w", "45", "connection", "up", NEW, "ifname", dev)
                if rc == 0:         # only now is the older entry for this network replaced
                    for s in old:
                        nm("connection", "delete", s["uuid"])
                    nm("connection", "modify", NEW, "connection.id", "Wi-Fi " + ssid)
                    return self.joined(ssid)
            nm("connection", "delete", NEW)
            log("join failed:", e)
            if hidden:
                err = f"\u201c{ssid}\u201d could not be found. Check the name, or move the board closer to your router."
            elif re.search(r"secret|password|psk", e, re.I):
                err = f"The password for \u201c{ssid}\u201d was not accepted. Please try again."
            else:
                err = f"Could not connect to \u201c{ssid}\u201d. Please check the password and try again."
        self.error, self.mode, self.offline_since = err, "offline", time.monotonic()
        if from_hotspot:
            self.open_hotspot(forced)
            self.last_use = time.monotonic()
        else:
            self.join_saved()
        return False

    def joined(self, ssid):
        log("joined", ssid)
        os.sync()                   # the plug may be pulled any moment now
        self.mode, self.was_online, self.offline_since = "online", True, None
        return True

    # ---- the loop
    def step(self):
        now = time.monotonic()
        self.tick = now
        if self.request:
            req, self.request = self.request, None
            return self.join(req)
        if self.open_now.is_set():
            self.open_now.clear()
            self.last_use = now
            if self.mode == "hotspot":
                self.forced = True
            else:
                self.error = None
                self.open_hotspot(True)
            return
        up = links()
        if self.mode == "hotspot":
            idle = now - max(self.last_use, self.opened)
            if not any(d["con"] == AP and d["up"] for d in devices()):
                log("hotspot dropped, opening it again")
                if not self.open_hotspot(self.forced):
                    self.mode, self.offline_since = "offline", now
            elif idle > 20 * self.scale and any(d["type"] == "ethernet" for d in up) and (not self.forced or now - self.cable_seen < 15):
                log("network cable connected, closing the hotspot")
                self.close_hotspot()
                self.join_saved()
            elif self.forced:
                if idle > FORCED_FOR * self.scale:
                    self.close_hotspot()
                    self.join_saved()
            elif idle > RETRY_SAVED * self.scale and self.saved():
                self.close_hotspot()    # the router may be back after a power cut
                if not self.join_saved():
                    self.open_hotspot(False)
            return
        if up:
            self.mode, self.offline_since, self.was_online = "online", None, True
            return self.keep_name(up, now)
        self.mode = "offline"
        if self.offline_since is None:
            self.offline_since = now
        if now < self.retry_at:
            return
        grace = GRACE_NEW if not self.saved() else GRACE_RUNNING if self.was_online else GRACE_BOOT
        if now - self.offline_since > grace * self.scale:
            self.open_hotspot(False)

    def keep_name(self, up, now):
        """The page shows the board's real name. A name lost to its own second connection is taken back when that is gone."""
        of = sorted(d["dev"] for d in up)
        if of != self.name_of:
            self.name_of, self.name_at, self.name_fixed = of, now + 10 * self.scale, False
        elif now >= self.name_at:
            self.name_at = now + 60 * self.scale
            name = own_name()
            if name and name != CFG["hostname"] and len(up) == 1 and not self.name_fixed:
                log("asking for the name", CFG["hostname"], "again, now", name)
                self.name_fixed, self.name_at = True, now + 10 * self.scale     # once: there may really be a second board
                run("systemctl", "restart", "avahi-daemon")
            self.name = name or CFG["hostname"]

    @property
    def scale(self):
        from common import SPEED
        return SPEED

    def loop(self):
        answer_for_itself()
        nm("connection", "delete", AP)
        nm("connection", "delete", NEW)
        if os.path.exists(os.path.join(STATE, "open-hotspot")):   # unplugged three times in a row
            os.remove(os.path.join(STATE, "open-hotspot"))
            log("hotspot asked for by unplugging three times")
            self.open_now.set()
        while True:
            try:
                self.step()
            except Exception as e:      # one odd reading must never stop the board
                log("network:", repr(e))
            nap(2)
