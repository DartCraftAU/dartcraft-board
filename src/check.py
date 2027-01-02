"""Check my board: tests the Wi-Fi, the internet, the cameras and the board itself, and says in plain words what to do.

It only looks. Nothing is changed or restarted, except that a sleeping board is woken for its cameras and put back to sleep.
"""
import http.client, os, re, socket, statistics, threading, time
import urllib.parse, urllib.request

import darts, network
from common import CAMERAS, HERE, PRODUCT, log, nap, read, run, unit_id

PLAY = os.environ.get("DC_PLAY", "play.autodarts.com")              # the web page. A server near the home may answer for it
# The way a dart goes: from the board to the first, and from the second to the player's screen. Taken from what other Autodarts
# tools use, as Autodarts doesn't publish it. Timed from Perth on 28 December 2026: 276 and 281 ms, and 15 for the web page. If these ever move, the delay shows as not measured, never as a fault
ROUTE = os.environ.get("DC_ROUTE", "https://boards.ws.autodarts.com/ https://play.ws.autodarts.com/ms/v0/subscribe").split()
# The list a system update downloads too, on servers close to most homes. Upload isn't measured: that needs a server of our own
SPEEDTEST = os.environ.get("DC_SPEEDTEST", "https://deb.debian.org/debian/dists/stable/main/binary-arm64/Packages.xz")
LONGEST = 6             # seconds: a slow line isn't kept busy for long

# What counts as good. First guesses: change them here once a few real kits have been measured
WEAK_SIGNAL = -70       # dBm, closer to 0 is stronger
SLOW_ROUTER = 60        # ms
SLOW_AUTODARTS = 400    # ms there and back. The servers are in Germany, so about 280 is normal in Australia
UNSTEADY = 60           # ms from one answer to the next, on average
SLOW_NEAR = 300         # ms to the first server on the way
LOST = 0.15             # share of tries without an answer
SLOW_DOWN = 5           # Mbit a second
SLOW_CAMERA = 0.8       # share of the speed Autodarts asks for
WARM = 70               # degrees C: the BTT Pi starts slowing itself down about here
TOO_HOT = 80


def item(name, ok, value, fix=""):
    """ok: True is good, False needs attention, None could not be measured."""
    return {"name": name, "ok": ok, "value": value, "fix": fix if ok is False else ""}


def signal(dev):
    """Wi-Fi strength in dBm."""
    m = re.search(r"signal:\s*(-\d+)", run("iw", "dev", dev, "link", timeout=5)[1])
    m = m or re.search(re.escape(dev) + r":\s+\S+\s+\S+\s+(-\d+)", read("/proc/net/wireless"))
    return int(m.group(1)) if m else None


def answer_time(host, port, timeout=2):
    """How long the other side takes to answer, in ms. A refusal is an answer too. None: no answer."""
    began = time.monotonic()
    try:
        socket.create_connection((host, port), timeout=timeout).close()
    except ConnectionRefusedError:
        pass
    except OSError:
        return None
    return (time.monotonic() - began) * 1000


def answer_times(host, port, n):
    got = []
    for _ in range(n):
        got.append(answer_time(host, port))
        nap(0.2)
    good = [t for t in got if t is not None]
    return (statistics.median(good) if good else None), 1 - len(good) / n


def round_trips(url, n):
    """How long Autodarts itself takes to answer, there and back, in ms, and how much that jumps about. None: not measured.

    A server close by may pick up the call and pass it on, so the time to connect says little. The time to a real answer does."""
    to = urllib.parse.urlsplit(url)
    kind = http.client.HTTPSConnection if to.scheme == "https" else http.client.HTTPConnection
    line, got = kind(to.netloc, timeout=4), []
    try:
        for _ in range(n):
            try:
                if line.sock is None:
                    line.connect()
                began = time.monotonic()
                line.request("GET", to.path or "/", headers={"User-Agent": "dartcraft-board", "Cache-Control": "no-cache"})
                back = line.getresponse()
                took = (time.monotonic() - began) * 1000
                back.read()
                if back.status < 500:       # "not signed in" or "not found" is an answer too
                    got.append(took)
            except (OSError, http.client.HTTPException):
                line.close()
                if not got:                 # it won't start answering now
                    break
            nap(0.2)
    finally:
        line.close()
    jumps = [abs(b - a) for a, b in zip(got, got[1:])]
    return (statistics.median(got) if got else None), (statistics.mean(jumps) if jumps else 0)


def router():
    m = re.search(r"^default via (\S+)", run("ip", "-4", "route", "show", "default", timeout=5)[1], re.M)
    return m.group(1) if m else None


def download():
    """Mbit a second, or None when it could not be measured."""
    try:
        req = urllib.request.Request(SPEEDTEST, headers={"User-Agent": "dartcraft-board"})
        with urllib.request.urlopen(req, timeout=10) as r:
            began, size = time.monotonic(), 0
            while time.monotonic() - began < LONGEST:
                part = r.read1(65536)
                if not part:
                    break
                size += len(part)
            took = time.monotonic() - began
        return size * 8 / 1e6 / max(took, .001) if size > 100_000 or took >= LONGEST else None
    except (OSError, ValueError, http.client.HTTPException):
        return None


def mbit(v):
    return f"{v:.1f}" if v < 10 else f"{v:.0f}"


class Check:
    def __init__(self, net, d, care):
        self.net, self.darts, self.care = net, d, care
        self.running, self.step, self.items, self.at = False, "", [], 0.0
        self.unit, self.route = unit_id(), {}
        self.lock = threading.Lock()

    def start(self):
        with self.lock:
            if self.running or self.darts.busy or self.darts.power or self.care.job.running or self.net.mode != "online":
                return False
            self.running, self.step, self.items = True, "Starting", []
            self.darts.busy = "Checking your board"         # keeps everything else off the cameras meanwhile
        threading.Thread(target=self.go, daemon=True).start()
        return True

    def view(self):
        done = bool(self.items) and not self.running
        return {"running": self.running, "step": self.step, "items": self.items, "done": done,
                "bad": sum(i["ok"] is False for i in self.items), "text": self.text() if done else ""}

    def go(self):
        try:
            for step, work in (("Checking the Wi-Fi", self.wifi), ("Checking the internet", self.internet),
                               ("Checking the cameras", self.cameras), ("Checking the board", self.board)):
                self.step = step
                try:
                    self.items = self.items + work()
                except Exception as e:          # one odd reading must not lose the rest
                    log("check:", step, repr(e))
                    self.items = self.items + [item(step.replace("Checking the ", "").capitalize(), None, "Couldn\u2019t be checked")]
            self.at = time.time()
            log("check done:", "; ".join(f"{i['name']}: {i['value']}" + (" (!)" if i["ok"] is False else "") for i in self.items))
        finally:
            self.darts.busy, self.step, self.running = "", "", False

    # ---- the checks
    def wifi(self):
        up = network.links()
        cable = any(x["type"] == "ethernet" for x in up)
        out = []
        if cable:
            out.append(item("Connection", True, "Network cable"))
        else:
            dev = next((x["dev"] for x in up if x["type"] == "wifi"), None)
            seen = []
            for _ in range(5):
                v = signal(dev) if dev else None
                if v is not None:
                    seen.append(v)
                nap(1)
            if seen:
                v = round(statistics.median(seen))
                word = "Strong" if v >= -55 else "Good" if v >= -65 else "Fair" if v >= WEAK_SIGNAL else "Weak"
                out.append(item("Wi-Fi strength", v >= WEAK_SIGNAL, f"{word} ({v} dBm)",
                                "Move your router closer to the board, or add a Wi-Fi extender near it. A network cable is best of all."))
            else:
                out.append(item("Wi-Fi strength", None, "Couldn\u2019t be measured"))
        gate = router()
        port = next((p for p in (80, 53, 443) if answer_time(gate, p) is not None), None) if gate else None
        if port:                                # some routers never answer: that says nothing about the connection
            ms, lost = answer_times(gate, port, 15)
            bad = ms is None or ms > SLOW_ROUTER or lost > LOST
            out.append(item("Reaching your router", not bad, "No steady answer" if ms is None else f"{ms:.0f} ms" + (f", {lost:.0%} lost" if lost else ""),
                            "Restart your router. Check that cable and its plugs." if cable else
                            "Restart your router. If it stays slow, move it closer to the board or use a network cable."))
        return out

    def internet(self):
        near, lost = answer_times(PLAY, 443, 15)
        self.route = {}
        if near is None:
            return [item("Reaching Autodarts", False, "No answer",
                         "Check that other devices in your home are online, then restart your router. If they are fine, Autodarts may be down for now.")]
        trips = {urllib.parse.urlsplit(u).hostname: round_trips(u, 12) for u in ROUTE}
        self.route = {PLAY + " (nearest server)": near, **{k: v[0] for k, v in trips.items()}}
        ms = max((v for v, _ in trips.values() if v is not None), default=None)
        jumpy = max(j for _, j in trips.values()) > UNSTEADY
        gaps = (", unsteady" if jumpy else "") + (f", {lost:.0%} lost" if lost else "")
        home = near > SLOW_NEAR or lost > LOST or jumpy      # slow before it has gone far
        out = [item("Reaching Autodarts", False if lost > LOST or jumpy else None if ms is None else ms <= SLOW_AUTODARTS,
                    ("Delay couldn\u2019t be measured" if ms is None else f"{ms:.0f} ms") + gaps,
                    "Darts can take longer to show up. " +
                    ("Pause big downloads and streaming at home, then check again. If it stays like this, restart your router." if home else
                     "Your own internet answers quickly, so the delay is further away. Try again later."))]
        self.step = "Checking the internet speed"
        v = download()
        out.append(item("Internet speed", None, "Couldn\u2019t be measured") if v is None else
                   item("Internet speed", v >= SLOW_DOWN, mbit(v) + " Mbps", "Your internet is slow at the board. Pause big downloads and streaming at home, then check again. "
                                                                             "If it stays slow, ask your internet provider."))
        return out

    def cameras(self):
        d = self.darts
        slept, was_on = d.asleep, d.running()
        if d.damaged():
            return [item("Autodarts", False, "Damaged", "Open this board\u2019s main page and tap Install again.")]
        if not d.installed():
            return [item("Autodarts", None, "Not installed yet", "")]
        if was_on is None and not slept:
            return [item("Autodarts", False, "Not running", "In Settings, open Autodarts and tap Restart Autodarts. Then check again.")]
        if not was_on:
            d.wake_up()
            nap(5)
        try:
            info = d.cameras()
            if not info:
                return [item("Autodarts", False, "Not running", "In Settings, open Autodarts and tap Restart Autodarts. Then check again.")]
            found = len(info["real"])
            out = [item("Cameras found", found >= CAMERAS, f"{found} of {CAMERAS}",
                        "Unplug the kit, push every camera cable firmly into the processing unit, then plug it back in.")]
            if found >= CAMERAS and len(info["ids"]) < CAMERAS:
                out.append(item("Cameras in use", False, f"{len(info['ids'])} of {CAMERAS}", "In Settings, open Cameras and tap Check cameras."))
            rounds = []
            for _ in range(8):
                live = darts.obj(darts.api("GET", "/api/cams/stats", timeout=5)[1]).get("fps") or []
                rounds.append([v if isinstance(v, (int, float)) else 0 for v in live])
                nap(1)
            n = max(map(len, rounds))
            if not n:
                out.append(item("Camera speed", False, "No pictures", "Unplug the kit, wait 10 seconds and plug it back in. Then check again."))
            for i in range(n):
                got = [r[i] if i < len(r) else 0 for r in rounds]
                v, steady = statistics.median(got), min(got) > 0
                out.append(item(f"Camera {i + 1}", v >= info["fps"] * SLOW_CAMERA and steady,
                                ("No pictures" if v < 1 else f"{v:.0f} frames a second") + ("" if steady or v < 1 else ", stops at times"),
                                "Push its cable firmly in at both ends." if v < 1 or not steady else
                                "Make sure the light ring is on, as cameras slow down in the dark. Then try its cable in another USB port."))
            return out
        finally:
            if slept:
                d.sleep()
            elif not was_on:
                darts.api("PUT", "/api/stop")

    def board(self):
        f, s = self.care.facts(), self.darts.state()
        out = []
        if s.get("running"):
            held = {"": "", "taken": "In use on another unit", "noConnection": "Not connected"}.get(s.get("blocked", ""), "Not ready")
            ready = s["signed_in"] and s["board"] and s["calibrated"] and not held
            out.append(item("Autodarts", bool(ready), "Ready" if ready else "Not signed in" if not s["signed_in"] else "No board" if not s["board"] else held or "Not calibrated",
                            "Go to the start page and finish the setup there."))
        out.append(self.heat())
        out.append(self.power_cuts())
        out.append(item("Storage used", f["disk_free"] >= 1, f"{f['disk_used']}%", "The card is nearly full. Send us these results so we can help."))
        if f["mem"] > 90:
            out.append(item("Memory", False, f"{f['mem']}% used", "Restart the board."))
        if f["power_low"]:
            out.append(item("Power supply", False, "Too weak", "Use the power adapter that came with your kit."))
        if run("timedatectl", "show", "-p", "NTPSynchronized", "--value", timeout=5)[1].strip() == "no":
            out.append(item("Clock", False, "Not set", "Restart the board. The clock sets itself once the board is online."))
        return out

    @staticmethod
    def card():
        """What the system itself says about the card: its settings, and MB written since the board started."""
        dev = os.stat("/").st_dev
        name = os.path.basename(os.path.realpath(f"/sys/dev/block/{os.major(dev)}:{os.minor(dev)}"))
        written = read(f"/sys/fs/ext4/{name}/session_write_kbytes").strip()
        return read(f"/proc/fs/ext4/{name}/options").split(), int(written) / 1000 if written.isdigit() else None

    def power_cuts(self):
        """Is the card set up for being switched off at the wall? See system/card-safe."""
        words, _ = self.card()
        if not words:
            return item("Memory card", None, "Couldn\u2019t be checked")
        if "ro" in words:
            return item("Memory card", False, "Has a fault", "Unplug the kit, wait 10 seconds and plug it back in, so it can repair itself. If this comes back, send us these results.")
        if "data=journal" not in words:
            return item("Power cut protection", False, "Not on yet", "Restart the board in Settings, Power. Then check again. If this comes back, send us these results.")
        return item("Power cut protection", True, "On")

    def heat(self):
        seen, slowed = [], False
        for _ in range(5):
            v = self.care.temperature()
            if v:
                seen.append(v)
            slowed = self.care.slowed() or slowed
            nap(1)
        if not seen:
            return item("Temperature", None, "Couldn\u2019t be measured")
        v = round(statistics.median(seen))
        word = ", too hot" if v >= TOO_HOT else ", getting warm" if v >= WARM else ""
        return item("Temperature", v < WARM, f"{v} \u00b0C{word}" + (", slowed down to cool" if slowed else ""),
                    "Make sure nothing covers the vents on the processing unit, and keep it away from heaters and direct sun." +
                    (" Turn the kit off until it has cooled down." if v >= TOO_HOT else ""))

    # ---- for the email. No names, no addresses, no passwords
    def text(self):
        f = self.care._slow
        lines = [f"{PRODUCT}, unit {self.unit}", f"Checked {time.strftime('%Y-%m-%d %H:%M', time.localtime(self.at))}",
                 f"Software {read(os.path.join(HERE, 'VERSION')).strip()}, Autodarts {f.get('autodarts') or 'unknown'}", ""]
        mark = {True: "Good", False: "NEEDS ATTENTION", None: "Not measured"}
        lines += [f"{i['name']}: {i['value']} - {mark[i['ok']]}" for i in self.items]
        mb, up = self.card()[1], float(read("/proc/uptime", "0").split()[0]) / 3600
        if mb is not None and up:
            lines += ["", f"Written to the card: {mb:.0f} MB in {up:.1f} hours"]
        if self.route:
            lines += ["", "Autodarts delay: " + ", ".join(f"{k} {'?' if v is None else f'{v:.0f} ms'}" for k, v in self.route.items())]
        return "\n".join(lines)

