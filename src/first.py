"""The first setup's Autodarts step. Autodarts isn't on the card a kit ships with: the owner installs it here, with one
button, from Autodarts' own installer. Before that, the board gets the newest DartCraft software by itself."""
import glob, json, os, platform, re, shutil, signal, subprocess, tempfile, threading, time, urllib.request

import care
from common import HERE, SPEED, STATE, log, nap, read, read_json, run

INSTALLER = os.environ.get("DC_INSTALLER", "https://autodarts.sh")
NEWEST = os.environ.get("DC_NEWEST", "https://releases.autodarts.com/headless/downloads/latest.stable.json")
API = os.environ.get("DC_AUTODARTS", "http://127.0.0.1:3180")
PRESSED = os.path.join(STATE, "autodarts-installing")       # there from the press until Autodarts runs: a power cut carries on
TRIED = os.path.join(STATE, "first-update")                 # the version this board already tried to update to
STUCK = 75                      # seconds without a single new byte: the internet is gone
NO_INTERNET = "Your internet dropped out. Check your router is on, then try again."
TRY_LATER = "Autodarts couldn\u2019t be installed just now. Please try again in a few minutes."


def remove(path):
    if os.path.lexists(path):
        os.remove(path)


def download_size():
    """How big the download is, from Autodarts' own list. 0 when that can't be read: the number then goes by time."""
    try:
        with urllib.request.urlopen(urllib.request.Request(NEWEST, headers={"User-Agent": "Mozilla/5.0"}), timeout=15) as r:
            platforms = json.loads(r.read(500000))["platforms"]
        files = platforms["linux-" + {"aarch64": "arm64", "x86_64": "amd64"}[platform.machine()]]["files"]
        return max(int(f.get("size") or 0) for f in files)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        log("autodarts size not known:", repr(e))
        return 0


class First:
    def __init__(self, net, internet, fresh=lambda: None):
        self.net, self.internet, self.fresh = net, internet, fresh
        self.phase, self.percent, self.error, self.again = "", 0.0, "", False
        self.go = threading.Event()
        self.lock = threading.Lock()
        if self.installed() and not os.path.exists(PRESSED):
            self.phase = "done"

    # ---- facts
    @staticmethod
    def home():
        u = care.account()
        return u.pw_dir if u else None

    def installed(self):
        h = self.home()
        return h is None or os.access(h + "/.local/share/autodarts/autodarts", os.X_OK)

    def ready(self):
        """Autodarts is there, so everything else may count on it."""
        return self.phase == "done"

    def view(self):
        return None if self.ready() else {"phase": self.phase, "percent": round(self.percent), "error": self.error}

    def set(self, phase, error=""):
        self.phase, self.error = phase, error
        self.fresh()

    # ---- the page
    def begin(self):
        """The page has reached this step. Not earlier: an update in the middle of choosing Wi-Fi would be in the way."""
        self.go.set()
        return True

    def install(self):
        with self.lock:
            if self.phase == "installing":
                return True
            if self.phase not in ("ready", "failed"):
                return False
            open(PRESSED, "w").close()
            self.percent = 0.0
            self.set("installing")
        threading.Thread(target=self.work, daemon=True).start()
        return True

    # ---- in the background
    def loop(self):
        if self.ready():
            return
        if os.path.exists(PRESSED):         # switched off halfway: carry on by itself
            self.set("installing")
            for _ in range(60):
                if self.internet():
                    break
                nap(2)
            return self.work()
        self.go.wait()
        while not (self.net.mode == "online" and self.internet()):
            nap(1)
        try:
            self.own_update()
        except Exception as e:              # never a reason to stop the setup
            log("first update:", repr(e))
        self.set("ready")

    def own_update(self):
        if os.path.exists(care.NO_AUTO):
            return
        self.set("checking")
        run(care.UPDATER, "check", timeout=90)
        new, now = read_json(os.path.join(STATE, "update.json")).get("latest"), read(os.path.join(HERE, "VERSION")).strip()
        if not care.wanted(new, now) or care.lower(new, now) or read(TRIED).strip() == new:     # never back to a version from before this step
            return
        with open(TRIED, "w") as f:         # one go: a version that doesn't work can't hold up the setup
            f.write(new)
        log("first setup: updating to", new)
        self.set("updating")
        if run("systemctl", "start", "--no-block", "dartcraft-update.service")[0]:
            return
        end = time.monotonic() + 420 * SPEED        # normally this program is restarted in the middle of this
        while time.monotonic() < end:
            nap(5)
            if run("systemctl", "show", "dartcraft-update.service", "-p", "ActiveState", "--value")[1].strip() != "activating":
                return

    def work(self):
        try:
            why = self.try_install()
        except Exception as e:
            log("autodarts install:", repr(e))
            why = TRY_LATER
        remove(PRESSED)
        if why:
            self.again = True
            log("autodarts install failed:", why)
            return self.set("failed", why)
        self.percent = 100
        self.fresh()
        log("autodarts installed")
        nap(3)                              # long enough to see it arrive
        self.set("done")

    def up_to(self, top, per_second):
        """No way to measure this part: move on slower and slower, and never past the top."""
        self.percent = max(self.percent, min(top, self.percent + (top - self.percent) * per_second))

    def answers(self):
        try:
            return urllib.request.urlopen(API + "/api/system", timeout=3).status == 200
        except OSError:
            return False

    def try_install(self):
        """Returns what to tell the owner, or nothing when Autodarts runs."""
        self.percent = max(self.percent, 1)
        if not self.installed() or self.again:
            if not self.internet():
                return NO_INTERNET
            if not self.download():
                return TRY_LATER if self.internet() else NO_INTERNET
        self.percent = max(self.percent, 85)
        u = care.account()
        user = lambda *a: run(*care.as_user("systemctl", "--user", *a), timeout=90)
        run("loginctl", "enable-linger", u.pw_name)
        for _ in range(20):
            if os.path.exists(f"/run/user/{u.pw_uid}/bus"):
                break
            nap(1)
        if user("is-enabled", "-q", "autodarts.service")[0]:
            run(*care.as_user(u.pw_dir + "/.local/bin/autodarts", "service", "install"), timeout=90)
            user("daemon-reload")
        user("enable", "autodarts.service")
        code, _, err = user("restart", "autodarts.service")
        if code:
            log("autodarts service:", err)
        for _ in range(90):
            if self.answers():
                return ""
            self.up_to(99, .04)
            nap(2)
        return "Autodarts is installed but didn\u2019t start. Please try again."

    def download(self):
        u, share = care.account(), self.home() + "/.local/share/"
        parts = lambda: glob.glob(share + ".autodarts.download.*")
        for old in parts() + glob.glob(share + "autodarts.new.*"):      # left behind by a power cut
            shutil.rmtree(old, ignore_errors=True) if os.path.isdir(old) else remove(old)
        size, got, seen = download_size(), 0, False
        with tempfile.TemporaryFile("w+", errors="replace") as out:
            p = subprocess.Popen(care.as_user("bash", "-c", "cd ~ && set -o pipefail; curl -fsSL \"$1\" | bash -s -- --headless", "_", INSTALLER),
                                 stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
            moved = began = time.monotonic()
            while p.poll() is None:
                nap(.5)
                now, have = time.monotonic(), sum(os.path.getsize(f) for f in parts() if os.path.isfile(f))
                if have != got:
                    got, moved, seen = have, now, seen or have > 0
                if have and size:
                    self.percent = max(self.percent, 3 + 72 * min(1, have / size))
                else:
                    self.up_to(82 if seen else 3 if size else 75, .02)
                if now - moved > (STUCK if have or not seen else 240) * SPEED or now - began > 1800 * SPEED:
                    log("autodarts installer is stuck, stopping it")
                    try:
                        os.killpg(p.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    p.wait()
                    break
            out.seek(0)
            last = [re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", l).strip() for l in out.read().splitlines() if l.strip()][-6:]
        log("autodarts installer answer", p.returncode, "|", " / ".join(last))
        return p.returncode == 0 and self.installed()
