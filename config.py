"""Persistent settings for the VF300 Attendance app (stored in ``config.json``)."""
from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from urllib.parse import urlparse

CONFIG_FILENAME = "config.json"
SYNC_DB_FILENAME = "sync_state.db"
NCCC_REPORTS_WEBHOOK_URL = "https://reports.northeastcarcare.com/api/timesheets/vf300/webhook"


@dataclass
class AppSettings:
    ip: str = "192.168.1.201"
    port: int = 4370
    password: int = 0          # Comm Key
    force_udp: bool = False
    timeout: int = 10          # seconds
    ommit_ping: bool = True    # skip ICMP ping pre-check (often blocked on LANs)
    lock_keypad: bool = False  # lock the terminal while downloading (off: staff can still clock in; a punch made mid-read is picked up next time)
    users_refresh_hours: int = 24  # re-read the staff list at most this often (sooner when the terminal's user count changes)
    appearance: str = "Dark"   # Dark / Light / System
    mock_mode: bool = False    # use simulated device (no hardware needed)

    # Cloud / NCCC Reports sync settings
    webhook_url: str = NCCC_REPORTS_WEBHOOK_URL
    api_token: str = ""        # Sent as Authorization: Bearer <api_token>
    device_label: str = "RET2" # RET1 (Office), RET2 (Mechanics), or OJT:<SCHOOL>
    auto_sync_enabled: bool = False
    sync_interval_minutes: int = 15
    sync_offset_minutes: int = 5   # runs on the clock: every 15 at offset 5 -> :05 :20 :35 :50 (keeps clear of other readers at :40)
    close_to_tray: bool = True
    auto_update: bool = True
    admin_pin_hash: str = ""       # set from the window; empty until an admin creates a PIN       # install new versions from the public GitHub releases by itself, when idle     # closing the window keeps the app (and Auto-Sync) running in the tray
    pin_shared_hash: str = ""      # the admin_pin_hash whose PIN the site already has
    batch_size: int = 200
    history_days: int = 30          # send only punches from the last N days (older ones are already on the site); 0 = all
    batch_pause_seconds: float = 1.0  # rest between batches so the site's disk keeps up

    def validate(self) -> "AppSettings":
        """Return a normalised copy or raise ValueError with a readable message."""
        ip = str(self.ip).strip()
        parts = ip.split(".")
        if len(parts) != 4 or not all(p.isdigit() and 0 <= int(p) <= 255 for p in parts):
            raise ValueError(f"Invalid IP address: '{ip}'")
        try:
            port = int(self.port)
        except (TypeError, ValueError):
            raise ValueError(f"Port must be a number, got '{self.port}'") from None
        if not 1 <= port <= 65535:
            raise ValueError("Port must be between 1 and 65535")
        try:
            password = int(self.password)
        except (TypeError, ValueError):
            raise ValueError("Comm Key must be a number (0 if none)") from None
        if password < 0:
            raise ValueError("Comm Key cannot be negative")
        try:
            timeout = int(self.timeout)
        except (TypeError, ValueError):
            raise ValueError("Timeout must be a whole number of seconds") from None
        if not 1 <= timeout <= 300:
            raise ValueError("Timeout must be between 1 and 300 seconds")
        appearance = self.appearance if self.appearance in ("Dark", "Light", "System") else "Dark"

        webhook_url = str(self.webhook_url or "").strip()
        if webhook_url:
            parsed = urlparse(webhook_url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise ValueError("Webhook URL must start with https:// or http://")

        api_token = str(self.api_token or "").strip()
        if any(ch in api_token for ch in ("\r", "\n")):
            raise ValueError("API token cannot contain newline characters")

        device_label = str(self.device_label or "").strip() or "RET2"

        try:
            sync_interval = int(self.sync_interval_minutes)
        except (TypeError, ValueError):
            raise ValueError("Sync interval must be a whole number of minutes") from None
        if not 1 <= sync_interval <= 1440:
            raise ValueError("Sync interval must be between 1 and 1440 minutes")

        try:
            sync_offset = int(self.sync_offset_minutes)
        except (TypeError, ValueError):
            raise ValueError("Sync offset must be a whole number of minutes") from None
        if not 0 <= sync_offset <= 59:
            raise ValueError("Sync offset must be between 0 and 59 minutes")

        try:
            users_refresh_hours = int(self.users_refresh_hours)
        except (TypeError, ValueError):
            raise ValueError("Staff list refresh must be a whole number of hours") from None
        if not 0 <= users_refresh_hours <= 168:
            raise ValueError("Staff list refresh must be between 0 and 168 hours")

        try:
            batch_size = int(self.batch_size)
        except (TypeError, ValueError):
            raise ValueError("Batch size must be a whole number") from None
        try:
            history_days = int(self.history_days)
        except (TypeError, ValueError):
            raise ValueError("History days must be a whole number") from None
        if not 0 <= history_days <= 3650:
            raise ValueError("History days must be between 0 (all) and 3650")
        try:
            batch_pause = float(self.batch_pause_seconds)
        except (TypeError, ValueError):
            raise ValueError("Batch pause must be a number of seconds") from None
        if not 0 <= batch_pause <= 30:
            raise ValueError("Batch pause must be between 0 and 30 seconds")

        if not 1 <= batch_size <= 2000:
            raise ValueError("Batch size must be between 1 and 2000")

        auto_sync = bool(self.auto_sync_enabled)
        if auto_sync and not webhook_url:
            raise ValueError("Enter a Webhook URL before enabling Auto-Sync")

        return AppSettings(
            ip=ip,
            port=port,
            password=password,
            force_udp=bool(self.force_udp),
            timeout=timeout,
            ommit_ping=bool(self.ommit_ping),
            lock_keypad=bool(self.lock_keypad),
            users_refresh_hours=users_refresh_hours,
            appearance=appearance,
            mock_mode=bool(self.mock_mode),
            webhook_url=webhook_url,
            api_token=api_token,
            device_label=device_label,
            auto_sync_enabled=auto_sync,
            sync_interval_minutes=sync_interval,
            sync_offset_minutes=sync_offset,
            close_to_tray=bool(self.close_to_tray),
            auto_update=bool(self.auto_update),
            admin_pin_hash=str(self.admin_pin_hash or ""),
            pin_shared_hash=str(self.pin_shared_hash or ""),
            batch_size=batch_size,
            history_days=history_days,
            batch_pause_seconds=batch_pause,
        )


def _app_dir() -> Path:
    if getattr(sys, "frozen", False):  # PyInstaller bundle
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def default_config_path() -> Path:
    """config.json next to the app; falls back to the user's home if not writable."""
    app_dir = _app_dir()
    if os.access(app_dir, os.W_OK):
        return app_dir / CONFIG_FILENAME
    return Path.home() / ".vf300_attendance" / CONFIG_FILENAME


USERS_CACHE_FILENAME = "users_cache.json"


def default_users_cache_path(config_path: Path | None = None) -> Path:
    """Staff list cache (clock ID -> name) stored alongside ``config.json``."""
    base = Path(config_path).resolve().parent if config_path else default_config_path().parent
    return base / USERS_CACHE_FILENAME


def default_sync_db_path(config_path: Path | None = None) -> Path:
    """SQLite database stored alongside ``config.json`` to track synced punches."""
    base = Path(config_path).resolve().parent if config_path else default_config_path().parent
    return base / SYNC_DB_FILENAME


def load_settings(path: Path | None = None) -> AppSettings:
    path = Path(path) if path else default_config_path()
    if not path.exists():
        return AppSettings()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        known = {f.name for f in fields(AppSettings)}
        return AppSettings(**{k: v for k, v in data.items() if k in known}).validate()
    except (OSError, ValueError, TypeError):
        # Corrupt / invalid file -> fall back to defaults rather than crash.
        return AppSettings()


def save_settings(settings: AppSettings, path: Path | None = None) -> Path:
    path = Path(path) if path else default_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(settings.validate()), indent=2), encoding="utf-8")
    return path
