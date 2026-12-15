import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE)

print("=== mafs .EXE Builder ===")
print("[1/3] Stelle sicher, dass alle Pakete da sind...")
subprocess.check_call([
    sys.executable, "-m", "pip", "install", "--quiet",
    "customtkinter", "pyperclip", "pystray", "Pillow", "pyinstaller"
])

print("\n[2/3] Erstelle das Icon...")
from clipboard_manager import make_icon  # noqa: E402
os.makedirs("build", exist_ok=True)
icon_path = "mafs.ico"  # eigenes Programm-Icon; fehlt es, wird das Standard-Icon erzeugt
if not os.path.exists(icon_path):
    icon_path = os.path.join("build", "mafs.ico")
    make_icon(256).save(icon_path, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])

# Eine laufende mafs.exe (oder alte Paster.exe) würde das Überschreiben blockieren
for exe in ("mafs.exe", "Paster.exe"):
    subprocess.call(["taskkill", "/IM", exe, "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

print("\n[3/3] Erstelle die .EXE Datei (das kann einen Moment dauern)...")
subprocess.check_call([
    sys.executable, "-m", "PyInstaller",
    "--noconfirm",
    "--onedir",
    "--windowed",
    "--clean",
    "--name", "mafs",
    "--icon", icon_path,
    "--collect-data", "customtkinter",
    "clipboard_manager.py"
])

print("\n------------------------------------------")
print("FERTIG! mafs wurde erstellt:")
print(os.path.join(HERE, "dist", "mafs", "mafs.exe"))
print("------------------------------------------")
try:
    input("\nDrücke Enter zum Schließen...")
except EOFError:
    pass
