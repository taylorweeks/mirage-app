"""The Mirage app's window (tkinter): sign in with a key, then Mirage runs; admins can also set a server up here.
What it does is in mirage_app.py. PyInstaller builds this file into Mirage-Strategies.exe and Mirage-Strategies.dmg
(.github/workflows/launcher.yml)."""

from __future__ import annotations

import base64
import contextlib
import io
import queue
import re
import shutil
import subprocess
import threading
import time
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any

from mirage_app import (
    APP,
    PORT,
    RESTART_CODE,
    Refused,
    Saved,
    answering,
    base,
    bundled,
    call,
    install,
    private_file,
    read_key,
    set_up,
    start,
)

SIGN_IN_SECONDS = 45  # signing in given up on after this long, whatever it's waiting on


class App:
    def __init__(self) -> None:
        self.saved = Saved()
        self.root = tk.Tk()
        self.root.title(APP)
        with contextlib.suppress(tk.TclError, OSError):  # (the window's icon: the app's own on Windows and Mac too)
            self.icon = tk.PhotoImage(file=str(bundled("icon.png")))
            self.root.iconphoto(True, self.icon)
        self.root.geometry("520x560")
        self.root.minsize(420, 420)
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.signing: object | None = None  # the sign-in waited on now
        self.mirage: subprocess.Popen[bytes] | None = None
        self.showing = 0  # which start of Mirage the window shows now: a stopped one's news is ignored
        self.ending = threading.Lock()  # (one Mirage at a time: the next starts once the last has ended)
        self.opened = False
        self.frame = ttk.Frame(self.root, padding=24)
        self.frame.pack(fill="both", expand=True)
        style = ttk.Style()
        style.configure("Title.TLabel", font=("TkDefaultFont", 18, "bold"))
        style.configure("Muted.TLabel", foreground="#666")
        self.root.protocol("WM_DELETE_WINDOW", self.quit)
        self.root.after(100, self.pump)
        if self.saved.get("session") and self.saved.get("expires", 0) > time.time() + 3600:
            self.running_screen()
        elif self.saved.get("key"):
            self.sign_in_screen(self.saved.get("key"))
        else:
            self.sign_in_screen()

    # each screen ---------------------------------------------------------------------------------------------

    def clear(self) -> None:
        for child in self.frame.winfo_children():
            child.destroy()

    def title(self, text: str, sub: str = "") -> None:
        ttk.Label(self.frame, text=text, style="Title.TLabel").pack(anchor="w")
        if sub:
            label = ttk.Label(self.frame, text=sub, style="Muted.TLabel", wraplength=460, justify="left")
            label.pack(anchor="w", pady=(4, 16))

    def sign_in_screen(self, key: str = "", why: str = "") -> None:
        self.clear()
        self.title("Sign in to Mirage", "Paste the key your admin gave you.")
        ttk.Label(self.frame, text="Your key").pack(anchor="w")
        entry = ttk.Entry(self.frame, width=50)
        entry.insert(0, key)
        entry.pack(fill="x", pady=(2, 10))
        code = ttk.Entry(self.frame, width=10)
        code_label = ttk.Label(self.frame, text="Code from your authenticator app (admins)")
        code_label.pack(anchor="w")
        code.pack(anchor="w", pady=(2, 10))
        message = ttk.Label(self.frame, text=why, foreground="#c33", wraplength=460, justify="left")
        button = ttk.Button(self.frame, text="Sign in", command=lambda: self.sign_in(entry.get(), code.get(), message,
                                                                                     button))  # fmt: skip
        button.pack(anchor="w")
        message.pack(anchor="w", pady=8)
        ttk.Separator(self.frame).pack(fill="x", pady=16)
        ttk.Label(self.frame, text="Admins: no server yet?", style="Muted.TLabel").pack(anchor="w")
        ttk.Button(self.frame, text="Set up a server", command=self.setup_screen).pack(anchor="w", pady=4)
        entry.focus_set()
        self.root.bind("<Return>", lambda _e: button.invoke())

    def sign_in(self, key: str, code: str, message: ttk.Label, button: ttk.Button) -> None:
        button.state(["disabled"])
        message.configure(text="Signing in…", foreground="#666")
        attempt = object()
        self.signing = attempt  # (an answer to an attempt given up on is ignored)

        def answer(kind: str, value: Any) -> None:
            if self.signing is attempt:
                self.signing = None
                self.events.put((kind, value))

        def work() -> None:
            try:
                hub, _ = read_key(key)
                found = call(f"{hub}/hub/sign-in", {"key": "".join(key.split()), "code": "".join(code.split())})
                if self.signing is attempt:
                    self.saved.set(key="".join(key.split()), hub=hub, session=found["session"], name=found["name"],
                                   role=found["role"], expires=found["expires"])  # fmt: skip
                answer("signed-in", None)
            except (ValueError, ConnectionError) as exc:
                why = "Type the 6-digit code from your authenticator app" if str(exc) == "code needed" else str(exc)
                answer("sign-in-failed", (key, why))
            except Exception as exc:  # (never left saying "Signing in…")
                answer("sign-in-failed", (key, f"Couldn't sign in: {exc}"))

        threading.Thread(target=work, daemon=True).start()
        # never left saying "Signing in…": finding the server's address isn't bound by the request's own timeout
        self.root.after(SIGN_IN_SECONDS * 1000, lambda: answer("sign-in-failed", (key, "Your server didn't answer: "
                        "check your internet connection and sign in again")))  # fmt: skip

    def running_screen(self) -> None:
        self.clear()
        self.root.unbind("<Return>")
        role = "Admin" if self.saved.get("role") == "admin" else "Researcher"
        self.title(APP, f"Signed in as {self.saved.get('name')} ({role}). Keep this window open while you use "
                        "Mirage: closing it stops Mirage.")  # fmt: skip
        self.status = ttk.Label(self.frame, text="Starting…", wraplength=460, justify="left")
        self.status.pack(anchor="w", pady=(0, 12))
        self.progress = ttk.Progressbar(self.frame, mode="indeterminate")
        self.progress.pack(fill="x")
        self.progress.start(12)
        row = ttk.Frame(self.frame)
        row.pack(anchor="w", pady=16)
        self.open_button = ttk.Button(row, text="Open Mirage", command=self.open_browser)
        self.open_button.pack(side="left")
        self.open_button.state(["disabled"])
        ttk.Button(row, text="Sign out", command=self.sign_out).pack(side="left", padx=8)
        self.details = tk.Text(self.frame, height=8, wrap="word", relief="flat", font=("TkFixedFont", 9))
        self.details.pack(fill="both", expand=True)
        self.showing += 1
        threading.Thread(target=self.keep_running, args=(self.showing,), daemon=True).start()

    # running Mirage ---------------------------------------------------------------------------------------------

    def keep_running(self, run: int) -> None:
        """Install, start, and start again on each update, until the window closes or signs out (a newer run)."""

        def tell(kind: str, value: Any) -> None:  # (news from a run no longer shown is dropped in pump)
            self.events.put((kind, (run, value)))

        def say(text: str) -> None:
            tell("say", text)

        while run == self.showing:
            try:
                self.end_mirage()  # (the one before, still ending after a sign out, has the dashboard's port)
                folder, version = install(self.saved.get("hub"), self.saved.get("session"), say)
                if run != self.showing:
                    return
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
                    tell("running", version)
                code = process.wait()
                if code == RESTART_CODE:
                    say("Updating Mirage")
                    continue
                tell("stopped", code)
                return
            except Refused as exc:  # the hub turned the session down: sign in again
                tell("signed-out", str(exc))
                return
            except Exception as exc:  # shown; tried again with Start again
                tell("failed", str(exc))
                return

    def end_mirage(self) -> None:
        """The running Mirage stopped and waited on (up to 20 s, then killed). Never from the window's own thread
        while the window is shown: it would freeze while Mirage saves what it has."""
        with self.ending:
            process = self.mirage
            if process is None or process.poll() is not None:
                return
            process.terminate()
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    def open_browser(self) -> None:
        webbrowser.open(f"http://127.0.0.1:{PORT}/")

    def sign_out(self) -> None:
        if not messagebox.askyesno(APP, "Sign out? Mirage stops, and you'll need your key to sign in again."):
            return
        self.showing += 1  # (what the stopping Mirage says from here on isn't for the sign-in screen)
        threading.Thread(target=self.end_mirage, daemon=True).start()
        self.saved.forget()
        self.sign_in_screen()

    def quit(self) -> None:
        if self.mirage and self.mirage.poll() is None and not messagebox.askyesno(APP, "Close Mirage?"):
            return
        self.showing += 1
        self.root.withdraw()  # (gone at once; Mirage gets its few seconds to save, then the app ends)
        self.end_mirage()
        self.root.destroy()

    # setting a server up ---------------------------------------------------------------------------------------

    def setup_screen(self) -> None:
        self.clear()
        self.root.unbind("<Return>")
        self.title(
            "Set up a server",
            "Connects to your AWS server (Mirage installed on it), installs Tailscale, and makes its sign-in "
            "address and your admin key.",
        )
        form = ttk.Frame(self.frame)
        form.pack(fill="x")
        ttk.Label(form, text="Server address (its public IPv4 address)").grid(row=0, column=0, sticky="w")
        host = ttk.Entry(form, width=24)
        host.grid(row=1, column=0, sticky="w", pady=(2, 8))
        ttk.Label(form, text="User").grid(row=0, column=1, sticky="w", padx=(12, 0))
        user = ttk.Entry(form, width=12)
        user.insert(0, "ubuntu")
        user.grid(row=1, column=1, sticky="w", padx=(12, 0), pady=(2, 8))
        chosen = tk.StringVar(value="")
        ttk.Label(form, textvariable=chosen, style="Muted.TLabel").grid(row=3, column=0, columnspan=2, sticky="w")

        def pick() -> None:
            got = filedialog.askopenfilename(title="The server's key file (.pem)",
                                             filetypes=[("Key file", "*.pem *.key"), ("Any file", "*")])  # fmt: skip
            if got:
                chosen.set(got)

        ttk.Button(form, text="Choose the key file (.pem)…", command=pick).grid(row=2, column=0, sticky="w")
        row = ttk.Frame(self.frame)
        row.pack(anchor="w", pady=12)
        go = ttk.Button(row, text="Set up", command=lambda: self.set_up(host.get(), user.get(), chosen.get(), go))
        go.pack(side="left")
        ttk.Button(row, text="Back", command=lambda: self.sign_in_screen()).pack(side="left", padx=8)
        self.login_button = ttk.Button(self.frame, text="Sign in to Tailscale")
        self.setup_status = ttk.Label(self.frame, text="", wraplength=460, justify="left")
        self.setup_status.pack(anchor="w")
        self.details = tk.Text(self.frame, height=10, wrap="word", relief="flat", font=("TkFixedFont", 9))
        self.details.pack(fill="both", expand=True, pady=(8, 0))

    def set_up(self, host: str, user: str, pem: str, button: ttk.Button) -> None:
        host, user = host.strip(), user.strip() or "ubuntu"
        if not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", host) or not pem:
            messagebox.showerror(APP, "Give the server's address and choose its key file.")
            return
        if shutil.which("ssh") is None:
            messagebox.showerror(APP, "This computer has no SSH: on Windows, Settings > Apps > Optional features > "
                                 "OpenSSH Client.")  # fmt: skip
            return
        button.state(["disabled"])
        key_copy = base() / "server-key.pem"  # (SSH refuses a key others can read: a copy only you can)
        private_file(key_copy, Path(pem).read_text(encoding="utf-8").strip() + "\n")
        threading.Thread(target=self.run_setup, args=(host, user, key_copy, button), daemon=True).start()

    def tell(self, kind: str, text: str) -> None:
        self.events.put((kind, text))

    def run_setup(self, host: str, user: str, pem: Path, button: ttk.Button, new_admin: bool = False) -> None:
        self.server = (host, user, pem)
        try:
            self.events.put(("setup-done", set_up(host, user, pem, self.tell, new_admin)))
        except Exception as exc:
            self.events.put(("setup-failed", (str(exc), button)))

    def new_admin(self) -> None:
        self.setup_screen()
        self.setup_status.configure(text="Making a new admin key…")
        button = ttk.Button(self.frame)  # (nothing to re-enable on this run)
        threading.Thread(target=self.run_setup, args=(*self.server, button, True), daemon=True).start()

    def setup_done(self, found: dict[str, str]) -> None:
        self.clear()
        if "KEY" not in found:
            self.title("Server set up", "It already has an admin: sign in with that key, or make a new admin key "
                       "(for a lost one: revoke the old one afterwards on Settings > People).")  # fmt: skip
            row = ttk.Frame(self.frame)
            row.pack(anchor="w")
            ttk.Button(row, text="Sign in", command=lambda: self.sign_in_screen()).pack(side="left")
            ttk.Button(row, text="New admin key", command=self.new_admin).pack(side="left", padx=8)
            return
        self.title("Your admin key", "Shown once: save it in your password manager. Then add the code to your "
                   "authenticator app (Google Authenticator, Microsoft Authenticator, 1Password).")  # fmt: skip
        entry = ttk.Entry(self.frame)
        entry.insert(0, found["KEY"])
        entry.pack(fill="x")
        ttk.Button(self.frame, text="Copy key", command=lambda: self.copy(found["KEY"])).pack(anchor="w", pady=6)
        try:
            import segno

            link = f"otpauth://totp/Mirage:Admin?secret={found['CODE']}&issuer=Mirage&digits=6"
            png = io.BytesIO()
            segno.make(link, error="m").save(png, kind="png", scale=5, border=2)
            self.qr = tk.PhotoImage(data=base64.b64encode(png.getvalue()))
            tk.Label(self.frame, image=self.qr).pack(anchor="w", pady=6)
        except Exception:  # (no QR: the secret below works the same)
            pass
        ttk.Label(self.frame, text=f"Or type into the app: {found['CODE']}", style="Muted.TLabel").pack(anchor="w")
        ttk.Button(self.frame, text="Continue: sign in", command=lambda: self.sign_in_screen(found["KEY"])).pack(
            anchor="w", pady=12)  # fmt: skip

    def copy(self, text: str) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(text)

    # what the threads said -------------------------------------------------------------------------------------

    def detail(self, text: str) -> None:
        if hasattr(self, "details") and self.details.winfo_exists():
            self.details.insert("end", text + "\n")
            self.details.see("end")

    RUN_NEWS = ("say", "running", "stopped", "failed", "signed-out")  # each tagged with its run (keep_running)

    def pump(self) -> None:
        while True:
            try:
                kind, value = self.events.get_nowait()
            except queue.Empty:
                break
            if kind in self.RUN_NEWS:
                run, value = value
                if run != self.showing:
                    continue  # (a Mirage stopped by signing out: its screen is gone)
            try:
                self.show(kind, value)
            except Exception as exc:  # (one bad piece of news never stops the window taking the next)
                with contextlib.suppress(Exception):
                    self.detail(f"{kind}: {exc}")
        self.root.after(100, self.pump)

    def show(self, kind: str, value: Any) -> None:
        if kind == "signed-in":
            self.running_screen()
        elif kind == "sign-in-failed":
            self.sign_in_screen(*value)
        elif kind == "say":
            if hasattr(self, "status") and self.status.winfo_exists():
                self.status.configure(text=value + "…")
            self.detail(value)
        elif kind == "running":
            self.progress.stop()
            self.progress.configure(mode="determinate", value=100)
            self.status.configure(text=f"Mirage is running (version {value[:7]}). It updates itself.")
            self.open_button.state(["!disabled"])
            if not self.opened:
                self.opened = True
                self.open_browser()
        elif kind == "stopped":
            self.progress.stop()
            self.status.configure(text=f"Mirage stopped (code {value}). Its console: {base() / 'home/mirage.log'}")
            ttk.Button(self.frame, text="Start again", command=self.running_screen).pack(anchor="w")
        elif kind == "failed":
            self.progress.stop()
            self.status.configure(text=f"Couldn't start Mirage: {value}")
            ttk.Button(self.frame, text="Try again", command=self.running_screen).pack(anchor="w")
        elif kind == "signed-out":
            self.saved.set(session="")
            self.sign_in_screen(self.saved.get("key"), f"Sign in again: {value}")
        elif kind == "setup-step":
            self.setup_status.configure(text=value)
            self.detail(value)
        elif kind == "setup-login":
            self.login_button.configure(command=lambda url=value: webbrowser.open(url))
            self.login_button.pack(anchor="w", pady=6)
            webbrowser.open(value)
        elif kind == "setup-line":
            self.detail(value)
        elif kind == "setup-done":
            self.setup_done(value)
        elif kind == "setup-failed":
            why, button = value
            self.setup_status.configure(text=why, foreground="#c33")
            button.state(["!disabled"])

    def run(self) -> None:
        self.root.mainloop()


if __name__ == "__main__":
    App().run()
