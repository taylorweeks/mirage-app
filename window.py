"""The Mirage app: one window that signs you in, starts Mirage, then shows Mirage itself (a web view: Edge's on
Windows, Safari's on a Mac, nothing to install). Its own screens are launcher.html; what it does is in mirage_app.py.
PyInstaller builds this file into Mirage-Strategies.exe and Mirage-Strategies.dmg (build.yml)."""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import webview
from mirage_app import (
    APP,
    NO_WINDOW,
    PORT,
    RESTART_CODE,
    Refused,
    Saved,
    answering,
    base,
    box,
    bundled,
    call,
    end,
    end_leftover,
    install,
    misplaced,
    move_in,
    read_key,
    server_name,
    set_up,
    settle,
    settled,
    sign_out,
    start,
    uninstall,
)
from webview.menu import Menu, MenuAction, MenuSeparator

SIGN_IN_SECONDS = 45  # signing in given up on after this long, whatever it's waiting on
DASHBOARD = f"http://127.0.0.1:{PORT}/"
DETAIL_LINES = 300  # the Details box keeps this many of the latest lines
CLOSE_WORDS = {"global.quitConfirmation": "Close Mirage? It stops until you open the app again.",
               "global.quit": "Close"}  # fmt: skip


class App:
    """What the window shows (self.view, drawn by launcher.html), and Mirage started, watched and stopped."""

    def __init__(self) -> None:
        self.saved = Saved()
        self.lock = threading.Lock()
        self.version = 0  # each change to what's shown (launcher.html asks for it only when it moved on)
        self.view: dict[str, Any] = {}
        self.details: list[str] = []
        self.window: Any = None
        self.on_dashboard = False  # Mirage itself in the window (else the app's own screens)
        self.mirage: subprocess.Popen[bytes] | None = None
        self.showing = 0  # which start of Mirage the window shows now: a stopped one's news is ignored
        self.ending = threading.Lock()  # (one Mirage at a time: the next starts once the last has ended)
        self.signing: object | None = None  # the sign-in waited on now
        self.asked: tuple[str, str, str] | None = None  # the sign-in (key, code, hub) waiting on "Is this your server?"
        self.pem = ""  # the server's key file, chosen on Set up a server
        self.server: tuple[str, str, Path] | None = None

    def begin(self) -> None:
        """The sign-in screen, every time the app opens. A session an older app kept as it closed is ended."""
        if self.saved.left:
            threading.Thread(target=sign_out, args=(self.saved.get("hub"), self.saved.left), daemon=True).start()
        self.sign_in_screen(self.saved.get("key"))

    def close(self) -> None:
        """The window closed: Mirage stopped (it gets its few seconds to save), then signed out."""
        self.showing += 1
        self.end_mirage()
        sign_out(self.saved.get("hub"), self.saved.get("session"))

    # what's shown ------------------------------------------------------------------------------------------------

    def show(self, **view: Any) -> None:
        """A screen of launcher.html (view["screen"]) with what it shows."""
        with self.lock:
            self.view = view
            self.version += 1

    def change(self, **changes: Any) -> None:
        with self.lock:
            self.view.update(changes)
            self.version += 1

    def detail(self, line: str) -> None:
        with self.lock:
            self.details = [*self.details, *line.splitlines()][-DETAIL_LINES:]
            self.version += 1

    def poll(self, seen: int) -> dict[str, Any] | None:
        with self.lock:
            if seen == self.version:
                return None
            return {"version": self.version, "view": {**self.view, "details": self.details}}

    def to_launcher(self) -> None:
        """The app's own screens back in the window (Mirage restarting, stopped, or signed out)."""
        if self.on_dashboard and self.window is not None:
            self.on_dashboard = False
            self.window.load_html(launcher_html())

    def to_dashboard(self) -> None:
        if self.window is not None:
            self.on_dashboard = True
            self.window.load_url(DASHBOARD)

    # signing in --------------------------------------------------------------------------------------------------

    def sign_in_screen(self, key: str = "", error: str = "") -> None:
        self.to_launcher()
        self.show(screen="sign-in", key=key, error=error)

    def sign_in(self, key: str, code: str) -> None:
        """Signs in with a key, once its server is one you've said yes to: anyone can make a key, and the app runs
        what its server hands out. Asked the first time and whenever the server changes, before it's reached."""
        key, code = "".join(key.split()), "".join(code.split())
        try:
            hub, _ = read_key(key)
        except ValueError as exc:
            self.show(screen="sign-in", key=key, error=str(exc))
            return
        if hub != self.saved.get("hub"):
            self.asked = (key, code, hub)
            self.show(screen="server", server=server_name(hub), key=key)
            return
        attempt = object()
        self.signing = attempt  # (an answer to an attempt given up on is ignored)
        self.show(screen="sign-in", key=key, busy=True)

        def answer(error: str) -> None:
            if self.signing is not attempt:
                return
            self.signing = None
            if error:
                self.show(screen="sign-in", key=key, error=error)
            else:
                self.start_mirage()

        def work() -> None:
            try:
                found = call(f"{hub}/hub/sign-in", {"key": key, "code": code})
                if self.signing is attempt:
                    self.saved.set(key=key, session=found["session"], name=found["name"], role=found["role"],
                                   expires=found["expires"])  # fmt: skip
                answer("")
            except (ValueError, ConnectionError) as exc:
                answer("Type the 6-digit code from your authenticator app" if str(exc) == "code needed" else str(exc))
            except Exception as exc:  # (never left saying "Signing in…")
                answer(f"Couldn't sign in: {exc}")

        threading.Thread(target=work, daemon=True).start()
        # (finding the server's address isn't bound by the request's own timeout)
        timer = threading.Timer(SIGN_IN_SECONDS, answer, args=("Your server didn't answer: check your internet "
                                                               "connection and sign in again",))  # fmt: skip
        timer.daemon = True
        timer.start()

    def trust_server(self) -> None:
        """Yes, it's your server: kept, and the sign-in that asked goes on."""
        if self.asked is None:
            return
        (key, code, hub), self.asked = self.asked, None
        self.saved.set(hub=hub, session="")  # (a session with another server is never sent to this one)
        self.sign_in(key, code)

    def sign_out(self) -> None:
        if not self.ask("Sign out? Mirage stops, and you'll need your key to sign in again."):
            return
        self.showing += 1  # (what the stopping Mirage says from here on isn't for the sign-in screen)
        hub, session = self.saved.get("hub"), self.saved.get("session")

        def leave() -> None:
            self.end_mirage()  # (it still uses the session)
            sign_out(hub, session)

        threading.Thread(target=leave).start()  # (not a daemon: the app closed right after still says so)
        self.saved.forget()
        self.sign_in_screen()

    # running Mirage ------------------------------------------------------------------------------------------------

    def start_mirage(self) -> None:
        self.showing += 1
        self.details = []
        self.show(screen="starting", state="starting", status="Starting…", name=self.saved.get("name"),
                  role=self.saved.get("role"))  # fmt: skip
        threading.Thread(target=self.keep_running, args=(self.showing,), daemon=True).start()

    def keep_running(self, run: int) -> None:
        """Install, start, and start again on each update, until the window closes or signs out (a newer run)."""

        def say(text: str) -> None:
            if run == self.showing:
                self.change(status=text + "…")
                self.detail(text)

        def stopped(status: str) -> None:
            if run == self.showing:
                self.to_launcher()
                self.change(state="stopped", status=status)

        while run == self.showing:
            try:
                self.end_mirage()  # (the one before, still ending after a sign out, has the dashboard's port)
                folder, version = install(self.saved.get("hub"), self.saved.get("session"), say)
                if run != self.showing:
                    return
                end_leftover()
                say("Starting Mirage")
                process = self.mirage = start(folder, version, self.saved)
                for _ in range(600):
                    if run != self.showing or answering() or process.poll() is not None:
                        break
                    time.sleep(0.5)
                if run != self.showing:
                    self.end_mirage()
                    return
                if process.poll() is None:
                    self.change(state="running", status=f"Mirage is running (version {version[:7]}).")
                    self.to_dashboard()
                code = process.wait()
                if code == RESTART_CODE:
                    if run == self.showing:
                        self.to_launcher()
                        self.change(state="starting")
                    say("Updating Mirage")
                    continue
                stopped(f"Mirage stopped (code {code}). Its console: {base() / 'home' / 'mirage.log'}")
                return
            except Refused as exc:  # the hub turned the session down: sign in again
                if run == self.showing:
                    self.saved.set(session="")
                    self.sign_in_screen(self.saved.get("key"), f"Sign in again: {exc}")
                return
            except Exception as exc:  # shown; tried again with Start again
                stopped(f"Couldn't start Mirage: {exc}")
                return

    def end_mirage(self) -> None:
        """The running Mirage stopped and waited on (end). Never from the window's own thread while the window is
        shown: it would freeze while Mirage saves what it has."""
        with self.ending:
            process = self.mirage
            if process is None or process.poll() is not None:
                return
            end(process)

    # setting a server up ---------------------------------------------------------------------------------------

    def setup_screen(self) -> None:
        self.details = []
        self.show(screen="setup", user="ubuntu", pem=self.pem)

    def pick_key_file(self) -> None:
        found = self.window.create_file_dialog(webview.FileDialog.OPEN, file_types=("Key file (*.pem;*.key)",
                                                                                     "All files (*.*)"))  # fmt: skip
        if found:
            self.pem = str(found[0])
            self.change(pem=self.pem, error="")

    def setup(self, host: str, user: str) -> None:
        host, user = host.strip(), user.strip() or "ubuntu"
        if not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", host) or not self.pem:
            self.change(host=host, user=user, error="Give the server's address and choose its key file.")
            return
        if shutil.which("ssh") is None:
            self.change(host=host, user=user, error="This computer has no SSH: on Windows, Settings > Apps > "
                        "Optional features > OpenSSH Client.")  # fmt: skip
            return
        self.change(host=host, user=user, busy=True, error="", status="Connecting…")
        threading.Thread(target=self.run_setup, args=(host, user, Path(self.pem)), daemon=True).start()

    def run_setup(self, host: str, user: str, pem: Path, new_admin: bool = False) -> None:
        self.server = (host, user, pem)

        def tell(kind: str, text: str) -> None:
            if kind == "setup-step":
                self.change(status=text)
                self.detail(text)
            elif kind == "setup-login":
                self.change(login=text)
                webbrowser.open(text)
            else:
                self.detail(text)

        try:
            self.setup_done(set_up(host, user, pem, tell, new_admin))
        except Exception as exc:
            self.change(busy=False, error=str(exc))

    def new_admin(self) -> None:
        if self.server is None:
            return
        self.show(screen="setup", host=self.server[0], user=self.server[1], pem=str(self.server[2]), busy=True,
                  status="Making a new admin key…")  # fmt: skip
        threading.Thread(target=self.run_setup, args=(*self.server, True), daemon=True).start()

    def setup_done(self, found: dict[str, str]) -> None:
        if "KEY" not in found:
            self.show(screen="has-admin")
            return
        qr = ""
        try:
            import segno

            link = f"otpauth://totp/Mirage:Admin?secret={found['CODE']}&issuer=Mirage&digits=6"
            qr = segno.make(link, error="m").png_data_uri(scale=5, border=2)
        except Exception:  # (no QR: the code shown works the same)
            pass
        self.show(screen="admin-key", made_key=found["KEY"], made_code=found.get("CODE", ""), qr=qr)

    # the window's own ---------------------------------------------------------------------------------------------

    def ask(self, question: str) -> bool:
        """Asked in a dialog of the window's own. Never from the window's thread (a Mac's would wait on itself): from
        the page's calls and the menu's, each on a thread of its own."""
        return self.window is None or bool(self.window.create_confirmation_dialog(APP, question))


def notification(title: str, text: str) -> None:
    """A desktop notification (an alert from Mirage): the web view can't show its own."""
    try:
        if sys.platform == "darwin":
            script = "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run"
            subprocess.run(["osascript", "-e", script, title, text], timeout=10, check=False)
        elif sys.platform == "win32":
            script = (
                "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, "
                "ContentType = WindowsRuntime] > $null;"
                "$t = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
                "[Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
                "$x = $t.GetElementsByTagName('text');"
                "$x.Item(0).AppendChild($t.CreateTextNode($env:MIRAGE_TITLE)) > $null;"
                "$x.Item(1).AppendChild($t.CreateTextNode($env:MIRAGE_TEXT)) > $null;"
                "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
                "'{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe')"
                ".Show([Windows.UI.Notifications.ToastNotification]::new($t))"
            )  # (the title and text reach it as environment variables: never read as PowerShell)
            subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], timeout=20,
                           check=False, creationflags=NO_WINDOW,
                           env={**os.environ, "MIRAGE_TITLE": title, "MIRAGE_TEXT": text})  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        pass  # (the alert still shows inside Mirage)


def copy(text: str) -> None:
    """`text` on the clipboard (your new admin key)."""
    tool = ["pbcopy"] if sys.platform == "darwin" else ["clip"] if sys.platform == "win32" else ["xclip", "-sel", "c"]
    flags = NO_WINDOW if sys.platform == "win32" else 0
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(tool, input=text.encode(), timeout=5, check=False, creationflags=flags)


class Api:
    """What the app's own screens call (launcher.html), through own() in page_functions."""

    def __init__(self, app: App) -> None:
        self._app = app

    def poll(self, seen: int) -> dict[str, Any] | None:
        return self._app.poll(int(seen))

    def sign_in(self, key: str, code: str = "") -> None:
        self._app.sign_in(str(key), str(code))

    def trust_server(self) -> None:
        self._app.trust_server()

    def sign_in_screen(self, key: str = "") -> None:
        self._app.sign_in_screen(str(key or self._app.saved.get("key")))

    def continue_sign_in(self) -> None:
        self._app.sign_in_screen(str(self._app.view.get("made_key", "")))

    def sign_out(self) -> None:
        self._app.sign_out()

    def start_again(self) -> None:
        self._app.start_mirage()

    def open_mirage(self) -> None:
        self._app.to_dashboard()

    def open_browser(self) -> None:
        webbrowser.open(DASHBOARD)

    def setup_screen(self, _key: str = "") -> None:
        self._app.setup_screen()

    def pick_key_file(self) -> None:
        self._app.pick_key_file()

    def setup(self, host: str, user: str) -> None:
        self._app.setup(str(host), str(user))

    def new_admin(self) -> None:
        self._app.new_admin()

    def tailscale_login(self) -> None:
        if login := self._app.view.get("login"):
            webbrowser.open(str(login))

    def copy(self, text: str) -> None:
        copy(str(text))


PASS = secrets.token_urlsafe(32)  # new each start: what the app's own screens show to use Api (page_functions)


def page_functions(app: App) -> list[Callable[..., Any]]:
    """What a page in the window can call (window.pywebview.api). pywebview gives every page it loads the same
    functions and never says which page is calling, so there are only two: notify, for Mirage's pages, and own, which
    answers only the app's own screens: they alone hold PASS (launcher_html). Given to window.expose, never as js_api:
    a page can call anything reachable from a js_api object, private or not (webview.util.js_bridge_call)."""
    api = Api(app)

    def notify(title: str, text: str = "") -> None:
        threading.Thread(target=notification, args=(str(title)[:200], str(text)[:500]), daemon=True).start()

    def own(key: str, name: str, args: list[Any]) -> Any:
        if not secrets.compare_digest(str(key).encode(), PASS.encode()) or name.startswith("_"):
            raise PermissionError("Only the app's own screens can do that")
        return getattr(api, name)(*args)

    return [notify, own]


def launcher_html() -> str:
    return bundled("launcher.html").read_text(encoding="utf-8").replace("{pass}", PASS)


def open_window(app: App, **options: Any) -> Any:
    """The app's window, on its own screens."""
    make: Any = cast(Any, webview).create_window  # (its type isn't wholly given)
    app.window = make(APP, html=launcher_html(), **options)
    app.window.expose(*page_functions(app))
    return app.window


def menu(app: App) -> list[Menu]:
    """The window's Mirage menu: back to the app's own screen, Mirage in your browser, reload, sign out."""

    def reload() -> None:
        if app.on_dashboard:
            app.to_dashboard()

    def status() -> None:
        app.to_launcher()

    return [Menu(APP, [MenuAction("App status", status), MenuAction("Reload", reload),
                       MenuAction("Open in browser", lambda: webbrowser.open(DASHBOARD)), MenuSeparator(),
                       MenuAction("Sign out", app.sign_out)])]  # fmt: skip


def gui() -> Any:
    """Windows: Edge's web view (WebView2) and nothing else (the old Internet Explorer one can't show Mirage)."""
    return "edgechromium" if sys.platform == "win32" else None


OPENS_SECONDS = 45.0  # the window not shown this long after opening the app: said, never left running unseen
LOOKS: dict[str, Any] = {"width": 1360, "height": 880, "min_size": (480, 520), "text_select": True,
                         "background_color": "#0a0a0b", "confirm_close": True}  # fmt: skip


def run_window(app: App, storage: Path, work: Callable[[], None] | None = None) -> None:
    """The window, until it's closed (the build's own check opens this very one: self_test)."""
    webview.settings["ALLOW_DOWNLOADS"] = True  # (reports, results, backups: each to where you choose)
    webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True  # (an exchange's page opens in your browser)
    storage.mkdir(parents=True, exist_ok=True)
    shown = threading.Event()
    app.window.events.shown += lambda: shown.set()

    def watch() -> None:
        if not shown.wait(OPENS_SECONDS):
            missing(RuntimeError(f"it didn't open: {base() / LOG} says more"))
            os._exit(1)

    threading.Thread(target=watch, daemon=True).start()
    # Windows takes the app's own icon (its window refuses a .png, and never opens)
    icon = None if sys.platform == "win32" else str(bundled("icon.png"))
    webview.start(work, gui=gui(), private_mode=False, storage_path=str(storage), menu=menu(app), icon=icon,
                  localization=CLOSE_WORDS)  # fmt: skip


LOG = "app.log"  # what went wrong in the app itself, in its folder (Mirage's own console: home/mirage.log)


def keep_log() -> None:
    """What the app prints, its errors above all, kept in LOG: built for Windows it has nowhere to print to."""
    if getattr(sys, "frozen", False) and sys.stderr is None:
        with contextlib.suppress(OSError):
            sys.stdout = sys.stderr = (base() / LOG).open("w", encoding="utf-8", buffering=1)


def main() -> None:
    keep_log()
    if sys.platform == "win32" and "--uninstall" in sys.argv:
        uninstall("--quiet" in sys.argv)
        return
    if move_in():  # opened from the download: now in Applications (Mac) or your programs folder (Windows)
        return
    if sys.platform == "win32" and getattr(sys, "frozen", False) and not misplaced() and not settled():
        threading.Thread(target=settle, args=(Path(sys.executable).resolve(),), daemon=True).start()
    app = App()
    open_window(app, **LOOKS)
    app.begin()
    try:  # (its storage: what Mirage's pages remember, the tab you were on, your filters)
        run_window(app, base() / "window")
    except Exception as exc:  # (Windows without Edge's web view: rare, but said rather than nothing)
        missing(exc)
    app.close()


def missing(exc: Exception) -> None:
    text = (f"Mirage couldn't open its window ({exc}). On Windows, install Microsoft Edge WebView2 from "
            "go.microsoft.com/fwlink/p/?LinkId=2124703, then open Mirage again.")  # fmt: skip
    if sys.platform == "win32":
        box(text, 0x10)
        webbrowser.open("https://go.microsoft.com/fwlink/p/?LinkId=2124703")
    else:
        print(text, file=sys.stderr)


# self_test's page asking for the app's functions as pywebview's own code does, whatever names it was given: what each
# answered (true: a refusal), and the names it has
PROBE = """(() => {
  const answers = {}, bridge = window.pywebview;
  const done = () => { window.probed = { names: Object.keys(bridge.api).sort(), answers }; };
  const ask = (name, args) => {
    bridge._returnValuesCallbacks[name] = { probe: (said) => {
      answers[name] = !!said.isError;
      if (name === "own") setTimeout(done, 1000); // (asked last: the others have had their chance by then)
    } };
    bridge._jsApiCallback(name, args, "probe");
  };
  ["poll", "sign_in_screen", "_app.poll", "own.__self__.poll", "notify.__globals__.keys"].forEach((n) => ask(n, [-1]));
  ask("own", ["", "poll", [-1]]);
})()"""


def self_test(out: Path) -> int:
    """The built app checked on the machine that builds it (build.yml): its window opens, its own screen draws and
    talks to the app, and a page from 127.0.0.1 (as Mirage's are) gets notify, keeps what it stores and can't use the
    app's own functions, each time one replaces the other."""
    import http.server
    import socketserver

    found: dict[str, Any] = {}

    class Page(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = b"<!doctype html><title>t</title><a id=d href=/f.txt download>f</a>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    server = socketserver.TCPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    app = App.__new__(App)  # (no sign-in, no Mirage: only the window's own parts)
    app.lock, app.version, app.details, app.on_dashboard, app.mirage = threading.Lock(), 0, [], False, None
    app.view = {"screen": "sign-in", "key": "the-saved-key", "error": ""}
    window = open_window(app, **LOOKS)
    page = f"http://127.0.0.1:{server.server_address[1]}/"

    def wait(script: str, seconds: float = 30) -> Any:
        end = time.time() + seconds
        while time.time() < end:
            try:
                got = window.evaluate_js(script)
                if got:
                    return got
            except Exception as exc:  # (not ready yet)
                found.setdefault("waits", []).append(str(exc)[:200])
            time.sleep(0.5)
        return None

    def shut_out() -> bool:
        """The page tries the app's functions, by name and past the names it's given: every answer is a refusal, and
        own's comes (so the way it asks does reach the app)."""
        window.evaluate_js(PROBE)
        got = json.loads(wait("window.probed && JSON.stringify(window.probed)") or "{}")
        found.setdefault("probes", []).append(got)
        return got.get("names") == ["notify", "own"] and set(got["answers"]) == {"own"} and got["answers"]["own"]

    def run() -> None:
        try:
            found["bridge"] = bool(wait("!!(window.pywebview && window.pywebview.api && window.pywebview.api.own)"))
            found["draws"] = wait("document.getElementById('key')?.value") == "the-saved-key"
            app.show(screen="setup", user="ubuntu", pem="")
            found["redraws"] = bool(wait("!!document.getElementById('setup')"))
            window.load_url(page)
            found["page_bridge"] = bool(wait("!!(document.getElementById('d') && window.pywebview.api.notify)"))
            shut = shut_out()
            window.load_html(launcher_html())
            found["draws_again"] = bool(wait("!!document.getElementById('setup')"))
            window.load_url(page)
            wait("!!document.getElementById('d')")
            found["page_shut_out"] = shut and shut_out()
            found["storage"] = wait("(localStorage.setItem('mirage-test', '1'), "
                                    "localStorage.getItem('mirage-test') === '1')") is True  # fmt: skip
        except Exception as exc:
            found["error"] = repr(exc)
        finally:
            out.write_text(json.dumps(found, indent=1))
            window.confirm_close = False
            window.destroy()

    storage = Path(os.environ.get("TMPDIR", "/tmp") if sys.platform != "win32" else os.environ["TEMP"]) / "mirage-test"
    run_window(app, storage, run)
    server.shutdown()
    print(out.read_text() if out.exists() else "{}")
    checks = ("bridge", "draws", "redraws", "page_bridge", "draws_again", "page_shut_out", "storage")
    passed = out.exists() and all(found.get(k) for k in checks)
    return 0 if passed else 1


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "--self-test":
        sys.exit(self_test(Path(sys.argv[2])))
    main()
