"""The app updating itself, on a real Windows PC and Mac (build.yml runs it on GitHub's): an old build, two broken ones
and a new one built here, each opened as a person does, with a stand-in for GitHub's releases that cuts a download off,
hands out a tampered one, or never answers. `python check_update.py`: says each step, ends with 1 at the first that
fails. `python check_update.py --released TAG FILES...`: these, as published under TAG on GitHub,
asked for and downloaded as the app does.
"""

from __future__ import annotations

import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import release
import updates
from mirage_app import _powershell  # pyright: ignore[reportPrivateUsage]

WINDOWS = sys.platform == "win32"
WORK = Path(tempfile.mkdtemp()).resolve()
if WINDOWS:  # (a folder of its own, whose name has a space and accents)
    os.environ["LOCALAPPDATA"] = str(WORK / "Zoë Ünï 日本")
KEY, OTHER = "a key for these checks alone, not the real one", "and another one, that the apps here don't know"
NAME = updates.DOWNLOADS.get(sys.platform, "")
BROKEN = {
    2: "raise SystemExit(1)",  # ends as it opens
    3: "import time; time.sleep(600)",  # never draws its window
    # opens from beside, never from its place
    4: "import sys\nif '--update' not in sys.argv: raise SystemExit(1)\nimport window\nwindow.main()",
    # opens from its place, and dies a second later
    5: "import os, threading, window\nsay = window.updates.say\ndef dies(mark):\n    say(mark)\n"
    "    if mark == 'opened-there': threading.Timer(1, os._exit, (1,)).start()\n"
    "window.updates.say = dies\nwindow.main()",
}
LAST = 6

built: dict[int, Path] = {}  # each build's download
offered, how = 1, "whole"
asked: list[str] = []  # the files downloaded, or begun
now = threading.Event()


class GitHub(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        name = self.path.rpartition("/")[2]
        if how == "silent":
            now.wait(120)
            return
        if name == updates.MANIFEST:
            file = release.entry(offered, "c", built[offered])
            body = release.manifest(OTHER if how == "forged" else KEY, {NAME: file}).encode()
        else:
            asked.append(name)
            body = built[offered].read_bytes()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if name != updates.MANIFEST and how == "cut":
            body = body[: len(body) // 2]
        if name != updates.MANIFEST and how == "tampered":
            body = body[:-1000] + bytes([body[-1000] ^ 1]) + body[-999:]
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass


def build(number: int, port: int) -> Path:
    """A build stamped with this number, as its download."""
    here, out = Path.cwd(), WORK / f"out{number}"
    entry = here / "window.py"
    if number in BROKEN:
        entry = WORK / f"broken{number}.py"
        entry.write_text(BROKEN[number], encoding="utf-8")
    said = {"number": number, "commit": "c", "key": release.public(KEY), "files": f"http://127.0.0.1:{port}"}
    (WORK / "build.json").write_text(json.dumps(said))
    name = Path(NAME).stem if WINDOWS else updates.APP
    data = [here / "remote_access.sh", here / "icon.png", here / "launcher.html", WORK / "build.json"]
    subprocess.run([sys.executable, "-m", "PyInstaller", "--windowed", *(["--onefile"] if WINDOWS else []),
                    "--noconfirm", "--log-level", "ERROR", "--name", name, "--paths", str(here), "--distpath", str(out),
                    "--workpath", str(WORK / "work"), "--specpath", str(WORK),
                    *(f"--add-data={d}{os.pathsep}." for d in data), str(entry)], check=True)  # fmt: skip
    if not WINDOWS:
        make = ["hdiutil", "create", "-volname", updates.APP, "-srcfolder", str(out / f"{name}.app"), "-ov", "-format",
                "UDZO", "-quiet", str(out / NAME)]  # fmt: skip
        for _ in range(5):  # (now and then "Resource busy" on GitHub's Macs)
            if not subprocess.run(make).returncode:
                break
            time.sleep(10)
    return out / NAME


def windows() -> list[str]:
    """The program behind each window of the app's that shows."""
    if WINDOWS:
        return _powershell("Get-Process Mirage* | Where-Object { $_.MainWindowTitle } | "
                           "ForEach-Object { $_.Path }").splitlines()  # fmt: skip
    import Quartz  # pyright: ignore

    quartz = cast(Any, Quartz)
    listed = cast(list[dict[str, Any]], quartz.CGWindowListCopyWindowInfo(quartz.kCGWindowListOptionOnScreenOnly, 0))
    pids = {str(w["kCGWindowOwnerPID"]) for w in listed if w.get("kCGWindowOwnerName") == updates.APP}
    return [subprocess.run(["ps", "-o", "comm=", "-p", p], capture_output=True, text=True).stdout.strip() for p in pids]


def shows(app: Path) -> bool:
    """Whether the only window of the app's is this one's."""
    found = windows()
    return bool(found) and all(Path(w.strip()).is_relative_to(app) for w in found)


def end() -> None:
    """Every copy of the app killed, as a power cut would."""
    args = ["taskkill", "/F", "/T", "/IM", NAME] if WINDOWS else ["pkill", "-9", "-x", updates.APP]
    subprocess.run(args, capture_output=True)
    time.sleep(2)


def until(what: str, done: Callable[[], Any], seconds: float = 90) -> None:
    began = time.monotonic()
    while time.monotonic() - began < seconds:
        if done():
            print(f"ok: {what} ({time.monotonic() - began:.0f}s)", flush=True)
            return
        time.sleep(0.3)
    print(f"FAILED: {what} ({time.strftime('%H:%M:%S')})\nwindows: {windows()}\nasked: {asked}", flush=True)
    for p in [updates.folder(), *updates.folder().glob("*"), *updates.folder().glob("*/*")]:
        print(p, p.stat().st_size if p.is_file() else "")
    if WINDOWS:
        print(_powershell("Get-CimInstance Win32_Process | Where-Object { $_.Name -match 'Mirage|WerFault' } | "
                          "ForEach-Object { \"$($_.ProcessId) of $($_.ParentProcessId) since $($_.CreationDate): "
                          "$($_.CommandLine)\" }"))  # fmt: skip
    else:
        print(subprocess.run(["pgrep", "-fl", updates.APP], capture_output=True, text=True).stdout)
    for log in (updates.base() / "app.log", updates.folder() / "started.log"):
        print(log.name, log.read_text(encoding="utf-8", errors="replace")[-3000:] if log.exists() else "isn't there")
    sys.stdout.flush()  # (os._exit doesn't)
    end()
    os._exit(1)


def main() -> None:
    global offered, how
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), GitHub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    for number in (1, *BROKEN, LAST):
        built[number] = build(number, server.server_address[1])
        print(f"built {number}: {built[number].stat().st_size >> 20} MB", flush=True)
    place = (updates.base().parent / "Programs" / updates.APP / NAME if WINDOWS
             else Path("/Applications") / f"{updates.APP}.app")  # fmt: skip

    def app_of(number: int) -> Path:
        return built[number] if WINDOWS else built[number].parent / f"{updates.APP}.app"

    def is_build(number: int) -> bool:
        """Whether what's in place is this build, whole."""
        if WINDOWS:
            return place.read_bytes() == built[number].read_bytes()
        whole = subprocess.run(["codesign", "--verify", "--deep", "--strict", str(place)], capture_output=True)
        said = next(place.rglob("build.json"), None)
        return not whole.returncode and said is not None and json.loads(said.read_text())["number"] == number

    def start() -> None:
        if WINDOWS:
            subprocess.Popen([str(place)])
        else:
            subprocess.run(["open", "-n", str(place)], check=True)

    def downloaded(number: int) -> bool:
        there = updates.folder() / str(number)
        return (there / (NAME if WINDOWS else f"{updates.APP}.app")).exists()

    def put_first() -> None:
        """The old build in place, and nothing downloaded."""
        shutil.rmtree(updates.folder(), ignore_errors=True)
        place.parent.mkdir(parents=True, exist_ok=True)
        if WINDOWS:
            shutil.copy2(app_of(1), place)
        else:
            shutil.rmtree(place, ignore_errors=True)
            subprocess.run(["ditto", str(app_of(1)), str(place)], check=True)

    put_first()
    offered = 1
    start()
    until("the old build opens", lambda: shows(place))
    time.sleep(5)
    assert not asked, "it downloaded its own build"
    end()
    offered = LAST
    for how, what in (("silent", "GitHub never answers"), ("forged", "one signed by another key"),
                      ("cut", "a download cut off"), ("tampered", "a tampered download")):  # fmt: skip
        asked.clear()
        start()
        until(f"{what}: it opens as ever", lambda: shows(place))
        if how in ("cut", "tampered"):
            until("(asked for)", lambda: asked, 30)
        time.sleep(8)
        assert not downloaded(LAST) and (asked or how in ("silent", "forged")), f"{what}: {asked}"
        print("ok: and it's not taken", flush=True)
        end()
    now.set()
    how = "whole"
    for offered, what in ((2, "one that ends as it opens"), (3, "one that never draws its window"),
                          (4, "one that opens from beside, never from its place"),
                          (5, "one that opens from its place, then dies")):  # fmt: skip
        start()
        until(f"downloaded: {what}", lambda: downloaded(offered))  # noqa: B023
        assert is_build(1), "put in place while the app was open"
        end()
        start()
        until("the old build opens instead", lambda: is_build(1) and shows(place), 200)
        if offered == 3:  # (it may only have been slow: tried once more)
            end()
            start()
            until("and the second time", lambda: shows(place), 80)
        assert is_build(1), "the old build isn't the one in place"
        asked.clear()
        time.sleep(8)
        end()
        start()
        until("and at once the time after", lambda: shows(place), 40)
        time.sleep(8)
        assert not asked and not downloaded(offered), "the broken build was downloaded again"
        end()
    offered = LAST
    start()
    until("downloaded: a new build", lambda: downloaded(LAST))
    end()
    start()
    until("it's in place, and open", lambda: is_build(LAST) and shows(place), 180)
    time.sleep(updates.WATCH_SECONDS + 20)
    assert is_build(LAST) and shows(place), "the new build was taken away again"
    print("ok: and it stays", flush=True)
    end()
    put_first()
    start()
    until("downloaded again, for what goes wrong on the way", lambda: downloaded(LAST))
    end()
    if WINDOWS:  # (an antivirus reading the app: Windows won't have it replaced meanwhile)
        with place.open("rb"):
            print(f"held, and started at {time.strftime('%H:%M:%S')}", flush=True)
            start()
            until("the app held by another program: the old build opens", lambda: is_build(1) and shows(place), 180)
        said = updates.base() / "app.log"
        print(said.read_text(encoding="utf-8", errors="replace")[-2000:] if said.exists() else "no app.log", flush=True)
        print(sorted(str(p.relative_to(updates.base())) for p in updates.base().rglob("*") if p.is_file())[:40], flush=True)
        end()
    for seconds in (3.0, 9.0):  # (a power cut, or two)
        start()
        time.sleep(seconds)
        end()
        assert is_build(1) or is_build(LAST), "neither build is in place"
        print(f"ok: cut {seconds:.0f}s in, a whole app is in place ({1 if is_build(1) else LAST})", flush=True)
    start()
    until("the new build is in place, and open", lambda: is_build(LAST) and shows(place), 180)
    until("and what was downloaded is gone", lambda: end() or start() or time.sleep(15) or not downloaded(LAST), 120)
    until("it opens as ever", lambda: shows(place))
    until("nothing's left beside it",
          lambda: [p.name for p in place.parent.iterdir() if "Mirage" in p.name] == [place.name], 40)  # fmt: skip
    if not WINDOWS:
        marks = subprocess.run(["xattr", "-r", str(place)], capture_output=True, text=True).stdout
        assert "quarantine" not in marks, marks
    end()
    # an old download opened again: the newer one in place opens instead
    old = WORK / "Downloads" / app_of(1).name
    old.parent.mkdir()
    if WINDOWS:
        shutil.copy2(app_of(1), old)
        subprocess.Popen([str(old)])
    else:
        subprocess.run(["ditto", str(app_of(1)), str(old)], check=True)
        subprocess.run(["open", "-n", str(old)], check=True)
    until("an old download opened again opens the newer one", lambda: shows(place))
    assert is_build(LAST), "the old download replaced the newer app"
    end()
    print("all good")


def released(tag: str, *new: str) -> None:
    repository = updates.RELEASES.removesuffix("/releases/latest")
    found = {"files": f"{repository}/releases/download/{tag}", "api": f"{updates.API.removesuffix('latest')}tags/{tag}"}
    read = updates._read  # pyright: ignore[reportPrivateUsage]

    def signed_in(url: str) -> Any:
        """(GitHub's limit without a sign-in is shared by all of its own machines: asked with this run's)"""
        if not url.startswith("https://api.github.com/"):
            return read(url)
        return json.loads(subprocess.run(["gh", "api", url], check=True, capture_output=True).stdout)

    updates._read = signed_in  # pyright: ignore[reportPrivateUsage]
    for system in updates.DOWNLOADS:
        sys.platform = system
        number, name, size, digest = updates.newest(found)
        if not number and name not in new:
            print(f"ok: {name} isn't named: nothing new for its apps")
            continue
        assert number, f"{name} isn't named"
        updates.fetch(f"{found['files']}/{name}", WORK / name, size, digest, lambda: True)
        print(f"ok: build {number}, {name}: {size >> 20} MB, as GitHub's own SHA-256 has it")


if __name__ == "__main__":
    released(*sys.argv[2:]) if sys.argv[1:2] == ["--released"] else main()
