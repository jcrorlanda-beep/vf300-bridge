"""GUI smoke tests using the mock device (requires a display; skipped otherwise)."""
import time
from functools import partial

import pandas as pd
import pytest

from zk_client import MockVF300Client

tk = pytest.importorskip("tkinter")


@pytest.fixture
def app(tmp_path):
    posts = []
    def fake_post(url, payload, token, timeout):
        posts.append((url, payload, token))
        return 200, '{"ok":true}'

    try:
        import main
        a = main.App(settings_path=tmp_path / "config.json", force_mock=True,
                     client_factory=partial(MockVF300Client, delay=0),
                     http_post=fake_post, tray_factory=None, update_check=None)
        a._test_posts = posts
    except tk.TclError as exc:  # no display available
        pytest.skip(f"No display: {exc}")
    a.withdraw()
    yield a
    a.destroy()


def pump_until(app, cond, timeout=45):  # the Windows build machine can be slow
    end = time.time() + timeout
    while time.time() < end:
        app.update()
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_test_connection_shows_device_info(app):
    app.on_test_connection()
    assert pump_until(app, lambda: not app.busy and "MOCK-VF300-0001" in app.info_box.get("1.0", "end"))
    assert "Total Users: 8" in app.info_box.get("1.0", "end")
    assert "Connection OK" in app.status_label.cget("text")


def test_fetch_renders_table_and_summary(app):
    app.on_fetch_logs()
    assert pump_until(app, lambda: not app.busy and app.all_records)
    rows = app.tree.get_children()
    assert len(rows) == len(app.all_records) > 0
    values = app.tree.item(rows[0], "values")
    assert len(values) == 6 and values[4] in ("Check-In", "Check-Out", "Break-Out", "Break-In",
                                              "Overtime-In", "Overtime-Out")
    assert "Unique employees: 9" in app.summary_label.cget("text")


def test_filters_and_export(app, tmp_path):
    app.on_fetch_logs()
    assert pump_until(app, lambda: not app.busy and app.all_records)
    app.search_var.set("alice")
    assert app.apply_filters()
    assert app.filtered and all(r.name == "Alice Johnson" for r in app.filtered)
    assert len(app.tree.get_children()) == len(app.filtered)
    assert "Unique employees: 1" in app.summary_label.cget("text")

    day = app.filtered[0].date_str
    app.start_var.set(day)
    app.end_var.set(day)
    assert app.apply_filters()
    assert {r.date_str for r in app.filtered} == {day}

    app.start_var.set("bad-date")
    assert not app.apply_filters()
    assert "YYYY-MM-DD" in app.status_label.cget("text")
    app.clear_filters()
    assert len(app.filtered) == len(app.all_records)

    app.sort_by("Employee Name")
    names = [r.name.lower() for r in app.filtered]
    assert names == sorted(names)

    assert app.export_to(tmp_path / "a.xlsx", "xlsx")
    assert app.export_to(tmp_path / "a.csv", "csv")
    assert len(pd.read_excel(tmp_path / "a.xlsx")) == len(app.filtered)
    assert len(pd.read_csv(tmp_path / "a.csv")) == len(app.filtered)


def test_save_settings_and_validation(app, tmp_path):
    app.ip_var.set("10.1.2.3")
    app.udp_var.set(True)
    app.on_save_settings()
    assert '"10.1.2.3"' in (tmp_path / "config.json").read_text()
    app.port_var.set("abc")
    app.on_save_settings()
    assert "Port" in app.status_label.cget("text")


def test_appearance_toggle(app):
    app.on_appearance_change("Light")
    app.update()
    app.on_appearance_change("Dark")
    app.update()


def test_cloud_sync_tab_actions(app):
    # Pre-configured with NCCC Reports URL out of the box
    assert "reports.northeastcarcare.com/api/timesheets/vf300/webhook" in app.webhook_url_var.get()

    # Enabling auto-sync without a URL blocks and turns switch back off
    app.webhook_url_var.set("")
    app.auto_sync_var.set(True)
    app.on_toggle_auto_sync()
    assert app.auto_sync_var.get() is False
    assert "Webhook URL" in app.status_label.cget("text")

    # Configure URL & Bearer token, test webhook, then sync
    app.webhook_url_var.set("https://webapp.example.com/api/attendance")
    app.api_token_var.set("bearer_secret_42")
    app.on_test_webhook()
    assert pump_until(app, lambda: not app.busy and len(app._test_posts) == 1)
    assert "Webhook OK" in app.status_label.cget("text")
    assert app._test_posts[0][1]["event"] == "webhook.test"

    # Sync Now pulls from mock device, populates GUI table, and pushes batches
    app.on_sync_now()
    assert pump_until(app, lambda: not app.busy and app.all_records)
    assert "Sync OK" in app.status_label.cget("text")
    assert "Pending Queue: 0 punches" in app.sync_info_box.get("1.0", "end")
    assert len(app.tree.get_children()) == len(app.all_records)

    # Reset queue without modal prompt marks records pending again
    app.on_reset_sync_queue(confirm=False)
    assert f"Pending Queue: {len(app.all_records):,} punches" in app.sync_info_box.get("1.0", "end")


def test_table_is_capped_so_the_window_does_not_freeze(app):
    base = MockVF300Client(app.settings, delay=0).fetch_records().records
    many = base * 40   # over 10,000 records, like a terminal with months of punches
    app.MAX_TABLE_ROWS = 500
    app.load_records(many)
    assert len(app.tree.get_children()) == 500
    assert len(app.filtered) == len(many), "filters and export still use every record"
    assert "Table shows 500" in app.summary_label.cget("text")



class FakeTray:
    def __init__(self, title, post):
        self.post, self.notes, self.stopped, self.title = post, [], False, title
    def notify(self, text): self.notes.append(text)
    def set_title(self, text): self.title = text
    def stop(self): self.stopped = True


def test_close_hides_to_tray_and_tray_menu_works(tmp_path):
    import main
    trays = []
    try:
        a = main.App(settings_path=tmp_path / "config.json", force_mock=True,
                     client_factory=partial(MockVF300Client, delay=0),
                     tray_factory=lambda t, post: trays.append(FakeTray(t, post)) or trays[-1], update_check=None)
    except tk.TclError as exc:
        pytest.skip(f"No display: {exc}")
    try:
        a._on_close()                                  # the window's X
        a.update()
        assert a.winfo_exists() and a.state() == "withdrawn", "closing hides it, the app keeps running"
        assert len(trays[0].notes) == 1
        trays[0].post("show"); pump_until(a, lambda: a.state() == "normal")
        assert a.state() == "normal"
        a.settings.close_to_tray = False
        trays[0].post("quit"); pump_until(a, lambda: trays[0].stopped)
        assert trays[0].stopped
    finally:
        try:
            a.destroy()
        except Exception:
            pass


def test_save_keeps_settings_not_on_screen(app):
    app.settings.lock_keypad = True
    app.settings.users_refresh_hours = 6
    s = app.read_settings_from_ui()
    assert s.lock_keypad is True and s.users_refresh_hours == 6


def test_starts_locked_with_dashboard_and_pin_unlocks(app):
    app.update()
    assert not app.unlocked and app.dashboard.winfo_manager() == "grid"
    assert app.sidebar.winfo_manager() == "" and app.main_frame.winfo_manager() == ""
    assert "Waiting to send" in app.dash_box.get("1.0", "end")
    assert app.on_admin_login(new_pin="2468")            # first time: creates the PIN
    assert app.unlocked and app.sidebar.winfo_manager() == "grid"
    app.lock()
    assert not app.on_admin_login(pin="0000") and not app.unlocked
    assert app.on_admin_login(pin="2468") and app.unlocked
    import config
    assert config.load_settings(app.settings_path).admin_pin_hash.startswith("pbkdf2_sha256$")


def test_quit_needs_admin_when_pin_set(app):
    app.on_admin_login(new_pin="2468")
    app.lock()
    app._ask_pin = lambda *a: None                        # cancel the PIN prompt
    app.quit_app()
    assert app.winfo_exists()


def _locked_with_pin(app, reply):
    app.webhook_url_var.set("https://app.example/hook")
    app.api_token_var.set("old-token")
    app.settings = app.read_settings_from_ui()
    app.on_admin_login(pin="2468", new_pin="2468")        # creates the PIN, or logs in if it is there
    app.lock()
    app.http_post = reply


def test_forgot_pin_with_accepted_token_sets_new_pin(app):
    import config
    seen = []
    _locked_with_pin(app, lambda url, payload, token, timeout: seen.append((url, payload["event"], token)) or (200, '{"ok":true}'))
    assert app.forgot_btn.winfo_manager() == "grid"
    app._ask_pin = lambda *a: "1357"
    app.on_forgot_pin(token=" new-token ")
    assert not app.unlocked                               # nothing opens before the site answers
    assert pump_until(app, lambda: app.unlocked)
    assert seen[0] == ("https://app.example/hook", "webhook.test", "new-token")
    assert pump_until(app, lambda: len(seen) == 2) and seen[1] == ("https://app.example/hook", "bridge.pin", "new-token")
    app.lock()
    assert not app.on_admin_login(pin="2468") and app.on_admin_login(pin="1357")
    saved = config.load_settings(app.settings_path)
    assert saved.api_token == "new-token" and app.api_token_var.get() == "new-token"


def test_forgot_pin_refused_token_changes_nothing(app):
    from cloud_sync import WebhookError
    def refuse(*a):
        raise WebhookError("Webhook authentication failed (HTTP 401).")
    for reply in (refuse, lambda *a: (200, "<html>sign in</html>"), lambda *a: (200, "[]")):
        _locked_with_pin(app, reply)
        app._ask_pin = lambda *a: pytest.fail("must not ask for a new PIN")
        app.on_forgot_pin(token="bad")
        assert pump_until(app, lambda: not app.busy)
        assert not app.unlocked and app.settings.api_token == "old-token"
        assert app.on_admin_login(pin="2468")


def test_forgot_pin_cancelled_keeps_old_pin_and_needs_https(app):
    _locked_with_pin(app, lambda *a: (200, '{"ok":true}'))
    app._ask_pin = lambda *a: None
    app.on_forgot_pin(token="new-token")
    assert pump_until(app, lambda: not app.busy)
    assert not app.unlocked and app.on_admin_login(pin="2468")
    app.lock()
    app.settings.webhook_url = "http://app.example/hook"
    app.on_forgot_pin(token="new-token")
    assert not app.busy and not app.unlocked


def test_forgot_pin_hidden_until_a_pin_exists(app):
    app.update()
    assert app.forgot_btn.winfo_manager() == ""


def test_pin_is_sent_to_the_site_once_and_retried_after_a_failure(app):
    import json as j
    sent, answer = [], ['{"error":"Payload must include a records array."}']
    def post(url, payload, token, timeout):
        sent.append((payload["event"], payload.get("pin")))
        return 200, answer[0]
    app.http_post = post
    app.on_admin_login(new_pin="2468")                    # no token yet: nothing is sent
    app.settings.webhook_url, app.settings.api_token = "https://app.example/hook", "t"
    app.on_admin_login(pin="0000")                        # a wrong PIN is never sent
    app.update()
    assert sent == [] and app.settings.pin_shared_hash == ""
    app.on_admin_login(pin="2468")                        # an older site does not know the event
    assert pump_until(app, lambda: len(sent) == 1)
    app.update()
    assert app.settings.pin_shared_hash == ""
    answer[0] = j.dumps({"ok": True, "event": "bridge.pin"})
    app.on_admin_login(pin="2468")
    assert pump_until(app, lambda: app.settings.pin_shared_hash == app.settings.admin_pin_hash)
    app.on_admin_login(pin="2468")                        # the site has it: not sent again
    app.update()
    assert sent == [("bridge.pin", "2468")] * 2
    assert "2468" not in app.settings_path.read_text(encoding="utf-8").replace(app.settings.admin_pin_hash, "")
