"""Talks to Autodarts on this board: sign-in, creating the board, cameras, calibration."""
import json, os, threading, time
import urllib.error, urllib.request

from common import CAMERAS, CFG, SPEED, STATE, log, nap, read_json, write_json

API = os.environ.get("DC_AUTODARTS", "http://127.0.0.1:3180")
CAMFILE = os.path.join(STATE, "cameras.json")
FIRST_CHOICE = (1280, 720)
ASLEEP = os.path.join(os.environ.get("DC_RUN", "/run"), "dartcraft-asleep")     # outlives an update of this software, but not the power going off
NO_AUTO_SLEEP = os.path.join(STATE, "no-auto-sleep")    # there when the owner switched auto sleep off
SLEEP_AFTER = os.path.join(STATE, "auto-sleep.json")    # the time the owner chose
SLEEP_CHOICES = (15, 30, 60, 120, 240)                  # minutes without anything happening on the board
SLEEP_START = 0             # what every board starts with: 0 is off, or one of the choices. The light ring stays lit, so a sleeping board looks ready
SETTLE = 90 * SPEED          # a kit that is set up gets this long after a start before the page says that something is wrong
STEADY = 20 * SPEED          # the cameras have to look the same for this long before anything is changed by itself,
STEADY_SET_UP = 60 * SPEED   # and longer on a kit that already works
QUIET = 1800 * SPEED        # updates wait until nothing has happened on the board for this long


def api(method, path, body=None, timeout=10):
    """Returns (status, answer). Status 0 means Autodarts did not answer."""
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(API + path, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            code, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        code, raw = e.code, e.read()
    except (OSError, ValueError):
        return 0, None
    try:
        return code, json.loads(raw) if raw.strip() else None
    except ValueError:
        return code, None


def obj(answer):
    return answer if isinstance(answer, dict) else {}


def auto_sleep():
    """Minutes until the board goes to sleep by itself. 0 means never."""
    if os.path.exists(NO_AUTO_SLEEP):
        return 0
    minutes = read_json(SLEEP_AFTER).get("minutes")
    return minutes if minutes in SLEEP_CHOICES else SLEEP_START


def set_auto_sleep(minutes):
    if minutes:
        write_json(SLEEP_AFTER, {"minutes": minutes})
        if os.path.exists(NO_AUTO_SLEEP):
            os.remove(NO_AUTO_SLEEP)
    else:
        open(NO_AUTO_SLEEP, "w").close()


class Darts:
    def __init__(self):
        self.lock = threading.Lock()        # one change at a time
        self.busy = ""                      # shown on the page while something runs
        self.error = ""
        self.boards, self.boards_at = None, 0.0
        self.fetching = threading.Lock()
        self.wake = threading.Event()       # set when someone has just signed in: no need to wait for the next round
        self.was_signed_in = None
        self.cam_note = ""
        self.down_since = None
        self.restart = lambda: False        # set by board.py: restarts Autodarts
        self.blind = False                  # Autodarts answers, but no longer says what the board is doing
        self.seen, self.active_at, self.thrown_at = None, time.monotonic(), None    # just switched on counts as about to play
        self.failed_before_first = False    # calibration failed on a board that never had one
        self.service = lambda verb: False   # set by board.py: starts and stops Autodarts itself
        self.installed = lambda: True       # set by board.py: a new board has no Autodarts until its owner installs it
        self.damaged, self.broken, self.restarts = (lambda: False), (lambda: None), 0      # set by board.py too: is it damaged, and it won't start any more
        self.asleep, self.power = os.path.exists(ASLEEP), ""        # power: "sleeping" or "waking" while that is going on
        self.was_down, self.back_at = False, -1e9
        self.answered, self.answered_at = False, time.monotonic()   # the last answers, for the light in the button
        self.last_state, self.last_cams = {}, None
        self.up_since = None                # Autodarts answers since
        self.blocked, self.blocked_at = "", time.monotonic()    # why Autodarts can't score or calibrate now, and since when
        self.look, self.look_at = None, time.monotonic()    # which cameras there are, and since when

    # ---- is someone playing?
    def watch(self):
        """Autodarts tells what the board is doing. Any change means someone is there."""
        code, now = api("GET", "/api/state", timeout=5)
        if code == 0:
            self.was_down = True
            return
        if self.was_down:
            self.was_down, self.back_at = False, time.monotonic()
        self.blind = code != 200 or not isinstance(now, dict) or "running" not in now
        if self.blind:
            return
        seen = (now.get("running"), now.get("status"), now.get("event"), json.dumps(now.get("throws")))
        if seen != self.seen:
            if self.seen is not None:
                self.active_at = time.monotonic()
                if now.get("throws"):
                    self.thrown_at = self.active_at
            self.seen = seen
        if self.asleep and not self.power and now.get("running"):
            if time.monotonic() - self.back_at < 120 * SPEED:       # Autodarts was updated or restarted: that is not someone playing
                api("PUT", "/api/stop")
            else:
                log("someone started the board from Autodarts: awake")
                self.set_asleep(False)

    # ---- sleep and wake
    def set_asleep(self, on):
        self.asleep = on
        try:
            if on:
                open(ASLEEP, "w").close()
            elif os.path.exists(ASLEEP):
                os.remove(ASLEEP)
        except OSError as e:
            log("sleep note:", e)

    def running(self):
        """Is Autodarts using the cameras? None when it doesn't say."""
        code, now = api("GET", "/api/state", timeout=5)
        return now.get("running") if code == 200 and isinstance(now, dict) else None

    def sleep(self):
        """Cameras off. Autodarts itself stays on, so waking is quick and playing from its website works."""
        if not self.installed() or not self.lock.acquire(blocking=False):
            return
        try:
            self.power, self.error = "sleeping", ""
            code, _ = api("PUT", "/api/stop")
            for _ in range(8):
                if self.running() is False:
                    log("asleep, answer", code)
                    break
                nap(1)
            else:                           # it won't let go of the cameras: switch Autodarts off instead
                log("Autodarts did not stop the cameras, answer", code, "- switching it off:", self.service("stop"))
            self.set_asleep(True)
        finally:
            self.power = ""
            self.lock.release()

    def wake_up(self):
        if not self.installed() or not self.lock.acquire(blocking=False):
            return
        try:
            self.power, self.error, began = "waking", "", time.monotonic()
            if api("GET", "/api/system", timeout=5)[0] == 0:
                self.service("start")
                for _ in range(45):
                    if api("GET", "/api/system", timeout=3)[0] == 200:
                        break
                    nap(2)
                else:
                    self.error = "Your board didn\u2019t wake up. Try again, or restart it in Settings."
                    return
            api("PUT", "/api/start")
            info = self.cameras()
            for _ in range(20):
                live = obj(api("GET", "/api/cams/stats", timeout=5)[1]).get("fps") or []
                if live and min(live) > 0 and (not info or len(live) >= len(info["ids"])):
                    break
                nap(1)
            log("awake after", round(time.monotonic() - began), "seconds")
            self.set_asleep(False)
            self.active_at = time.monotonic()
        finally:
            self.power = ""
            self.lock.release()

    def start_power(self, on):
        """Wake up or go to sleep without waiting for it."""
        threading.Thread(target=self.wake_up if on else self.sleep, daemon=True).start()

    def nap_time(self, s):
        """Nothing has happened for the chosen time, on a board that is all set up."""
        minutes = auto_sleep()
        return bool(minutes and s["calibrated"] and s["board"] and not self.blind
                and time.monotonic() - self.active_at > minutes * 60 * SPEED)

    def quiet(self):
        """Nobody has played for half an hour. Only then may an update start by itself."""
        return time.monotonic() - self.active_at > QUIET and (not self.blind or 3 <= time.localtime().tm_hour < 6)

    def playing(self):
        return self.thrown_at is not None and time.monotonic() - self.thrown_at < 600 * SPEED

    # ---- what the page shows
    def state(self):
        code, user = api("GET", "/api/user", timeout=5)
        if code != 200 or not isinstance(user, dict):
            self.answered, self.up_since = False, None
            return {"running": False, "busy": self.busy, "error": self.error}
        self.up_since = self.up_since or time.monotonic()
        system = obj(api("GET", "/api/system", timeout=5)[1])
        status, login = obj(system.get("status")), obj(user.get("login"))
        board = obj(obj(system.get("config")).get("auth")).get("boardId") or ""
        out = {"running": True, "signed_in": bool(user.get("signedIn")), "user": user.get("name") or "",
               "login": {"active": bool(login.get("active")), "url": login.get("verificationUriComplete") or "",
                         "code": login.get("userCode") or "", "error": login.get("error") or ""},
               "board": board, "pending": bool(status.get("setupPending")),
               "blocked": self.why_not(status),
               "calibrated": bool(status.get("calibrated")) and not read_json(CAMFILE).get("recalibrate"),
               "busy": self.busy, "error": self.error, "playing": self.playing(),
               "young": time.monotonic() - self.up_since < 25 * SPEED}      # just started: the account and cameras may still be on their way
        if out["calibrated"] and board and not self.set_up():
            try:
                write_json(CAMFILE, {**read_json(CAMFILE), "set_up": True})
            except OSError:
                pass                        # the next round does it
        if out["calibrated"] and self.failed_before_first:      # sorted out since, for example in the board manager
            self.error = out["error"] = ""
            self.failed_before_first = False
        if out["signed_in"] != self.was_signed_in:
            if out["signed_in"] and self.was_signed_in is False:
                self.wake.set()
            self.was_signed_in = out["signed_in"]
        if not out["signed_in"]:
            self.boards = None              # the next person may use another account
        else:
            b = self.known_boards()
            if b is not None:
                out["claimable"] = [{"id": x.get("id"), "name": x.get("name") or "Board"} for x in b.get("claimable") or []]
                out["can_create"], out["hint"] = bool(b.get("canCreate", True)), b.get("createHint") or ""
                out["board_name"] = next((x.get("name") for x in b.get("all") or [] if x.get("id") == board), "") or ""
        self.answered, self.answered_at, self.last_state = True, time.monotonic(), out
        return out

    def why_not(self, status):
        """Autodarts calibrates and scores only while it is connected to its own service. "" when all is well,
        "taken": another unit or card has claimed this board since, so this one's key is refused. A short hiccup isn't worth telling."""
        blocker = status.get("blocker")
        refused = status.get("cloud") == "refused" and status.get("cloudRefusal") == "invalidKey"   # as seen on a real
        why = "taken" if status.get("takenOver") or refused else "" if blocker in (None, "", "none") else str(blocker)
        if why != self.blocked:
            log("Autodarts is held up by:", why or "nothing", "- connection", status.get("cloud"), status.get("cloudRefusal"))
            self.blocked, self.blocked_at = why, time.monotonic()
        return why if why and time.monotonic() - self.blocked_at > 20 * SPEED else ""

    def known_boards(self):
        """The list we have. Refreshed on the side, so the page never waits for the internet."""
        if (self.boards is None or time.monotonic() - self.boards_at > 20) and self.fetching.acquire(blocking=False):
            def work():
                try:
                    self.list_boards(fresh=True)
                finally:
                    self.fetching.release()
            threading.Thread(target=work, daemon=True).start()
        return self.boards

    def list_boards(self, fresh=False):
        if fresh or self.boards is None or time.monotonic() - self.boards_at > 20:
            code, b = api("GET", "/api/user/boards", timeout=15)
            if code == 200 and isinstance(b, dict):
                self.boards, self.boards_at = b, time.monotonic()
        return self.boards

    # ---- account
    def sign_in(self):
        code, user = api("GET", "/api/user")
        if code == 200 and isinstance(user, dict) and not user.get("signedIn") and not obj(user.get("login")).get("active"):
            api("POST", "/api/user/login", timeout=20)

    def use_board(self, board_id=None, name=""):
        """Put this unit on the account: move an existing board here, or make a new one."""
        if not self.lock.acquire(blocking=False):
            return
        try:
            self.error = ""
            self.busy = "Moving your board here" if board_id else "Creating your board"
            had = obj(obj(obj(api("GET", "/api/system")[1]).get("config")).get("auth")).get("boardId")
            if board_id:
                code, _ = api("POST", "/api/user/boards/claim", {"boardId": board_id}, timeout=30)
            else:
                code, _ = api("POST", "/api/user/boards", {"name": (name.strip() or CFG["board_name"])[:40]}, timeout=30)
            log("board", "moved" if board_id else "created", "answer", code)
            if code not in (200, 201, 204):
                self.error = "Autodarts did not accept that. Please try again."
                return
            if board_id and board_id != had:    # a replacement card or kit: a calibration that came along fits the old one
                write_json(CAMFILE, {**read_json(CAMFILE), "recalibrate": True})
            api("POST", "/api/setup/finish", timeout=20)
            nap(2)
            os.sync()
            self.list_boards(fresh=True)
            for _ in range(20):             # a board that was taken over: connected again before the page moves on
                self.why_not(obj(obj(api("GET", "/api/system")[1]).get("status")))
                if self.blocked != "taken":
                    break
                nap(2)
            else:
                self.error = "That didn\u2019t work yet. Wait a minute, then try again."
        finally:
            self.busy = ""
            self.lock.release()

    # ---- cameras
    def cameras(self):
        """What is plugged in and what Autodarts uses. Small boards also list their own video chips and
        Autodarts can start out with those selected, so only devices that send pictures count."""
        _, cfg = api("GET", "/api/config", timeout=5)
        _, devs = api("GET", "/api/devices", timeout=5)
        if not isinstance(cfg, dict) or not isinstance(devs, list):
            return None
        cam = obj(cfg.get("cam"))
        fps = cam.get("fps") or 30
        real, listed = {}, set()
        for d in devs:
            listed.add(d.get("id"))
            sizes = {(r.get("width") or 0, r.get("height") or 0)
                     for f in d.get("formats") or [] if f.get("name") == "MJPG"
                     for r in f.get("resolutions") or [] if max(r.get("framerates") or [0]) >= fps}
            sizes = {s for s in sizes if s[0] >= 640}
            if d.get("id") and sizes:
                real[d["id"]] = sizes
        chosen = [i for i in cam.get("cams") or [] if i]
        ids = [i for i in chosen if i in real]
        shared = set.intersection(*(real[i] for i in ids)) if ids else set()
        want = FIRST_CHOICE[0] * FIRST_CHOICE[1]
        sizes = sorted(shared, key=lambda s: (s != FIRST_CHOICE, abs(s[0] * s[1] - want)))
        live = obj(api("GET", "/api/cams/stats", timeout=5)[1]).get("fps") or []
        self.last_cams = {"chosen": chosen, "ids": ids, "real": sorted(real), "fps": fps, "sizes": sizes, "live": live,
                "junk": sum(i in listed and i not in real for i in chosen),     # selected, but not a camera
                "gone": sum(i not in listed for i in chosen),                   # selected, but unplugged
                "size": [cam.get("width"), cam.get("height")]}
        return self.last_cams

    @staticmethod
    def set_up():
        """This kit has worked before. Right after a start that says more than what Autodarts answers, as the
        cameras turn up one by one and the calibration is only known after a while."""
        seen = read_json(CAMFILE)
        return bool(seen.get("set_up") or seen.get("recalibrate") is False) and not seen.get("recalibrate")

    def settling(self, s, cams):
        """A kit that is set up, still on its way after a start. The page waits instead of asking for anything."""
        if not s.get("running") or self.up_since is None or time.monotonic() - self.up_since > SETTLE or not self.set_up():
            return False
        if not s["signed_in"] or not s["board"]:
            return s["young"]
        return not (s["calibrated"] and cams and len(cams["ids"]) >= 3
                    and len(cams["ids"]) == len(cams["chosen"]))

    def must_check(self, cams):
        """Is there something to set right by itself?"""
        if not cams or not cams["real"]:
            return False
        seen = read_json(CAMFILE)
        if self.set_up():                   # only for a camera that was swapped for another one
            return self.needs_choosing(cams) and seen.get("plugged") != cams["real"]
        return bool(self.needs_choosing(cams) and seen.get("plugged") != cams["real"] or not cams["gone"] and sorted(cams["ids"]) != seen.get("ids"))

    def steady(self, cams):
        """The same cameras for a while. They turn up one by one after a start, and a half finished list is no reason to change anything."""
        look = cams and (cams["chosen"], cams["real"], cams["junk"], cams["gone"])
        if look != self.look:
            self.look, self.look_at = look, time.monotonic()
        return time.monotonic() - self.look_at >= (STEADY_SET_UP if self.set_up() else STEADY)

    def needs_choosing(self, info):
        """A choice made by hand stays, and an unplugged camera keeps its place, so pushing a loose cable
        back in just works. Only step in when something plugged in ought to be used and isn't."""
        if not info["real"] or len(info["real"]) > CAMERAS:
            return False
        unused = set(info["real"]) - set(info["ids"])
        if not unused and self.set_up():
            return False                    # a camera that isn't ready yet, or is unplugged: there is nothing to put in its place
        plugged = read_json(CAMFILE).get("plugged")
        return bool(info["junk"] or (unused and (len(info["ids"]) < 3 or info["gone"] or plugged != info["real"])))

    def choose(self, info):
        """Select every real camera. Cameras that were right keep their place."""
        new = [i for i in info["real"] if i not in info["ids"]]
        keep = self.set_up()                # the order decides which calibration belongs to which camera, so a missing one keeps its place
        ids = [i if i in info["ids"] else new.pop(0) if new else i if keep else None for i in info["chosen"]]
        ids = [i for i in ids if i] + new
        code, _ = api("PATCH", "/api/config", {"cam": {"cams": ids}})
        now = self.cameras()
        done = bool(now) and now["chosen"] == ids
        log("cameras selected:", len(ids), "answer", code, "ok" if done else "did not stick")
        if done:
            write_json(CAMFILE, {**read_json(CAMFILE), "recalibrate": True})
        return now if done else None

    def streaming(self, count, fps, patience=30):
        """True when every camera keeps up a steady picture, three times in a row. Right after a start that can take a while."""
        api("PUT", "/api/start")
        nap(10)
        good, until = 0, time.monotonic() + patience * SPEED
        while True:
            live = obj(api("GET", "/api/cams/stats")[1]).get("fps") or []
            good = good + 1 if len(live) == count and min(live) >= fps * 0.6 else 0
            if good >= 3:
                return True
            if not good and time.monotonic() > until:
                return False
            nap(2)

    def check_cameras(self):
        """Select the real cameras, then keep the first picture size at which every one really works."""
        if not self.lock.acquire(blocking=False):
            return
        try:
            info = self.cameras()
            if not info or not info["real"]:
                self.cam_note = "No cameras found. Check that each cable is pushed in, then try again."
                return
            self.busy, self.cam_note = "Setting up your cameras", ""
            chosen = self.needs_choosing(info)
            if chosen:
                new = self.choose(info)
                if not new:
                    self.cam_note = "The cameras could not be selected. Restart the board, then check again."
                    self.remember(info, False)
                    return
                info = new
            if not info["ids"]:
                self.cam_note = "No cameras are selected. Open Camera pictures in Settings to choose them."
                self.remember(info, False)
                return
            n, before = len(info["ids"]), info["size"]
            current = tuple(before) if before[0] else None
            order = ([current] if current else []) + [s for s in info["sizes"] if s != current]
            if current and not chosen and self.set_up():
                order = [current]               # another picture size would cost them their calibration
            for w, h in order[:6]:
                if (w, h) != current:
                    api("PATCH", "/api/config", {"cam": {"width": w, "height": h}})
                ok = self.streaming(n, info["fps"], 30 if (w, h) == order[0] else 6)
                if not ok and chosen:       # a new selection may need Autodarts to start again
                    chosen = False
                    self.restart()
                    for _ in range(30):
                        nap(2)
                        if api("GET", "/api/system", timeout=3)[0] == 200:
                            break
                    ok = self.streaming(n, info["fps"])
                log("cameras", n, f"{w}x{h}", "ok" if ok else "not steady")
                current = (w, h)
                if ok:
                    self.remember(info, True)
                    return
            if before[0]:
                api("PATCH", "/api/config", {"cam": {"width": before[0], "height": before[1]}})
            self.remember(info, False)
            self.cam_note = "Not every camera is giving a steady picture. Swap the camera cables to other USB ports, then check again."
        finally:
            self.busy = ""
            self.lock.release()

    @staticmethod
    def remember(info, ok):
        write_json(CAMFILE, {**read_json(CAMFILE), "ids": sorted(info["ids"]), "plugged": info["real"], "ok": ok})

    def calibrate(self):
        info = self.cameras()
        for _ in range(30):                 # asked for right after a start: give the cameras their time
            if info and len(info["ids"]) >= 3 and len(info["ids"]) == len(info["chosen"]) \
                    or self.up_since is None or time.monotonic() - self.up_since > SETTLE:
                break
            nap(2)
            info = self.cameras()
        if info and self.needs_choosing(info):
            self.check_cameras()            # pointless to calibrate before the cameras are right
            info = self.cameras()
        if not self.lock.acquire(blocking=False):
            return
        try:
            self.error = ""
            if not info or len(info["ids"]) < 3:
                self.error = self.cam_note or "Not every camera was found. Check the camera cables, then try again."
                return
            self.busy = "Calibrating. Keep clear of the board"
            first = not obj(obj(api("GET", "/api/system")[1]).get("status")).get("calibrated")
            if not self.streaming(len(info["ids"]), info["fps"]):
                self.error = "Not every camera is giving a picture yet. Check the camera cables, then try again."
                return
            done, trouble = False, ""
            for turn in (1, 2, 3):          # the first try can come too early: again before anyone hears about it
                for _ in range(20):         # without its connection Autodarts refuses, whatever the cameras see
                    self.why_not(obj(obj(api("GET", "/api/system")[1]).get("status")))
                    if not self.blocked:
                        break
                    nap(2)
                if self.blocked:
                    trouble = ("This board is being used by another unit now." if self.blocked == "taken" else
                               "Autodarts isn\u2019t connected right now, so it can\u2019t calibrate. Wait a few minutes, then try again." if self.blocked == "noConnection" else
                               "Autodarts isn\u2019t ready to calibrate. Restart Autodarts in Settings, then try again.")
                    log("calibration not asked for, Autodarts is held up by:", self.blocked)
                    break
                code, _ = api("POST", "/api/config/calibration/auto", timeout=120)
                log("calibration asked for, answer", code)
                for _ in range(15):
                    if code not in (200, 201, 202, 204, 409):
                        break
                    status = obj(obj(api("GET", "/api/system")[1]).get("status"))
                    if status.get("calibrated") and not status.get("calibratingCams") and (code != 409 or first):
                        done = True         # after a 409 (Autodarts is still busy) only when it got there by itself
                        break
                    if code == 409 and not first and not status.get("calibratingCams"):
                        break
                    nap(2)
                if done or turn == 3:
                    trouble = "Autodarts is still busy. Wait a minute, then try again." if code == 409 else ""
                    break
                nap(8)
            if done:
                os.sync()               # the plug may be pulled any moment now
                write_json(CAMFILE, {**read_json(CAMFILE), "recalibrate": False})
            else:
                self.failed_before_first = first
                self.error = trouble or ("Calibration didn\u2019t work. Take every dart out, turn the light ring on, make sure nothing "
                                         "blocks the cameras, then try again.")
        finally:
            self.busy = ""
            self.lock.release()

    # ---- runs in the background so nothing depends on the phone staying on the page
    def loop(self):
        while True:
            self.wake.wait(6 * SPEED)
            self.wake.clear()
            try:
                self.watch()
                s = self.state()
                if not s["running"] and self.asleep:
                    self.down_since = None
                    continue
                if not s["running"] and not self.installed():
                    self.down_since = None      # a new board: the owner installs it during setup
                    continue
                if not s["running"]:
                    now = time.monotonic()
                    self.down_since = self.down_since or now
                    if now - self.down_since > 300:
                        log("Autodarts has not answered for 5 minutes, restarting it")
                        self.restarts += 1
                        if self.restarts > 2:           # a quarter of an hour: this won't come right by itself
                            self.restarts = 0
                            self.broken()
                            continue
                        self.restart()
                        self.down_since = now
                    continue
                self.down_since, self.restarts = None, 0
                if self.busy:
                    continue
                if s["signed_in"]:
                    if not s["board"]:
                        now_list = self.list_boards(fresh=True)     # never decide from an old list
                        if now_list and now_list.get("canCreate", True) and not now_list.get("claimable") and not s["error"]:
                            self.use_board()
                            continue
                    elif s["pending"]:
                        api("POST", "/api/setup/finish", timeout=20)
                if self.playing():
                    continue                # nothing touches the cameras during a game
                if self.asleep or self.power:
                    continue
                if self.nap_time(s):
                    log("nobody has played for", auto_sleep(), "minutes")
                    self.sleep()
                    continue
                if not (s["signed_in"] and s["board"]):
                    continue                # one thing at a time: first the account, then the cameras
                cams = self.cameras()       # a new, missing or swapped camera is checked by itself
                if self.steady(cams) and self.must_check(cams):
                    log("cameras changed:", len(cams["chosen"]), "selected,", len(cams["ids"]), "of them working,", len(cams["real"]), "plugged in")
                    self.check_cameras()
            except Exception as e:
                log("autodarts:", repr(e))
