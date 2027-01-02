"""Two logs for finding faults, both on the card because everything else is forgotten when the power goes.

The small one is always on: a line every five minutes, and a line whenever something happens. It is written in batches,
at most 96 times a day plus once a minute while things go wrong, and its oldest half is thrown away when it is full.
The detailed one is switched on by the owner under More, and switches itself off after an hour."""
import glob, json, os, re, signal, threading, time

import check, common, darts
from common import CAMERAS, SPEED, STATE, clean, log, quiet_log, read, run

DIR = os.path.join(STATE, "log")
SMALL, OLDER, DETAIL = (os.path.join(DIR, n) for n in ("small.txt", "small-older.txt", "detailed.txt"))
SMALL_MAX = 150_000         # bytes in each of the two files: together about a week of a board that is always on
DETAIL_MAX = 4_000_000      # bytes: a detailed log that grows faster than expected stops here
DETAIL_MINUTES = 60
LINE, BATCH = 300 * SPEED, 900 * SPEED      # seconds between the small log's lines, and between writing them to the card
SOON = 60 * SPEED           # something happened: on the card within a minute, as the owner may pull the plug next
LOOK, WATCH = 5 * SPEED, 0.5 * max(SPEED, 0.1)      # detailed: seconds between measurements, and between looks at the darts
KERNEL = re.compile(r"usb .*(disconnect|new .*device|not respond|reset|error)|uvcvideo.*(error|fail|non-zero)|i/o error|ext4-fs (error|warning)|mmc\d.*(error|timeout|crc)"
                    r"|out of memory|oom-kill|killed process|under-?voltage|thermal|segfault|hung task|rcu.*stall|oops|panic|watchdog", re.I)

# What every healthy start says, and what would otherwise look like trouble
NORMAL = re.compile(r"command line:|new usb device (found|strings)|registered thermal governor|watchdog.*(enabled|running|disabled|registered|using)|using .*watchdog", re.I)
HEARD = os.path.join(os.environ.get("DC_RUN", "/run"), "dartcraft-log")      # there once the system's start-up lines of this start were read


def uptime():
    return float((read("/proc/uptime") or "0").split()[0])


def stamp(at=None):
    """The clock is wrong until the internet has set it, so the time since the start is there as well. at: seconds since the start."""
    up = uptime() if at is None else at
    return time.strftime("%d %b %H:%M:%S", time.localtime(time.time() - (0 if at is None else max(0, uptime() - at)))) + f" +{int(up // 3600)}:{int(up // 60 % 60):02}:{int(up % 60):02}"


def add(path, text):
    """False when the card won't take it. Logging must never get in the way of playing."""
    try:
        os.makedirs(DIR, exist_ok=True)
        with open(path, "a", encoding="utf-8", errors="replace") as f:
            f.write(text)
        return True
    except OSError:
        return False


def size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def busy_ticks():
    """Processor time so far: (working, all) for every core together and each on its own."""
    out = []
    for l in read("/proc/stat").splitlines():
        if l.startswith("cpu"):
            v = [int(x) for x in l.split()[1:9]]
            out.append((sum(v) - v[3] - v[4], sum(v)))
    return out


def share(before, now):
    return [round(100 * (n[0] - b[0]) / max(1, n[1] - b[1])) for b, n in zip(before, now)]


def plugged():
    """How many USB cameras the system sees. The chip's own video parts don't count."""
    return len({d for d in (os.path.realpath(p + "/device") for p in glob.glob("/sys/class/video4linux/video*")) if "/usb" in d})


def own_ticks(pid):
    try:
        v = read(f"/proc/{pid}/stat").rpartition(")")[2].split()
        return int(v[11]) + int(v[12])
    except (IndexError, ValueError):
        return 0


def dart(t):
    """One dart in a few words: DART T20, 60 points, at x 0.01 y 0.61."""
    try:
        odd = [k for k in ("bouncer", "cheated", "failed") if t.get(k)]
        return (f"DART {t['segmentName']}, {t['points']} point{'' if t['points'] == 1 else 's'}, at x {t['coordsX']:.2f} y {t['coordsY']:.2f}, {t.get('method')}" + (", " + " ".join(odd).upper() if odd else ""))
    except (AttributeError, KeyError, TypeError, ValueError):      # a new Autodarts may say it another way
        return "DART " + clean(json.dumps(t, separators=(",", ":")))[:300]


class Recorder:
    def __init__(self, network, board_darts, care, version):
        self.net, self.darts, self.care, self.version = network, board_darts, care, version
        self.lock = threading.RLock()
        self.small, self.detail = [], []
        self.urgent = None          # when something happened that isn't on the card yet
        self.left = 0               # minutes the detailed log still runs
        self.cursor, self.said = "", {}
        self.sig, self.sig_at = None, -1e9
        self.pid, self.pid_at = 0, -1e9
        self.going = threading.Event()
        common.listeners.append(self.heard)

    # ---- writing
    def heard(self, text):
        """Everything this software says about itself. The same words again within ten minutes are left out."""
        now = time.monotonic()
        with self.lock:
            if now - self.said.get(text, -1e9) < 600 * SPEED:
                return self.fine(text)
            self.said = {k: t for k, t in self.said.items() if now - t < 600 * SPEED}
            self.said[text] = now
        self.note(text)

    def note(self, text, urgent=True, at=None):
        line = f"{stamp(at)}  {clean(str(text))[:400]}"
        with self.lock:
            self.small = (self.small + [line])[-500:]
            if self.left:
                self.detail.append(line)
            if urgent and self.urgent is None:
                self.urgent = time.monotonic()

    def fine(self, text):
        with self.lock:
            if self.left:
                self.detail.append(f"{stamp()}  {text}")

    def save_small(self):
        with self.lock:
            lines, self.small, self.urgent = self.small, [], None
            if not lines:
                return
            if size(SMALL) > SMALL_MAX:
                try:
                    os.replace(SMALL, OLDER)
                except OSError:
                    return
            add(SMALL, "\n".join(lines) + "\n")

    def save_detail(self, minute=False):
        with self.lock:
            lines, self.detail = self.detail, []
            if minute:
                lines.append("# minute")        # counted at a start: the hour goes on where it was
            if lines and not add(DETAIL, "\n".join(lines) + "\n"):
                self.left = 0
                self.going.clear()

    def save(self):
        self.save_small()
        self.save_detail()

    # ---- the detailed log, on and off
    def start(self):
        with self.lock:
            if self.left:
                return
            for f in (DETAIL,):
                if os.path.exists(f):
                    os.remove(f)
            self.detail, self.left, self.cursor = [], DETAIL_MINUTES, ""
            self.note("detailed log on, software " + self.version, urgent=False)
            self.save_detail()
            self.going.set()

    def stop(self, why="by the owner"):
        if not self.left:
            return
        self.journal()
        with self.lock:
            if not self.left:
                return
            self.note("detailed log off, " + why, urgent=False)
            self.detail.append("# end")
            self.save_detail()
            self.left = 0
            self.going.clear()

    def carry_on(self):
        """After a restart: the detailed log goes on for what was left of its hour."""
        if not size(DETAIL):
            return
        with open(DETAIL, encoding="utf-8", errors="replace") as f:
            marks = [l.strip() for l in f if l.startswith("# ")]
        if "# end" in marks:
            return
        add(DETAIL, "\n")           # the plug may have been pulled in the middle of a line
        self.left = max(1, DETAIL_MINUTES - marks.count("# minute"))
        self.note(f"detailed log goes on after a restart, {self.left} minutes left", urgent=False)
        self.going.set()

    def view(self):
        return {"on": bool(self.left), "left": self.left, "kept": not self.left and size(DETAIL) > 0}

    def forget(self):
        """Factory reset."""
        with self.lock:
            self.left, self.small, self.detail = 0, [], []
            self.going.clear()
            for f in (SMALL, OLDER, DETAIL):
                if os.path.exists(f):
                    os.remove(f)

    def summary(self, text):
        """The first thing to read: what stands out in both logs."""
        def numbers(what):
            return [int(x) for x in re.findall(what, text)]
        heat, cpu, wifi, free = numbers(r", temp (\d+)"), numbers(r"\+(?!0:0[0-2]:)\S+  cpu (\d+)%"), numbers(r"wifi (-\d+) dBm"), numbers(r", free (\d+) MB")
        cams = [[int(x) for x in c.split("/")] for c in re.findall(r"cams (\d+(?:/\d+)+)", text)]
        on = [c for c in cams if max(c)]         # all at 0: the cameras are resting
        count = lambda what: len(re.findall(what, text))
        last = text.partition("===== Detailed log")[0]
        seen = lambda what: len(re.findall(what, last))
        rows = [("Hottest", f"{max(heat)} \u00b0C" + (", slowed down to cool" if " SLOWED" in text else "") if heat else "not measured"),
                ("Cameras plugged in now", f"{plugged()} of {CAMERAS}"), ("Busiest, not counting the start", f"{max(cpu)}% of the processor" if cpu else "not measured"),
                ("Least free memory", f"{min(free)} MB" if free else "not measured"),
                ("Weakest Wi-Fi", f"{min(wifi)} dBm" + (", weak" if min(wifi) < -70 else "") if wifi else "no Wi-Fi measured"),
                ("Slowest camera in use", f"{min(min(c) for c in on)} pictures a second" if on else "cameras not in use"),
                ("Times a camera was slow or missing", sum(min(c) < 20 for c in on)),
                ("Internet lost", seen(r"internet NO")), ("Switched off at the wall, or stopped suddenly", seen(r"Before this the power went off")),
                ("USB unplugged", seen(r"USB disconnect")), ("Memory card errors", seen(r"(?i)system: .*(ext4-fs (error|warning)|i/o error|mmc\d.*(error|timeout|crc))")),
                ("Darts in the detailed log", count(r"DART ") if size(DETAIL) else "no detailed log")]
        return "===== Summary =====\n" + "\n".join(f"{a}: {b}" for a, b in rows) + "\n"

    def text(self):
        """For the report."""
        self.save()
        small = (read(OLDER) + read(SMALL)).strip()
        out = f"===== Last days =====\n{small}\n"
        if size(DETAIL):
            out += f"\n===== Detailed log =====\n{read(DETAIL).strip()}\n"
        return out.replace("\0", "")

    # ---- measuring
    def measure(self, before):
        """One line of numbers, mostly from files the system keeps anyway."""
        now = busy_ticks()
        mem = dict(re.findall(r"^(MemAvailable|SwapFree|SwapTotal):\s+(\d+)", read("/proc/meminfo"), re.M))
        if time.monotonic() - self.sig_at > 28 * SPEED:     # this one does start a small program
            dev = next((p.split("/")[4] for p in glob.glob("/sys/class/net/*/phy80211")), None)
            self.sig, self.sig_at = check.signal(dev) if dev else None, time.monotonic()
        speed = read("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq").strip()
        words = [f"cpu {share(before, now)[0] if before else 0}%", f"temp {self.care.temperature() or '?'}" + (" SLOWED" if self.hot() else ""),
                 f"free {int(mem.get('MemAvailable', 0)) // 1024} MB", f"load {read('/proc/loadavg').split(' ')[0]}"]
        if int(mem.get("SwapTotal", 0)) > int(mem.get("SwapFree", 0)):
            words.append(f"swap {(int(mem['SwapTotal']) - int(mem['SwapFree'])) // 1024} MB")
        if self.sig:
            words.append(f"wifi {self.sig} dBm")
        if speed.isdigit():
            words.append(f"{int(speed) // 1000} MHz")
        return words, now

    @staticmethod
    def hot():
        return any("cpu" in read(p + "/type") and read(p + "/cur_state", "0").strip() not in ("", "0")
                   for p in glob.glob(common.THERMAL + "/cooling_device*"))

    def scoring(self):
        """What Autodarts says about the cameras and its connection."""
        code, a = darts.api("GET", "/api/system", timeout=4)
        if code == 0:
            return ["autodarts no answer"]
        s = darts.obj(darts.obj(a).get("status"))
        fps = darts.obj(darts.api("GET", "/api/cams/stats", timeout=4)[1]).get("fps") or []
        words = ["cams " + ("/".join(str(round(x)) if isinstance(x, (int, float)) else "?" for x in fps) or "off")]
        if s.get("cloud") not in (None, "connected"):
            words.append(f"autodarts {s.get('cloud')} {s.get('cloudRefusal') or ''}".strip())
        if plugged() < CAMERAS:
            words.append(f"only {plugged()} cameras plugged in")
        if s.get("calibrated") is False:
            words.append("not calibrated")
        return words

    # ---- always on
    def loop(self):
        try:
            self.carry_on()
        except OSError:
            pass
        last, said, wrote, before = None, time.monotonic() - LINE + 60 * SPEED, time.monotonic(), busy_ticks()
        while True:
            now = time.monotonic()
            try:
                seen = (self.net.mode, self.care.internet() if self.care.internet else None)
                if seen != last:
                    self.note(f"network {seen[0]}, internet {'?' if seen[1] is None else 'yes' if seen[1] else 'NO'}", urgent=seen[1] is False)
                    last = seen
                if now - said >= LINE:
                    words, before = self.measure(before)
                    self.note(", ".join(words + self.scoring()), urgent=False)
                    said = now
                if now - wrote >= BATCH or self.urgent is not None and now - self.urgent >= SOON:
                    self.save_small()
                    wrote = now
            except Exception as e:          # never a reason to stop
                print("record:", repr(e), flush=True)
            time.sleep(min(5, 5 * SPEED))

    def kernel(self):
        """What the system itself says about cables, the card and the power. Waits for news, so it costs nothing."""
        try:
            fd = os.open("/dev/kmsg", os.O_RDONLY)
        except OSError:
            return
        many, since = [0, 0.0], uptime() if os.path.exists(HEARD) else 0      # after an update of this software: only what is new
        try:
            open(HEARD, "w").close()
        except OSError:
            pass
        while True:
            try:
                head, _, text = os.read(fd, 8192).decode(errors="replace").partition(";")
                text, at = text.split("\n")[0], int(head.split(",")[2]) / 1e6
            except BrokenPipeError:         # news came faster than we read: go on with the oldest there is
                continue
            except OSError:
                return
            except (IndexError, ValueError):
                continue
            if at < since or at < 40 and "new " in text and "usb" in text:       # the cameras being there at a start is no news
                continue
            if KERNEL.search(text) and not NORMAL.search(text):
                if time.monotonic() - many[1] > 600 * SPEED:
                    many = [0, time.monotonic()]
                many[0] += 1
                if many[0] <= 40:           # a loose plug can say the same thing thousands of times
                    self.note("system: " + text + (" (and more like this, left out for 10 minutes)" if many[0] == 40 else ""), at=at)

    # ---- detailed
    def journal(self):
        """What Autodarts and the system wrote since the last time."""
        uid = str(self.care.uid())
        out = run("journalctl", "--no-pager", "-q", "-o", "short", "--show-cursor", "-n", "400" if self.cursor else "50",
                  *(["--after-cursor", self.cursor] if self.cursor else []), "_UID=" + uid, "+", "PRIORITY=0", "+", "PRIORITY=1", "+", "PRIORITY=2", "+", "PRIORITY=3", "+", "PRIORITY=4", timeout=20)[1]
        lines = quiet_log(out, 400).splitlines()
        if lines and lines[-1].startswith("-- cursor: "):
            self.cursor = lines.pop()[11:].strip()
        with self.lock:
            self.detail += ["    journal " + clean(l)[:500] for l in lines]

    def find(self):
        """Autodarts' process, and how much of the processor it and we use."""
        if time.monotonic() - self.pid_at > 60 * SPEED or not os.path.exists(f"/proc/{self.pid}"):
            self.pid, self.pid_at = 0, time.monotonic()
            for p in glob.glob("/proc/[0-9]*/comm"):
                if read(p).strip() == "autodarts":
                    self.pid = max(self.pid, int(p.split("/")[2]))      # the newest one does the work
        return own_ticks(self.pid) if self.pid else 0

    def details(self):
        while True:
            self.going.wait()
            try:
                self.hour()
            except Exception as e:
                log("detailed log:", repr(e))
                nap = 5 * SPEED
                time.sleep(nap)

    def hour(self):
        before, seen, known, looked, minute = busy_ticks(), None, [], time.monotonic(), time.monotonic()
        auto, own, hz = self.find(), own_ticks(os.getpid()), os.sysconf("SC_CLK_TCK")
        while self.left:
            now = time.monotonic()
            code, a = darts.api("GET", "/api/state", timeout=3)
            a = darts.obj(a)
            throws = a.get("throws") or []
            what = (code, a.get("running"), a.get("status"), a.get("event"), json.dumps(throws, separators=(",", ":")))
            if what != seen:
                had = known if seen else []         # a dart is told once: not again when the takeout starts or a dart is taken back
                new = [dart(t) for t in throws[len(had):]] or (["corrected to" + dart(throws[-1])[4:]] if throws and len(throws) == len(had) and throws != had else [])
                known = throws if code == 200 else had
                self.fine(f"darts: {a.get('status')} / {a.get('event')}, {len(throws)} in the board" + "".join(", " + n for n in new)
                          if code == 200 else f"darts: no answer from Autodarts ({code})")
                seen = what
            if now - looked >= LOOK:
                cores = busy_ticks()
                words, _ = self.measure(before)
                a2, o2 = self.find(), own_ticks(os.getpid())
                took = (now - looked) * hz
                words += ["cores " + "/".join(map(str, share(before, cores)[1:])), f"autodarts {max(0, round(100 * (a2 - auto) / took))}%",
                          f"ours {max(0, round(100 * (o2 - own) / took))}%"]
                self.fine(", ".join(words + self.scoring()))
                before, auto, own, looked = cores, a2, o2, now
            if now - minute >= 60 * SPEED:
                minute = now
                self.journal()
                self.save_detail(minute=True)
                if self.left > 1:
                    self.left -= 1
                else:
                    self.stop("the hour is over")
                if size(DETAIL) > DETAIL_MAX:
                    self.stop("it is full")
            time.sleep(WATCH)

    def begin(self):
        """Started by board.py, in its main thread."""
        tail = read(SMALL)[-200:]
        if tail and not tail.endswith("\n"):        # the plug was pulled in the middle of a line
            add(SMALL, "\n")
        ended = tail.strip().splitlines()
        self.note(f"software {self.version} started" + ("" if not ended or "stopped in order" in ended[-1] else ". Before this the power went off or it was stopped suddenly"))
        signal.signal(signal.SIGTERM, self.goodbye)
        for work in (self.loop, self.kernel, self.details):
            threading.Thread(target=work, daemon=True).start()

    def goodbye(self, *_):
        try:
            if self.lock.acquire(timeout=2):
                self.note("stopped in order")
                self.save()
        finally:
            os._exit(0)
