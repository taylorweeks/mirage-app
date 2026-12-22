"""The app keeping itself current: the newest build published in its public repository, downloaded while the app is open
and put in place the next time it opens.

No opening is ever left without an app. What's in place isn't touched until the new build has opened from beside
(`try_newer`), as it would anywhere, and drawn its sign-in. Then it puts a copy of itself in place, in one step, and
opens that (`take_over`); the old one is kept until it has drawn too. One that doesn't is never tried again, and the app
that was there opens instead.

build.yml stamps each build (build.json: its number, its commit, the public half of the signing key) and publishes
update.json with it (release.py): the number, and each file's size and SHA-256, signed with Ed25519. A build stamped
without a key takes the SHA-256 GitHub itself gives.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from mirage_app import (
    APP,
    DETACHED,
    IN_PLACE,
    NO_WINDOW,
    TLS,
    WINDOWS_EXE,
    _bundle,  # pyright: ignore[reportPrivateUsage]
    _fresh_env,  # pyright: ignore[reportPrivateUsage]
    base,
    bundled,
    held,
    misplaced,
    swap,
    to_disk,
)

RELEASES = "https://github.com/taylorweeks/mirage-app/releases/latest"  # where a person downloads it, too
FILES = f"{RELEASES}/download"
API = "https://api.github.com/repos/taylorweeks/mirage-app/releases/latest"
MANIFEST = "update.json"
DOWNLOADS = {"win32": WINDOWS_EXE, "darwin": "Mirage-Strategies.dmg"}
EVERY_SECONDS = 3 * 3600.0  # how often an open app asks
TRY_SECONDS = 30.0  # you wait this long on a new build that shows nothing, then the one you had opens
SLOW_TRIES = 2  # openings one that shows nothing in time is given (a slow PC is quicker the second time)
WATCH_SECONDS = 90.0  # and one opened from its place, with "Updating…" on the screen
TRIES = 5  # openings a build that draws, but never gets in place, is given
ALONE_SECONDS = 30.0  # the app that started a new build is gone well within this
LARGEST = 1 << 30
UPDATE, AS_IS = "--update", "--as-is"  # how the app starts a new build, and how that one starts what's in place


# --- the signature (Ed25519, RFC 8032: only public values here, so nothing to hide in its timing) ----------------

P = 2**255 - 19
ORDER = 2**252 + 27742317777372353535851937790883648493
D = -121665 * pow(121666, -1, P) % P
Point = tuple[int, int, int, int]


def _add(a: Point, b: Point) -> Point:
    m, n = (a[1] - a[0]) * (b[1] - b[0]) % P, (a[1] + a[0]) * (b[1] + b[0]) % P
    c, d = 2 * a[3] * b[3] * D % P, 2 * a[2] * b[2] % P
    e, f, g, h = n - m, d - c, d + c, n + m
    return e * f % P, g * h % P, f * g % P, e * h % P


def times(k: int, point: Point) -> Point:
    out: Point = (0, 1, 1, 0)
    while k:
        if k & 1:
            out = _add(out, point)
        point, k = _add(point, point), k >> 1
    return out


def packed(point: Point) -> bytes:
    z = pow(point[2], -1, P)
    x, y = point[0] * z % P, point[1] * z % P
    return (y | (x & 1) << 255).to_bytes(32, "little")


def unpacked(raw: bytes) -> Point:
    whole = int.from_bytes(raw, "little")
    y, odd = whole & (2**255 - 1), whole >> 255
    square = (y * y - 1) * pow(D * y * y + 1, -1, P) % P
    x = pow(square, (P + 3) // 8, P)
    if (x * x - square) % P:
        x = x * pow(2, (P - 1) // 4, P) % P
    if len(raw) != 32 or y >= P or (x * x - square) % P or (not x and odd):
        raise ValueError("not a point")
    x = P - x if x & 1 != odd else x
    return x, y, 1, x * y % P


BASE = unpacked((4 * pow(5, -1, P) % P).to_bytes(32, "little"))


def challenge(*parts: bytes) -> int:
    return int.from_bytes(hashlib.sha512(b"".join(parts)).digest(), "little") % ORDER


def signed(public: bytes, message: bytes, signature: bytes) -> bool:
    """Whether `signature` is `message`'s, by the key whose public half this is."""
    try:
        s = int.from_bytes(signature[32:], "little")
        key, r = unpacked(public), unpacked(signature[:32])
    except ValueError:
        return False
    k = challenge(signature[:32], public, message)
    return len(signature) == 64 and s < ORDER and packed(times(s, BASE)) == packed(_add(r, times(k, key)))


# --- what's here -------------------------------------------------------------------------------------------------


def stamp() -> dict[str, Any]:
    """This build's stamp ({} run from source: it never updates)."""
    try:
        return cast(dict[str, Any], json.loads(bundled("build.json").read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}


def place() -> Path | None:
    """The app where it belongs, to be replaced (the .exe, or a Mac's .app); None when it can't be: opened from
    somewhere else, or no right to write there."""
    if os.environ.get("MIRAGE_STAY") or misplaced():
        return None
    exe = Path(sys.executable).resolve()
    if sys.platform == "win32":
        return exe
    bundle = _bundle(exe)
    return bundle if bundle and os.access(bundle.parent, os.W_OK) and os.access(bundle, os.W_OK) else None


def folder() -> Path:
    """What's downloaded: a folder for each build, named by its number."""
    return base() / "update"


def _number(path: Path) -> int:
    try:
        return int(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0


class Open:
    """Every open copy of the app holds one byte of app.open, so each can tell whether it's the only one."""

    COPIES = 32

    def __init__(self) -> None:
        self._file = (base() / "app.open").open("a+b")
        self._mine: int | None = None
        for _ in range(20):  # (another copy looking holds them all, for a moment)
            self._mine = next((k for k in range(self.COPIES) if self._lock(k)), None)
            if self._mine is not None:
                break
            time.sleep(0.05)

    def _lock(self, k: int, on: bool = True) -> bool:
        try:
            if sys.platform == "win32":
                import msvcrt

                self._file.seek(k)
                msvcrt.locking(self._file.fileno(), msvcrt.LK_NBLCK if on else msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.lockf(self._file, fcntl.LOCK_EX | fcntl.LOCK_NB if on else fcntl.LOCK_UN, 1, k)
        except OSError:
            return False
        return True

    def alone(self) -> bool:
        others = [k for k in range(self.COPIES) if k != self._mine]
        got = [k for k in others if self._lock(k)]
        for k in got:
            self._lock(k, on=False)
        return self._mine is not None and got == others


# --- asking and downloading --------------------------------------------------------------------------------------


def _read(url: str) -> Any:
    with urllib.request.urlopen(url, timeout=20, context=TLS) as r:
        return json.loads(r.read(1 << 20))


def newest(build: dict[str, Any]) -> tuple[int, str, int, str]:
    """This system's download in the newest release: its build's number (0: none is named), its name, its size and its
    SHA-256. The two systems' can be of different builds: GitHub has no Mac free at times."""
    name = DOWNLOADS[sys.platform]
    said = _read(f"{build.get('files', FILES)}/{MANIFEST}")
    text = str(said["manifest"])
    key = build.get("key")
    if key and not signed(bytes.fromhex(key), text.encode(), bytes.fromhex(said["signature"])):
        raise ValueError("the release isn't signed by its key")
    file = json.loads(text)["files"].get(name)
    if file is None:
        return 0, name, 0, ""
    if key:
        return int(file["number"]), name, int(file["size"]), str(file["sha256"])
    asset = next(a for a in _read(build.get("api", API))["assets"] if a["name"] == name)
    return int(file["number"]), name, int(asset["size"]), str(asset["digest"]).removeprefix("sha256:")


def fetch(url: str, dest: Path, size: int, digest: str, go: Callable[[], bool]) -> None:
    """`url` saved to `dest` when it's exactly the file expected, else nothing. `go`: False gives it up."""
    part, sha = dest.with_name(dest.name + ".part"), hashlib.sha256()
    try:
        with urllib.request.urlopen(url, timeout=60, context=TLS) as r, part.open("wb") as f:
            while f.tell() <= size and (piece := r.read(1 << 18)):
                if not go():
                    raise InterruptedError("not now")
                f.write(piece)
                sha.update(piece)
            whole = f.tell() == size and sha.hexdigest() == digest
            f.flush()
            os.fsync(f.fileno())  # (a power cut after it has its name never leaves it empty)
        if not whole:
            raise ValueError("the download isn't the file expected")
        held(lambda: part.replace(dest))
    finally:
        with contextlib.suppress(OSError):
            part.unlink(missing_ok=True)


def _run(*args: str) -> None:
    subprocess.run(args, check=True, capture_output=True, timeout=300)


def _disk_image(*args: str) -> None:
    """hdiutil, tried again: it's now and then "busy"."""
    for left in reversed(range(3)):
        try:
            return _run("/usr/bin/hdiutil", *args)
        except subprocess.SubprocessError:
            if not left:
                raise
            time.sleep(2)


def _unpack(dmg: Path, app: Path) -> None:
    """The Mac app out of its .dmg, whole or not at all."""
    part = app.with_name("part")
    shutil.rmtree(part, ignore_errors=True)
    with tempfile.TemporaryDirectory() as at:
        _disk_image("attach", str(dmg), "-nobrowse", "-readonly", "-noautoopen", "-mountpoint", at)
        try:
            _run("/usr/bin/ditto", str(Path(at) / app.name), str(part))
        finally:
            _disk_image("detach", at, "-force")
    to_disk(part)
    part.rename(app)
    dmg.unlink()


def _app_in(there: Path) -> Path:
    return there / (WINDOWS_EXE if sys.platform == "win32" else f"{APP}.app")


def _whole(app: Path, there: Path) -> bool:
    """Whether `app` is the build downloaded there, as it was (a disk's fault, an antivirus)."""
    try:
        if sys.platform == "win32":
            digest = (there / "sha256").read_text(encoding="utf-8")
            return hashlib.sha256(app.read_bytes()).hexdigest() == digest
        _run("/usr/bin/codesign", "--verify", "--deep", "--strict", str(app))
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def look(go: Callable[[], bool]) -> bool:
    """Asks for the newest release and downloads it when it's newer than this build. True: one is out that can't be
    put in place here (you download it yourself). Raises whatever went wrong: asked again later."""
    build = stamp()
    if not build or sys.platform not in DOWNLOADS:
        return False
    mine, bad = int(build["number"]), _number(folder() / "bad")
    number, name, size, digest = newest(build)
    fresh = number > max(mine, bad) and size <= LARGEST
    if folder().exists():
        for old in folder().iterdir():
            # (this build's own is still in use while it takes its place: settled_in)
            if old.is_dir() and old.name != str(mine) and not (fresh and old.name == str(number)):
                shutil.rmtree(old, ignore_errors=True)
    if not fresh:
        return False
    if place() is None:
        return True
    there = folder() / str(number)
    if _app_in(there).exists():
        return False
    there.mkdir(parents=True, exist_ok=True)
    (there / "sha256").write_text(digest, encoding="utf-8")
    fetch(f"{build.get('files', FILES)}/{name}", there / name, size, digest, go)
    if sys.platform == "darwin":
        _unpack(there / name, _app_in(there))
    return False


# --- putting it in place -----------------------------------------------------------------------------------------


def _program(app: Path) -> str:
    """What to run of an app: the .exe itself, or the program in a Mac's .app."""
    return str(app if sys.platform == "win32" else app / "Contents" / "MacOS" / APP)


def _start(app: Path, *args: str) -> subprocess.Popen[bytes]:
    if sys.platform == "win32":  # (it keeps its own log: window.keep_log)
        return subprocess.Popen([_program(app), *args], env=_fresh_env(), creationflags=DETACHED)
    # (what one started from beside says is kept; no key is ever typed into it)
    with (folder() / "started.log").open("wb") if UPDATE in args else open(os.devnull, "wb") as out:
        return subprocess.Popen([_program(app), *args], env=_fresh_env(), stdin=subprocess.DEVNULL, stdout=out,
                                stderr=out, start_new_session=True)  # fmt: skip


def _end(process: subprocess.Popen[bytes]) -> None:
    """All of a build that didn't open (the .exe runs as two processes)."""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=30, creationflags=NO_WINDOW)  # fmt: skip
        else:
            os.killpg(process.pid, signal.SIGKILL)
        process.wait(20)


def _draws(process: subprocess.Popen[bytes], seconds: float, *marks: Path) -> bool:
    """Whether a build just started says, with one of these files, that its window drew (or that you closed it
    first). One that doesn't is ended."""
    until = time.monotonic() + seconds
    while True:
        over = process.poll() is not None or time.monotonic() > until  # (looked at first: a mark can be its last act)
        if any(mark.exists() for mark in marks):
            return True
        if over:
            _end(process)
            return False
        time.sleep(0.1)


def _give_up(number: int) -> None:
    (folder() / "bad").write_text(str(number), encoding="utf-8")


def try_newer(mine: Open) -> bool:
    """As the app opens: a newer build downloaded earlier is started from beside. True: its window is up, so this one
    closes and it takes the place. False: this one opens (none, or it didn't start: never tried again)."""
    here = place()
    if here is None or not folder().exists() or not mine.alone():
        return False
    floor = max(int(stamp().get("number", 0)) or sys.maxsize, _number(folder() / "bad"))
    found = [int(p.name) for p in folder().iterdir() if p.name.isdecimal() and _app_in(p).exists()]
    if not found or (number := max(found)) <= floor:
        return False
    there = folder() / str(number)
    if not _whole(_app_in(there), there):
        shutil.rmtree(there, ignore_errors=True)
        return False
    for mark in (OPENED, OPENED_THERE, STAYED, CLOSED):
        (there / mark).unlink(missing_ok=True)
    tried = _number(there / "tries") + 1
    (there / "tries").write_text(str(tried), encoding="utf-8")
    if tried <= TRIES:
        note(f"build {number} is tried from beside")
        process = _start(_app_in(there), UPDATE, str(here))
        began = time.monotonic()
        if _draws(process, TRY_SECONDS, there / OPENED, there / CLOSED):
            if (there / CLOSED).exists():
                (there / "tries").unlink()
            note("it opened: this one closes")
            return True
        note(f"it didn't open (code {process.poll()}): this one does")
        if time.monotonic() - began >= TRY_SECONDS and tried < SLOW_TRIES:
            return False
    _give_up(number)
    shutil.rmtree(there, ignore_errors=True)
    return False


# Files in a build's folder, by which it says how it opened: drawn, from beside; drawn, from its place, and still open
# STAYS_SECONDS later; or closed by you
OPENED, OPENED_THERE, STAYED, CLOSED = "opened", "opened-there", "stayed", "closed"
STAYS_SECONDS = 10.0


def say(mark: str) -> None:
    there = folder() / str(stamp().get("number"))
    if there.exists():
        (there / mark).touch()


def _beside(where: Path) -> Path:
    """Where a copy is made, to be put in place (and on a Mac, where the old one then is)."""
    return where.with_name(f"{'' if sys.platform == 'win32' else '.'}{where.name}.new")


def _remove(path: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)


def settled_in(mine: Open) -> None:
    """Said by the app opened from its place, once it has drawn and stayed open: the one before can go."""
    if (here := place()) is None:
        return
    say(STAYED)
    with contextlib.suppress(OSError):
        (base() / IN_PLACE).write_text(str(stamp().get("number", 0)), encoding="utf-8")
    until = time.monotonic() + ALONE_SECONDS  # (the build that opened this one is closing)
    while not mine.alone():
        if time.monotonic() > until:
            return
        time.sleep(0.5)
    _remove(_beside(here))
    _remove(folder() / str(stamp()["number"]))


class Busy(OSError):
    """Not now, for no fault of the build's: another copy is open, or you closed this one."""


def _wait_alone(mine: Open, go: Callable[[], bool]) -> None:
    until = time.monotonic() + ALONE_SECONDS
    while not mine.alone():
        if time.monotonic() > until:
            raise Busy("another copy of the app is open")
        time.sleep(0.2)
    if not go():
        raise Busy("closed")


def put_in_place(where: Path, mine: Open, go: Callable[[], bool]) -> Path:
    """This new build, running from beside, copied to where the app belongs, in one step: at every moment the old one
    or the new one is there, whole. A file still held (an antivirus) is left for the next opening. The old one's kept
    copy."""
    _wait_alone(mine, go)
    there = folder() / str(stamp()["number"])
    fresh = _beside(where)
    _remove(fresh)
    try:
        if sys.platform == "win32":
            old = there / "old"
            shutil.copyfile(where, old)
            shutil.copyfile(_app_in(there), fresh)
            to_disk(old)
        else:
            old = fresh
            _run("/usr/bin/ditto", str(_app_in(there)), str(fresh))
        to_disk(fresh)
        if not _whole(fresh, there):
            raise OSError("the copy isn't whole")
        _wait_alone(mine, go)  # (the copy took a while: another may have been opened)
        if sys.platform == "win32":
            held(lambda: os.replace(fresh, where))
        else:
            swap(fresh, where)
    except (OSError, subprocess.SubprocessError):
        _remove(fresh)
        raise
    return old


def _put_back(old: Path, where: Path) -> None:
    if sys.platform != "win32":
        swap(old, where)
        return _remove(old)
    for left in reversed(range(6)):  # (nobody else will do it: a minute, for a file that's held)
        try:
            return held(lambda: os.replace(old, where))
        except PermissionError:
            if not left:
                raise


def note(text: str) -> None:
    """A line in the app's log (window.keep_log), never in the way of what's being done."""
    with contextlib.suppress(Exception):
        print(f"{time.strftime('%H:%M:%S')} {text}", file=sys.stderr, flush=True)


def _open(where: Path, mine: Open) -> None:
    """The app opened from its place, for certain: started again until it holds its own byte of app.open."""
    for _ in range(5):
        try:
            process = _start(where, AS_IS)
        except OSError as exc:  # (its file held, say)
            note(f"the app didn't start: {exc!r}")
            time.sleep(2)
            continue
        until = time.monotonic() + TRY_SECONDS
        while process.poll() is None and time.monotonic() < until:
            if not mine.alone():
                return note("the app is open again")
            time.sleep(0.1)
        note(f"the app started, and didn't open (code {process.poll()})")
        _end(process)


def _took_over(where: Path, mine: Open, go: Callable[[], bool], hide: Callable[[], None]) -> bool:
    """take_over's work. False: the app in place is still to be opened."""
    say(OPENED)
    number = int(stamp()["number"])
    there = folder() / str(number)
    try:
        old = put_in_place(where, mine, go)
    except Busy:
        (there / "tries").unlink(missing_ok=True)
        raise
    note(f"build {number} is in place")
    process = _start(where, AS_IS)
    if _draws(process, WATCH_SECONDS, there / OPENED_THERE, there / CLOSED):
        hide()
        if _draws(process, WATCH_SECONDS, there / STAYED, there / CLOSED):
            return True
    note("it doesn't open from its place: the one before is put back")
    _put_back(old, where)
    with contextlib.suppress(OSError):  # (the disk full)
        _give_up(number)
    return False


def take_over(where: Path, mine: Open, go: Callable[[], bool], hide: Callable[[], None]) -> None:
    """All a new build started from beside does once it has drawn: in place, then the app opened from there, watched
    until that one has drawn (this window then goes: `hide`) and stayed open, else the old one is put back. Whatever
    goes wrong, the app in place is opened, unless you'd closed this one before anything was changed (`go`)."""
    closed = False
    try:
        if _took_over(where, mine, go, hide):
            return
    except Exception as exc:
        note(f"not updated this time: {exc!r}")
        closed = isinstance(exc, Busy) and not go()
    if not closed:
        _open(where, mine)
