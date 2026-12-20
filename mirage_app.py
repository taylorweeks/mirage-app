"""The Mirage Strategies app: one file to download (Mirage-Strategies.exe on Windows, Mirage-Strategies.dmg on a
Mac) and one key to paste.

It holds no Mirage code. Signed in with a person's key (made on the server's Settings > People: mirage/hub.py), it
downloads Mirage from that server, installs it with its own Python (uv), starts it and opens it in the browser, and
installs each newer version the server hands out. An admin also types the code from their authenticator app.
Admins can set a new server up from here too ("Set up a server"), with the key file AWS gave them.

Only the standard library, plus segno for the QR code shown after setting a server up. Built by
.github/workflows/launcher.yml into a single file with PyInstaller.
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import platform
import re
import shutil
import ssl
import stat
import subprocess
import sys
import tarfile
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

APP = "Mirage Strategies"  # its name, as shown
FOLDER = "Mirage"  # its folder on this computer (kept: an update leaves what's installed where it was)
PORT = 8765  # Mirage's dashboard, on this computer only
RESTART_CODE = 75  # Mirage ends with this to be updated and started again (mirage/update.py)
KEY_PREFIX = "mirage1."
PYTHON = "3.13"
UV = "https://github.com/astral-sh/uv/releases/latest/download/"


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


def private_file(path: Path, text: str) -> None:
    """A file only you can read (your key, your session)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


class Saved:
    """What's remembered between starts: the key, the hub's address, the session and who it is (launcher.json)."""

    def __init__(self) -> None:
        self.path = base() / "launcher.json"
        try:
            self.data: dict[str, Any] = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.data = {}

    def get(self, name: str, default: Any = "") -> Any:
        return self.data.get(name, default)

    def set(self, **changes: Any) -> None:
        self.data.update(changes)
        private_file(self.path, json.dumps(self.data, indent=1))

    def forget(self) -> None:
        self.data = {}
        self.path.unlink(missing_ok=True)


def read_key(key: str) -> tuple[str, str]:
    """A key's hub address and secret (mirage/hub.py make_key)."""
    key = "".join(key.split())
    if not key.startswith(KEY_PREFIX):
        raise ValueError("That isn't a Mirage key: it starts with mirage1.")
    text = key[len(KEY_PREFIX) :]
    try:
        found = json.loads(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)))
        return str(found["u"]).rstrip("/"), str(found["k"])
    except (ValueError, KeyError, TypeError):
        raise ValueError("That key is incomplete: copy all of it") from None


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
        raise ConnectionError(f"Couldn't reach your server ({exc.reason}): check your internet connection") from None
    except (OSError, http.client.HTTPException) as exc:  # (no answer in time, or the connection dropped mid-answer)
        raise ConnectionError(
            "Your server didn't answer. If this keeps happening, restart it: in the AWS console, "
            "EC2, Instances, select it, Instance state, Reboot."
        ) from exc


def download(url: str, dest: Path, session: str = "") -> None:
    headers = {"Authorization": f"Bearer {session}"} if session else {}
    part = dest.with_name(dest.name + ".part")
    asked = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(asked, timeout=600, context=TLS) as r, part.open("wb") as f:
        shutil.copyfileobj(r, f, 1 << 20)
    part.replace(dest)


# --- installing and running Mirage ------------------------------------------------------------------------------


def uv() -> Path:
    """uv (Astral's Python installer: github.com/astral-sh/uv), fetched once: it brings its own Python."""
    folder = base() / "uv"
    exe = folder / ("uv.exe" if sys.platform == "win32" else "uv")
    if exe.exists():
        return exe
    machine = platform.machine().lower()
    arm = machine in ("arm64", "aarch64")
    name = {
        "win32": "uv-x86_64-pc-windows-msvc.zip" if not arm else "uv-aarch64-pc-windows-msvc.zip",
        "darwin": "uv-aarch64-apple-darwin.tar.gz" if arm else "uv-x86_64-apple-darwin.tar.gz",
    }.get(sys.platform, "uv-aarch64-unknown-linux-gnu.tar.gz" if arm else "uv-x86_64-unknown-linux-gnu.tar.gz")
    folder.mkdir(parents=True, exist_ok=True)
    archive = folder / name
    download(UV + name, archive)
    wanted, part = exe.name, exe.with_name(exe.name + ".part")  # (put in place whole, or not at all)
    if name.endswith(".zip"):
        with zipfile.ZipFile(archive) as z:
            member = next(m for m in z.namelist() if Path(m).name == wanted)
            part.write_bytes(z.read(member))
    else:
        with tarfile.open(archive) as t:
            member = next(m for m in t.getmembers() if Path(m.name).name == wanted)
            got = t.extractfile(member)
            assert got is not None
            part.write_bytes(got.read())
    part.chmod(part.stat().st_mode | stat.S_IEXEC)
    os.replace(part, exe)
    archive.unlink(missing_ok=True)
    return exe


def _run(args: list[str], say: Any, cwd: Path | None = None) -> None:
    flags = NO_WINDOW if sys.platform == "win32" else 0
    done = subprocess.run(args, cwd=cwd, capture_output=True, text=True, creationflags=flags)
    if done.returncode:
        tail = (done.stderr or done.stdout).strip().splitlines()[-6:]
        say("\n".join(tail))
        raise RuntimeError(f"{Path(args[0]).name} failed: {tail[-1] if tail else 'no message'}")


def install(hub: str, session: str, say: Any) -> tuple[Path, str]:
    """Mirage's newest version from the server, installed (only what changed): its folder and version."""
    say("Asking your server for the newest Mirage")
    try:
        version = str(call(f"{hub}/hub/app", session=session)["version"])
    except Refused:
        raise
    except (ValueError, ConnectionError):  # the server unreachable (offline, or it's restarting): the installed one
        found = installed()
        if found is None:
            raise
        say("Your server isn't answering: starting the Mirage installed here")
        return found
    if not version:
        raise RuntimeError("Your server can't hand Mirage out yet (it isn't a Git install)")
    apps = base() / "app"
    folder = apps / version[:12]
    if not (folder / "pyproject.toml").exists():
        say("Downloading Mirage")
        apps.mkdir(parents=True, exist_ok=True)
        archive = apps / f"{version[:12]}.zip"
        download(f"{hub}/hub/app.zip", archive, session)
        staging = apps / f"{version[:12]}.unpacking"
        shutil.rmtree(staging, ignore_errors=True)
        with zipfile.ZipFile(archive) as z:
            z.extractall(staging)
        archive.unlink(missing_ok=True)
        staging.replace(folder)
    tool = uv()
    venv = base() / "venv"
    python = venv / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    if not python.exists():
        say("Installing Python (first start only: a minute or two)")
        _run([str(tool), "venv", "--seed", "--python", PYTHON, str(venv)], say)
    marker = venv / "mirage-version.txt"
    if not marker.exists() or marker.read_text().strip() != version:
        say("Installing Mirage's parts (first start: a few minutes)")
        _run([str(tool), "pip", "install", "--python", str(python), "-e", str(folder)], say)
        _run([str(python), "-c", "from mirage import update; update.place_core(); update.tidy_cores()"], say,
             cwd=folder)  # fmt: skip
        marker.write_text(version)
    for old in apps.iterdir():  # (older versions: gone once the new one is in)
        if old.is_dir() and old.name != folder.name:
            shutil.rmtree(old, ignore_errors=True)
    return folder, version


def installed() -> tuple[Path, str] | None:
    """The Mirage installed here, whole (its folder and version), if any."""
    marker = base() / "venv" / "mirage-version.txt"
    try:
        version = marker.read_text().strip()
    except OSError:
        return None
    folder = base() / "app" / version[:12]
    return (folder, version) if (folder / "pyproject.toml").exists() else None


def start(folder: Path, version: str, saved: Saved) -> subprocess.Popen[bytes]:
    """Mirage, started in the background, its data kept apart from its code (home/), its console in home/mirage.log."""
    home = base() / "home"
    home.mkdir(parents=True, exist_ok=True)
    venv = base() / "venv"
    python = venv / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    env = {**os.environ, "MIRAGE_HOME": str(home), "MIRAGE_STRATEGIES_PATH": str(folder / "strategies"),
           "MIRAGE_ROLE": saved.get("role"), "MIRAGE_HUB_URL": saved.get("hub"),
           "MIRAGE_HUB_SESSION": saved.get("session"), "MIRAGE_VERSION": version, "MIRAGE_LAUNCHER": "1",
           "MIRAGE_PORT": str(PORT), "PYTHONUNBUFFERED": "1"}  # fmt: skip
    log = (home / "mirage.log").open("ab")
    flags = NO_WINDOW if sys.platform == "win32" else 0
    return subprocess.Popen([str(python), "-m", "mirage", "--no-browser"], cwd=folder, env=env, stdout=log,
                            stderr=subprocess.STDOUT, creationflags=flags)  # fmt: skip


def answering() -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/", timeout=2):
            return True
    except (OSError, urllib.error.URLError):
        return False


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
    private_file(key, Path(pem).read_text(encoding="utf-8"))
    args = ["ssh", "-i", str(key), "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new", "-o",
            "ConnectTimeout=20", "-o", "ServerAliveInterval=30", f"{user}@{host}", "bash -s"]  # fmt: skip
    flags = NO_WINDOW if sys.platform == "win32" else 0
    found: dict[str, str] = {}
    process = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, encoding="utf-8", errors="replace", creationflags=flags)  # fmt: skip
    assert process.stdin is not None and process.stdout is not None
    process.stdin.write(("export MIRAGE_NEW_ADMIN=1\n" if new_admin else "") + setup_script())
    process.stdin.close()
    for raw in process.stdout:
        line = raw.strip()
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
            tell("setup-line", line)
    code = process.wait()
    if code:
        raise RuntimeError(f"Setup stopped (code {code}): see the lines above")
    return found
