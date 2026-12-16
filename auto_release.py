"""Automatisches Release (für eine geplante Windows-Aufgabe, z. B. alle 3 Tage):
Gibt es seit dem letzten Release neue Commits, wird die Version erhöht, der Changelog ergänzt,
gepusht, ARM + x64 gebaut und als GitHub-Release veröffentlicht. Sonst passiert nichts.
Protokoll: %LOCALAPPDATA%\\mafs-release.log
"""
import datetime
import os
import re
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SOURCE = os.path.join(HERE, "clipboard_manager.py")
CHANGELOG = os.path.join(HERE, "CHANGELOG.md")
LOG = os.path.join(os.environ.get("LOCALAPPDATA", HERE), "mafs-release.log")
NO_WINDOW = 0x08000000
GH = shutil.which("gh") or r"C:\Program Files\GitHub CLI\gh.exe"


def log(text):
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(f"{datetime.datetime.now():%Y-%m-%d %H:%M}  {text}\n")


def run(*cmd):
    return subprocess.run(cmd, cwd=HERE, check=True, capture_output=True, text=True, encoding="utf-8",
                          creationflags=NO_WINDOW).stdout.strip()


def main():
    run("git", "push", "-q", "origin", "main")  # offene Commits auf jeden Fall hochladen
    last = run("git", "describe", "--tags", "--abbrev=0")
    subjects = [s for s in run("git", "log", f"{last}..HEAD", "--format=%s").splitlines()
                if s and not s.startswith("Version ")]
    if not subjects:
        log(f"keine Änderungen seit {last} – kein Release")
        return
    if "--dry" in sys.argv:  # Probelauf: nur anzeigen
        print(f"seit {last}: {len(subjects)} Änderungen -> würde veröffentlichen:", *subjects, sep="\n  ")
        return
    src = open(SOURCE, encoding="utf-8").read()
    old = re.search(r'APP_VERSION = "(\d+)\.(\d+)\.(\d+)"', src)
    new = f"{old.group(1)}.{old.group(2)}.{int(old.group(3)) + 1}"
    open(SOURCE, "w", encoding="utf-8", newline="").write(src.replace(old.group(0), f'APP_VERSION = "{new}"'))
    notes = f"## mafs {new}\n\n" + "\n".join(f"- {s}" for s in reversed(subjects)) + "\n"
    rest = open(CHANGELOG, encoding="utf-8").read()
    open(CHANGELOG, "w", encoding="utf-8").write(notes + "\n" + rest)
    notes_file = os.path.join(os.environ.get("TEMP", HERE), "mafs_release_notes.md")
    open(notes_file, "w", encoding="utf-8").write(
        notes + "\n**Download:** `x64` für normale Windows-PCs (Intel/AMD), `ARM` für Windows auf ARM.\n"
        "Wer mafs schon hat, bekommt das Update automatisch angeboten (•••-Menü).\n")
    run("git", "add", "clipboard_manager.py", "CHANGELOG.md")
    run("git", "commit", "-q", "-m", f"Version {new}")
    run("git", "push", "-q", "origin", "main")
    sys.path.insert(0, HERE)
    import release
    zips = release.main()
    subprocess.run([GH, "release", "create", f"v{new}", *zips, "--title", f"mafs {new}", "--notes-file", notes_file],
                   cwd=HERE, check=True, capture_output=True, creationflags=NO_WINDOW)
    shutil.rmtree(os.path.join(HERE, "release"), ignore_errors=True)
    log(f"Release {new} veröffentlicht ({len(subjects)} Änderungen)")


if __name__ == "__main__":
    try:
        main()
    except Exception as err:
        log(f"FEHLER: {err}")
        raise
