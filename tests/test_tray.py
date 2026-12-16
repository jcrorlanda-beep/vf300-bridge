from datetime import datetime

import pytest

import tray


@pytest.mark.parametrize("now, expect_min", [
    (datetime(2026, 12, 16, 8, 37, 0), 8 * 60 + 50),     # every 15 at minute 5: :05 :20 :35 :50
    (datetime(2026, 12, 16, 8, 50, 0), 9 * 60 + 5),      # exactly on a run -> the next one
    (datetime(2026, 12, 16, 23, 55, 0), 24 * 60 + 5),    # over midnight
])
def test_runs_stay_on_the_clock_and_off_40(now, expect_min):
    ms = tray.next_sync_delay_ms(now, 15, 5)
    target = now.hour * 60 + now.minute + ms / 60000
    assert target == expect_min
    assert int(target) % 60 != 40


def test_startup_command_starts_minimized():
    assert tray.startup_command(r"C:\VF300\VF300Attendance.exe") == '"C:\\VF300\\VF300Attendance.exe" --minimized'


def test_startup_refused_outside_the_windows_exe(monkeypatch):
    monkeypatch.setattr(tray, "startup_supported", lambda: False)
    with pytest.raises(RuntimeError):
        tray.set_startup(True)
