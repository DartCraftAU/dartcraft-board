"""Settings and small helpers shared by the DartCraft board software."""
import json, os, re, subprocess, time

HERE = os.path.dirname(os.path.abspath(__file__))
CONF = os.environ.get("DC_CONF", "/etc/dartcraft/board.json")
STATE = os.environ.get("DC_STATE", "/var/lib/dartcraft")
PRODUCT = "DartCraft Orbit"      # the product's name. The page, the home screen app and new boards all take it from here
SUPPORT = "support@dartcraft.com.au"     # where "Send to DartCraft" goes
CAMERAS = 4                     # in every kit
THERMAL = os.environ.get("DC_THERMAL", "/sys/class/thermal")
SPEED = float(os.environ.get("DC_SPEED", "1"))          # tests only: shortens every wait

DEFAULTS = {
    "hotspot": "DartCraft-Setup",
    "hotspot_password": "darts1234",
    "hostname": "dartcraft",
    "board_name": PRODUCT,
    "user": "autodarts",
    "update_url": "",
    "play_url": "https://play.autodarts.com",
    "help_url": "https://dartcraft.com.au",
}


def load_conf():
    try:
        with open(CONF) as f:
            return {**DEFAULTS, **json.load(f)}
    except (OSError, ValueError):
        return dict(DEFAULTS)


CFG = load_conf()


listeners = []                  # record.py keeps what is said here on the card


def log(*a):
    print(*a, flush=True)
    for hear in listeners:
        hear(" ".join(map(str, a)))


def clean(text):
    """Without passwords, keys and tokens."""
    text = re.sub(r"(?i)\b(psk|password|api[_-]?key|token|secret)(\"?\s*[:=]\s*\"?)[^\s\",]+", r"\1\2***", text)
    return re.sub(r"\b[A-Za-z0-9_\-]{12,}\.[A-Za-z0-9_\-]{12,}\.[A-Za-z0-9_\-]{12,}\b", "***", text)


# What a healthy board says at every start, and other devices on the network asking in an old way, every minute
NOISE = re.compile(r"legacy unicast packet|KASLR disabled|Static allocation of GPIO|using dummy regulator|reading read-only switch|voltages below defined"
                   r"|dummy supplies not allowed|data=journal disables|skip the \w+ init|ac[23]00-\w+ .*error -22|alsa|sound-card\.rules|Setting file flags is only"
                   r"|No NSS support for mDNS|Automounting of tracing|No PHY found|phy init again|bgscan simple|Forward time jump|Failed to get driver for 'eth0'")


def quiet_log(text, keep=150):
    """Log lines without the ones that only look like trouble."""
    return "\n".join([l for l in text.splitlines() if not NOISE.search(l)][-keep:])


def nap(seconds):
    time.sleep(seconds * SPEED)


def read(path, default=""):
    try:
        with open(path, errors="replace") as f:
            return f.read()
    except OSError:
        return default


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".new"
    with open(tmp, "w") as f:
        json.dump(data, f)
        f.flush()
        os.fsync(f.fileno())        # survives the plug being pulled straight after
    os.replace(tmp, path)


def read_json(path):
    try:
        d = json.loads(read(path, "{}"))
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


def run(*cmd, timeout=60, stdin=None):
    """Returns (exit code, output, error text). Never raises."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout, input=stdin,
                           env={**os.environ, "LC_ALL": "C.UTF-8", "LANGUAGE": "C", "NO_COLOR": "1"})
        return p.returncode, p.stdout, p.stderr.strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, "", str(e)


def unit_id():
    """Four characters that identify this board, always the same for the same hardware."""
    for p in ("/sys/class/net/eth0/address", "/sys/class/net/end0/address", "/sys/class/net/wlan0/address"):
        mac = re.sub(r"[^0-9a-fA-F]", "", read(p))
        if len(mac) == 12 and int(mac, 16):
            return mac[-4:].upper()
    serial = re.sub(r"[^0-9a-fA-F]", "", read("/proc/device-tree/serial-number"))
    return serial[-4:].upper() or "0000"


PARTS = re.compile(r"(?i)\bbig[ _-]?tree[ _-]?tech\b|\bbigtree\w*|\bbtt\b([ _-]?(pi|cb1)\b)?|\bcb1\b|\bbtt_\w+|\ballwinner\b|\bsun\d+i\b|\w*sunxi\w*|\bh61[68]\b"
                   r"|\barmbian[\w-]*|\braspberry ?pi\b( \d\w*)?|\braspi[\w-]*|\brpi[\w-]*|\bbcm\d+\b|\bac[23]00\b")


def hide(text):
    """What a customer can read never says which board is inside."""
    return PARTS.sub("board", text)
