"""The button on the computer box, the light in it, and the switch for the light ring.

They sit on the board's 40 pin header, on the same places for every board we use. Talks straight to
Linux's own pin interface, so nothing extra has to be installed. A board without these parts, or with
a header we don't know, simply carries on without them.

The light runs as a small program of its own (this file, started with a pin). A pin is only ever on or off,
so dimming means switching it 125 times a second, and that has to stay even while the board is busy.
"""
import fcntl, glob, math, os, select, struct, subprocess, sys, time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from common import CAMERAS, SPEED, STATE, log, read_json

DEV = os.environ.get("DC_DEV", "/dev")
# Name of the pin chip: which line is on pin 7 (button), 18 (light in the button) and 37 (light ring switch)
HEADERS = {
    "300b000.pinctrl": (71, 73, 79),        # BTT Pi V1.2: PC7, PC9, PC15
    "pinctrl-bcm2835": (4, 24, 26),         # Raspberry Pi 3 and older
    "pinctrl-bcm2711": (4, 24, 26),         # Raspberry Pi 4
    "pinctrl-rp1": (4, 24, 26),             # Raspberry Pi 5
}
CHIP_INFO, GET_LINE, SET_VALUES = 0x8044B401, 0xC250B407, 0xC010B40F      # linux/gpio.h
ACTIVE_LOW, INPUT, OUTPUT, PRESSED, PULL_UP = 2, 4, 8, 16, 256
SETTLE = 50000      # millionths of a second a press must last, so interference on the lead is not a press

# What the light in the button does: seconds on, off, on, off ... then again from the start
LIGHTS = {
    "ready": (1,),                          # steady
    "setup": (1, 1),                        # slow blink: open the page on your phone
    "problem": (.2, .2),                    # fast blink: something needs a look
    "busy": (.2, .2, .2, 1.2),              # two short flashes: one moment
}                                           # "asleep" is not in here: a slow pulse, see glow()
PULSE = 5                   # seconds for one slow pulse, from dark to bright and back
CYCLE = .008                # seconds for one on and off when dimming: too quick to see
LEVELS = {"off": 0, "low": .4, "medium": .65, "full": 1.0}       # how bright it looks
LEVELFILE = os.path.join(STATE, "button-light.json")
WAIT = 20 * SPEED           # a problem has to last this long before the light shows it
STARTING = 180 * SPEED      # Autodarts can take this long to start


def find_header():
    """Returns (path of the pin chip, its three lines), or None."""
    for path in sorted(glob.glob(os.path.join(DEV, "gpiochip*"))):
        try:
            fd = os.open(path, os.O_RDWR | os.O_CLOEXEC)
            try:
                info = fcntl.ioctl(fd, CHIP_INFO, bytes(68))
            finally:
                os.close(fd)
        except OSError:
            continue
        label = info[32:64].split(b"\0")[0].decode(errors="replace")
        if label in HEADERS:
            return path, HEADERS[label]
    return None


def claim(path, line, flags, settle=0):
    """Take one pin. Returns its file, or None when something else already uses it."""
    # gpio_v2_line_config: flags, number of attributes, padding, then room for 10 attributes of 24 bytes
    attribute = struct.pack("=IIQQ", 3, 0, settle, 1) if settle else b""
    config = struct.pack("=QI20x", flags, 1 if settle else 0) + attribute.ljust(240, b"\0")
    ask = struct.pack("=I252x32s", line, b"dartcraft") + config + struct.pack("=II20xi", 1, 0, 0)
    try:
        fd = os.open(path, os.O_RDWR | os.O_CLOEXEC)
        try:
            return struct.unpack("=i", fcntl.ioctl(fd, GET_LINE, ask)[-4:])[0]
        finally:
            os.close(fd)
    except OSError as e:
        log("pin line", line, "can't be used:", e)
        return None


def level():
    """The brightness chosen on the page."""
    name = read_json(LEVELFILE).get("level")
    return name if isinstance(name, str) and name in LEVELS else "full"


def put(fd, on):
    if fd is not None:
        fcntl.ioctl(fd, SET_VALUES, struct.pack("=QQ", int(on), 1))


def glow(name, t):
    """How bright the light should look, 0 to 1, t seconds after this began."""
    if name == "asleep":
        return (1 - math.cos(2 * math.pi * t / PULSE)) / 2
    pattern = LIGHTS[name]
    if len(pattern) == 1:
        return 1
    t %= sum(pattern)
    for n, part in enumerate(pattern):
        if t < part:
            return 1 - n % 2
        t -= part
    return 0


def shine(path, line):
    """The light's own program. Each line it is sent says what to show and how bright. Stops when the board software does."""
    fd = claim(path, line, OUTPUT)
    if fd is None:
        return 1
    try:
        os.sched_setscheduler(0, os.SCHED_FIFO, os.sched_param(1))      # goes first, or the light flickers during a game
    except OSError as e:
        log("light: no priority:", e)
    name, bright, on, began, checked = "busy", 1.0, None, time.monotonic(), 0.0

    def switch(want):
        nonlocal on
        if want != on:
            put(fd, want)
            on = want

    while True:
        now = time.monotonic()
        share = (glow(name, now - began) * bright) ** 2.2      # eyes see half the light as much more than half as bright
        if name == "asleep" and bright:
            share = max(share, .015)            # down to a faint glow: switching off would show as a jump
        steady = share < .01 or share > .99
        if steady:
            switch(share > .5)
        else:
            switch(True)
            time.sleep(share * CYCLE)
            switch(False)
            time.sleep(max(0, now + CYCLE - time.monotonic()))
        if steady or now - checked > .05:
            checked = now
            if select.select([0], [], [], .02 if steady else 0)[0]:
                words = os.read(0, 4096).decode().split()
                if not words:
                    switch(False)
                    return 0
                if words[-2] != name:
                    name, began = words[-2], time.monotonic()
                bright = LEVELS[words[-1]]


class Button:
    def __init__(self, net, darts, care, internet):
        """internet is a question to ask: is there any?"""
        self.net, self.darts, self.care, self.internet = net, darts, care, internet
        self.button = self.light = self.ring = None
        self.light_pin, self.light_at, self.told = None, 0.0, None
        self.trouble_since = None
        self.shown = "busy"
        self.installing = lambda: False     # set by board.py

    @property
    def fitted(self):
        """For the page: can this board have a button and switch the light ring? The parts themselves can't be seen."""
        return self.button is not None and self.ring is not None

    def connect(self):
        found = find_header()
        if not found:
            log("no header for a button on this board")
            return False
        path, (button, light, ring) = found
        self.ring = claim(path, ring, OUTPUT)
        self.light_pin = path, light
        self.start_light()
        self.button = claim(path, button, INPUT | ACTIVE_LOW | PULL_UP | PRESSED, SETTLE)
        log("button and light ring switch:", *("ok" if x is not None else "not available" for x in (self.button, self.ring)))
        return True

    def start_light(self):
        self.light_at, self.told = time.monotonic(), None
        self.light = subprocess.Popen([sys.executable, "-I", "-u", os.path.realpath(__file__), self.light_pin[0], str(self.light_pin[1])],
                                      stdin=subprocess.PIPE)

    def tell_light(self, say):
        """Only when something changed. A light that stopped gets another go after a minute."""
        if self.light.poll() is not None:
            if time.monotonic() - self.light_at < 60:
                return
            self.start_light()
        if say != self.told:
            try:
                self.light.stdin.write(say.encode())
                self.light.stdin.flush()
                self.told = say
            except OSError:         # it stopped just now: the next round sees that
                pass

    # ---- what the light should say
    def now(self):
        d, mode = self.darts, self.net.mode
        if d.power == "waking":
            return "busy"
        if d.asleep or d.power:
            return "asleep"
        if mode == "hotspot":
            return "setup"
        if d.busy or self.care.job.running or mode in ("starting", "connecting"):
            return "busy"
        if mode == "offline":       # just switched on: the router gets a minute
            return "busy" if time.monotonic() - (self.net.offline_since or 0) < 60 * SPEED else "problem"
        if not d.installed():       # still being set up
            return "busy" if self.installing() else "problem" if d.damaged() else "setup"
        if not d.answered:
            return "busy" if time.monotonic() - d.answered_at < STARTING else "problem"
        if self.internet() is False:
            return "problem"
        s, c = d.last_state, d.last_cams
        if not (s.get("signed_in") and s.get("board") and s.get("calibrated")):
            return "setup"
        if c and (c["gone"] or len(c["ids"]) < CAMERAS):
            return "problem"
        return "ready"

    def status(self):
        """The same, but a short hiccup doesn't make the light go off."""
        want = self.now()
        if want != "problem":
            self.trouble_since = None
            self.shown = want
        else:
            self.trouble_since = self.trouble_since or time.monotonic()
            if time.monotonic() - self.trouble_since >= WAIT:
                self.shown = want
            elif self.shown == "asleep":
                self.shown = "busy"
        return self.shown

    def ring_on(self):
        """On whenever the board is awake, so the cameras can see. Off as soon as it goes to sleep."""
        d = self.darts
        return d.power == "waking" or not (d.asleep or d.power)

    # ---- the button
    def pressed(self):
        """Sleep or wake, the same as on the page. Does nothing while the board is in the middle of something."""
        d = self.darts
        if d.busy or d.power:
            log("button: still busy")
            return
        log("button:", "wake up" if d.asleep else "sleep")
        d.start_power(d.asleep)

    def loop(self):
        if not self.connect():
            return
        looked, ring = -1.0, None
        while True:
            try:
                now = time.monotonic()
                if self.ring_on() != ring:
                    put(self.ring, not ring)
                    ring = not ring
                if now - looked > .4:
                    looked = now
                    self.tell_light(f"{self.status()} {level()}\n")
                if self.button is None:
                    time.sleep(.05)
                elif select.select([self.button], [], [], .05)[0]:
                    os.read(self.button, 48 * 16)       # several at once still count as one press
                    self.pressed()
                    looked = -1.0
            except Exception as e:      # a loose wire must never stop the board
                log("button:", repr(e))
                time.sleep(5)


if __name__ == "__main__":
    sys.exit(shine(sys.argv[1], int(sys.argv[2])))
