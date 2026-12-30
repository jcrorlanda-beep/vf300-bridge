import hashlib
import json

import pytest

import updater


def fake_fetch(files):
    def fetch(url):
        if url not in files:
            raise OSError(f"404 {url}")
        return files[url]
    return fetch


def release_files(version="1.4.0", body=b"MZ" + b"x" * 100, sha=None):
    exe_url = f"https://github.com/{updater.REPO}/releases/download/v{version}/VF300Attendance.exe"
    sha_url = exe_url + ".sha256"
    api = {"tag_name": f"v{version}", "body": "notes", "assets": [
        {"name": "VF300Attendance.exe", "browser_download_url": exe_url, "size": len(body)},
        {"name": "VF300Attendance.exe.sha256", "browser_download_url": sha_url, "size": 64}]}
    return {updater.LATEST_URL: json.dumps(api).encode(), exe_url: body,
            sha_url: ((sha or hashlib.sha256(body).hexdigest()) + "  VF300Attendance.exe\n").encode()}


def test_versions():
    assert updater.is_newer("1.3.1", "1.3.0") and updater.is_newer("v2.0.0", "1.9.9")
    assert not updater.is_newer("1.3.0", "1.3.0") and not updater.is_newer("1.2.9", "1.3.0")
    with pytest.raises(updater.UpdateError):
        updater.parse_version("latest")


def test_check_finds_newer_and_ignores_same():
    files = release_files("1.4.0")
    rel = updater.check("1.3.0", fake_fetch(files))
    assert rel and rel.version == "1.4.0"
    assert updater.check("1.4.0", fake_fetch(files)) is None


def test_download_is_verified(tmp_path):
    files = release_files()
    rel = updater.latest_release(fake_fetch(files))
    out = updater.download_verified(rel, tmp_path / "new.exe", fake_fetch(files))
    assert out.read_bytes() == files[rel.exe_url]


def test_bad_checksum_is_refused(tmp_path):
    files = release_files(sha="0" * 64)
    rel = updater.latest_release(fake_fetch(files))
    with pytest.raises(updater.UpdateError):
        updater.download_verified(rel, tmp_path / "new.exe", fake_fetch(files))
    assert not (tmp_path / "new.exe").exists()


def test_foreign_download_address_is_refused():
    files = release_files()
    api = json.loads(files[updater.LATEST_URL])
    api["assets"][0]["browser_download_url"] = "https://evil.example/VF300Attendance.exe"
    files[updater.LATEST_URL] = json.dumps(api).encode()
    with pytest.raises(updater.UpdateError):
        updater.latest_release(fake_fetch(files))


def test_swap_script_keeps_old_copy_and_restarts_in_tray(tmp_path):
    s = updater.swap_script(tmp_path / "VF300Attendance.exe", tmp_path / "VF300Attendance.new.exe", 1234)
    assert "PID eq 1234" in s and "VF300Attendance.old.exe" in s and "--minimized" in s


def test_install_refused_outside_windows_exe(monkeypatch):
    monkeypatch.setattr(updater, "supported", lambda: False)
    with pytest.raises(updater.UpdateError):
        updater.install_and_relaunch(updater.Release("9.9.9", "u", "s", 1))


def test_swap_script_does_not_use_timeout_and_gives_up_waiting(tmp_path):
    s = updater.swap_script(tmp_path / "A.exe", tmp_path / "A.new.exe", 1234)
    assert "timeout" not in s and "ping.exe" in s and "taskkill.exe" in s
    assert "%S%\\find.exe" in s


def test_relaunch_env_drops_the_old_unpacked_folder():
    env = updater.relaunch_env({"PATH": "x", "_PYI_APPLICATION_HOME_DIR": "old", "_MEIPASS2": "old"})
    assert env == {"PATH": "x", "PYINSTALLER_RESET_ENVIRONMENT": "1"}
