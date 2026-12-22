"""What build.yml needs beyond PyInstaller for the app to update itself (updates.py):

    python release.py key                                the signing key's public half
    python release.py stamp NUMBER COMMIT KEY            build.json, built into the app
    python release.py manifest NUMBER COMMIT FILES...    update.json, published beside the files

The signing key is the repository's secret MIRAGE_UPDATE_KEY: any long random text. Without it, builds are stamped with
no key and update by the SHA-256 GitHub gives each file. Once one has been published with a key, `manifest` refuses to
publish without that very key (published.json: the update.json out now): the apps out there would never update again.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

from updates import BASE, MANIFEST, ORDER, challenge, packed, times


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


def manifest(secret: str, number: int, commit: str, files: list[Path]) -> str:
    said = {p.name: {"size": p.stat().st_size, "sha256": hashlib.sha256(p.read_bytes()).hexdigest()} for p in files}
    text = json.dumps({"number": number, "commit": commit, "files": said})
    return json.dumps({"manifest": text, "key": public(secret),
                       "signature": sign(secret, text.encode()).hex() if secret else ""}, indent=1)  # fmt: skip


def check(secret: str, number: int, out: Path) -> None:
    """Stops a release the apps out there would never take."""
    if not out.exists():
        return
    now = json.loads(out.read_text(encoding="utf-8"))
    if now["key"] and now["key"] != public(secret):
        sys.exit("The release out now is signed with another MIRAGE_UPDATE_KEY: its apps would never take this one")
    if json.loads(now["manifest"])["number"] > number:
        sys.exit("The release out now is newer than this one")


def main() -> None:
    secret = os.environ.get("MIRAGE_UPDATE_KEY", "").strip()
    match sys.argv[1:]:
        case ["key"]:
            print(public(secret))
        case ["stamp", number, commit, key]:
            Path("build.json").write_text(json.dumps({"number": int(number), "commit": commit, "key": key}))
        case ["manifest", number, commit, *files]:
            check(secret, int(number), Path("published.json"))
            Path(MANIFEST).write_text(manifest(secret, int(number), commit, [Path(f) for f in files]))
        case _:
            sys.exit(__doc__)


if __name__ == "__main__":
    main()
