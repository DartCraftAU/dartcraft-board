"""Looking after the board: updates, clock, logs, restart, factory reset, status light."""
import fcntl, glob, os, pwd, re, shutil, struct, subprocess, threading, time

import darts
from common import CFG, HERE, PRODUCT, STATE, THERMAL, clean, hide, log, nap, quiet_log, read, read_json, run, write_json

INSTALLER = "https://autodarts.sh"
UPDATER = os.path.join(HERE, "system", "dartcraft-update")
BETA = os.path.join(STATE, "beta")                  # there when beta versions are switched on
NO_AUTO = os.path.join(STATE, "no-auto-update")     # there when the owner switched automatic board updates off
SYSTEM_UPDATE = os.path.join(HERE, "system", "system-update")
AUTODARTS_UPDATE = os.path.join(HERE, "system", "autodarts-update")
TWO_COPIES = os.path.join(HERE, "system", "two-copies")
HAS_TWO = os.path.exists("/etc/dartcraft/two-copies")       # a BTT Pi kit: the card holds a spare copy of the system
SYSTEM_RESULT = os.path.join(STATE, "system-result")        # how a system update went, known only after the restart


def account():
    try:
        return pwd.getpwnam(CFG["user"])
    except KeyError:
        return None


def as_user(*cmd):
    """Autodarts belongs to a normal user, so everything about it runs as that user."""
    u = account()
    return ["runuser", "-u", u.pw_name, "--", "env", "HOME=" + u.pw_dir, "USER=" + u.pw_name,
            f"XDG_RUNTIME_DIR=/run/user/{u.pw_uid}", f"PATH={u.pw_dir}/.local/bin:/usr/local/bin:/usr/bin:/bin",
            "NO_COLOR=1", *cmd]


def autodarts_service(verb):
    return account() is not None and run(*as_user("systemctl", "--user", verb, "autodarts.service"), timeout=90)[0] == 0


def autodarts_version():
    u = account()
    if not u:
        return ""
    out = run(*as_user(u.pw_dir + "/.local/share/autodarts/autodarts", "--version"), timeout=15)[1]
    m = re.search(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?", out)
    return m.group(0) if m else ""


def wanted(new, now):
    """The same rule as in system/dartcraft-update: newer, or back to normal after beta versions."""
    def order(v):
        m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:-beta\.(\d+))?", v or "")
        return (*map(int, m.group(1, 2, 3)), 0 if m.group(4) else 1, int(m.group(4) or 0)) if m else (-1,)
    if order(new) == (-1,):
        return False
    return order(new) > order(now) or ("-beta" in now and "-beta" not in new and not os.path.exists(BETA))


def lower(new, now):
    """Is this an older version than the one in use?"""
    number = lambda v: [int(x) for x in re.findall(r"\d+", v.partition("-")[0])]
    return number(new) < number(now) or (number(new) == number(now) and "-beta" in new and "-beta" not in now)


def system_summary(lines):
    found = [int(m.group(1)) for m in (re.search(r"^(\d+) upgraded", l) or re.search(r"Upgrading: (\d+)", l) for l in lines) if m]
    n = max(found, default=0)
    if not n:
        return "Everything is already up to date.", False
    return f"Done. {n} part{'s' if n != 1 else ''} of the system updated. Restart the board to finish.", True


class Job:
    """One long task at a time. Its last lines are kept for the page and the support report."""
    def __init__(self):
        self.name, self.step, self.lines, self.running, self.result, self.restart = "", "", [], False, "", False
        self.lock = threading.Lock()

    def start(self, name, steps, summary):
        """steps: (what it says on the page, command). summary: turns the output into (result, restart needed)."""
        with self.lock:
            if self.running:
                return False
            self.name, self.step, self.lines, self.running, self.result, self.restart = name, "", [], True, "", False
        threading.Thread(target=self._go, args=(steps, summary), daemon=True).start()
        return True

    def view(self):
        return {"name": self.name, "running": self.running, "step": self.step, "last": hide(self.lines[-1]) if self.lines else "",
                "result": hide(self.result), "restart": self.restart}

    def _go(self, steps, summary):
        ok = True
        for n, (label, cmd) in enumerate(steps, 1):
            self.step = (f"Step {n} of {len(steps)}: " if len(steps) > 1 else "") + label
            try:
                p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True,
                                     errors="replace", env={**os.environ, "DEBIAN_FRONTEND": "noninteractive", "NO_COLOR": "1"})
                for line in p.stdout:
                    line = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", line).strip()
                    if line:
                        self.lines = (self.lines + [line])[-200:]
                ok = p.wait() == 0
            except OSError as e:
                self.lines.append(str(e))
                ok = False
            if not ok:
                break
        log("job", self.name, "ok" if ok else "failed")
        last = self.lines[-1] if self.lines else ""
        self.result, self.restart = summary(self.lines) if ok else (f"It did not finish. {last}", False)
        self.running = False


class Care:
    def __init__(self, network):
        self.net, self.job = network, Job()
        self.version, self.version_at, self.looked = "", 0.0, 0
        self._slow, self._slow_at = {}, 0.0
        self.recorder = self.internet = None        # set by board.py
        self.after_restart()

    def after_restart(self):
        text = read(SYSTEM_RESULT).strip()
        if text and not self.job.running and self.job.result != text:
            self.job.name, self.job.result, self.job.restart = "System update", text, False

    # ---- facts for the settings page
    def facts(self):
        self.after_restart()
        if time.monotonic() - self._slow_at > 20 or not self._slow:
            mem = {k: int(v.split()[0]) for k, v in (l.split(":", 1) for l in read("/proc/meminfo").splitlines() if ":" in l)}
            disk = shutil.disk_usage("/data" if os.path.ismount("/data") else "/")     # a card with a spare copy keeps its free space there
            if not self.version or time.monotonic() - self.version_at > 300:    # slow to ask on a small board
                self.version, self.version_at = autodarts_version() or self.version, time.monotonic()
            self._slow = {
                "autodarts": self.version,
                "auto": run("systemctl", "is-enabled", "-q", "dartcraft-autodarts-update.timer")[0] == 0,
                "ssh": run("systemctl", "is-active", "-q", "ssh.service")[0] == 0,
                "temp": self.temperature(),
                "mem": round(100 * (1 - mem.get("MemAvailable", 0) / max(1, mem.get("MemTotal", 1)))),
                "disk_free": round(disk.free / 1e9, 1),
                "disk_used": max(1, round(100 * disk.used / max(1, disk.used + disk.free))),     # percent: sizes confuse on a card with a spare copy
                "power_low": self.power_low(),
                "tz": os.path.realpath("/etc/localtime").partition("zoneinfo/")[2],
                "saved": self.net.saved(),
            }
            self._slow_at = time.monotonic()
        return {**self._slow, "update": self.update_state(), "can_update": bool(CFG["update_url"]),
                "auto_board": not os.path.exists(NO_AUTO), "autodarts_previous": read(os.path.join(STATE, "autodarts-previous")).strip(),
                "autodarts_skipped": read(os.path.join(STATE, "autodarts-skip")).strip(), "auto_sleep": darts.auto_sleep(), "beta": os.path.exists(BETA), "spare": HAS_TWO, "job": self.job.view(), "detail": self.recorder.view() if self.recorder else None}

    def update_state(self):
        """Newer DartCraft software? Someone opening the page is also a reason to look, at most every 6 hours."""
        up = read_json(os.path.join(STATE, "update.json"))
        now = time.time()
        if CFG["update_url"] and self.net.mode == "online" and now - (up.get("checked") or 0) > 21600 and now - self.looked > 900:
            self.looked = now
            run("systemctl", "start", "--no-block", "dartcraft-update-check.service")
        # Asked from the system, so a plug pulled during an update can't leave "Updating" on the page forever
        installing = up.get("phase") == "installing" and \
            run("systemctl", "show", "dartcraft-update.service", "-p", "ActiveState", "--value")[1].strip() == "activating"
        return {"latest": up.get("latest"), "notes": up.get("notes") or "", "message": up.get("message") or "", "phase": up.get("phase"),
                "error": up.get("error") or "", "age": max(0, round(now - up["checked"])) if up.get("checked") else None,
                "installing": installing, "available": bool(CFG["update_url"]) and wanted(up.get("latest"), read(HERE + "/VERSION").strip())}

    @staticmethod
    def temperature():
        """The processor's temperature in degrees C, or 0 when there is no believable reading: the BTT Pi's chip now and then
        says -60 or 267."""
        zones = sorted(glob.glob(THERMAL + "/thermal_zone*"), key=lambda z: ("cpu" not in read(z + "/type"), z))
        for zone in zones:
            try:
                now = round(int(read(zone + "/temp")) / 1000)
            except ValueError:
                continue
            return now if 0 < now < 125 else 0      # not the next zone: that is another part of the chip
        return 0

    @staticmethod
    def slowed():
        """The processor is running slower to cool down."""
        for part in glob.glob(THERMAL + "/cooling_device*"):
            if "cpu" in read(part + "/type") and read(part + "/cur_state", "0").strip() not in ("", "0"):
                return True
        if not shutil.which("vcgencmd"):
            return False
        m = re.search(r"0x([0-9a-fA-F]+)", run("vcgencmd", "get_throttled")[1])
        return bool(m and int(m.group(1), 16) & 0x8)        # a Raspberry Pi 3B+ does this from 60 degrees

    @staticmethod
    def power_low():
        """Raspberry Pi only: the power supply has been too weak since start-up."""
        if not shutil.which("vcgencmd"):
            return False
        m = re.search(r"0x([0-9a-fA-F]+)", run("vcgencmd", "get_throttled")[1])
        return bool(m and int(m.group(1), 16) & 0x10001)

    @staticmethod
    def uid():
        return account().pw_uid if account() else 0

    def report(self):
        """One text file a customer can send for help. No passwords and no account keys."""
        uid = str(self.uid())
        parts = [("Board", f"{PRODUCT}  {CFG['hostname']}  software {read(HERE + '/VERSION').strip()}  Autodarts {self.version}\n"
                           f"{run('uptime')[1]}"),
                 ("Network", run("nmcli", "-f", "DEVICE,TYPE,STATE", "device")[1]),
                 ("USB", run("lsusb")[1]),
                 *([("System copies", run(TWO_COPIES, "status", timeout=20)[1] + "\n" + run(TWO_COPIES, "log", timeout=20)[1])] if HAS_TWO else []),
                 ("DartCraft", run("journalctl", "-u", "dartcraft-board", "-n", "300", "--no-pager", "-o", "short")[1]),
                 ("Updates", run("journalctl", "-u", "dartcraft-autodarts-update", "-u", "dartcraft-update", "-u", "dartcraft-copies", "-u", "dartcraft-data", "-n", "100", "--no-pager")[1]),
                 ("Autodarts", run("journalctl", "_UID=" + uid, "_SYSTEMD_USER_UNIT=autodarts.service", "-n", "300", "--no-pager")[1]),
                 ("Warnings", quiet_log(run("journalctl", "-b", "-p", "warning", "-n", "3000", "--no-pager")[1]))]
        text = "\n".join(f"===== {t} =====\n{b.strip()}\n" for t, b in parts)
        logs = self.recorder.text() if self.recorder else ""
        return hide(clean((self.recorder.summary(logs) + "\n" if logs else "") + text + "\n" + logs))

    # ---- clock: these boards have no battery, and a wrong clock breaks the Autodarts sign-in
    def phone_clock(self, epoch_ms, tz):
        try:
            phone = float(epoch_ms) / 1000
        except (TypeError, ValueError):
            phone = 0
        synced = run("timedatectl", "show", "-p", "NTPSynchronized", "--value")[1].strip() == "yes"
        if not synced and 1.76e9 < phone < 4e9 and abs(phone - time.time()) > 30:
            run("date", "-s", f"@{phone:.0f}")
            log("clock set from the phone")
        if isinstance(tz, str) and re.fullmatch(r"[A-Za-z0-9_+\-]+(/[A-Za-z0-9_+\-]+){1,2}", tz) \
                and os.path.exists("/usr/share/zoneinfo/" + tz) \
                and os.path.realpath("/etc/localtime").partition("zoneinfo/")[2] != tz:
            run("timedatectl", "set-timezone", tz)
        self._slow_at = 0

    # ---- buttons
    def act(self, what, body):
        """Returns (ok, message)."""
        if what in ("restart", "off"):
            threading.Timer(2, run, ["systemctl", "reboot" if what == "restart" else "poweroff"]).start()
            return True, ""
        if what == "autodarts-restart":
            return autodarts_service("restart"), "Autodarts is restarting. This takes about 30 seconds."
        if what == "autodarts-update":
            return self.job.start("Autodarts update", [("Looking for a newer version", [AUTODARTS_UPDATE, "--now"])],
                                  self.autodarts_summary), ""
        if what == "autodarts-back":
            to = read(os.path.join(STATE, "autodarts-previous")).strip()
            if not to:
                return False, "There is no earlier version to go back to."
            return self.job.start("Autodarts update", [(f"Going back to version {to}", [AUTODARTS_UPDATE, "--back"])], self.autodarts_summary), ""
        if what == "job-clear":
            if not self.job.running:
                self.job.name = self.job.result = ""
                if os.path.exists(SYSTEM_RESULT):
                    os.remove(SYSTEM_RESULT)
            return True, ""
        if what == "auto":
            on = bool(body.get("on"))
            ok = run("systemctl", "enable" if on else "disable", "--now", "dartcraft-autodarts-update.timer")[0] == 0
            if ok:
                self._slow["auto"] = on     # the page can show it straight away
            return ok, ""
        if what == "beta":
            if body.get("on"):
                open(BETA, "w").close()
                run(UPDATER, "check", timeout=90)
            else:
                if os.path.exists(BETA):
                    os.remove(BETA)
                if "-beta" in read(HERE + "/VERSION"):      # back to the normal version right away
                    return run("systemctl", "start", "--no-block", "dartcraft-update.service")[0] == 0, ""
                run(UPDATER, "check", timeout=90)
            return True, ""
        if what == "auto-board":
            if not body.get("on"):
                open(NO_AUTO, "w").close()
            elif os.path.exists(NO_AUTO):
                os.remove(NO_AUTO)
            return True, ""
        if what == "detail":
            (self.recorder.start if body.get("on") else self.recorder.stop)()
            return True, ""
        if what == "auto-sleep":
            minutes = body.get("minutes")
            if type(minutes) is not int or minutes and minutes not in darts.SLEEP_CHOICES:
                return False, "Unknown time."
            darts.set_auto_sleep(minutes)
            return True, ""
        if what == "update-check":
            run(UPDATER, "check", timeout=90)       # the page shows what it found, or why it couldn't
            return True, ""
        if what == "update-install":        # runs outside this service, which gets restarted by it
            return run("systemctl", "start", "--no-block", "dartcraft-update.service")[0] == 0, "Updating. This page comes back in about a minute."
        if what == "system-update":
            if self.power_low():
                return False, "The power supply is too weak for this. Use the one that came with your kit."
            if os.path.exists(SYSTEM_RESULT):
                os.remove(SYSTEM_RESULT)
            if HAS_TWO:         # all of it happens in the spare copy, which has to prove itself after the restart
                return self.job.start("System update", [(label, [TWO_COPIES, step]) for label, step in (
                    ("Looking for updates", "look"), ("Copying the system", "copy"), ("Downloading", "download"),
                    ("Installing updates", "install"), ("Checking them", "verify"))], system_summary), ""
            return self.job.start("System update", [(label, [SYSTEM_UPDATE, step]) for label, step in (
                ("Checking the board", "check"), ("Looking for updates", "look"), ("Downloading", "download"),
                ("Installing updates. Leave the power on", "install"), ("Checking it all still works", "verify"))], system_summary), ""
        if what == "forget":
            ok = self.net.forget(str(body.get("uuid") or ""))
            self._slow["saved"] = self.net.saved()
            return ok, ""
        if what == "ssh":
            ok, msg = self.ssh(body)
            if ok:
                self._slow["ssh"] = bool(body.get("on"))
            return ok, msg
        if what == "reset":
            threading.Timer(2, self.factory_reset).start()
            return True, ""
        return False, "Unknown action."

    def autodarts_summary(self, lines):
        self.version_at = self._slow_at = 0
        return (lines[-1] if lines else "Done") + ".", False

    def ssh(self, body):
        """Off on every board that leaves the workshop. Uses the board's own login password."""
        if not body.get("on"):
            run("systemctl", "disable", "--now", "ssh.service", "ssh.socket")
            return True, "Remote login is off."
        run("ssh-keygen", "-A")
        return run("systemctl", "enable", "--now", "ssh.service")[0] == 0, "Remote login is on. Turn it off when you\u2019re done."

    def factory_reset(self):
        """Back to the way it left the workshop: no Wi-Fi, no account, no calibration, no Autodarts."""
        log("factory reset")
        autodarts_service("stop")
        u = account()
        for d in ([u.pw_dir + "/.config/autodarts", u.pw_dir + "/.local/state/autodarts"] if u else []):
            shutil.rmtree(d, ignore_errors=True)
        if u:           # the next owner installs it from Autodarts, the same as with a new kit
            autodarts_service("disable")
            shutil.rmtree(u.pw_dir + "/.local/share/autodarts", ignore_errors=True)
            for f in (".local/bin/autodarts", ".local/bin/ad", ".config/systemd/user/autodarts.service"):
                if os.path.lexists(os.path.join(u.pw_dir, f)):
                    os.remove(os.path.join(u.pw_dir, f))
        if self.recorder:
            self.recorder.forget()
        for s in self.net.saved():
            run("nmcli", "connection", "delete", s["uuid"])
        for f in ("cameras.json", "kit.json", "no-auto-update", "no-auto-sleep", "auto-sleep.json", "beta", "button-light.json", "first-update", "autodarts-installing",
                  "autodarts-previous", "autodarts-skip", "autodarts-update-pending", "autodarts-update-looked",
                  "system-result", "system-trial", "system-update-count"):
            if os.path.exists(os.path.join(STATE, f)):
                os.remove(os.path.join(STATE, f))
        run("systemctl", "disable", "ssh.service", "ssh.socket")
        os.sync()
        run("systemctl", "reboot")


# ---- status light on the board: blinking = join the hotspot, steady = online, off = working on it
def light(network):
    leds = [p for n in ("ACT", "led0", "*status*", "*green*") for p in glob.glob("/sys/class/leds/" + n)]
    if not leds:
        return
    last = None
    while True:
        want = {"hotspot": "timer", "online": "default-on"}.get(network.mode, "none")
        if want != last:
            try:
                with open(leds[0] + "/trigger", "w") as f:
                    f.write(want)
                last = want
            except OSError:
                return
        time.sleep(2)


# ---- SD card: empty the file system's safety log regularly, so a pulled plug costs nothing at next start
def finish_update():
    """A power cut during a system update can leave it half done. Finish it quietly at the next start."""
    if os.path.exists(os.path.join(STATE, "system-updating")):
        nap(45)
        log("system update repaired" if run(SYSTEM_UPDATE, "repair", timeout=1800)[0] == 0 else "system update still not finished")


def tidy_card(place="/"):
    CHECKPOINT = 0x4004662B     # EXT4_IOC_CHECKPOINT
    if place == "/" and os.path.ismount("/data"):
        threading.Thread(target=tidy_card, args=("/data",), daemon=True).start()
    dev = os.stat(place).st_dev
    name = os.path.basename(os.path.realpath(f"/sys/dev/block/{os.major(dev)}:{os.minor(dev)}"))
    info, seen = f"/proc/fs/jbd2/{name}-8/info", None
    while os.path.exists(info):
        time.sleep(60)
        count = read(info).split(" ")[0]
        if count != seen:
            try:
                fd = os.open(place, os.O_RDONLY)
                try:
                    fcntl.ioctl(fd, CHECKPOINT, struct.pack("I", 0))
                finally:
                    os.close(fd)
            except OSError:
                return
            seen = read(info).split(" ")[0]
