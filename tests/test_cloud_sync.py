import io
import json
import socket
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from functools import partial

import pytest

from cloud_sync import (CloudSyncEngine, SyncError, SyncStore, WebhookError,
                        compute_record_id, post_json)
from config import AppSettings, save_settings
from sync_agent import run_agent
from zk_client import (AttendanceRecord, DeviceError, DeviceInfo, FetchResult,
                       MockVF300Client)


class StubDeviceClient:
    """Controllable VF300 client for incremental sync and offline tests."""

    def __init__(self, records=None, fail_exc=None):
        self.records = list(records or [])
        self.fail_exc = fail_exc
        self.info = DeviceInfo(
            firmware="Ver 6.60", serial="VF300-SN01", platform="ZMM100",
            device_name="VF300", users=2, records=len(self.records), protocol="TCP",
        )

    def fetch_records(self, progress=None):
        if self.fail_exc:
            raise self.fail_exc
        return FetchResult(list(self.records), 2, self.info)


def sample_records():
    base = datetime(2026, 12, 15, 8, 0, 0)
    return [
        AttendanceRecord("1", "Alice Johnson", base, 0, 15),
        AttendanceRecord("2", "Bob Smith", base + timedelta(minutes=5), 0, 1),
        AttendanceRecord("1", "Alice Johnson", base + timedelta(hours=9), 1, 15),
    ]


def sync_settings(**kw):
    defaults = dict(
        ip="192.168.1.201",
        webhook_url="https://example.com/api/attendance",
        api_token="secret-token-123",
        device_label="HQ-Entrance",
        sync_interval_minutes=5,
        batch_size=2,
        mock_mode=True,
    )
    defaults.update(kw)
    return AppSettings(**defaults).validate()


def test_sync_settings_validation():
    with pytest.raises(ValueError, match="https://"):
        AppSettings(webhook_url="ftp://bad-url").validate()
    with pytest.raises(ValueError, match="Webhook URL before enabling Auto-Sync"):
        AppSettings(webhook_url="", auto_sync_enabled=True).validate()
    with pytest.raises(ValueError, match="Sync interval"):
        AppSettings(sync_interval_minutes=0).validate()
    with pytest.raises(ValueError, match="Batch size"):
        AppSettings(batch_size=5000).validate()


def test_incremental_sync_deduplication_and_batches(tmp_path):
    store = SyncStore(tmp_path / "sync.db")
    recs = sample_records()
    stub = StubDeviceClient(recs)
    sent_calls = []

    def fake_post(url, payload, token, timeout):
        sent_calls.append((url, payload, token))
        return 200, '{"ok":true}'

    engine = CloudSyncEngine(
        sync_settings(batch_size=2),
        store=store,
        client_factory=lambda _s: stub,
        http_post=fake_post,
    )

    # 1st sync: 3 records split into 2 batches (2 + 1)
    r1 = engine.sync_once()
    assert (r1.fetched_from_device, r1.newly_queued, r1.pushed, r1.batches_sent) == (3, 3, 3, 2)
    assert len(sent_calls) == 2
    url, first_payload, token = sent_calls[0]
    assert url == "https://example.com/api/attendance"
    assert token == "secret-token-123"
    assert first_payload["event"] == "attendance.batch"
    assert first_payload["device"]["label"] == "HQ-Entrance"
    assert first_payload["device"]["serial"] == "VF300-SN01"
    assert first_payload["batch"] == {"index": 1, "total_batches": 2, "count": 2}
    assert first_payload["records"][0]["punch_type"] == "Check-In"
    assert len(first_payload["records"][0]["record_id"]) == 24

    stats = store.get_stats()
    assert (stats.total_tracked, stats.synced_count, stats.pending_count) == (3, 3, 0)

    # 2nd sync with identical device logs: 0 HTTP requests sent
    sent_calls.clear()
    r2 = engine.sync_once()
    assert r2.pushed == 0 and r2.newly_queued == 0
    assert sent_calls == []

    # 3rd sync after 1 new punch arrives on VF300: only the 1 new punch is pushed
    new_punch = AttendanceRecord("2", "Bob Smith", datetime(2026, 12, 15, 17, 10, 0), 1, 1)
    stub.records.append(new_punch)
    r3 = engine.sync_once()
    assert (r3.fetched_from_device, r3.newly_queued, r3.pushed, r3.batches_sent) == (4, 1, 1, 1)
    assert len(sent_calls) == 1
    assert sent_calls[0][1]["records"][0]["record_id"] == compute_record_id("VF300-SN01", new_punch)


def test_partial_batch_failure_preserves_progress_and_retries(tmp_path):
    store = SyncStore(tmp_path / "sync.db")
    stub = StubDeviceClient(sample_records())
    call_count = 0

    def flaky_post(url, payload, token, timeout):
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            raise WebhookError("Webapp returned HTTP 503 Service Unavailable")
        return 200, "ok"

    engine = CloudSyncEngine(
        sync_settings(batch_size=2),
        store=store,
        client_factory=lambda _s: stub,
        http_post=flaky_post,
    )

    # Batch 1 (2 records) succeeds; Batch 2 (1 record) fails
    with pytest.raises(WebhookError, match="1 punch\\(es\\) safely queued"):
        engine.sync_once()

    stats = store.get_stats()
    assert (stats.synced_count, stats.pending_count, stats.last_status) == (2, 1, "error")

    # Next scheduled sync retries only the 1 remaining unsynced record
    res = engine.sync_once()
    assert res.pushed == 1
    assert store.get_stats().pending_count == 0


def test_device_offline_still_flushes_pending_queue(tmp_path):
    store = SyncStore(tmp_path / "sync.db")
    recs = sample_records()
    store.stage_records(recs, DeviceInfo(serial="VF300-SN01"), "192.168.1.201")
    assert store.get_stats().pending_count == 3

    offline_stub = StubDeviceClient(fail_exc=DeviceError("Connection timed out"))
    pushed_batches = []
    engine = CloudSyncEngine(
        sync_settings(batch_size=10),
        store=store,
        client_factory=lambda _s: offline_stub,
        http_post=lambda u, p, t, to: (pushed_batches.append(p), (200, "ok"))[1],
    )

    with pytest.raises(DeviceError, match="Flushed 3 queued punch"):
        engine.sync_once()
    assert len(pushed_batches) == 1
    assert store.get_stats().pending_count == 0


def test_reset_queue_and_test_webhook(tmp_path):
    store = SyncStore(tmp_path / "sync.db")
    stub = StubDeviceClient(sample_records())
    events = []
    engine = CloudSyncEngine(
        sync_settings(batch_size=10),
        store=store,
        client_factory=lambda _s: stub,
        http_post=lambda u, p, t, to: (events.append(p["event"]), (200, "ok"))[1],
    )
    assert "HTTP 200" in engine.test_webhook()
    engine.sync_once()
    assert store.get_stats().pending_count == 0

    reset_cnt = store.reset_all_to_pending()
    assert reset_cnt == 3 and store.get_stats().pending_count == 3
    res = engine.sync_once()
    assert res.pushed == 3
    assert events == ["webhook.test", "attendance.batch", "attendance.batch"]


def test_post_json_headers_and_error_translation(monkeypatch):
    captured = {}

    class DummyResp:
        status = 201
        def read(self, _n=-1): return b'{"accepted":1}'
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def ok_urlopen(req, timeout=0):
        captured["url"] = req.full_url
        captured["headers"] = dict(req.header_items())
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return DummyResp()

    monkeypatch.setattr(urllib.request, "urlopen", ok_urlopen)
    payload = {"event": "attendance.batch", "records": [{"record_id": "abc123"}]}
    code, text = post_json("https://app.example/hook", payload, api_token="tok_xyz")
    assert code == 201 and "accepted" in text
    headers_ci = {k.lower(): v for k, v in captured["headers"].items()}
    assert headers_ci["authorization"] == "Bearer tok_xyz"
    assert "x-idempotency-key" in headers_ci
    assert "application/json" in headers_ci["content-type"]

    # HTTP 401 -> clear auth error
    def unauth_urlopen(req, timeout=0):
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b"invalid token"))

    monkeypatch.setattr(urllib.request, "urlopen", unauth_urlopen)
    with pytest.raises(WebhookError, match="Bearer API token"):
        post_json("https://app.example/hook", payload, api_token="bad")

    # HTTP 404 -> route error
    def notfound_urlopen(req, timeout=0):
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b""))

    monkeypatch.setattr(urllib.request, "urlopen", notfound_urlopen)
    with pytest.raises(WebhookError, match="404"):
        post_json("https://app.example/hook", payload)

    # Timeout
    def timeout_urlopen(req, timeout=0):
        raise socket.timeout("timed out")

    monkeypatch.setattr(urllib.request, "urlopen", timeout_urlopen)
    with pytest.raises(WebhookError, match="timed out"):
        post_json("https://app.example/hook", payload)


def test_sync_agent_cli_modes(tmp_path, capsys):
    cfg_path = tmp_path / "config.json"
    save_settings(sync_settings(sync_interval_minutes=1, batch_size=500), cfg_path)
    posts = []
    fake_post = lambda u, p, t, to: (posts.append(p["event"]), (200, "ok"))[1]
    mock_factory = partial(MockVF300Client, delay=0)

    # --test-webhook
    assert run_agent(["--config", str(cfg_path), "--test-webhook"],
                     client_factory=mock_factory, http_post=fake_post) == 0
    assert posts == ["webhook.test"]

    # --once
    assert run_agent(["--config", str(cfg_path), "--once"],
                     client_factory=mock_factory, http_post=fake_post) == 0
    assert "attendance.batch" in posts

    # --status
    assert run_agent(["--config", str(cfg_path), "--status"],
                     client_factory=mock_factory, http_post=fake_post) == 0
    out = capsys.readouterr().out
    assert "Pending Queue: 0 punches" in out

    # --reset
    assert run_agent(["--config", str(cfg_path), "--reset"],
                     client_factory=mock_factory, http_post=fake_post) == 0
    assert "Reset" in capsys.readouterr().out

    # missing webhook URL returns exit code 1
    empty_cfg = tmp_path / "empty.json"
    save_settings(AppSettings(webhook_url=""), empty_cfg)
    assert run_agent(["--config", str(empty_cfg), "--once"],
                     client_factory=mock_factory, http_post=fake_post) == 1


def test_first_sync_sends_only_recent_punches_with_pauses(tmp_path):
    from datetime import date, timedelta
    from functools import partial
    from cloud_sync import CloudSyncEngine, SyncStore
    from config import AppSettings
    from zk_client import MockVF300Client

    sent, naps = [], []
    def post(url, payload, token, timeout):
        sent.append(payload)
        return 200, '{"ok":true}'
    s = AppSettings(ip="10.0.0.5", mock_mode=True, webhook_url="https://app.example/hook", api_token="t",
                    batch_size=20, history_days=5)
    store = SyncStore(tmp_path / "q.db")
    engine = CloudSyncEngine(s, store=store, client_factory=partial(MockVF300Client, delay=0), http_post=post,
                             sleep=naps.append, today=date.today)   # the mock's punches end today
    res = engine.sync_once()
    days = {r["date"] for p in sent for r in p["records"]}
    assert days and min(days) >= (date.today() - timedelta(days=5)).isoformat()
    assert res.pushed == sum(len(p["records"]) for p in sent)
    assert len(naps) == len(sent) - 1 and all(n == 1.0 for n in naps)
    stats = store.get_stats()
    assert stats.pending_count == 0 and stats.synced_count == res.pushed < stats.total_tracked

    # 0 = all: Reset Queue then everything goes
    store.reset_all_to_pending()
    sent.clear()
    CloudSyncEngine(AppSettings(**{**s.__dict__, "history_days": 0}), store=store,
                    client_factory=partial(MockVF300Client, delay=0), http_post=post, sleep=lambda _s: None).sync_once()
    assert sum(len(p["records"]) for p in sent) == stats.total_tracked
