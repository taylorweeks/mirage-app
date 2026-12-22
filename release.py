"""What build.yml needs beyond PyInstaller for the app to update itself (updates.py):

    python release.py key                                the signing key's public half
    python release.py stamp NUMBER COMMIT KEY            build.json, built into the app
    python release.py mac                                whether this run's Mac build is there: "built", or "none" when
                                                         GitHub had no Mac free (one that failed: ends with 1)
    python release.py publish TAG NUMBER COMMIT FILES... these files out, with the other system's as it is out now

The signing key is the repository's secret MIRAGE_UPDATE_KEY: any long random text. Without it, builds are stamped with
no key and update by the SHA-256 GitHub gives each file. Once one has been published with a key, nothing is published
without that very key: the apps out there would never update again.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from updates import BASE, DOWNLOADS, MANIFEST, ORDER, challenge, packed, signed, times

MAC_SECONDS = 300.0  # a Mac still not found this long after Windows is done: released without
TITLE = "Mirage Strategies"
NOTES = "Download Mirage-Strategies.exe (Windows) or Mirage-Strategies.dmg (Mac), open it and paste your key."


def _halves(secret: str) -> tuple[int, bytes, bytes]:
    """The key made from the secret's text: its scalar, its prefix, its public half (RFC 8032, 5.1.5)."""
    whole = hashlib.sha512(hashlib.sha256(secret.encode()).digest()).digest()
    scalar = int.from_bytes(whole[:32], "little") & ((1 << 254) - 8) | (1 << 254)
    return scalar, whole[32:], packed(times(scalar, BASE))


def public(secret: str) -> str:
    if secret and len(secret) < 40:
        sys.exit("MIRAGE_UPDATE_KEY is too short: 40 random characters or more")
    return _halves(secret)[2].hex() if secret else ""


def sign(secret: str, message: bytes) -> bytes:
    scalar, prefix, key = _halves(secret)
    r = challenge(prefix, message)
    point = packed(times(r, BASE))
    return point + ((r + challenge(point, key, message) * scalar) % ORDER).to_bytes(32, "little")


def entry(number: int, commit: str, file: Path) -> dict[str, Any]:
    raw = file.read_bytes()
    return {"number": number, "commit": commit, "size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}


def manifest(secret: str, files: dict[str, dict[str, Any]]) -> str:
    text = json.dumps({"files": files})
    return json.dumps({"manifest": text, "key": public(secret),
                       "signature": sign(secret, text.encode()).hex() if secret else ""}, indent=1)  # fmt: skip


def merged(secret: str, now: dict[str, Any] | None, new: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """The files of the next update.json: the new ones, and what's named now (`now`: the update.json that's out) of the
    others. Stops a release that the apps out there would never take."""
    if now is None:
        return new
    if key := now["key"]:
        if key != public(secret):
            sys.exit("What's out now is signed with another MIRAGE_UPDATE_KEY: its apps would never take this")
        if not signed(bytes.fromhex(key), now["manifest"].encode(), bytes.fromhex(now["signature"])):
            sys.exit("What's out now isn't signed by its own key")
    files = json.loads(now["manifest"])["files"]
    for name, file in new.items():
        if name in files and files[name]["number"] > file["number"]:
            sys.exit(f"The {name} out now is newer than this one")
    return files | new


def _gh(*args: str) -> str:
    done = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8")
    if done.returncode:
        print(done.stderr, file=sys.stderr)
        done.check_returncode()
    return done.stdout


def _releases() -> list[dict[str, Any]]:
    """The releases out, the newest first."""
    said = json.loads(_gh("api", f"repos/{os.environ['GH_REPO']}/releases?per_page=100"))
    return sorted((r for r in said if not r["draft"]), key=lambda r: r["published_at"], reverse=True)


def publish(secret: str, tag: str, number: int, commit: str, built: list[Path]) -> None:
    """A release of its own, out before the ones it replaces go: the download link never leads nowhere. One tagged
    "test-…" is a prerelease, which no app looks at."""
    test = tag.startswith("test-")
    out = _releases()
    kind = [r for r in out if r["prerelease"] == test]
    folder = Path("release")
    folder.mkdir()
    now, others = None, list[str]()
    if last := next(iter(kind or out), None):  # (a first test goes by what's really out)
        there = {a["name"] for a in last["assets"]}
        others = sorted(there & set(DOWNLOADS.values()) - {p.name for p in built})
        for name in [*others, *(there & {MANIFEST})]:
            _gh("release", "download", last["tag_name"], "--pattern", name, "--dir", str(folder))
        if MANIFEST in there:
            now = json.loads((folder / MANIFEST).read_text(encoding="utf-8"))
            if test and now["key"]:  # (a test is never signed)
                now["key"] = ""
    files = merged(secret, now, {p.name: entry(number, commit, p) for p in built})
    for name in others:
        named = files.get(name)  # (one from before the app updated itself isn't)
        if named and entry(0, "", folder / name)["sha256"] != named["sha256"]:
            sys.exit(f"The {name} out now isn't the one its {MANIFEST} names")
        said = f"build {named['number']}" if named else "not named: it never updated itself"
        print(f"{name}: as it's out now ({said})")
    (folder / MANIFEST).write_text(manifest(secret, files), encoding="utf-8")
    _gh("release", "create", tag, *map(str, built), *(str(folder / n) for n in [*others, MANIFEST]), "--title", TITLE,
        "--target", commit, "--notes", NOTES, "--prerelease" if test else "--latest")  # fmt: skip
    print(f"{tag} is out, with {', '.join(p.name for p in built)} of build {number}")
    for old in kind:
        _gh("release", "delete", old["tag_name"], "--yes", "--cleanup-tag")


def mac() -> str:
    """Waits for this run's Mac build, if it has a machine or gets one within MAC_SECONDS."""
    run = f"repos/{os.environ['GH_REPO']}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
    url = f"{run}/attempts/{os.environ['GITHUB_RUN_ATTEMPT']}/jobs?per_page=100"
    until = time.monotonic() + MAC_SECONDS
    while True:
        job = next(j for j in json.loads(_gh("api", url))["jobs"] if j["name"] == "mac")
        began = bool(job.get("runner_name") or job.get("steps"))  # (a machine took it)
        if job["status"] == "completed" and job["conclusion"] == "success":
            return "built"
        if job["status"] == "completed" and began:
            sys.exit(f"The Mac build didn't pass ({job['conclusion']}): nothing is published")
        if not began and (job["status"] == "completed" or time.monotonic() > until):
            return "none"
        time.sleep(15)


def main() -> None:
    secret = os.environ.get("MIRAGE_UPDATE_KEY", "").strip()
    match sys.argv[1:]:
        case ["key"]:
            print(public(secret))
        case ["stamp", number, commit, key]:
            Path("build.json").write_text(json.dumps({"number": int(number), "commit": commit, "key": key}))
        case ["mac"]:
            print(mac())
        case ["publish", tag, number, commit, *files] if files:
            publish(secret, tag, int(number), commit, [Path(f) for f in files])
        case _:
            sys.exit(__doc__)


if __name__ == "__main__":
    main()
