"""Windows only: builds two tiny one-file exes, lets version 1 update itself to version 2 through updater.py, and
checks that version 2 really starts. Run by the release workflow: python tests/e2e_update.py [folder of updater.py]"""
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent).resolve()
APP = '''
import hashlib, sys, time
from pathlib import Path
import updater
here = Path(sys.executable).parent
def log(text):
    with open(here / "log.txt", "a") as fh:
        fh.write(text + "\\n")
log("{v} started " + " ".join(sys.argv[1:]))
if "{v}" == "1":
    body = (here / "server.bin").read_bytes()
    files = {{"exe": body, "sha": hashlib.sha256(body).hexdigest().encode()}}
    updater.install_and_relaunch(updater.Release("2.0.0", "exe", "sha", len(body)), files.__getitem__)
    time.sleep(0.5)
else:
    time.sleep(5)
    assert Path(sys._MEIPASS).is_dir()
    import sqlite3
    log("2 works")
'''


def build(work: Path, version: str) -> Path:
    src = work / f"app{version}.py"
    src.write_text(APP.format(v=version))
    subprocess.run([sys.executable, "-m", "PyInstaller", str(src), "--onefile", "--windowed", "--noconfirm",
                    "--log-level", "ERROR", "--paths", str(ROOT), "--distpath", str(work / "dist"),
                    "--workpath", str(work / "build"), "--specpath", str(work)], check=True)
    return work / "dist" / f"app{version}.exe"


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="vf300 e2e "))
    folder = work / "My Downloads"
    folder.mkdir()
    exe = folder / "VF300Attendance.new.exe"   # the awkward name seen on a real PC
    one, two = build(work, "1"), build(work, "2")
    exe.write_bytes(one.read_bytes())
    (folder / "server.bin").write_bytes(two.read_bytes())
    subprocess.Popen([str(exe)])
    log, end = folder / "log.txt", time.time() + 60
    while time.time() < end and not (log.exists() and "2 works" in log.read_text()):
        time.sleep(1)
    time.sleep(2)
    text = log.read_text() if log.exists() else ""
    left = list(Path(tempfile.gettempdir()).glob("vf300-update-*.cmd"))
    same = exe.exists() and exe.read_bytes() == two.read_bytes()
    print(text, "files:", sorted(p.name for p in folder.iterdir()), "swapped:", same, "script left behind:", bool(left))
    ok = "2 started --minimized" in text and "2 works" in text and same and not left
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
