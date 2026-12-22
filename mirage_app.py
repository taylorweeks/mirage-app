"""The Mirage Strategies app: one file to download (Mirage-Strategies.exe on Windows, Mirage-Strategies.dmg on a
Mac) and one key to paste.

It holds no Mirage code. Signed in with a person's key (made on the server's Settings > People: mirage/hub.py), it
downloads Mirage from that server, installs it with its own Python (uv), starts it and shows it in its window, and
installs each newer version the server hands out. An admin also types the code from their authenticator app.
Admins can set a new server up from here too ("Set up a server"), with the key file AWS gave them.

Only the standard library, certifi's certificates and segno for the QR code shown after setting a server up
(window.py: the window, with pywebview). Built into a single file with PyInstaller by build.yml, which runs in the
app's public repository.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import http.client
import json
import os
import platform
import re
import shutil
import signal
import socket
import ssl
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from collections.abc import Callable
from pathlib import Path
from typing import IO, Any, cast

APP = "Mirage Strategies"  # its name, as shown
FOLDER = "Mirage"  # its folder on this computer (kept: an update leaves what's installed where it was)
PORT = 8765  # Mirage's dashboard, on this computer only (or the first free one after it: free_port)
PORTS = 40
RESTART_CODE = 75  # Mirage ends with this to be updated and started again (mirage/update.py)
KEY_PREFIX = "mirage1."
PYTHON = "3.13"
# uv, pinned to one version and checked against PyPI's checksum of each computer's build before it runs: a download
# that isn't exactly that file is never run. Upgraded on purpose (PyPI: the version's files, their sha256).
UV_VERSION = "0.13.12"
UV = "https://files.pythonhosted.org/packages/py3/u/uv/"
UV_BUILDS = {  # (platform, arm) -> the wheel's tag, its sha256
    ("win32", False): ("win_amd64", "6122dd1196dc2fcd236c4d13a327eeae995ec62bf3b85428c8aef7c72ccf0808"),
    ("win32", True): ("win_arm64", "b2901f0d8648dcbb7133dce535373c0d5a260782f63af3942d5935d0f10cf4b7"),
    ("darwin", True): ("macosx_11_0_arm64", "b936899bf70be332514f79d405d9c5ffaf9b3a76b9a300b6d377e3b5bc6ecb83"),
    ("darwin", False): ("macosx_10_12_x86_64", "eb96dacbdf28bb9850da383be8407c7444bd83775941885fd6f5477565c687bf"),
    ("linux", True): ("manylinux2014_aarch64.manylinux_2_17_aarch64.musllinux_1_1_aarch64",
                      "ea089187bcc07ea7556072c008be5d29c527dfa697386dc49afe82a5ea3632b4"),
    ("linux", False): ("manylinux2014_x86_64.manylinux_2_17_x86_64",
                       "b474962e22ab0a1ee00921698763df427e944c166e27b0699c7f87db4dc80f7a"),
}  # fmt: skip


def _certificates() -> ssl.SSLContext:
    """HTTPS checked against certifi's certificates (a Mac's Python, as built into the app, has none of its own)."""
    try:
        import certifi
    except ImportError:  # pragma: no cover
        return ssl.create_default_context()
    return ssl.create_default_context(cafile=certifi.where())


TLS = _certificates()
LOGIN = re.compile(r"https://login\.tailscale\.com/\S+")
NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW: no console window flashes up on Windows
DETACHED = 0x00000008 | 0x00000200  # DETACHED_PROCESS, CREATE_NEW_PROCESS_GROUP: it outlives the app


def base() -> Path:
    """Where the app keeps Mirage, its Python and your data: your user's own app folder."""
    if sys.platform == "win32":
        root = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        root = Path.home() / "Library" / "Application Support"
    else:
        root = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    path = root / FOLDER
    path.mkdir(parents=True, exist_ok=True)
    return path


HELD_SECONDS = 10.0  # Windows won't move or delete a file another program has open (an antivirus reads each new one
# for a moment): tried again for this long


def held(move: Callable[[], Any]) -> None:
    """Moves or deletes a file or folder (`move`), tried again while another program holds it."""
    until = time.monotonic() + HELD_SECONDS
    while True:
        try:
            move()
            return
        except PermissionError:
            if sys.platform != "win32" or time.monotonic() > until:  # (elsewhere it's no rights to it: no wait helps)
                raise
            time.sleep(0.25)


def private_file(path: Path, text: str) -> None:
    """A file only you can read (your key, your session)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    held(lambda: path.unlink(missing_ok=True))
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


class Saved:
    """The sign-in while the app is open. All that's remembered once it's closed (launcher.json) is the server's
    address: never a key or a session, so each opening asks for them."""

    def __init__(self) -> None:
        self.path = base() / "launcher.json"
        try:
            found = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            found = None
        kept = cast(dict[str, Any], found if isinstance(found, dict) else {})
        self.left = str(kept.get("session") or "")  # an older app's, kept as it closed: to be ended (App.begin)
        self.data: dict[str, Any] = {}
        if hub := kept.get("hub"):
            self.data["hub"] = hub
        if kept.keys() - {"hub"}:  # (an older app's key and session, off the disk)
            self._write()

    def get(self, name: str, default: Any = "") -> Any:
        return self.data.get(name, default)

    def set(self, **changes: Any) -> None:
        hub = self.get("hub")
        self.data.update(changes)
        if self.get("hub") != hub:
            self._write()

    def _write(self) -> None:
        with contextlib.suppress(OSError):  # (the disk full: signed in all the same, and asked again next time)
            private_file(self.path, json.dumps({"hub": self.get("hub")}, indent=1))

    def forget(self) -> None:
        """Everything but the server's address: signing in to the same one again doesn't ask about it again."""
        hub = self.get("hub")
        self.data = {}
        with contextlib.suppress(OSError):
            held(lambda: self.path.unlink(missing_ok=True))
        if hub:
            self.set(hub=hub)


# A key's server: a Tailscale Funnel address (https://<server>.<tailnet>.ts.net:<port>), or this computer (a test)
HUB_ADDRESS = re.compile(r"^(https://[a-z0-9-]+(\.[a-z0-9-]+)*\.ts\.net(:\d+)?|http://127\.0\.0\.1:\d+)$")


def read_key(key: str) -> tuple[str, str]:
    """A key's hub address and secret (mirage/hub.py make_key)."""
    key = "".join(key.split())
    if not key.startswith(KEY_PREFIX):
        raise ValueError("That isn't a Mirage key: it starts with mirage1.")
    text = key[len(KEY_PREFIX) :]
    try:
        found = json.loads(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)))
        address, secret = str(found["u"]).rstrip("/"), str(found["k"])
    except (ValueError, KeyError, TypeError):
        raise ValueError("That key is incomplete: copy all of it") from None
    if not HUB_ADDRESS.match(address):  # (a made-up key can't send the app to another site to install from)
        raise ValueError("That key's server isn't a Mirage server's address: ask your admin for a new key")
    return address, secret


def proves(key: str) -> str:
    """A key's hash, all of it that's held while the app is open, in memory alone: it signs no one in, but proves to
    the server that the key was typed here (mirage/hub.py: proof)."""
    return hashlib.sha256(read_key(key)[1].encode()).hexdigest()


def opens(key: str) -> str:
    """What opens the exchange keys kept on this computer (mirage/homekeys.py): worked out of the key itself, never of
    its hash, which the server has. In memory alone, and handed to Mirage on its input (start)."""
    return hmac.new(read_key(key)[1].encode(), b"mirage: the exchange keys on this computer", "sha256").hexdigest()


def server_name(hub: str) -> str:
    """A hub's address as a person reads it: mirage-server.tail1234.ts.net."""
    return urllib.parse.urlsplit(hub).hostname or hub


class Refused(ValueError):
    """The hub turned this person's session or key down (401 or 403): sign in again."""


def call(url: str, body: dict[str, Any] | None = None, session: str = "", timeout: float = 30) -> Any:
    """The hub's JSON answer; its own error message raised as ValueError when it turns the request down."""
    headers = {"Content-Type": "application/json"} if body is not None else {}
    if session:
        headers["Authorization"] = f"Bearer {session}"
    data = json.dumps(body).encode() if body is not None else None
    try:
        request = urllib.request.Request(url, data=data, headers=headers)
        with urllib.request.urlopen(request, timeout=timeout, context=TLS) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as exc:
        try:
            said = json.loads(exc.read()).get("error") or str(exc)
        except ValueError:
            said = str(exc)
        raise (Refused if exc.code in (401, 403) else ValueError)(said) from None
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, ssl.SSLCertVerificationError) and exc.reason.verify_code in (9, 10):  # (its dates)
            raise ConnectionError("This computer's date or time is wrong: set it right, then try again") from None
        raise ConnectionError(f"Couldn't reach your server ({exc.reason}): check your internet connection") from None
    except (OSError, http.client.HTTPException) as exc:  # (no answer in time, or the connection dropped mid-answer)
        raise ConnectionError(
            "Your server didn't answer. If this keeps happening, restart it: in the AWS console, "
            "EC2, Instances, select it, Instance state, Reboot."
        ) from exc


def sign_out(hub: str, session: str) -> None:
    """The hub told this session is over, so a copy of it is no use to anyone (else it lasts days: hub.py). Best
    effort: signed out here either way."""
    if session:
        with contextlib.suppress(ValueError, OSError):  # (over already, or the server out of reach)
            call(f"{hub}/hub/sign-out", {}, session, timeout=10)


DOWNLOAD_TRIES = 3


def download(url: str, dest: Path, session: str = "") -> None:
    """`url` saved to `dest`, whole or not at all; a connection that drops is tried again."""
    for left in reversed(range(DOWNLOAD_TRIES)):
        try:
            _download(url, dest, session)
            return
        except urllib.error.HTTPError as exc:  # (an answer: asking again gets the same)
            raise ConnectionError(
                f"{server_name(url)} couldn't send the download ({exc.code}): try again later"
            ) from None
        except (OSError, http.client.HTTPException) as exc:
            dropped = isinstance(exc, (urllib.error.URLError, ConnectionError, TimeoutError, ssl.SSLError))
            if not dropped and isinstance(exc, OSError):  # (the disk full, say)
                raise
            if not left:
                why = "The download was cut off: check your internet connection, then click Start again"
                raise ConnectionError(why) from None
            time.sleep(1)


def _download(url: str, dest: Path, session: str) -> None:
    headers = {"Authorization": f"Bearer {session}"} if session else {}
    part = dest.with_name(dest.name + ".part")
    asked = urllib.request.Request(url, headers=headers)
    # (the timeout is for each piece, not the whole: a slow connection gets there, a dead one is said)
    with urllib.request.urlopen(asked, timeout=60, context=TLS) as r, part.open("wb") as f:
        shutil.copyfileobj(r, f, 1 << 20)
        whole = r.headers.get("Content-Length")
        if whole is not None and f.tell() != int(whole):
            raise ConnectionError("cut off")
    held(lambda: part.replace(dest))


# --- installing and running Mirage ------------------------------------------------------------------------------


def uv() -> Path:
    """uv (Astral's Python installer: github.com/astral-sh/uv), fetched once: it brings its own Python."""
    folder = base() / "uv"
    exe = folder / ("uv.exe" if sys.platform == "win32" else "uv")
    if exe.exists():
        return exe
    arm = platform.machine().lower() in ("arm64", "aarch64")
    tag, digest = UV_BUILDS[(sys.platform if sys.platform in ("win32", "darwin") else "linux", arm)]
    name = f"uv-{UV_VERSION}-py3-none-{tag}.whl"
    folder.mkdir(parents=True, exist_ok=True)
    archive = folder / name
    download(UV + name, archive)
    if hashlib.sha256(archive.read_bytes()).hexdigest() != digest:
        archive.unlink(missing_ok=True)
        raise RuntimeError("The Python installer downloaded wasn't the expected file: try again later")
    wanted, part = exe.name, exe.with_name(exe.name + ".part")  # (put in place whole, or not at all)
    with zipfile.ZipFile(archive) as z:  # (a wheel is a zip: the program is in its scripts)
        member = next(m for m in z.namelist() if Path(m).name == wanted and "/scripts/" in m)
        part.write_bytes(z.read(member))
    part.chmod(part.stat().st_mode | stat.S_IEXEC)
    held(lambda: part.replace(exe))
    archive.unlink(missing_ok=True)
    return exe


_installer: subprocess.Popen[str] | None = None  # the program installing Mirage's parts now


_cut = False  # the install under way isn't wanted any more: what it starts next is ended too


def stop_installing() -> None:
    """The install under way cut off (the app closed, or signed out): it never runs on alone."""
    global _cut
    _cut = True
    if (process := _installer) is not None and process.poll() is None:
        process.kill()


def clean_env() -> dict[str, str]:
    """This computer's environment for Mirage's own Python: another Python's settings would break it."""
    other = ("PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP", "VIRTUAL_ENV", "CONDA_PREFIX")
    return {k: v for k, v in _fresh_env().items() if k.upper() not in other}


def _proxied() -> dict[str, str]:
    """The proxy this computer's own settings name (Windows and a Mac keep one there, where uv doesn't look)."""
    found = urllib.request.getproxies()
    return {f"{k.upper()}_PROXY": found[k] for k in ("http", "https") if found.get(k)}


def _run(args: list[str], say: Any, cwd: Path | None = None) -> None:
    global _installer
    flags = NO_WINDOW if sys.platform == "win32" else 0
    _installer = process = subprocess.Popen(args, cwd=cwd, env=clean_env() | _proxied(), stdout=subprocess.PIPE,
                                            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                                            creationflags=flags)  # fmt: skip
    if _cut:
        process.kill()
    out, err = process.communicate()
    if process.returncode:
        tail = (err or out).strip().splitlines()[-6:]
        say("\n".join(tail))
        raise RuntimeError(f"{Path(args[0]).name} failed: {tail[-1] if tail else 'no message'}")


def _end_installers(tool: Path) -> None:
    """An installer an app that was killed left running (it's this app's turn: none is at work) ended, or it would
    write among what's installed now."""
    if sys.platform == "win32":
        _powershell("Get-Process uv -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $env:MIRAGE_TOOL } | "
                    "Stop-Process -Force", tool=str(tool))  # fmt: skip
        return
    for line in _said_by("/bin/ps", "-axww", "-o", "pid=,command=").splitlines():
        pid, _, command = line.strip().partition(" ")
        if command.strip().startswith(str(tool)):
            with contextlib.suppress(OSError):
                os.kill(int(pid), signal.SIGKILL)


def _python() -> Path:
    """Mirage's own Python."""
    return base() / "venv" / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")


def _marker() -> Path:
    """Says which version is installed, whole: gone while one is being installed."""
    return base() / "venv" / "mirage-version.txt"


def install(hub: str, session: str, say: Any) -> tuple[Path, str]:
    """Mirage's newest version from the server, installed (only what changed): its folder and version. When it can't
    be had, the one installed here."""
    global _cut
    _cut = False
    say("Asking your server for the newest Mirage")
    here = installed()
    try:
        version = str(call(f"{hub}/hub/app", session=session, timeout=10)["version"])  # (what's here starts then)
    except Refused:
        raise
    except (ValueError, ConnectionError):  # the server unreachable (offline, or it's restarting): the installed one
        if here is None:
            raise
        say("Your server isn't answering: starting the Mirage installed here")
        return here
    if not version:
        raise RuntimeError("Your server can't hand Mirage out yet (it isn't a Git install)")
    if here is not None and here[1] == version and _python().exists():
        return here
    try:
        folder, version = _fetch(hub, session, version, say)
    except Exception:  # (cut off, damaged, or no room on the disk: the installed one is whole)
        if here is None or not _python().exists():
            raise
        say("The newest Mirage couldn't be downloaded: starting the one installed here")
        return here
    tool, venv = uv(), base() / "venv"
    _end_installers(tool)
    if here is None or not _python().exists():  # (one whose install was cut off is made again, never built on)
        say("Installing Python (first start only: a minute or two)")
        for aside in base().glob("venv.*.old"):
            _remove(aside)
        _remove(venv, must=True)
        _run([str(tool), "venv", "--seed", "--python", PYTHON, str(venv)], say)
    say("Installing Mirage's parts (first start: a few minutes)")
    held(lambda: _marker().unlink(missing_ok=True))
    try:
        _run([str(tool), "pip", "install", "--python", str(_python()), "-e", str(folder)], say)
        _run([str(_python()), "-c", "from mirage import update; update.place_core(); update.tidy_cores()"], say,
             cwd=folder)  # fmt: skip
    except RuntimeError:  # (its parts couldn't be downloaded, say: tried again at the next start)
        if here is None:
            raise
        _marker().write_text(here[1])
        say("The newest Mirage couldn't be installed: starting the one installed here")
        return here
    _marker().write_text(version)
    for old in folder.parent.iterdir():  # (older versions: gone once the new one is in)
        if old.is_dir() and old.name != folder.name:
            _remove(old)
    return folder, version


def _fetch(hub: str, session: str, version: str, say: Any) -> tuple[Path, str]:
    """This version's folder (app/<version>), downloaded unless it's here, and the version it really is."""
    apps = base() / "app"
    folder = apps / version[:12]
    if (folder / "pyproject.toml").exists():
        return folder, version
    say("Downloading Mirage")
    apps.mkdir(parents=True, exist_ok=True)
    archive, staging = apps / f"{version[:12]}.zip", apps / f"{version[:12]}.unpacking"
    _remove(staging)
    try:
        download(f"{hub}/hub/app.zip", archive, session)
        with zipfile.ZipFile(archive) as z:
            z.extractall(staging)
            made = z.comment.decode(
                "ascii", "replace"
            )  # (git writes the version in: the server may have updated since)
        if re.fullmatch(r"[0-9a-f]{40}", made):
            folder, version = apps / made[:12], made
        if folder.exists():
            _remove(folder, must=True)
        held(lambda: staging.replace(folder))
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError):
        raise ConnectionError("The download was damaged on its way: click Start again") from None
    finally:
        for left in (archive, archive.with_name(archive.name + ".part")):
            with contextlib.suppress(OSError):
                left.unlink(missing_ok=True)
    return folder, version


def _remove(folder: Path, must: bool = False) -> None:
    """A folder deleted: moved aside first, so one cut off halfway is never taken for whole. One in use stays as it is
    for now, or with `must`, is waited for and then said."""
    aside = folder
    if folder.exists() and not folder.name.endswith(".old"):
        aside = folder.with_name(f"{folder.name}.{time.time_ns()}.old")
        try:
            held(lambda: folder.rename(aside)) if must else folder.rename(aside)
        except OSError:
            if must:
                raise
            return
    shutil.rmtree(aside, ignore_errors=True)


def installed() -> tuple[Path, str] | None:
    """The Mirage installed here, whole (its folder and version), if any."""
    try:
        version = _marker().read_text().strip()
    except (OSError, ValueError):
        return None
    folder = base() / "app" / version[:12]
    return (folder, version) if version and (folder / "pyproject.toml").exists() else None


ROOM_BYTES = 2_000_000_000  # what installing Mirage takes, and more


def doubt() -> None:
    """What's installed ended before it ever answered: a file damaged or taken away, perhaps (the power cut, an
    antivirus). All of it is installed afresh at the next start, when the disk has the room."""
    if shutil.disk_usage(base()).free < ROOM_BYTES:
        return
    found = installed()
    with contextlib.suppress(OSError):
        held(lambda: _marker().unlink(missing_ok=True))
    if found is not None:
        with contextlib.suppress(OSError):
            _remove(found[0], must=True)


def home_of(role: str) -> Path:
    """Where Mirage keeps this person's data on this computer: an admin's (every recording, the server's settings) is
    never a researcher's to see, so each role has its own. One folder was once everyone's: it goes to the researcher
    when no admin has used it (an admin's holds the server's settings)."""
    shared, own = base() / "home", base() / "home-researcher"
    if role == "admin":
        return shared
    if (
        shared.exists()
        and not own.exists()
        and not any((shared / "data" / of_admins).exists() for of_admins in ("preferences.json", "researcher"))
    ):
        held(lambda: shared.rename(own))  # (in use still: said, and tried again, never left behind for a new one)
    return own


LOG_BYTES = 10_000_000  # Mirage's console is kept to this, and as much again of the one before


def start(folder: Path, version: str, saved: Saved, port: int = PORT) -> subprocess.Popen[bytes]:
    """Mirage, started in the background, its data kept apart from its code (home_of) with its console, mirage.log."""
    home = home_of(str(saved.get("role")))
    home.mkdir(parents=True, exist_ok=True)
    env = {**clean_env(), "MIRAGE_HOME": str(home), "MIRAGE_STRATEGIES_PATH": str(folder / "strategies"),
           "MIRAGE_ROLE": saved.get("role") or "researcher", "MIRAGE_HUB_URL": saved.get("hub"),
           "MIRAGE_HUB_SESSION": saved.get("session"), "MIRAGE_HUB_KEY_HASH": saved.get("proves"),
           "MIRAGE_HUB_NAME": saved.get("name"), "MIRAGE_VERSION": version, "MIRAGE_LAUNCHER": "1",
           "MIRAGE_PORT": str(port), "MIRAGE_TIED": "1", "MIRAGE_TOLD": "1", "PYTHONUNBUFFERED": "1",
           "PYTHONIOENCODING": "utf-8:replace"}  # fmt: skip
    path = home / "mirage.log"
    with contextlib.suppress(OSError):
        if path.stat().st_size > LOG_BYTES:
            path.replace(path.with_name("mirage.log.old"))
    flags = NO_WINDOW if sys.platform == "win32" else 0
    with path.open("ab") as log:
        # (stdin: a pipe that closes with the app, however it ends: Mirage ends with it, MIRAGE_TIED)
        process = subprocess.Popen([str(_python()), *STARTED], cwd=folder, env=env,
                                   stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT,
                                   creationflags=flags)  # fmt: skip
    # (its first line: never in its environment, which its helper processes get too. An older Mirage reads past it)
    if process.stdin is not None:
        with contextlib.suppress(OSError):
            process.stdin.write(json.dumps({"opens": saved.get("opens")}).encode() + b"\n")
            process.stdin.flush()
    return process


TRADING_SECONDS = 45.0  # one that trades from this computer gets this long to take its orders off as it ends


def end(process: subprocess.Popen[bytes], trading: bool = False) -> None:
    """Mirage stopped, what it has saved first: told the app is gone (its input closes), waited on, then killed.
    `trading`: a run goes on in it, so it has orders to take off first."""
    with contextlib.suppress(OSError):
        if process.stdin is not None:
            process.stdin.close()
    # (an older Mirage doesn't see its input close: asked to stop soon, but later on Windows, where that's a kill)
    unasked = TRADING_SECONDS if trading else 15.0 if sys.platform == "win32" else 3.0
    for ask, seconds in ((lambda: None, unasked), (process.terminate, 12.0), (process.kill, 20.0)):
        ask()
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=seconds)
            return


class Turn:
    """One open app at a time installs and runs Mirage: the lock on app.lock, let go however the app ends."""

    def __init__(self) -> None:
        self._file: IO[bytes] | None = None

    def take(self) -> bool:
        """Whether it's this app's turn (it stays so until let_go)."""
        if self._file is not None:
            return True
        file = (base() / "app.lock").open("ab")
        try:
            if sys.platform == "win32":
                import msvcrt

                file.seek(0)
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            file.close()
            return False
        self._file = file
        return True

    def let_go(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None


def _taken(port: int) -> bool:
    """Whether a program on this computer has this port."""
    with socket.socket() as probe:
        return probe.connect_ex(("127.0.0.1", port)) == 0


def _free(port: int) -> bool:
    """Whether Mirage can have this port: no program has it, and Windows doesn't keep it for itself (Hyper-V's)."""
    if _taken(port):
        return False
    with socket.socket() as probe:
        if sys.platform != "win32":
            probe.setsockopt(
                socket.SOL_SOCKET, socket.SO_REUSEADDR, 1
            )  # (as Mirage's server asks: just closed is free)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def _holding() -> list[tuple[int, str]]:
    """The programs that have the dashboard's port: each one's id, and the command it was started with (on Windows with
    the one that started it: a virtual environment's python.exe runs the real Python, whose own path says nothing)."""
    if sys.platform == "win32":
        said = _powershell(
            "Get-NetTCPConnection -State Listen -LocalPort $env:MIRAGE_PORTED -ErrorAction SilentlyContinue | "
            "Select-Object -Unique -ExpandProperty OwningProcess | ForEach-Object { "
            "$p = Get-CimInstance Win32_Process -Filter \"ProcessId=$_\"; "
            "$q = Get-CimInstance Win32_Process -Filter \"ProcessId=$($p.ParentProcessId)\"; "
            "\"$_ $($p.ExecutablePath) $($p.CommandLine) $($q.ExecutablePath) $($q.CommandLine)\" }",
            ported=str(PORT))  # fmt: skip
        found = [line.partition(" ")[::2] for line in said.splitlines()]
    else:
        ids = _said_by(shutil.which("lsof") or "/usr/sbin/lsof", "-nP", "-t", f"-iTCP:{PORT}", "-sTCP:LISTEN").split()
        found = [(i, _said_by("/bin/ps", "-ww", "-o", "command=", "-p", i)) for i in ids]
    return [(int(i), command) for i, command in found if i.strip().isdigit()]


def _said_by(*args: str) -> str:
    try:
        return subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=15).stdout  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return ""


def _runs(pid: int) -> bool:
    if sys.platform == "win32":  # (stopped at once there: end_leftover)
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return not _said_by("/bin/ps", "-o", "stat=", "-p", str(pid)).startswith("Z")


STARTED = ("-m", "mirage", "--no-browser")  # how this app starts Mirage, and nothing else does (start)


def _ours(command: str) -> bool:
    """Whether a program was started by this app: with its own Python, or, where that shows as another (a Mac's
    runs as Python.app, wherever it was started from), the way the app starts it."""
    return str(base() / "venv").casefold() in command.casefold() or " ".join(STARTED) in command


def end_leftover() -> None:
    """A Mirage of this app's still running from before (the app was killed, or an older one) is ended: it's still
    signed in. Another program that has the dashboard's port is left alone (free_port)."""
    ours = [pid for pid, command in _holding() if _ours(command)] if _taken(PORT) else []
    for sign in (signal.SIGTERM, getattr(signal, "SIGKILL", signal.SIGTERM)):  # (given time to save, then killed)
        for pid in (left := [p for p in ours if _runs(p) or sys.platform == "win32"]):
            with contextlib.suppress(OSError):
                os.kill(pid, sign)
        until = time.monotonic() + 15
        while left and (_taken(PORT) or any(_runs(p) for p in left)) and time.monotonic() < until:
            time.sleep(0.2)


def free_port() -> int:
    """The port Mirage's dashboard gets: PORT, else the first free one after it (another program has PORT)."""
    found = next((port for port in range(PORT, PORT + PORTS) if _free(port)), None)
    if found is None:
        raise ConnectionError("another program is in Mirage's place on this computer: restart the computer")
    return found


HERE = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # this computer is never reached through a proxy


def answering(port: int = PORT) -> bool:
    try:
        with HERE.open(f"http://127.0.0.1:{port}/", timeout=2):
            return True
    except (OSError, http.client.HTTPException):
        return False


def runs(port: int) -> tuple[str, int]:
    """The run going on in Mirage on this computer ("wet", "dry"), "" for none (or an older Mirage, or no answer), and
    how many positions nobody sells as planned once it ends."""
    try:
        with HERE.open(f"http://127.0.0.1:{port}/app/trading", timeout=2) as r:
            said = json.loads(r.read(1000))
            return str(said["run"]), int(said.get("exits") or 0)
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
        return "", 0


WINDOWS_EXE = "Mirage-Strategies.exe"  # the Windows download (launcher/build.yml: --name)
MAC_VOLUME = Path("/Volumes") / APP  # the Mac download, opened (launcher/build.yml: -volname)


def _bundle(exe: Path) -> Path | None:
    """The Mac app (the .app folder) this program runs from."""
    return next((p for p in exe.parents if p.suffix == ".app"), None)


def home_of_apps() -> Path:
    """Where the app belongs on Windows: your own programs folder (no admin needed)."""
    root = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    return root / "Programs" / APP


def misplaced() -> bool:
    """True when this is the built app opened from where it was downloaded, not from Applications (Mac) or your
    programs folder (Windows). Run from source, or with MIRAGE_STAY set, it stays where it is."""
    if not getattr(sys, "frozen", False) or os.environ.get("MIRAGE_STAY"):
        return False
    exe = Path(sys.executable).resolve()
    if sys.platform == "darwin":
        bundle = _bundle(exe)
        return bundle is not None and bundle.parent not in (Path("/Applications"), Path.home() / "Applications")
    if sys.platform == "win32":
        return os.path.normcase(exe.parent) != os.path.normcase(home_of_apps().resolve())
    return False


def _fresh_env() -> dict[str, str]:
    """This app's environment for the copy it opens: that copy starts as itself, not as part of this one."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("_PYI", "_MEI"))}
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def to_disk(path: Path) -> None:
    """A file, or a folder's files, really on the disk: a power cut after it's given its name never leaves it empty."""
    files = [path] if path.is_file() else [p for p in path.rglob("*") if p.is_file() and not p.is_symlink()]
    for file in files:
        with file.open("rb+" if sys.platform == "win32" else "rb") as f:
            os.fsync(f.fileno())
    if sys.platform == "darwin":
        import fcntl

        with files[0].open("rb") as f, contextlib.suppress(OSError):  # (a disk that can't)
            fcntl.fcntl(f.fileno(), 51)  # (F_FULLFSYNC: the disk's own cache too)


def swap(a: Path, b: Path) -> None:
    """Two folders' names changed over in one step (a Mac's disk does; renaming one, then the other, could be cut
    between the two)."""
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    if libc.renamex_np(os.fsencode(a), os.fsencode(b), 2):  # (RENAME_SWAP)
        raise OSError(ctypes.get_errno(), "couldn't change the app over")


def _place_mac(bundle: Path) -> Path | None:
    """Copies the app into Applications (yours, when the Mac's needs an admin), replacing an older one."""
    for apps in (Path("/Applications"), Path.home() / "Applications"):
        place, fresh, old = (apps / f"{prefix}{bundle.name}{suffix}" for prefix, suffix in
                             (("", ""), (".", ".new"), (".", ".old")))  # fmt: skip
        try:
            apps.mkdir(exist_ok=True)
            shutil.rmtree(fresh, ignore_errors=True)
            subprocess.run(["/usr/bin/ditto", str(bundle), str(fresh)], check=True, capture_output=True, timeout=300)
            # Opened once already (you allowed it): the copy opens without asking again
            subprocess.run(["/usr/bin/xattr", "-dr", "com.apple.quarantine", str(fresh)], capture_output=True,
                           timeout=60)  # fmt: skip
            to_disk(fresh)
            shutil.rmtree(old, ignore_errors=True)
            if place.exists():
                swap(fresh, place)
                fresh.rename(old)
            else:
                fresh.rename(place)
        except (OSError, subprocess.SubprocessError):
            shutil.rmtree(fresh, ignore_errors=True)
            continue
        shutil.rmtree(old, ignore_errors=True)
        return place
    return None


LISTED = r"HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\MirageStrategies"  # Installed apps' entry
SETTLED = "windows-app.txt"  # in the app's folder: the copy that has its shortcuts and its place in Installed apps


def _powershell(script: str, **given: str) -> str:
    """What a PowerShell script printed ("" when it failed); `given` in its environment, so no path is ever read as
    part of the script."""
    # (said in UTF-8: a name with an accent in a path reads back as it is)
    script = "try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch {}; " + script
    args = ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script]
    env = {**os.environ, **{f"MIRAGE_{k.upper()}": v for k, v in given.items()}}
    try:
        return subprocess.run(args, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=60, creationflags=NO_WINDOW).stdout.removeprefix("\ufeff")  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return ""


def settle(exe: Path) -> None:
    """The app's Start menu and desktop shortcuts, and its entry in Windows' Installed apps (with Uninstall)."""
    _powershell(
        "$w = New-Object -ComObject WScript.Shell; "
        "foreach ($d in @([Environment]::GetFolderPath('Programs'), [Environment]::GetFolderPath('Desktop'))) { "
        "$s = $w.CreateShortcut((Join-Path $d ($env:MIRAGE_NAME + '.lnk'))); $s.TargetPath = $env:MIRAGE_EXE; "
        "$s.WorkingDirectory = (Split-Path $env:MIRAGE_EXE); $s.Save() }; "
        "New-Item -Force $env:MIRAGE_LISTED | Out-Null; $q = '\"' + $env:MIRAGE_EXE + '\"'; "
        "$e = @{DisplayName = $env:MIRAGE_NAME; Publisher = $env:MIRAGE_NAME; DisplayIcon = $env:MIRAGE_EXE; "
        "InstallLocation = (Split-Path $env:MIRAGE_EXE); UninstallString = $q + ' --uninstall'; "
        "QuietUninstallString = $q + ' --uninstall --quiet'}; "
        "foreach ($k in $e.Keys) { Set-ItemProperty $env:MIRAGE_LISTED $k $e[$k] }; "
        "foreach ($k in 'NoModify', 'NoRepair') { Set-ItemProperty $env:MIRAGE_LISTED $k 1 -Type DWord }; "
        "Set-ItemProperty $env:MIRAGE_LISTED EstimatedSize -Type DWord "
        "([int]((Get-Item $env:MIRAGE_EXE).Length / 1KB))",
        name=APP, exe=str(exe), listed=LISTED,
    )  # fmt: skip
    with contextlib.suppress(OSError):
        (base() / SETTLED).write_text(str(exe.resolve()), encoding="utf-8")


def settled() -> bool:
    """Whether this copy has its shortcuts and its entry (one moved in by an older version has no entry)."""
    try:
        return (base() / SETTLED).read_text(encoding="utf-8") == str(Path(sys.executable).resolve())
    except OSError:
        return False


def _others(exe: Path, stop_hidden: bool = False) -> int:
    """How many other copies of the app at `exe` are open. `stop_hidden`: when none of them shows a window (one that
    failed as it opened runs on unseen, and holds its file), they're ended first."""
    said = _powershell(
        "$own = $env:MIRAGE_OWN.Split(' '); "
        "$p = @(Get-Process | Where-Object { $_.Path -eq $env:MIRAGE_EXE -and $own -notcontains $_.Id });"
        " if ($env:MIRAGE_STOP -and -not ($p | Where-Object { $_.MainWindowHandle -ne 0 })) "
        "{ $p | Stop-Process -Force; Start-Sleep 1; $p = @() }; $p.Count",
        exe=str(exe), own=f"{os.getpid()} {os.getppid()}", stop="1" if stop_hidden else "",
    )  # fmt: skip
    return int(said.strip() or 0) if said.strip().isdigit() else 0


def box(text: str, buttons: int = 0) -> int:
    """A Windows message box: which button was clicked (1 OK, 2 Cancel, 6 Yes, 7 No)."""
    import ctypes

    return int(ctypes.windll.user32.MessageBoxW(0, text, APP, buttons | 0x10000))  # pyright: ignore


def uninstall(quiet: bool = False) -> None:
    """Uninstall, from Windows' Installed apps: the shortcuts, the entry and the app itself go; what's kept on this
    computer (strategies, backtests, recordings, the sign-in) only when you say so. The server is never touched."""
    exe = Path(sys.executable).resolve()
    everything = False
    if not quiet:
        while _others(exe, stop_hidden=True):
            if box("Close Mirage first, then click Retry.", 0x5 | 0x30) != 4:  # (Retry, Cancel)
                return
        answer = box("Also delete the strategies, backtests, recordings and sign-in on this computer?\n\n"
                     "Yes: delete them\nNo: uninstall and keep them\n\nYour server isn't affected.",
                     0x3 | 0x20 | 0x100)  # (Yes, No, Cancel; No unless you choose)  # fmt: skip
        if answer not in (6, 7):
            return
        everything = answer == 6
    _powershell(
        "foreach ($d in @([Environment]::GetFolderPath('Programs'), [Environment]::GetFolderPath('Desktop'))) { "
        "Remove-Item (Join-Path $d ($env:MIRAGE_NAME + '.lnk')) -ErrorAction SilentlyContinue }; "
        "Remove-Item $env:MIRAGE_LISTED -Recurse -ErrorAction SilentlyContinue",
        name=APP, listed=LISTED,
    )  # fmt: skip
    (base() / SETTLED).unlink(missing_ok=True)
    mine = base()
    shutil.rmtree(mine / "update", ignore_errors=True)
    (mine / IN_PLACE).unlink(missing_ok=True)
    if everything:
        shutil.rmtree(mine, ignore_errors=True)
    if exe.parent == home_of_apps().resolve():  # (its own folder, holding only itself), once this has closed
        subprocess.Popen(f'cmd /c ping -n 4 127.0.0.1 >nul & rmdir /s /q "{exe.parent}"', close_fds=True,
                         cwd=os.environ.get("SYSTEMROOT"), creationflags=NO_WINDOW | DETACHED)  # fmt: skip
    if not quiet:
        box("Mirage is uninstalled." + (f"\n\nSome files in {mine} were in use: delete that folder yourself."
                                        if everything and mine.exists() else ""))  # fmt: skip


IN_PLACE = "in-place.txt"  # in the app's folder: the number of the build where apps belong, once it has opened there


def newer_there(number: int, target: Path) -> bool:
    """Whether the app where apps belong is a newer build than this one, `number` (an old download opened again)."""
    try:
        return target.exists() and int((base() / IN_PLACE).read_text(encoding="utf-8")) > number > 0
    except (OSError, ValueError):
        return False


def move_in(number: int = 0, alone: Callable[[], bool] = lambda: True) -> bool:
    """Moves the app where apps belong and opens it from there: into Applications on a Mac (the download then
    ejects), into your programs folder on Windows with Start menu and desktop shortcuts (the download is then
    deleted). True: the moved copy is opening, so this one closes. False: it stays where it is (already in place,
    or the move couldn't be made, e.g. another copy is open: `alone`). A newer build there than this one (`number`)
    is opened as it is."""
    if not misplaced():
        return False
    exe = Path(sys.executable).resolve()
    if sys.platform == "darwin":
        bundle = _bundle(exe)
        if bundle is None or not alone():
            return False
        homes = (Path("/Applications") / bundle.name, Path.home() / "Applications" / bundle.name)
        place = next((p for p in homes if newer_there(number, p)), None) or _place_mac(bundle)
        if place is None:
            return False
        subprocess.Popen(["/usr/bin/open", "-n", str(place)], env=_fresh_env())
        if MAC_VOLUME.exists():  # opened from the .dmg: eject it once this copy has closed
            tidy = ["/bin/sh", "-c", 'sleep 3; /usr/bin/hdiutil detach "$1" -quiet', "sh", str(MAC_VOLUME)]
            subprocess.Popen(tidy, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    target = home_of_apps() / WINDOWS_EXE
    fresh = target.with_name(target.name + ".new")
    if target.exists():
        _others(target, stop_hidden=True)
    if not alone():
        return False
    if newer_there(number, target):
        subprocess.Popen([str(target)], env=_fresh_env(), creationflags=DETACHED, close_fds=True)
        return True
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(exe, fresh)
        to_disk(fresh)
        with contextlib.suppress(OSError):  # opened once already (you allowed it): the copy opens without asking again
            os.remove(f"{fresh}:Zone.Identifier")
        held(
            lambda: os.replace(fresh, target)
        )  # (refused while the one there is open: this copy then stays where it is)
    except OSError:
        with contextlib.suppress(OSError):
            fresh.unlink()
        return False
    settle(target)
    subprocess.Popen([str(target)], env=_fresh_env(), creationflags=DETACHED, close_fds=True)
    # The download, deleted once this copy has closed
    subprocess.Popen(f'cmd /c ping -n 4 127.0.0.1 >nul & del /f /q "{exe}"', creationflags=NO_WINDOW | DETACHED,
                     close_fds=True)  # fmt: skip
    return True


def bundled(name: str) -> Path:
    """A file built into the app (PyInstaller unpacks them beside it), or beside this file when run from source."""
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / name


def setup_script() -> str:
    """The server's setup script (scripts/remote_access.sh), as built into this app."""
    here = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    for path in (here / "remote_access.sh", here.parent / "scripts" / "remote_access.sh"):
        if path.exists():
            return path.read_text(encoding="utf-8")
    raise RuntimeError("This app is missing its server setup script: download it again")


def set_up(host: str, user: str, pem: Path, tell: Any, new_admin: bool = False) -> dict[str, str]:
    """A server set up over SSH with scripts/remote_access.sh: what it printed for the app (MIRAGE_KEY, CODE, HUB,
    ADDRESS); each step, Tailscale sign-in link and other line told as it comes (tell(kind, text))."""
    key = base() / "server-key.pem"  # (ssh refuses a key others can read, as a download from AWS usually is)
    args = ["ssh", "-i", str(key), "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new", "-o",
            "ConnectTimeout=20", "-o", "ServerAliveInterval=30", f"{user}@{host}", "bash -s"]  # fmt: skip
    flags = NO_WINDOW if sys.platform == "win32" else 0
    found: dict[str, str] = {}
    last = ""
    try:
        private_file(key, Path(pem).read_text(encoding="utf-8"))
        process = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   creationflags=flags)  # fmt: skip
        assert process.stdin is not None and process.stdout is not None
        script = ("export MIRAGE_NEW_ADMIN=1\n" if new_admin else "") + setup_script()
        with contextlib.suppress(OSError):  # (ssh gone already: what it printed says why)
            process.stdin.write(script.encode())  # (bytes: as text, Windows would end each line its own way, which the
            process.stdin.close()  # server's bash can't read)
        for raw in process.stdout:
            line = raw.decode("utf-8", "replace").strip()
            said = re.match(r"^MIRAGE_(KEY|CODE|HUB|ADDRESS) (\S+)$", line)
            if said:
                found[said.group(1)] = said.group(2)
            elif line.startswith("MIRAGE_STEP "):
                tell("setup-step", line.removeprefix("MIRAGE_STEP "))
            elif line == "MIRAGE_HAS_ADMIN":
                found["HAS_ADMIN"] = "1"
            elif login := LOGIN.search(line):
                tell("setup-login", login.group(0))
            elif line:
                last = line
                tell("setup-line", line)
        code = process.wait()
    finally:  # (the server's own key isn't left on this computer for whoever uses it next)
        with contextlib.suppress(OSError):
            held(lambda: key.unlink(missing_ok=True))
    if code:
        raise RuntimeError(f"Setup stopped (code {code}): {last or 'see the lines above'}")
    return found
