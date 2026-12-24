"""Builds IkaHubAgente.exe:  python windows_app/build.py [output folder] [version, for tests]"""
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
AGENT = HERE.parent
VERSION = sys.argv[2] if len(sys.argv) > 2 else (AGENT / "VERSION").read_text(encoding="utf-8").strip()


def details(folder: Path) -> Path:
    numbers = tuple(int(part) for part in VERSION.split(".")) + (0,)
    texts = {"CompanyName": "IkaHub", "FileDescription": "IkaHub Agente", "FileVersion": VERSION, "ProductName": "IkaHub Agente",
             "ProductVersion": VERSION, "OriginalFilename": "IkaHubAgente.exe", "LegalCopyright": "PolyForm Noncommercial 1.0.0"}
    strings = ", ".join(f"StringStruct({key!r}, {value!r})" for key, value in texts.items())
    path = folder / "version.txt"
    path.write_text(f"VSVersionInfo(ffi=FixedFileInfo(filevers={numbers}, prodvers={numbers}), kids=[StringFileInfo([StringTable('041604B0', "
                    f"[{strings}])]), VarFileInfo([VarStruct('Translation', [1046, 1200])])])", encoding="utf-8")
    return path


def main() -> None:
    target = Path(sys.argv[1] if len(sys.argv) > 1 else "dist").resolve()
    with tempfile.TemporaryDirectory() as work:
        folder = Path(work)
        (folder / "VERSION").write_text(VERSION + "\n", encoding="utf-8")
        subprocess.run([
            sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--windowed", "--name", "IkaHubAgente",
            "--paths", str(AGENT), "--icon", str(HERE / "icon.ico"), "--version-file", str(details(folder)),
            "--add-data", f"{folder / 'VERSION'};.", "--add-data", f"{HERE / 'art'};windows_app/art", "--collect-submodules", "runners", "--collect-submodules", "game_client",
            "--collect-submodules", "services", "--collect-submodules", "sessions", "--collect-data", "tzdata",
            "--hidden-import", "https_main", "--exclude-module", "celery", "--exclude-module", "redis",
            "--distpath", str(target), "--workpath", str(folder / "build"), "--specpath", str(folder), str(HERE / "main.py"),
        ], check=True, cwd=AGENT)
    print(target / "IkaHubAgente.exe", VERSION)


if __name__ == "__main__":
    main()
