"""The app's work checked on a real Windows PC and Mac (build.yml runs it on GitHub's): a server of its own with a small
stand-in for Mirage, then real sign-ins, installs with uv, updates, closes and kills, in a folder whose name has a space
and accents. `python check.py`: says each step, and ends with 1 at the first that fails."""

from __future__ import annotations

import base64
import http.server
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

HOME = Path(sys.argv[2] if len(sys.argv) > 2 else tempfile.mkdtemp()) / "Zoë Ünï 日本"
HOME.mkdir(parents=True, exist_ok=True)
for name in ("LOCALAPPDATA", "HOME", "XDG_DATA_HOME"):
    os.environ[name] = str(HOME)
os.environ.setdefault("UV_PYTHON_INSTALL_DIR", str(HOME.parent / "pythons"))

import mirage_app  # noqa: E402
import window  # noqa: E402

VERSIONS = {"one": "1" * 40, "two": "2" * 40}
FILES = {
    "pyproject.toml": '[build-system]\nrequires = ["setuptools>=61"]\nbuild-backend = "setuptools.build_meta"\n'
    '[project]\nname = "mirage-dashboard"\nversion = "0.1"\ndependencies = ["segno"]\n'
    '[tool.setuptools]\npackages = ["mirage"]\n',
    "mirage/__init__.py": "",
    "mirage/held.txt": "a file another program has open",
    "mirage/update.py": "def place_core(): pass\ndef tidy_cores(): pass\n",
    # Mirage as the app sees it: answers on its port, ends (saving first) when its input closes, and with 75 to update
    "mirage/__main__.py": """
import http.server, multiprocessing, os, pathlib, socketserver, sys, threading, time
import segno
if __name__ != "__main__": raise SystemExit  # (a helper process)
home = pathlib.Path(os.environ["MIRAGE_HOME"])
print(time.strftime("%H:%M:%S"), "Zo\\u00eb \\u65e5\\u672c \\u2192")  # (its console takes any letter)
if (home / "ends").exists(): os._exit(3)
class Page(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(os.environ["MIRAGE_VERSION"].encode())
        if self.path == "/update": threading.Timer(0.2, os._exit, (75,)).start()
    def log_message(self, *a): pass
if not (home / "untied").exists():
    apart = os.dup(0); os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
def tied():
    while os.read(apart, 1): pass
    time.sleep(0.5); (home / "saved").write_text("yes"); os._exit(0)
if not (home / "untied").exists(): threading.Thread(target=tied, daemon=True).start()
time.sleep(0.5)
helper = multiprocessing.get_context("spawn").Process(target=print, args=("a helper ran",))  # (as a backtest's)
helper.start(); helper.join(60); assert helper.exitcode is not None, "a helper process hung"
class Server(http.server.HTTPServer):
    allow_reuse_address = os.name != "nt"
    def server_bind(self):  # (http.server's asks for this computer's name: half a minute on GitHub's Macs)
        socketserver.TCPServer.server_bind(self); self.server_name, self.server_port = self.server_address
server = Server(("127.0.0.1", int(os.environ["MIRAGE_PORT"])), Page)
print(time.strftime("%H:%M:%S"), "answering")
server.serve_forever()
""",
}
newest = "one"
sessions: set[str] = set()


def zipped(version: str) -> bytes:
    made = io.BytesIO()
    with zipfile.ZipFile(made, "w") as z:
        for name, text in FILES.items():
            z.writestr(name, text)
        z.comment = version.encode()
    return made.getvalue()


class Hub(http.server.BaseHTTPRequestHandler):
    def answer(self, body: bytes, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def session(self) -> str:
        return self.headers.get("Authorization", "").removeprefix("Bearer ")

    def do_POST(self) -> None:  # noqa: N802
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path == "/hub/sign-out":
            sessions.discard(self.session())
            return self.answer(b"{}")
        token = f"s{time.time_ns()}"
        sessions.add(token)
        self.answer(json.dumps({"session": token, "name": "Zoë", "role": "researcher", "expires": 9e9}).encode())

    def do_GET(self) -> None:  # noqa: N802
        if self.session() not in sessions:
            return self.answer(b'{"error": "Your sign-in is over"}', 401)
        whole = self.path == "/hub/app.zip"
        self.answer(zipped(VERSIONS[newest]) if whole else json.dumps({"version": VERSIONS[newest]}).encode())

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass


def until(what: str, done: Callable[[], Any], seconds: float = 60) -> None:
    began = time.monotonic()
    while time.monotonic() - began < seconds:
        if done():
            print(f"ok: {what} ({time.monotonic() - began:.0f}s)", flush=True)
            return
        time.sleep(0.1)
    print(f"FAILED: {what} ({time.strftime('%H:%M:%S')})", flush=True)
    for app in apps:
        print({k: v for k, v in app.view.items() if k != "key"}, app.details[-10:])
    log = mirage_app.home_of("researcher") / "mirage.log"
    print(log.read_text(encoding="utf-8", errors="replace")[-2000:] if log.exists() else "no console")
    sys.stdout.flush()  # (os._exit doesn't)
    os._exit(1)


apps: list[window.App] = []


def signed_in(hub: str) -> window.App:
    app = window.App()
    apps.append(app)
    app.begin()
    key = "mirage1." + base64.urlsafe_b64encode(json.dumps({"u": hub, "k": "k"}).encode()).decode()
    app.sign_in(key, "")
    if app.view["screen"] == "server":
        app.trust_server()
    return app


def runs(app: window.App, version: str) -> bool:
    if app.view.get("state") != "running":
        return False
    try:
        with mirage_app.HERE.open(app.dashboard(), timeout=2) as page:
            return page.read().decode() == VERSIONS[version]
    except OSError:
        return False


def quiet(port: int) -> bool:
    return not mirage_app._taken(port)  # pyright: ignore[reportPrivateUsage]


def main() -> None:
    global newest
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Hub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    hub = f"http://127.0.0.1:{server.server_address[1]}"
    if sys.argv[1:2] == ["--app"]:  # an app of its own process, to be killed
        signed_in(hub)
        time.sleep(600)
    port, home = mirage_app.PORT, mirage_app.home_of("researcher")
    app = signed_in(hub)
    until("signed in", lambda: runs(app, "one") or app.view.get("state") == "stopped", 400)
    until("installed and running", lambda: runs(app, "one"), 2)  # (else what went wrong is said at once)
    second = signed_in(hub)
    until("a second window waits", lambda: "another window" in str(second.view.get("status")))
    app.close()
    until("closed: what it had was saved", (home / "saved").exists, 5)
    until("the second window goes on", lambda: runs(second, "one"))
    held = (mirage_app.base() / "app" / ("1" * 12) / "mirage" / "held.txt").open()  # (Windows won't delete it now)
    newest = "two"
    mirage_app.HERE.open(second.dashboard() + "update", timeout=5).close()
    until("updated, with a file of the old version in use", lambda: runs(second, "two"), 200)
    newest = "one"
    held.close()
    mirage_app.HERE.open(second.dashboard() + "update", timeout=5).close()
    until("and back to the version before", lambda: runs(second, "one"), 200)
    process = second.mirage
    assert process is not None
    process.kill()
    until(
        "Mirage killed: it's started again by itself", lambda: second.mirage is not process and runs(second, "one"), 20
    )
    (home / "ends").touch()  # (a Mirage that ends as it starts)
    assert second.mirage is not None
    second.mirage.kill()
    until("one that keeps stopping is given up on, and said", lambda: second.view.get("state") == "stopped", 90)
    (home / "ends").unlink()
    time.sleep(1)
    assert second.mirage.poll() is not None
    second.start_mirage()
    until("started again by hand", lambda: runs(second, "one"), 90)
    assert second.mirage is not None
    second.mirage.kill()
    time.sleep(0.2)  # (closed just as it's being started again)
    second.close()
    until("closed, every sign-in is over", lambda: not sessions, 5)
    until("and nothing has the port", lambda: quiet(port), 10)

    alone = [sys.executable, __file__, "--app", str(HOME.parent)]
    killed = subprocess.Popen(alone)
    until("an app of its own runs", lambda: not quiet(port), 90)
    killed.kill()
    until("the app killed, its Mirage ends too", lambda: quiet(port), 20)
    (home / "untied").touch()  # (as an older Mirage, which ran on)
    killed = subprocess.Popen(alone)
    until("an app with an older Mirage runs", lambda: not quiet(port), 90)
    time.sleep(1)
    killed.kill()
    time.sleep(3)
    (home / "untied").unlink()
    print("an older Mirage left running:", not quiet(port), mirage_app._holding(), flush=True)  # pyright: ignore[reportPrivateUsage]
    third = signed_in(hub)
    until("it's ended, and a new one runs in its place", lambda: runs(third, "one") and third.port == port, 90)
    third.close()

    mirage_app._marker().unlink()  # pyright: ignore[reportPrivateUsage]
    fourth = signed_in(hub)
    until("an install is under way", lambda: "Installing" in str(fourth.view.get("status")), 60)
    fourth.close()
    with socket.create_server(("127.0.0.1", port)):
        fifth = signed_in(hub)
        until("installed after one cut off, beside another program on its port",
              lambda: runs(fifth, "one") and fifth.port != port, 300)  # fmt: skip
        fifth.close()
    until("every sign-in is over", lambda: not sessions, 5)
    if sys.platform == "darwin":  # (Cmd+Q never comes back to main)
        from Foundation import NSNotificationCenter  # pyright: ignore

        last = signed_in(hub)
        window.close_as_it_quits(last)
        until("running once more", lambda: runs(last, "one"))
        center: Any = NSNotificationCenter.defaultCenter()  # pyright: ignore
        center.postNotificationName_object_("NSApplicationWillTerminateNotification", None)
        until("quit from the menu: closed and signed out", lambda: last.closed and not sessions and quiet(port), 5)
    print("all good")


if __name__ == "__main__":
    main()
