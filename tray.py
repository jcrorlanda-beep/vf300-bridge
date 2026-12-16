"""System-tray icon and the "Start with Windows" entry.

The tray icon (pystray) runs on its own thread; its menu only puts messages on the app's queue, which the Tk
thread handles, so Tk is never touched from another thread. "Start with Windows" is one value under
HKEY_CURRENT_USER\\...\\Run (this user only, no administrator rights): the exe started with --minimized.
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from typing import Callable, Optional

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "VF300Attendance"


# --------------------------------------------------------------------------- start with Windows
def startup_supported() -> bool:
    """Only the built Windows exe can register itself (a script path would break when moved)."""
    return sys.platform == "win32" and bool(getattr(sys, "frozen", False))


def startup_command(exe: Optional[str] = None) -> str:
    return f'"{exe or sys.executable}" --minimized'


def is_startup_enabled() -> bool:
    if sys.platform != "win32":
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            value, _ = winreg.QueryValueEx(key, RUN_VALUE)
            return bool(value)
    except OSError:
        return False


def set_startup(enabled: bool) -> None:
    if not startup_supported():
        raise RuntimeError("Start with Windows is only available in the Windows app (VF300Attendance.exe).")
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
        if enabled:
            winreg.SetValueEx(key, RUN_VALUE, 0, winreg.REG_SZ, startup_command())
        else:
            try:
                winreg.DeleteValue(key, RUN_VALUE)
            except FileNotFoundError:
                pass


# --------------------------------------------------------------------------- clock-aligned schedule
def next_sync_delay_ms(now: datetime, interval_min: int, offset_min: int) -> int:
    """Milliseconds until the next run on the clock: minutes where (minute of day - offset) is a multiple of
    the interval, e.g. every 15 at offset 5 -> :05, :20, :35, :50 (never :40)."""
    interval = max(1, int(interval_min))
    offset = int(offset_min) % interval
    mins = now.hour * 60 + now.minute
    k = ((mins - offset) // interval + 1) * interval + offset
    target = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(minutes=k)
    return max(1000, int((target - now).total_seconds() * 1000))


# --------------------------------------------------------------------------- tray icon
def _icon_image():
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((2, 2, 62, 62), fill=(46, 139, 87, 255))
    d.line((18, 20, 32, 46, 46, 20), fill=(255, 255, 255, 255), width=7, joint="curve")
    return img


class Tray:
    def __init__(self, title: str, post: Callable[[str], None]):
        import pystray
        self._pystray = pystray
        self.post = post
        menu = pystray.Menu(
            pystray.MenuItem("Open", lambda *_: post("show"), default=True),
            pystray.MenuItem("Sync now", lambda *_: post("sync")),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit", lambda *_: post("quit")),
        )
        self.icon = pystray.Icon(RUN_VALUE, _icon_image(), title, menu)

    def start(self):
        self.icon.run_detached()

    def set_title(self, text: str):
        try:
            self.icon.title = text[:120]
        except Exception:
            pass

    def notify(self, text: str):
        try:
            self.icon.notify(text, "VF300 Attendance")
        except Exception:
            pass

    def stop(self):
        try:
            self.icon.stop()
        except Exception:
            pass


def default_tray_factory(title: str, post: Callable[[str], None]) -> Optional[Tray]:
    """A tray icon on Windows; None elsewhere or if pystray is missing (the window then just closes)."""
    if sys.platform != "win32":
        return None
    try:
        tray = Tray(title, post)
        tray.start()
        return tray
    except Exception:
        return None
