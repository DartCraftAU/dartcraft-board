#!/usr/bin/env python3
"""Packs src/ into a new version.   python3 make-release.py 1.0.1 "What changed" """
import hashlib, json, os, re, sys, tarfile
here = os.path.dirname(os.path.abspath(__file__))
if len(sys.argv) < 2 or not re.fullmatch(r"\d+\.\d+\.\d+(-beta\.\d+)?", sys.argv[1]):
    sys.exit(__doc__)
ver, notes = sys.argv[1], " ".join(sys.argv[2:])
open(here + "/src/VERSION", "w").write(ver + "\n")
name = f"dartcraft-board-{ver}.tar.gz"
def keep(t):
    if "__pycache__" in t.name:
        return None
    t.uid = t.gid = 0; t.uname = t.gname = "root"
    script = os.path.basename(t.name) in ("board.py", "install.sh") or ("system/" in t.name and "." not in os.path.basename(t.name))
    t.mode = 0o755 if t.isdir() or script else 0o644
    return t
with tarfile.open(f"{here}/{name}", "w:gz") as t:
    for f in sorted(os.listdir(here + "/src")):
        t.add(f"{here}/src/{f}", f, filter=keep)
data = open(f"{here}/{name}", "rb").read()
json.dump({"version": ver, "file": name, "sha256": hashlib.sha256(data).hexdigest(), "notes": notes, "commit": os.environ.get("COMMIT", "")}, open(here + "/release.json", "w"), indent=1)
print("Made", name, len(data) // 1024, "KB")
