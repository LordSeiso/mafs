"""Baut mafs für Windows ARM64 und x64 und packt beide als ZIP (mit Anleitung) für ein GitHub-Release.

    python release.py            -> release\\mafs-<version>-Windows-ARM.zip und ...-x64.zip
    python release.py --publish  -> zusätzlich als GitHub-Release hochladen (braucht 'gh', angemeldet)
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
SOURCE = os.path.join(HERE, "clipboard_manager.py")
ICON = os.path.join(HERE, "mafs.ico")
# x64-Python (für Intel/AMD-PCs) – Pfad per Umgebungsvariable oder Standardort im Benutzerordner
PYTHONS = {"ARM": sys.executable.replace("pythonw.exe", "python.exe"),
           "x64": os.environ.get("MAFS_PY_X64", os.path.join(os.path.expanduser("~"), "Python313-x64", "python.exe"))}
NO_WINDOW = 0x08000000  # Build-Fenster nicht anzeigen (läuft auch als geplante Aufgabe im Hintergrund)
OUT = os.path.join(HERE, "release")


def version():
    return re.search(r'APP_VERSION = "([^"]+)"', open(SOURCE, encoding="utf-8").read()).group(1)


def build(arch, python, work):
    subprocess.run([python, "-m", "PyInstaller", "--noconfirm", "--onedir", "--windowed", "--clean",
                    "--name", "mafs", "--icon", ICON, "--collect-data", "customtkinter",
                    "--distpath", os.path.join(work, "dist"), "--workpath", os.path.join(work, "build"),
                    "--specpath", work, SOURCE], check=True, cwd=HERE, creationflags=NO_WINDOW,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return os.path.join(work, "dist", "mafs")


def pack(arch, folder, ver):
    os.makedirs(OUT, exist_ok=True)
    target = os.path.join(OUT, f"mafs-{ver}-Windows-{arch}.zip")
    guide = open(os.path.join(HERE, "ANLEITUNG.txt"), encoding="utf-8").read()
    hint = ("für Windows auf ARM (z. B. Surface mit Snapdragon)" if arch == "ARM"
            else "für normale Windows-PCs mit Intel- oder AMD-Prozessor")
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as z:
        for root, _dirs, files in os.walk(folder):
            for name in files:
                path = os.path.join(root, name)
                z.write(path, os.path.join("mafs", os.path.relpath(path, folder)))
        z.writestr("Anleitung.txt", f"mafs {ver} – {hint}\r\n\r\n" + guide)
    return target


def main():
    ver = version()
    zips = []
    for arch, python in PYTHONS.items():
        if not os.path.exists(python):
            print(f"Überspringe {arch}: {python} fehlt")
            continue
        work = tempfile.mkdtemp(prefix=f"mafs_{arch}_")
        try:
            zips.append(pack(arch, build(arch, python, work), ver))
        finally:
            shutil.rmtree(work, ignore_errors=True)
    shutil.rmtree(os.path.join(HERE, "__pycache__"), ignore_errors=True)
    print("\n".join(zips))
    if "--publish" in sys.argv:
        subprocess.run(["gh", "release", "create", f"v{ver}", *zips, "--title", f"mafs {ver}",
                        "--notes-file", os.path.join(HERE, "CHANGELOG.md")], check=True, cwd=HERE)
    return zips


if __name__ == "__main__":
    main()
