"""Automatic updates from the public GitHub releases of the bridge.

A release is tagged vX.Y.Z and carries VF300Attendance.exe plus VF300Attendance.exe.sha256. The app downloads the
exe next to itself, checks its size and SHA-256 against the release, then hands over to a small .cmd script that
waits for the app to close, swaps the file (keeping the old one as .old.exe), and starts the new one in the tray.
Only the built Windows exe updates itself; settings, the sync queue and the staff cache stay in the same folder.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

REPO = "jcrorlanda-beep/vf300-bridge"
LATEST_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
EXE_NAME = "VF300Attendance.exe"
CHECK_EVERY_HOURS = 6
_ALLOWED_HOSTS = ("https://github.com/", "https://objects.githubusercontent.com/",
                  "https://release-assets.githubusercontent.com/")


class UpdateError(Exception):
    pass


@dataclass
class Release:
    version: str
    exe_url: str
    sha_url: str
    size: int
    notes: str = ""


def parse_version(text: str) -> tuple:
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", (text or "").strip())
    if not m:
        raise UpdateError(f"Not a version: {text!r}")
    return tuple(int(x) for x in m.groups())


def is_newer(latest: str, current: str) -> bool:
    return parse_version(latest) > parse_version(current)


def supported() -> bool:
    return sys.platform == "win32" and bool(getattr(sys, "frozen", False))


def _get(url: str, timeout: int = 30) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "VF300Attendance-updater",
                                               "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def latest_release(fetch: Callable[[str], bytes] = _get) -> Release:
    try:
        data = json.loads(fetch(LATEST_URL))
    except Exception as exc:
        raise UpdateError(f"Could not check for updates: {exc}") from None
    assets = {a.get("name"): a for a in data.get("assets") or []}
    exe, sha = assets.get(EXE_NAME), assets.get(EXE_NAME + ".sha256")
    if not exe or not sha:
        raise UpdateError("The latest release has no Windows exe.")
    for u in (exe.get("browser_download_url", ""), sha.get("browser_download_url", "")):
        if not u.startswith(_ALLOWED_HOSTS):
            raise UpdateError(f"Unexpected download address: {u}")
    return Release(version=str(data.get("tag_name", "")).lstrip("v"), exe_url=exe["browser_download_url"],
                   sha_url=sha["browser_download_url"], size=int(exe.get("size") or 0),
                   notes=str(data.get("body") or "")[:500])


def download_verified(release: Release, dest: Path, fetch: Callable[[str], bytes] = _get) -> Path:
    """Download the exe to dest and check it against the release's SHA-256 and size; a bad file is deleted."""
    expected = fetch(release.sha_url).decode("ascii", "replace").split()[0].strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise UpdateError("The release's checksum file is not valid.")
    body = fetch(release.exe_url)
    got = hashlib.sha256(body).hexdigest()
    if got != expected or (release.size and len(body) != release.size) or body[:2] != b"MZ":
        raise UpdateError("The downloaded update failed its checks and was not installed.")
    dest.write_bytes(body)
    return dest


def swap_script(exe: Path, new: Path, pid: int) -> str:
    """Runs in a hidden console. Uses full paths to the Windows tools, and ping rather than timeout for waiting:
    timeout stops at once when there is no keyboard input to read."""
    old = exe.with_name(exe.stem + ".old.exe")
    return "\r\n".join([
        "@echo off",
        "setlocal",
        'set "S=%SystemRoot%\\System32"',
        "set N=0",
        ":wait",
        f'"%S%\\tasklist.exe" /NH /FI "PID eq {pid}" | "%S%\\find.exe" "{pid}" >nul || goto closed',
        "set /a N+=1",
        f'if %N% geq 60 "%S%\\taskkill.exe" /F /PID {pid} >nul',
        "if %N% geq 65 goto end",
        '"%S%\\ping.exe" -n 2 127.0.0.1 >nul',
        "goto wait",
        ":closed",
        "set N=0",
        ":swap",
        f'if exist "{old}" del /f /q "{old}"',
        f'move /y "{exe}" "{old}" >nul && goto place',
        "set /a N+=1",
        "if %N% geq 15 goto start",
        '"%S%\\ping.exe" -n 2 127.0.0.1 >nul',
        "goto swap",
        ":place",
        f'move /y "{new}" "{exe}" >nul || move /y "{old}" "{exe}" >nul',
        ":start",
        f'start "" "{exe}" --minimized',
        ":end",
        'del "%~f0"',
    ]) + "\r\n"


def relaunch_env(env=None) -> dict:
    """The environment for the swap script. A one-file PyInstaller app passes its unpacked folder on in _PYI_*
    variables; without this the new exe would look for its files in the old one's folder, which is gone by then."""
    out = {k: v for k, v in (os.environ if env is None else env).items() if not k.upper().startswith(("_PYI_", "_MEI"))}
    out["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return out


def install_and_relaunch(release: Release, fetch: Callable[[str], bytes] = _get) -> None:
    """Download, verify and hand over to the swap script. The caller must then close the app."""
    if not supported():
        raise UpdateError("Automatic updates work only in the Windows app (VF300Attendance.exe).")
    exe = Path(sys.executable).resolve()
    new = exe.with_name(exe.stem + ".new.exe")
    download_verified(release, new, fetch)
    fd, script = tempfile.mkstemp(prefix="vf300-update-", suffix=".cmd")
    with os.fdopen(fd, "w", encoding="ascii", errors="replace") as fh:
        fh.write(swap_script(exe, new, os.getpid()))
    # CREATE_NO_WINDOW gives the script a hidden console; with DETACHED_PROCESS it had none and never finished.
    subprocess.Popen(["cmd.exe", "/c", script], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                     close_fds=True, env=relaunch_env(), cwd=str(exe.parent), stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def check(current: str, fetch: Callable[[str], bytes] = _get) -> Optional[Release]:
    """The newer release, or None when this is the latest."""
    rel = latest_release(fetch)
    return rel if is_newer(rel.version, current) else None
