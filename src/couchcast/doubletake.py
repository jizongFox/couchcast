"""Locate or install the doubletake AirPlay sender."""

import hashlib
import io
import os
import platform
import shutil
import tarfile
import urllib.request
from pathlib import Path

from couchcast import CouchcastError

VERSION = "v0.7.0"
# SHA-256 of the release archives, so a changed download is never executed.
ARCHIVES = {
    "x86_64": ("linux-x86_64", "c637d16828455a211469114de3aebc0c32d0740038f765348f8123102d4d49bc"),
    "aarch64": ("linux-arm64", "01a479c60fec95a38327b4e6169f50400f90ce4360c2f78c1ed4da519033bce9"),
}


def installed_path() -> Path:
    data = Path(os.environ.get("XDG_DATA_HOME") or "~/.local/share").expanduser()
    return data / "couchcast" / "doubletake"


def find() -> str:
    candidates = (os.environ.get("COUCHCAST_DOUBLETAKE"), installed_path(), shutil.which("doubletake"))
    for candidate in candidates:
        if candidate and os.access(candidate, os.X_OK):
            return str(candidate)
    raise CouchcastError("doubletake is not installed. Run: couchcast setup")


def install() -> Path:
    try:
        asset, digest = ARCHIVES[platform.machine()]
    except KeyError:
        raise CouchcastError(f"no doubletake release for {platform.machine()}") from None
    url = (
        f"https://github.com/omarroth/doubletake/releases/download/{VERSION}/"
        f"doubletake-{VERSION}-{asset}.tar.gz"
    )
    with urllib.request.urlopen(url, timeout=120) as response:
        data = response.read()
    if hashlib.sha256(data).hexdigest() != digest:
        raise CouchcastError(f"checksum mismatch for {url}")
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        binary = archive.extractfile("usr/bin/doubletake").read()
    path = installed_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_suffix(".new")
    staged.write_bytes(binary)
    staged.chmod(0o755)
    staged.replace(path)
    return path
