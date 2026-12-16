import json
import socket
from datetime import datetime
from pathlib import Path

import pytest

import zk_client
from config import AppSettings, load_settings, save_settings
from zk_client import (DeviceError, MockVF300Client, ReadOnlyConnection, VF300Client,
                       friendly_error)

ROOT = Path(__file__).resolve().parents[1]


# ----------------------------------------------------------------- fake pyzk
class FakeZK:
    instances = []
    fail_on = None          # method name that should raise
    fail_exc = RuntimeError("boom")

    def __init__(self, ip, port=4370, timeout=60, password=0, force_udp=False, ommit_ping=False):
        self.kwargs = dict(ip=ip, port=port, timeout=timeout, password=password,
                           force_udp=force_udp, ommit_ping=ommit_ping)
        self.calls = []
        self.users = 2
        self.records = 3
        self.is_enabled = True
        FakeZK.instances.append(self)

    def _call(self, name, result=None):
        self.calls.append(name)
        if FakeZK.fail_on == name:
            raise FakeZK.fail_exc
        return result

    def connect(self):
        self._call("connect")
        return self

    def disconnect(self): return self._call("disconnect", True)
    def enable_device(self):
        self.is_enabled = True
        return self._call("enable_device", True)
    def disable_device(self):
        self.is_enabled = False
        return self._call("disable_device", True)
    def get_firmware_version(self): return self._call("get_firmware_version", "Ver 6.60")
    def get_serialnumber(self): return self._call("get_serialnumber", "SN123")
    def get_platform(self): return self._call("get_platform", "ZMM100")
    def get_device_name(self): return self._call("get_device_name", "VF300")
    def read_sizes(self): return self._call("read_sizes", True)

    def get_users(self):
        class U:
            def __init__(s, i, n): s.user_id, s.name = i, n
        return self._call("get_users", [U("1", "Alice"), U("2", "Bob")])

    def get_attendance(self):
        class A:
            def __init__(s, i, t, p): s.user_id, s.timestamp, s.punch, s.status = i, t, p, 1
        return self._call("get_attendance", [A("1", datetime(2026, 12, 1, 8), 0),
                                             A("2", datetime(2026, 12, 1, 9), 0),
                                             A("1", datetime(2026, 12, 1, 17), 1)])

    # destructive methods that must never be reached
    def clear_attendance(self): raise AssertionError("clear_attendance called!")
    def delete_user(self, **kw): raise AssertionError("delete_user called!")
    def clear_data(self): raise AssertionError("clear_data called!")


@pytest.fixture(autouse=True)
def fake_zk(monkeypatch):
    FakeZK.instances.clear()
    FakeZK.fail_on = None
    monkeypatch.setattr(zk_client, "ZK", FakeZK)
    return FakeZK


def settings(**kw):
    return AppSettings(**{"ip": "10.0.0.5", "timeout": 3, **kw})


# ----------------------------------------------------------------- read-only safety
@pytest.mark.parametrize("method", ["clear_attendance", "delete_user", "clear_data", "set_user",
                                    "restart", "poweroff", "set_time", "delete_user_template"])
def test_read_only_proxy_blocks_destructive_methods(method):
    proxy = ReadOnlyConnection(FakeZK("1.1.1.1"))
    with pytest.raises(PermissionError):
        getattr(proxy, method)
    with pytest.raises(PermissionError):
        proxy.something = 1


def test_source_has_no_destructive_calls():
    forbidden = ["clear_attendance(", "delete_user(", "clear_data(", ".set_user(", "poweroff(", "restart("]
    for f in ("zk_client.py", "main.py", "records.py", "cloud_sync.py", "sync_agent.py"):
        src = (ROOT / f).read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in src, f"{token} found in {f}"


# ----------------------------------------------------------------- real client w/ fake ZK
def test_test_connection_reads_info_and_disconnects():
    msgs = []
    info = VF300Client(settings(force_udp=True, password=1234)).test_connection(msgs.append)
    zk = FakeZK.instances[0]
    assert zk.kwargs["force_udp"] is True and zk.kwargs["password"] == 1234
    assert (info.firmware, info.serial, info.users, info.records, info.protocol) == \
        ("Ver 6.60", "SN123", 2, 3, "UDP")
    assert zk.calls[-1] == "disconnect"
    assert "disable_device" not in zk.calls
    assert msgs[-1] == "Disconnected."


def test_fetch_records_does_not_lock_by_default():
    res = VF300Client(settings()).fetch_records()
    zk = FakeZK.instances[0]
    assert len(res.records) == 3
    assert "disable_device" not in zk.calls and zk.calls[-1] == "disconnect"


def test_staff_list_is_cached_until_count_changes_or_it_is_old(tmp_path):
    cache = tmp_path / "users_cache.json"
    first = VF300Client(settings(), users_cache=cache).fetch_records()
    assert "get_users" in FakeZK.instances[-1].calls and cache.exists()
    second = VF300Client(settings(), users_cache=cache).fetch_records()
    assert "get_users" not in FakeZK.instances[-1].calls, "second read uses the saved list"
    assert [r.name for r in second.records] == [r.name for r in first.records]
    data = json.loads(cache.read_text())
    data["count"] = 99
    cache.write_text(json.dumps(data))
    VF300Client(settings(), users_cache=cache).fetch_records()
    assert "get_users" in FakeZK.instances[-1].calls, "user count changed: list re-read"
    data = json.loads(cache.read_text())
    data["saved"] = "2020-01-01T00:00:00"
    cache.write_text(json.dumps(data))
    VF300Client(settings(), users_cache=cache).fetch_records()
    assert "get_users" in FakeZK.instances[-1].calls, "older than a day: list re-read"
    VF300Client(settings(users_refresh_hours=0), users_cache=cache).fetch_records()
    assert "get_users" in FakeZK.instances[-1].calls, "0 hours: always read"


def test_fetch_records_locks_then_reenables_when_asked():
    res = VF300Client(settings(lock_keypad=True)).fetch_records()
    zk = FakeZK.instances[0]
    assert [r.name for r in res.records] == ["Alice", "Bob", "Alice"]
    assert res.records[-1].punch_type == "Check-Out"
    assert res.user_count == 2
    assert zk.calls.index("disable_device") < zk.calls.index("get_attendance") < zk.calls.index("enable_device")
    assert zk.calls[-2:] == ["enable_device", "disconnect"]


@pytest.mark.parametrize("fail_on", ["get_users", "get_attendance"])
def test_finally_reenables_and_disconnects_on_error(fail_on):
    FakeZK.fail_on = fail_on
    FakeZK.fail_exc = socket.timeout("timed out")
    with pytest.raises(DeviceError, match="timed out"):
        VF300Client(settings(lock_keypad=True)).fetch_records()
    zk = FakeZK.instances[0]
    assert zk.calls[-2:] == ["enable_device", "disconnect"]


def test_wrong_comm_key_message():
    from zk.exception import ZKErrorResponse
    FakeZK.fail_on = "connect"
    FakeZK.fail_exc = ZKErrorResponse("Unauthenticated")
    with pytest.raises(DeviceError, match="wrong Comm Key"):
        VF300Client(settings()).test_connection()


def test_friendly_errors():
    s = settings()
    assert "refused" in friendly_error(ConnectionRefusedError(), s)
    assert "timed out" in friendly_error(TimeoutError(), s)
    assert "Force UDP" in friendly_error(Exception("Invalid response: Can't connect"), s)


def test_mock_client_success_and_failure():
    m = MockVF300Client(settings(), delay=0)
    res = m.fetch_records()
    assert len(res.records) > 50 and res.info.serial == "MOCK-VF300-0001"
    assert m.disconnect_calls == 1
    bad = MockVF300Client(settings(), delay=0, fail_with=socket.timeout("timed out"))
    with pytest.raises(DeviceError, match="timed out"):
        bad.test_connection()
    assert bad.enabled_calls == 1 and bad.disconnect_calls == 1


# ----------------------------------------------------------------- config
def test_settings_roundtrip(tmp_path):
    p = tmp_path / "config.json"
    save_settings(AppSettings(ip="192.168.0.50", port=4371, password=99, force_udp=True), p)
    data = json.loads(p.read_text())
    assert data["ip"] == "192.168.0.50" and data["force_udp"] is True
    s = load_settings(p)
    assert (s.ip, s.port, s.password, s.force_udp) == ("192.168.0.50", 4371, 99, True)


def test_settings_defaults_and_corrupt(tmp_path):
    s = load_settings(tmp_path / "missing.json")
    assert (s.ip, s.port, s.password, s.force_udp) == ("192.168.1.201", 4370, 0, False)
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    assert load_settings(bad).ip == "192.168.1.201"


@pytest.mark.parametrize("kw", [{"ip": "999.1.1.1"}, {"ip": "abc"}, {"port": "0"},
                                {"port": "x"}, {"password": "-1"}, {"timeout": "0"}])
def test_settings_validation(kw):
    with pytest.raises(ValueError):
        AppSettings(**kw).validate()
