"""Offline self-check for the web UI's search ranking and peer failover: python3 ui/test_ui.py"""
import os
import re
import shutil
import subprocess
import sys
import tempfile

os.environ.update(WEB_DATA_PATH=tempfile.mkdtemp())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "discovery"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ui  # noqa: E402


def f(user, name, ext="flac", free=True, queue=0, length=200, bitRate=None, bitDepth=None):
    return {"user": user, "filename": f"M\\{user}\\{name}", "name": name, "size": 100, "ext": ext, "free": free,
            "queue": queue, "speed": 1, "length": length, "bitRate": bitRate, "bitDepth": bitDepth}


# quality first, then a free slot, then the shorter queue
files = [f("mp3", "x.mp3", "mp3", bitRate=320), f("busy", "x.flac", free=False, queue=1),
         f("long", "x.flac", queue=50), f("short", "x.flac", queue=2), f("hires", "x.flac", free=False, bitDepth=24)]
assert [x["user"] for x in sorted(files, key=ui.rank)] == ["hires", "short", "long", "busy", "mp3"]

assert ui.track_id(f("a", "Covet - Effloresce - 06 - Howl.flac")) == ui.track_id(f("b", "0106 - Howl.flac")) == "howl"
assert not ui.same_track(f("a", "06 - Howl.flac"), f("b", "06 - Howl.flac", length=260))  # another song
assert ui.same_track(f("a", "06 - Howl.flac"), f("b", "06 - Howl.mp3", "mp3"))  # another format: a last resort

# hasko refuses, offline is gone, swift has it: the line moves on and remembers who is after swift
sent = []
ui.post_download = lambda user, fs: (_ for _ in ()).throw(OSError("offline")) if user == "offline" else sent.append(user)
ui._searches["s"] = sorted([f("hasko", "0106 - Howl.flac"), f("offline", "06 Howl.flac"),
                            f("swift", "Covet - Effloresce - 06 - Howl.flac", queue=3),
                            f("last", "Howl.flac", queue=9), f("other", "0105 - Falkor.flac"),
                            f("mp3", "06 - Howl.mp3", "mp3", bitRate=320)], key=ui.rank)
ui.enqueue("hasko", [{"filename": "M\\hasko\\0106 - Howl.flac", "size": 100}], "s")
assert sent == ["hasko"] and [a["user"] for a in ui._next[("hasko", "M\\hasko\\0106 - Howl.flac")]] == \
    ["offline", "swift", "last", "mp3"]
ui.sk = lambda path, *a, **k: [{"username": "hasko", "directories": [{"files": [
    {"filename": "M\\hasko\\0106 - Howl.flac", "state": "Completed, Rejected"}]}]}]
ui.check_refusals()
ui.check_refusals()  # once only
assert sent == ["hasko", "swift"], sent
assert [a["user"] for a in ui._next[("swift", "M\\swift\\Covet - Effloresce - 06 - Howl.flac")]] == ["last", "mp3"]
assert "hasko" in ui._shy and "offline" in ui._shy
# an mp3 you picked falls back to the flacs only after every other mp3
ui._searches["t"] = sorted([f("a", "x.mp3", "mp3", bitRate=320), f("b", "x.flac"), f("c", "x.mp3", "mp3", bitRate=128)],
                           key=ui.rank)
ui.enqueue("a", [{"filename": "M\\a\\x.mp3", "size": 100}], "t")
assert [x["user"] for x in ui._next[("a", "M\\a\\x.mp3")]] == ["c", "b"]
# a peer that refused lately is tried last, not skipped: nobody else left means asking them again
sent.clear()
ui.failover([f("hasko", "Howl.flac"), f("fresh", "Howl.flac")])
assert sent == ["fresh"] and [x["user"] for x in ui._next[("fresh", "M\\fresh\\Howl.flac")]] == ["hasko"]
ui.failover([f("hasko", "Howl.flac")])
assert sent == ["fresh", "hasko"]

# the page's script parses (the Python checks never load it); skipped where node is missing
if shutil.which("node"):
    page = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html"), encoding="utf-8").read()
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as js:
        js.write("\n".join(re.findall(r"<script[^>]*>(.*?)</script>", page, re.S)))
    check = subprocess.run(["node", "--check", js.name], capture_output=True, text=True)
    assert check.returncode == 0, check.stderr
print("ok")
