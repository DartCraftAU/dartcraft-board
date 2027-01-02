#!/usr/bin/env python3
"""DartCraft board software: the setup hotspot, the phone pages and the settings.

Uses only Python's standard library. Runs as root from dartcraft-board.service.
Hotspot page: http://192.168.4.1    On the home network: http://dartcraft.local
"""
import json, os, re, socket, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import care, check, darts, first, network, record
from common import CFG, HERE, PRODUCT, STATE, SUPPORT, log, nap, read, unit_id

PATIENCE = 4            # seconds a page waits for news before it gets what was known last
PORT = int(os.environ.get("DC_PORT", "80"))
WWW = os.path.join(HERE, "www")
VERSION = read(os.path.join(HERE, "VERSION")).strip()
FILES = {"/": ("index.html", "text/html; charset=utf-8"), "/instrument-sans.woff2": ("instrument-sans.woff2", "font/woff2"), "/figtree.woff2": ("figtree.woff2", "font/woff2"),
         "/app.webmanifest": ("app.webmanifest", "application/manifest+json"),
         **{f"/{n}.png": (n + ".png", "image/png") for n in ("icon-180", "icon-192", "icon-512")},
         **{f"/{n}.webp": (n + ".webp", "image/webp") for n in ("kit-on", "kit-off", "cable")}}
NAMED = ("index.html", "app.webmanifest")       # these say {{product}} and {{short}} where the name goes


class Board:
    def __init__(self):
        self.net = network.Network()
        self.darts = darts.Darts()
        self.care = care.Care(self.net)
        self.darts.restart = lambda: care.autodarts_service("restart")
        self.darts.service = care.autodarts_service
        self.id = unit_id()
        self.internet = None
        self.check = check.Check(self.net, self.darts, self.care)
        self.first = first.First(self.net, lambda: self.internet, self.fresh)
        self.darts.installed, self.darts.damaged, self.darts.broken = self.first.ready, self.first.damaged, self.first.broken
        self.recorder = self.care.recorder = record.Recorder(self.net, self.darts, self.care, VERSION)
        self.care.internet = lambda: self.internet
        self.last_view = 0.0
        self.lock, self.gathering = threading.Lock(), threading.Lock()
        self.cache, self.cache_at = {}, 0.0
        self.looking = None                 # set once the look that is going on now is done

    def state(self):
        """Everything the page shows, always within a few seconds. Right after the power comes on, or when Autodarts hangs, asking
        everyone takes far longer than a page waits, and it would then say that the board can't be found."""
        self.last_view = time.monotonic()
        with self.lock:
            if self.looking is None or self.looking.is_set():
                self.looking = threading.Event()
                threading.Thread(target=self.look, args=(self.looking,), daemon=True).start()
            done = self.looking
        done.wait(PATIENCE)
        n = self.net
        if self.cache.get("mode") == n.mode:
            return self.cache
        return {"id": self.id, "version": VERSION, "host": n.name + ".local", "hotspot": CFG["hotspot"], "play": CFG["play_url"],
                "help": CFG["help_url"], "mode": n.mode if n.mode != "hotspot" else "starting", "links": [], "networks": [],
                "error": n.error, "target": n.target, "internet": self.internet, "note": "", "darts": {"running": False}, "cams": None}

    def look(self, done):
        try:
            self.collect()
        except Exception as e:
            log("state:", repr(e))
        finally:
            done.set()

    def collect(self):
        """Shared between phones, so small boards aren't kept busy."""
        with self.gathering:
            waiting = self.cache.get("darts", {}).get("running") and not self.cache["darts"].get("board")    # someone is signing in: answer quicker
            if self.cache and time.monotonic() - self.cache_at < (0.8 if waiting or self.darts.power else 2):
                return self.cache
            n = self.net
            nets = [{"type": d["type"], "ip": network.ip_of(d["dev"]), "name": re.sub(r"^Wi-Fi ", "", d["con"])} for d in network.links()]
            s = {"id": self.id, "version": VERSION, "host": n.name + ".local", "hotspot": CFG["hotspot"],
                 "play": CFG["play_url"], "help": CFG["help_url"], "mode": n.mode, "links": nets, "networks": n.networks,
                 "error": n.error, "target": n.target, "internet": self.internet, "note": self.darts.cam_note}
            if n.mode == "hotspot":
                s["hotspot_password"] = CFG["hotspot_password"]     # for "join it again": whoever sees this is already on it
            else:
                s["setup"] = self.first.view()
                s["darts"] = self.darts.state()
                c = self.darts.cameras() if s["darts"]["running"] else None
                s["cams"] = c and {"count": len(c["ids"]), "plugged": len(c["real"]), "gone": c["gone"], "size": c["size"], "live": c["live"], "fps": c["fps"]}
                if s["darts"]["running"]:
                    s["darts"] = {**s["darts"], "settling": self.darts.settling(s["darts"], c), "checking": not s["darts"]["calibrated"] and self.darts.must_check(c)}
                s["facts"] = self.care.facts()
                s["check"], s["support"] = self.check.view(), SUPPORT
                s["power"] = {"asleep": self.darts.asleep, "phase": self.darts.power}
            self.cache, self.cache_at = s, time.monotonic()
            return s

    def busy(self):
        """Not a good moment for an automatic update: someone is playing, setting up, or has the page open."""
        return bool(not self.first.ready() and self.first.phase != "damaged" or self.net.mode in ("hotspot", "connecting") or not self.darts.quiet() or self.darts.busy or self.darts.power or self.care.job.running
                    or (self.last_view and time.monotonic() - self.last_view < 300))

    def fresh(self):
        self.cache_at = 0.0

    def watch_internet(self):
        while True:
            ok = False
            if self.net.mode == "online":
                for host in ("play.autodarts.com", "connectivitycheck.gstatic.com"):
                    try:
                        socket.create_connection((host, 443), timeout=5).close()
                        ok = True
                        break
                    except OSError:
                        pass
            self.internet = ok if self.net.mode == "online" else None
            nap(20 if ok else 6)


def tell_systemd(net):
    """If the network loop ever hangs, stop saying we are fine: systemd then restarts us."""
    path = os.environ.get("NOTIFY_SOCKET")
    if not path:
        return
    s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    s.connect("\0" + path[1:] if path[0] == "@" else path)
    while True:
        if time.monotonic() - net.tick < 420:
            s.send(b"WATCHDOG=1")
        time.sleep(30)


def check_wifi(body):
    ssid, pw = body.get("ssid"), body.get("password") or ""
    if not isinstance(ssid, str) or not isinstance(pw, str) or not 1 <= len(ssid.encode()) <= 32:
        return None, "Please choose your Wi-Fi network."
    if pw and not (8 <= len(pw) <= 63 or re.fullmatch(r"[0-9a-fA-F]{64}", pw)):
        return None, "Wi-Fi passwords have at least 8 characters. Please check it."
    return {"ssid": ssid, "password": pw}, None


class Handler(BaseHTTPRequestHandler):
    board = None
    timeout = 20

    def log_message(self, *a):
        pass

    def send(self, code, body=b"", ctype="application/json", **headers):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        for k, v in {"Content-Type": ctype, "Content-Length": str(len(body)), "Cache-Control": "no-store",
                     "X-Frame-Options": "DENY", **{k.replace("_", "-"): v for k, v in headers.items()}}.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def ours(self):
        host = re.sub(r":\d+$", "", (self.headers.get("Host") or "").lower())
        me = CFG["hostname"]
        return (host == self.connection.getsockname()[0] or host in ("localhost", me)
                or bool(re.fullmatch(re.escape(me) + r"(-\d+)?\.local", host)))   # -2 when there are two boards

    def cabled(self):
        """The hotspot is open, but this page came in over a network cable."""
        return self.board.net.mode == "hotspot" and self.connection.getsockname()[0] not in (network.AP_IP, "127.0.0.1")

    def file(self, name, ctype, **headers):
        try:
            with open(os.path.join(WWW, name), "rb") as f:
                body = f.read()
            if name in NAMED:
                body = body.replace(b"{{product}}", PRODUCT.encode()).replace(b"{{short}}", PRODUCT.split()[-1].encode())
            self.send(200, body, ctype, **headers)
        except OSError:
            self.send(404)

    def do_GET(self):
        path, b = self.path.split("?")[0], self.board
        if path == "/api/hello" and self.ours():
            # The hotspot page asks this across networks, to see that the board has arrived
            return self.send(200, {"dartcraft": b.id, "mode": b.net.mode, "version": VERSION, "busy": b.busy()}, Access_Control_Allow_Origin="*")
        if self.ours():
            if path in FILES:
                if not self.cabled():
                    b.net.last_use = time.monotonic()
                # The page asks for pictures with the version in the address, so phones can keep them
                keep = {"Cache_Control": "max-age=31536000, immutable"} if "?v=" in self.path and path != "/" else {}
                return self.file(*FILES[path], **keep)
            if path == "/api/state":
                if self.cabled():       # the network thread now closes the hotspot, unless a phone is busy on it
                    b.net.cable_seen = time.monotonic()
                    return self.send(200, {**{k: v for k, v in b.state().items() if k != "hotspot_password"}, "cabled": True})
                return self.send(200, b.state())
            if path == "/report" and b.net.mode != "hotspot":
                return self.send(200, (b.care.report() + (f"\n===== Check =====\n{b.check.view()['text']}\n" if b.check.items and not b.check.running else "")).encode(), "text/plain; charset=utf-8",
                                 Content_Disposition=f'attachment; filename="dartcraft-{b.id}-report.txt"')
        if b.net.mode == "hotspot":     # a phone looking for the internet: opens the setup page by itself
            return self.send(302, b"", "text/plain", Location=f"http://{network.AP_IP}/")
        self.send(404)

    def do_POST(self):
        # Browsers only send this header from our own page, so other websites can't press the buttons
        if not self.ours() or self.headers.get("X-DartCraft") != "1":
            return self.send(403, {"error": "Not allowed"})
        try:
            body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 4096)) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self.send(400, {"error": "Bad request"})
        b, path = self.board, self.path.split("?")[0]
        if not self.cabled():
            b.net.last_use = time.monotonic()
        b.fresh()
        if path == "/api/touch":
            return self.send(200, {})
        if path == "/api/clock":
            b.care.phone_clock(body.get("now"), body.get("tz"))
            return self.send(200, {})
        if path == "/api/connect":
            req, err = check_wifi(body)
            if err:
                return self.send(400, {"error": err})
            if b.net.mode == "connecting" or b.net.request or self.cabled():
                return self.send(409, {"error": "One moment, still busy. Please try again."})
            b.net.error, b.net.request = None, req
            return self.send(200, {})
        if b.net.mode == "hotspot":     # a stranger on the hotspot can set up Wi-Fi and nothing else
            return self.send(403, {"error": "Connect to Wi-Fi first."})
        if path == "/api/scan":
            dev = network.wifi_dev()
            if dev and b.net.mode != "connecting":
                b.net.scan(dev, tries=2)
            return self.send(200, {"networks": b.net.networks, "wifi": bool(dev)})
        d = b.darts
        if path == "/api/signin":
            d.sign_in()
            b.fresh()
            return self.send(200, d.state())
        if path == "/api/check":
            ok = b.check.start()
            b.fresh()
            return self.send(200, {}) if ok else self.send(409, {"error": "One moment, still busy. Try again in a minute."})
        jobs = {"/api/board": lambda: d.use_board(str(body.get("id") or "") or None, str(body.get("name") or "")),
                "/api/cameras": lambda: (d.asleep and d.wake_up(), d.check_cameras()), "/api/calibrate": lambda: (d.asleep and d.wake_up(), d.calibrate()),
                "/api/power": d.wake_up if body.get("on") else d.sleep}
        if path in jobs:
            log("page asked for", path, "-", round(d.up_since and time.monotonic() - d.up_since or 0), "seconds after Autodarts started")
            if d.busy or d.power:
                return self.send(409, {"error": "One moment, still busy."})
            threading.Thread(target=jobs[path], daemon=True).start()
            time.sleep(0.4)
            b.fresh()
            return self.send(200, {})
        if path in ("/api/first", "/api/install"):
            ok = b.first.begin() if path == "/api/first" else b.first.install()
            b.fresh()
            return self.send(200, {}) if ok else self.send(409, {"error": "One moment, still busy. Please try again."})
        if path == "/api/do":
            ok, msg = b.care.act(str(body.get("what") or ""), body)
            if ok and body.get("what") == "auto-sleep":
                d.active_at = time.monotonic()      # the new time starts now, not when someone last played
            b.fresh()
            return self.send(200 if ok else 400, {"message": msg} if ok else {"error": msg or "That did not work."})
        self.send(404)


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], OSError):      # phones hanging up mid-page is normal
            super().handle_error(request, client_address)


def main():
    b = Handler.board = Board()
    os.makedirs(STATE, exist_ok=True)
    server = Server(("0.0.0.0", PORT), Handler)
    for work in (b.net.loop, b.watch_internet, b.darts.loop, b.first.loop,
                 lambda: care.light(b.net), care.tidy_card, care.finish_update, lambda: tell_systemd(b.net)):
        threading.Thread(target=work, daemon=True).start()
    try:
        b.recorder.begin()
    except Exception as e:          # a log that can't be kept is no reason not to start
        print("record:", repr(e), flush=True)
    log("DartCraft board", b.id, "software", VERSION)
    server.serve_forever()


if __name__ == "__main__":
    main()
