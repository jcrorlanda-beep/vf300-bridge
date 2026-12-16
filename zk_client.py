"""Read-only communication layer for the ZKTeco VF300 terminal (via ``pyzk``).

Safety guarantees
-----------------
* This module NEVER clears attendance logs, deletes users, or writes to the device.
  Device access goes through :class:`ReadOnlyConnection`, a whitelist proxy that
  refuses any method not explicitly listed in ``ALLOWED_DEVICE_METHODS``.
* Every session is wrapped in ``try...finally`` so ``enable_device()`` and
  ``disconnect()`` always run, even if an error occurs mid-transfer.
"""
from __future__ import annotations

import json
import random
import socket
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Iterable, Optional

from config import AppSettings

try:  # pyzk is optional for mock mode / tests
    from zk import ZK
    from zk.exception import ZKError, ZKErrorResponse, ZKNetworkError
except ImportError:  # pragma: no cover - handled at runtime
    ZK = None

    class ZKError(Exception):
        pass

    class ZKErrorResponse(ZKError):
        pass

    class ZKNetworkError(ZKError):
        pass


ProgressCallback = Optional[Callable[[str], None]]

# --------------------------------------------------------------------------- #
# Data models
# --------------------------------------------------------------------------- #
PUNCH_LABELS = {
    0: "Check-In",
    1: "Check-Out",
    2: "Break-Out",
    3: "Break-In",
    4: "Overtime-In",
    5: "Overtime-Out",
}


def punch_label(code) -> str:
    try:
        return PUNCH_LABELS.get(int(code), f"Unknown ({code})")
    except (TypeError, ValueError):
        return f"Unknown ({code})"


@dataclass(frozen=True)
class AttendanceRecord:
    user_id: str
    name: str
    timestamp: datetime
    punch: int        # 0..5 -> Check-In / Check-Out / ...
    status: int       # raw status / verification code reported by the device

    @property
    def date_str(self) -> str:
        return self.timestamp.strftime("%Y-%m-%d")

    @property
    def time_str(self) -> str:
        return self.timestamp.strftime("%H:%M:%S")

    @property
    def punch_type(self) -> str:
        return punch_label(self.punch)


@dataclass
class DeviceInfo:
    firmware: str = "N/A"
    serial: str = "N/A"
    platform: str = "N/A"
    device_name: str = "N/A"
    users: int = 0
    records: int = 0
    protocol: str = "TCP"

    def summary(self) -> str:
        return (f"Device: {self.device_name} | Firmware: {self.firmware} | "
                f"Serial: {self.serial} | Users: {self.users} | Logs: {self.records} "
                f"| Protocol: {self.protocol}")


@dataclass
class FetchResult:
    records: list
    user_count: int
    info: DeviceInfo


class DeviceError(Exception):
    """User-friendly error raised by this module."""


# --------------------------------------------------------------------------- #
# Read-only safety proxy
# --------------------------------------------------------------------------- #
ALLOWED_DEVICE_METHODS = frozenset({
    "connect", "disconnect", "enable_device", "disable_device",
    "get_firmware_version", "get_serialnumber", "get_platform", "get_device_name",
    "read_sizes", "get_users", "get_attendance",
})
# Read-only attributes populated by read_sizes() / connect()
ALLOWED_DEVICE_ATTRS = frozenset({"users", "records", "is_connect", "is_enabled", "tcp"})


class ReadOnlyConnection:
    """Wraps a pyzk ``ZK`` instance and only exposes whitelisted read operations."""

    def __init__(self, zk):
        object.__setattr__(self, "_zk", zk)

    def __getattr__(self, name):
        if name in ALLOWED_DEVICE_METHODS or name in ALLOWED_DEVICE_ATTRS:
            return getattr(self._zk, name)
        raise PermissionError(f"Blocked device operation '{name}': this app is read-only.")

    def __setattr__(self, name, value):
        raise PermissionError("ReadOnlyConnection is immutable.")


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def build_records(users: Iterable, attendances: Iterable) -> list[AttendanceRecord]:
    """Join raw pyzk attendance rows with users to produce named records."""
    names = {}
    for u in users or []:
        uid = str(getattr(u, "user_id", "")).strip()
        name = str(getattr(u, "name", "") or "").strip()
        if uid:
            names[uid] = name
    out = []
    for a in attendances or []:
        uid = str(getattr(a, "user_id", "")).strip()
        ts = getattr(a, "timestamp", None)
        if not isinstance(ts, datetime):
            continue
        out.append(AttendanceRecord(
            user_id=uid,
            name=names.get(uid) or f"Unknown ({uid})",
            timestamp=ts,
            punch=_to_int(getattr(a, "punch", 0)),
            status=_to_int(getattr(a, "status", 0)),
        ))
    out.sort(key=lambda r: (r.timestamp, r.user_id))
    return out


def _to_int(v, default=0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def friendly_error(exc: BaseException, settings: AppSettings) -> str:
    """Translate low-level errors into clear, actionable messages."""
    msg = str(exc)
    low = msg.lower()
    target = f"{settings.ip}:{settings.port}"
    if isinstance(exc, PermissionError):
        return msg
    if "unauth" in low:
        return "Authentication failed: wrong Comm Key / password. Check the key in the device's Comm settings."
    if isinstance(exc, (socket.timeout, TimeoutError)) or "timed out" in low or "timeout" in low:
        return (f"Connection timed out after {settings.timeout}s reaching {target}. Check the IP, "
                "that the device is powered on and on the same LAN, or try 'Force UDP'.")
    if isinstance(exc, ConnectionRefusedError) or "refused" in low:
        return f"Connection refused by {target}. Verify the port (default 4370) or try 'Force UDP'."
    if isinstance(exc, ZKNetworkError) or "can't reach" in low or "unreachable" in low:
        return f"Device unreachable at {settings.ip}. Check network cable / IP address."
    if isinstance(exc, OSError):
        return f"Network error talking to {target}: {msg or exc.__class__.__name__}"
    if "can't connect" in low or "invalid response" in low:
        return (f"Device at {target} rejected the connection. Try toggling 'Force UDP' "
                "(older VF300 firmware) or check the Comm Key.")
    return f"{exc.__class__.__name__}: {msg}" if msg else exc.__class__.__name__


def _safe_str(fn) -> str:
    try:
        v = fn()
        return str(v).strip() if v not in (None, "") else "N/A"
    except Exception:  # some firmwares don't support every info command
        return "N/A"


# --------------------------------------------------------------------------- #
# Real device client
# --------------------------------------------------------------------------- #
class VF300Client:
    """Strictly read-only client for the ZKTeco VF300."""

    def __init__(self, settings: AppSettings, users_cache: Path | None = None):
        self.settings = settings.validate()
        self.users_cache = Path(users_cache) if users_cache else None

    # -- staff list cache: the user list rarely changes, so it is not downloaded on every read ------- #
    def _cached_users(self, count: int):
        hours = self.settings.users_refresh_hours
        if not self.users_cache or hours <= 0 or not self.users_cache.exists():
            return None
        try:
            data = json.loads(self.users_cache.read_text(encoding="utf-8"))
            saved = datetime.fromisoformat(data["saved"])
            if data.get("count") != count or datetime.now() - saved > timedelta(hours=hours):
                return None
            return [_CachedUser(str(u[0]), str(u[1])) for u in data["users"]]
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            return None

    def _save_users(self, users, count: int):
        if not self.users_cache:
            return
        try:
            rows = [[str(getattr(u, "user_id", "")), str(getattr(u, "name", "") or "")] for u in users]
            self.users_cache.parent.mkdir(parents=True, exist_ok=True)
            self.users_cache.write_text(json.dumps({"saved": datetime.now().isoformat(timespec="seconds"),
                                                    "count": count, "users": rows}), encoding="utf-8")
        except OSError:
            pass

    # -- session management ------------------------------------------------- #
    def _new_zk(self):
        if ZK is None:
            raise DeviceError("The 'pyzk' package is not installed. Run: pip install pyzk")
        s = self.settings
        return ZK(s.ip, port=s.port, timeout=s.timeout, password=s.password,
                  force_udp=s.force_udp, ommit_ping=s.ommit_ping)

    def _session(self, work: Callable[[ReadOnlyConnection], object],
                 progress: ProgressCallback, lock_device: bool):
        say = progress or (lambda _m: None)
        s = self.settings
        conn = None
        disabled = False
        try:
            say(f"Connecting to {s.ip}:{s.port} ({'UDP' if s.force_udp else 'TCP'})...")
            conn = ReadOnlyConnection(self._new_zk().connect())
            say("Connected.")
            if lock_device:
                say("Locking keypad during transfer...")
                conn.disable_device()
                disabled = True
            return work(conn)
        except DeviceError:
            raise
        except Exception as exc:
            raise DeviceError(friendly_error(exc, s)) from exc
        finally:
            if conn is not None:
                # Always re-enable the terminal and disconnect, even after an error.
                try:
                    if disabled or not getattr(conn, "is_enabled", True):
                        conn.enable_device()
                except Exception:
                    pass
                try:
                    conn.disconnect()
                except Exception:
                    pass
                say("Disconnected.")

    @staticmethod
    def _read_info(conn, protocol: str) -> DeviceInfo:
        info = DeviceInfo(protocol=protocol)
        info.firmware = _safe_str(conn.get_firmware_version)
        info.serial = _safe_str(conn.get_serialnumber)
        info.platform = _safe_str(conn.get_platform)
        info.device_name = _safe_str(conn.get_device_name)
        try:
            conn.read_sizes()
            info.users = int(conn.users)
            info.records = int(conn.records)
        except Exception:
            pass
        return info

    # -- public API ------------------------------------------------------------ #
    def test_connection(self, progress: ProgressCallback = None) -> DeviceInfo:
        proto = "UDP" if self.settings.force_udp else "TCP"

        def work(conn):
            (progress or (lambda m: None))("Reading device information...")
            return self._read_info(conn, proto)

        return self._session(work, progress, lock_device=False)

    def fetch_records(self, progress: ProgressCallback = None) -> FetchResult:
        proto = "UDP" if self.settings.force_udp else "TCP"
        say = progress or (lambda m: None)

        def work(conn):
            info = self._read_info(conn, proto)
            users = self._cached_users(info.users)
            if users is None:
                say(f"Downloading user list ({info.users} users)...")
                users = conn.get_users() or []
                self._save_users(users, info.users)
            else:
                say(f"Using saved user list ({len(users)} users).")
            say(f"Downloading attendance logs ({info.records} records)...")
            atts = conn.get_attendance() or []
            say("Processing records...")
            return FetchResult(build_records(users, atts), len(users), info)

        return self._session(work, progress, lock_device=self.settings.lock_keypad)


# --------------------------------------------------------------------------- #
# Mock client (no hardware required)
# --------------------------------------------------------------------------- #
@dataclass
class _CachedUser:
    user_id: str
    name: str


@dataclass
class _MockUser:
    user_id: str
    name: str


@dataclass
class _MockAttendance:
    user_id: str
    timestamp: datetime
    status: int
    punch: int


MOCK_EMPLOYEES = [
    ("1", "Alice Johnson"), ("2", "Bob Smith"), ("3", "Carlos Reyes"),
    ("4", "Diana Prince"), ("5", "Ethan Hunt"), ("6", "Fatima Khan"),
    ("7", "George Lim"), ("8", "Hana Sato"),
]


def generate_mock_data(days: int = 14, end: datetime | None = None, seed: int = 300):
    """Deterministic fake users + attendance rows shaped like pyzk objects."""
    rng = random.Random(seed)
    end = (end or datetime.now()).replace(hour=0, minute=0, second=0, microsecond=0)
    users = [_MockUser(uid, name) for uid, name in MOCK_EMPLOYEES]
    atts = []
    for d in range(days, 0, -1):
        day = end - timedelta(days=d - 1)
        if day.weekday() == 6:  # Sundays off
            continue
        for u in users:
            if rng.random() < 0.1:  # absent
                continue
            t_in = day + timedelta(hours=8, minutes=rng.randint(-20, 25), seconds=rng.randint(0, 59))
            b_out = day + timedelta(hours=12, minutes=rng.randint(0, 10), seconds=rng.randint(0, 59))
            b_in = b_out + timedelta(minutes=rng.randint(45, 65))
            t_out = day + timedelta(hours=17, minutes=rng.randint(0, 30), seconds=rng.randint(0, 59))
            seq = [(t_in, 0), (b_out, 2), (b_in, 3), (t_out, 1)]
            if rng.random() < 0.2:
                ot_in = t_out + timedelta(minutes=rng.randint(10, 30))
                seq += [(ot_in, 4), (ot_in + timedelta(hours=rng.randint(1, 3)), 5)]
            for ts, punch in seq:
                atts.append(_MockAttendance(u.user_id, ts, rng.choice([1, 15]), punch))
    # one orphan record whose user was deleted from the device
    atts.append(_MockAttendance("99", end + timedelta(hours=9), 1, 0))
    return users, atts


class MockVF300Client:
    """Drop-in replacement for :class:`VF300Client` that simulates a device."""

    def __init__(self, settings: AppSettings | None = None, delay: float = 0.4,
                 fail_with: Exception | None = None):
        self.settings = (settings or AppSettings()).validate()
        self.delay = delay
        self.fail_with = fail_with
        self.users, self.atts = generate_mock_data()
        self.enabled_calls = 0
        self.disconnect_calls = 0

    def _step(self, progress, msg):
        if progress:
            progress(msg)
        if self.delay:
            time.sleep(self.delay)

    def _info(self) -> DeviceInfo:
        return DeviceInfo(firmware="Ver 6.60 Mock", serial="MOCK-VF300-0001", platform="ZMM100_TFT",
                          device_name="VF300 (Mock)", users=len(self.users), records=len(self.atts),
                          protocol="UDP" if self.settings.force_udp else "TCP")

    def _run(self, work, progress):
        try:
            self._step(progress, f"[MOCK] Connecting to {self.settings.ip}:{self.settings.port}...")
            if self.fail_with:
                raise self.fail_with
            return work()
        except DeviceError:
            raise
        except Exception as exc:
            raise DeviceError(friendly_error(exc, self.settings)) from exc
        finally:
            self.enabled_calls += 1
            self.disconnect_calls += 1
            if progress:
                progress("[MOCK] Disconnected.")

    def test_connection(self, progress: ProgressCallback = None) -> DeviceInfo:
        return self._run(lambda: (self._step(progress, "[MOCK] Reading device info..."), self._info())[1],
                         progress)

    def fetch_records(self, progress: ProgressCallback = None) -> FetchResult:
        def work():
            self._step(progress, "[MOCK] Downloading users...")
            self._step(progress, "[MOCK] Downloading attendance logs...")
            return FetchResult(build_records(self.users, self.atts), len(self.users), self._info())
        return self._run(work, progress)


def make_client(settings: AppSettings):
    if settings.mock_mode:
        return MockVF300Client(settings)
    from config import default_users_cache_path
    return VF300Client(settings, users_cache=default_users_cache_path())
