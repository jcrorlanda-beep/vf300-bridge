"""Bundle the app into a standalone single-file executable with PyInstaller.

Usage:   python build.py          -> dist/VF300Attendance(.exe)
         python build.py --clean  -> also removes build/ and dist/ first

Build on the target OS (Windows builds .exe, macOS builds a Mach-O binary).
"""
import argparse
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
APP_NAME = "VF300Attendance"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--clean", action="store_true", help="remove build/ and dist/ first")
    args = ap.parse_args()

    # keep PyInstaller's cache inside the project (self-contained, no writes to ~/Library etc.)
    os.environ.setdefault("PYINSTALLER_CONFIG_DIR", str(ROOT / "build" / ".pyinstaller-cache"))

    try:
        import PyInstaller.__main__ as pyi
    except ImportError:
        sys.exit("PyInstaller not installed. Run: pip install pyinstaller")

    if args.clean:
        for d in ("build", "dist"):
            shutil.rmtree(ROOT / d, ignore_errors=True)

    opts = [
        str(ROOT / "main.py"),
        "--name", APP_NAME,
        "--onefile",
        "--windowed",                     # no console window
        "--noconfirm",
        "--collect-data", "customtkinter",  # theme JSON / assets
        "--hidden-import", "zk",
        "--hidden-import", "pystray._win32",
        "--collect-submodules", "pystray",
        "--exclude-module", "pytest",
        "--distpath", str(ROOT / "dist"),
        "--workpath", str(ROOT / "build"),
        "--specpath", str(ROOT / "build"),
    ]
    icon = ROOT / ("icon.ico" if sys.platform == "win32" else "icon.icns")
    if icon.exists():
        opts += ["--icon", str(icon)]

    print("Running PyInstaller", " ".join(opts))
    pyi.run(opts)
    print(f"\nDone. Executable is in: {ROOT / 'dist'}")


if __name__ == "__main__":
    main()
