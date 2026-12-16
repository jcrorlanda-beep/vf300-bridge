"""LAN-to-Cloud sync engine: SQLite deduplication queue + HTTPS JSON batch push."""
from __future__ import annotations

import hashlib
import json
import socket
import sqlite3
import ssl
import urllib.error
import time
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable, Optional

from config import AppSettings, default_sync_db_path
from zk_client import AttendanceRecord, DeviceError, DeviceInfo, FetchResult, make_client

ProgressCallback = Optional[Callable[[str], None]]
HttpPostFn = Callable[[str, dict, str, int], tuple[int, str]]


class SyncError(Exception):
    """Base error for cloud sync operations."""


class WebhookError(SyncError):
    """Raised when the remote webapp rejects or cannot receive a webhook POST."""


@dataclass
class SyncStats:
    total_tracked: int = 0
    synced_count: int = 0
    pending_count: int = 0
    last_sync_at: str = "Never"
    last_status: str = "idle"
    last_message: str = "No sync run yet."

    def summary_lines(self, settings: Optional[AppSettings] = None) -> str:
        lines = []
        if settings is not None:
            if settings.auto_sync_enabled and settings.webhook_url:
                lines.append(f"Auto-Sync: ON (every {settings.sync_interval_minutes} min)")
            else:
                lines.append("Auto-Sync: OFF")
        lines.extend([
            f"Pending Queue: {self.pending_count:,} punches",
            f"Total Synced:  {self.synced_count:,} (of {self.total_tracked:,})",
            f"Last Sync:     {self.last_sync_at}",
            f"Last Result:   {self.last_message}",
        ])
        return "\n".join(lines)


@dataclass
class SyncRunResult:
    fetched_from_device: int
    newly_queued: int
    pushed: int
    batches_sent: int
    pending_remaining: int
    fetch_result: Optional[FetchResult] = None


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _local_now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def compute_record_id(device_key: str, r: AttendanceRecord) -> str:
    """Deterministic 24-char SHA-256 hex ID for idempotent webapp ingestion."""
    ts = r.timestamp.strftime("%Y-%m-%dT%H:%M:%S")
    raw = f"{device_key.strip()}|{r.user_id.strip()}|{ts}|{int(r.punch)}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


# --------------------------------------------------------------------------- #
# SQLite persistent queue & deduplication store
# --------------------------------------------------------------------------- #
class SyncStore:
    """Tracks every punch seen from the VF300 so only new records are pushed."""

    def __init__(self, db_path: Optional[Path] = None):
        self.db_path = Path(db_path) if db_path else default_sync_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sync_records (
                    record_id     TEXT PRIMARY KEY,
                    device_serial TEXT NOT NULL,
                    device_ip     TEXT NOT NULL,
                    user_id       TEXT NOT NULL,
                    employee_name TEXT NOT NULL,
                    timestamp     TEXT NOT NULL,
                    date          TEXT NOT NULL,
                    time          TEXT NOT NULL,
                    punch_code    INTEGER NOT NULL,
                    punch_type    TEXT NOT NULL,
                    status_code   INTEGER NOT NULL,
                    synced        INTEGER NOT NULL DEFAULT 0,
                    synced_at     TEXT,
                    first_seen_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_sync_pending
                    ON sync_records(synced, timestamp, user_id);

                CREATE TABLE IF NOT EXISTS sync_meta (
                    key   TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )

    def _set_meta(self, conn: sqlite3.Connection, items: dict[str, str]) -> None:
        conn.executemany(
            "INSERT INTO sync_meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            list(items.items()),
        )

    def _get_meta(self, conn: sqlite3.Connection) -> dict[str, str]:
        rows = conn.execute("SELECT key, value FROM sync_meta").fetchall()
        return {r["key"]: r["value"] for r in rows}

    def stage_records(self, records: Iterable[AttendanceRecord],
                      info: Optional[DeviceInfo], device_ip: str) -> int:
        """Insert newly discovered punches as pending (synced=0). Returns new count."""
        serial = info.serial if (info and info.serial not in ("", "N/A")) else ""
        device_key = serial or device_ip
        now = _utc_now_iso()
        added = 0
        with self._connect() as conn:
            for r in records:
                rid = compute_record_id(device_key, r)
                ts_iso = r.timestamp.strftime("%Y-%m-%dT%H:%M:%S")
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO sync_records (
                        record_id, device_serial, device_ip, user_id, employee_name,
                        timestamp, date, time, punch_code, punch_type, status_code,
                        synced, synced_at, first_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, ?)
                    """,
                    (rid, serial or "N/A", device_ip, r.user_id, r.name,
                     ts_iso, r.date_str, r.time_str, int(r.punch), r.punch_type,
                     int(r.status), now),
                )
                if cur.rowcount == 1:
                    added += 1
                elif not r.name.startswith("Unknown ("):
                    # Keep unsynced record name fresh if user name was updated on device
                    conn.execute(
                        "UPDATE sync_records SET employee_name = ? "
                        "WHERE record_id = ? AND synced = 0",
                        (r.name, rid),
                    )
            if info is not None:
                self._set_meta(conn, {
                    "device_serial": info.serial,
                    "device_name": info.device_name,
                    "device_firmware": info.firmware,
                    "device_ip": device_ip,
                })
        return added

    def get_cached_device_info(self, fallback_ip: str = "") -> DeviceInfo:
        with self._connect() as conn:
            m = self._get_meta(conn)
        return DeviceInfo(
            firmware=m.get("device_firmware", "N/A"),
            serial=m.get("device_serial", "N/A"),
            device_name=m.get("device_name", fallback_ip or "N/A"),
        )

    def get_pending(self, limit: Optional[int] = None) -> list[dict]:
        sql = (
            "SELECT record_id, user_id, employee_name, timestamp, date, time, "
            "punch_code, punch_type, status_code "
            "FROM sync_records WHERE synced = 0 "
            "ORDER BY timestamp ASC, user_id ASC"
        )
        params: tuple = ()
        if limit is not None:
            sql += " LIMIT ?"
            params = (int(limit),)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def skip_older_than(self, cutoff_day: str) -> int:
        """Mark queued punches dated before cutoff_day (YYYY-MM-DD) as done without sending them: the site already has the
        terminal's old history from the timesheet files. Reset Queue brings them back."""
        with self._connect() as conn:
            cur = conn.execute("UPDATE sync_records SET synced = 2, synced_at = NULL WHERE synced = 0 AND date < ?",
                               [cutoff_day])  # 2 = skipped as old: not pending, not counted as sent
            return cur.rowcount or 0

    def mark_synced(self, record_ids: list[str], synced_at: Optional[str] = None) -> int:
        if not record_ids:
            return 0
        ts = synced_at or _utc_now_iso()
        updated = 0
        with self._connect() as conn:
            for i in range(0, len(record_ids), 500):
                chunk = record_ids[i:i + 500]
                placeholders = ",".join("?" for _ in chunk)
                cur = conn.execute(
                    f"UPDATE sync_records SET synced = 1, synced_at = ? "
                    f"WHERE record_id IN ({placeholders})",
                    [ts, *chunk],
                )
                updated += cur.rowcount
        return updated

    def record_outcome(self, success: bool, message: str) -> None:
        items = {
            "last_status": "ok" if success else "error",
            "last_message": message,
            "last_attempt_at": _local_now_str(),
        }
        if success:
            items["last_sync_at"] = _local_now_str()
        with self._connect() as conn:
            self._set_meta(conn, items)

    def get_stats(self) -> SyncStats:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS total, "
                "COALESCE(SUM(CASE WHEN synced = 1 THEN 1 ELSE 0 END), 0) AS synced_cnt, "
                "COALESCE(SUM(CASE WHEN synced = 0 THEN 1 ELSE 0 END), 0) AS pending_cnt "
                "FROM sync_records"
            ).fetchone()
            meta = self._get_meta(conn)
        return SyncStats(
            total_tracked=int(row["total"]),
            synced_count=int(row["synced_cnt"]),
            pending_count=int(row["pending_cnt"]),
            last_sync_at=meta.get("last_sync_at", "Never"),
            last_status=meta.get("last_status", "idle"),
            last_message=meta.get("last_message", "No sync run yet."),
        )

    def reset_all_to_pending(self) -> int:
        """Mark every stored record as unsynced so the next sync re-pushes all."""
        with self._connect() as conn:
            cur = conn.execute("UPDATE sync_records SET synced = 0, synced_at = NULL")
            self._set_meta(conn, {
                "last_status": "idle",
                "last_message": f"Queue reset ({cur.rowcount} punches queued for re-push).",
            })
            return cur.rowcount


# --------------------------------------------------------------------------- #
# HTTPS JSON payload & POST client
# --------------------------------------------------------------------------- #
def build_payload(event: str, settings: AppSettings, info: Optional[DeviceInfo],
                  records_batch: list[dict], batch_index: int = 1,
                  total_batches: int = 1) -> dict:
    return {
        "event": event,
        "sent_at": _utc_now_iso(),
        "device": {
            "label": settings.device_label,
            "ip": settings.ip,
            "port": settings.port,
            "serial": info.serial if info else "N/A",
            "name": info.device_name if info else "N/A",
            "firmware": info.firmware if info else "N/A",
        },
        "batch": {
            "index": batch_index,
            "total_batches": total_batches,
            "count": len(records_batch),
        },
        "records": records_batch,
    }


def post_json(url: str, payload: dict, api_token: str = "",
              timeout: int = 15) -> tuple[int, str]:
    """POST JSON with Bearer auth; returns (status_code, response_body) or raises WebhookError."""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/json",
        "User-Agent": "VF300-SyncBridge/1.1",
    }
    if api_token:
        headers["Authorization"] = f"Bearer {api_token}"

    recs = payload.get("records") or []
    if recs:
        idem_seed = f"{payload.get('event')}|{recs[0]['record_id']}|{recs[-1]['record_id']}|{len(recs)}"
        headers["X-Idempotency-Key"] = hashlib.sha256(idem_seed.encode("utf-8")).hexdigest()[:32]

    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=max(timeout, 5)) as resp:
            status = getattr(resp, "status", None) or resp.getcode()
            resp_text = resp.read(4096).decode("utf-8", errors="replace")
            if 200 <= status < 300:
                return status, resp_text
            raise WebhookError(f"Webapp returned unexpected HTTP {status}")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            snippet = exc.read(300).decode("utf-8", errors="replace").strip()
            if snippet:
                detail = f" ({snippet[:140]})"
        except Exception:
            pass
        if exc.code in (401, 403):
            raise WebhookError(
                f"Webhook authentication failed (HTTP {exc.code}). Check your Bearer API token.{detail}"
            ) from exc
        if exc.code == 404:
            raise WebhookError(
                f"Webhook endpoint not found (HTTP 404): {url}. Verify the route on your webapp."
            ) from exc
        raise WebhookError(f"Webapp returned HTTP {exc.code} {exc.reason}{detail}") from exc
    except ssl.SSLError as exc:
        raise WebhookError(f"TLS/SSL certificate error connecting to {url}: {exc}") from exc
    except (socket.timeout, TimeoutError) as exc:
        raise WebhookError(f"Webhook timed out waiting for {url}") from exc
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        raise WebhookError(f"Cannot reach webapp at {url}: {reason}") from exc
    except OSError as exc:
        raise WebhookError(f"Network error pushing to {url}: {exc}") from exc


# --------------------------------------------------------------------------- #
# Cloud sync orchestrator
# --------------------------------------------------------------------------- #
class CloudSyncEngine:
    """Pulls logs from VF300 over LAN, deduplicates in SQLite, and pushes new batches."""

    def __init__(self, settings: AppSettings, store: Optional[SyncStore] = None,
                 client_factory: Callable = make_client,
                 http_post: HttpPostFn = post_json,
                 sleep: Callable[[float], None] = time.sleep,
                 today: Callable[[], date] = date.today):
        self.sleep = sleep
        self.today = today
        self.settings = settings.validate()
        if not self.settings.webhook_url:
            raise SyncError("Webhook URL is empty. Enter your online webapp endpoint URL first.")
        self.store = store or SyncStore()
        self.client_factory = client_factory
        self.http_post = http_post

    def test_webhook(self, progress: ProgressCallback = None) -> str:
        say = progress or (lambda _m: None)
        say(f"Sending test ping to {self.settings.webhook_url}...")
        info = self.store.get_cached_device_info(self.settings.ip)
        payload = build_payload("webhook.test", self.settings, info, [])
        status, _ = self.http_post(
            self.settings.webhook_url,
            payload,
            self.settings.api_token,
            max(self.settings.timeout, 10),
        )
        msg = f"Webhook OK (HTTP {status}) -> {self.settings.webhook_url}"
        say(msg)
        return msg

    def sync_once(self, progress: ProgressCallback = None) -> SyncRunResult:
        say = progress or (lambda _m: None)
        fetch_result: Optional[FetchResult] = None
        device_error: Optional[DeviceError] = None
        fetched_count = 0
        newly_queued = 0

        # 1. Pull latest logs from VF300 over LAN & stage into local SQLite queue
        client = self.client_factory(self.settings)
        try:
            fetch_result = client.fetch_records(say)
            fetched_count = len(fetch_result.records)
            newly_queued = self.store.stage_records(
                fetch_result.records, fetch_result.info, self.settings.ip
            )
            say(f"Staged {newly_queued} new punch(es) ({fetched_count} total on device).")
        except DeviceError as exc:
            device_error = exc
            pending_check = self.store.get_pending(limit=1)
            if not pending_check:
                self.store.record_outcome(False, f"Device error: {exc}")
                raise
            say(f"VF300 unreachable ({exc}); flushing previously queued punches...")

        # 2. Push pending batches from SQLite to the online webapp: only the last history_days (the terminal always sends its
        #    whole log; older punches are already on the site)
        if self.settings.history_days:
            cutoff = (self.today() - timedelta(days=self.settings.history_days)).isoformat()
            skipped = self.store.skip_older_than(cutoff)
            if skipped:
                say(f"Skipped {skipped:,} punch(es) older than {cutoff} (already on the site).")
        pending = self.store.get_pending()
        if not pending:
            msg = f"Up to date — 0 new punches ({fetched_count:,} on device)."
            self.store.record_outcome(True, msg)
            say(msg)
            return SyncRunResult(
                fetched_from_device=fetched_count,
                newly_queued=newly_queued,
                pushed=0,
                batches_sent=0,
                pending_remaining=0,
                fetch_result=fetch_result,
            )

        info = fetch_result.info if fetch_result else self.store.get_cached_device_info(self.settings.ip)
        bsize = self.settings.batch_size
        batches = [pending[i:i + bsize] for i in range(0, len(pending), bsize)]
        pushed = 0
        batches_sent = 0

        try:
            for idx, batch in enumerate(batches, start=1):
                if idx > 1 and self.settings.batch_pause_seconds:
                    self.sleep(self.settings.batch_pause_seconds)
                say(f"Pushing batch {idx}/{len(batches)} ({len(batch)} punches) to webapp...")
                payload = build_payload(
                    "attendance.batch", self.settings, info, batch, idx, len(batches)
                )
                self.http_post(
                    self.settings.webhook_url,
                    payload,
                    self.settings.api_token,
                    max(self.settings.timeout, 15),
                )
                self.store.mark_synced([r["record_id"] for r in batch])
                pushed += len(batch)
                batches_sent += 1
        except WebhookError as exc:
            remaining = len(pending) - pushed
            err_msg = f"{exc} ({remaining:,} punch(es) safely queued locally for retry)"
            self.store.record_outcome(False, err_msg)
            raise WebhookError(err_msg) from exc

        if device_error is not None:
            msg = f"Flushed {pushed} queued punch(es), but VF300 pull failed: {device_error}"
            self.store.record_outcome(False, msg)
            raise DeviceError(msg) from device_error

        msg = f"Pushed {pushed:,} new punch(es) in {batches_sent} batch(es)."
        self.store.record_outcome(True, msg)
        say(msg)
        return SyncRunResult(
            fetched_from_device=fetched_count,
            newly_queued=newly_queued,
            pushed=pushed,
            batches_sent=batches_sent,
            pending_remaining=0,
            fetch_result=fetch_result,
        )
