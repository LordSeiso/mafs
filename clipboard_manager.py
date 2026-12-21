"""mafs – Zwischenablage- und Mathe-Symbol-Manager mit Kachel-Grid.

Klick auf eine Kachel fügt den Text direkt in das zuletzt aktive Programm ein.
Das Fenster klaut dabei nie den Fokus, bleibt immer im Vordergrund und lebt im Tray.
"""

import ast
import ctypes
import ctypes.wintypes as wt
import difflib
import functools
import json
import math
import os
import io
import queue
import re
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
import unicodedata
import winreg

import customtkinter as ctk
import pyperclip
import pystray
from PIL import Image, ImageDraw, ImageFont

# customtkinter setzt den grauen Platzhalter auch in ein Feld, in dem gerade getippt wird (z. B. bei
# configure(placeholder_text=…)). Dann landet die Eingabe hinter dem Beispiel und get() liefert "".
_ctk_activate_placeholder = ctk.CTkEntry._activate_placeholder


def _activate_placeholder_unless_focused(self):
    try:
        if self.focus_get() is self._entry:
            return
    except (KeyError, tk.TclError):
        pass
    _ctk_activate_placeholder(self)


ctk.CTkEntry._activate_placeholder = _activate_placeholder_unless_focused
_ctk_entry_init = ctk.CTkEntry.__init__


def _entry_init(self, *args, **kwargs):
    """Tippen oder Klicken in ein Feld entfernt das graue Beispiel immer zuerst (auch wenn kein FocusIn kam)."""
    _ctk_entry_init(self, *args, **kwargs)

    def clear(_event=None):
        if self._placeholder_text_active:
            self._deactivate_placeholder()
    self._entry.bind("<KeyPress>", clear, add="+")
    self._entry.bind("<ButtonPress-1>", clear, add="+")


ctk.CTkEntry.__init__ = _entry_init

APP_NAME = "mafs"

APP_VERSION = "1.0.2"
GITHUB_REPO = "LordSeiso/mafs"  # wird beim Veröffentlichen gesetzt
UPDATE_CHECK_HOURS = 6


def _version_tuple(text):
    return tuple(int(n) for n in re.findall(r"\d+", text)[:3]) or (0,)


def build_arch():
    """Architektur dieser mafs.exe: 'ARM' oder 'x64' (für die passende Update-Datei)."""
    import sysconfig
    return "ARM" if "arm" in sysconfig.get_platform().lower() else "x64"


def check_for_update():
    """Neueste Version auf GitHub -> (Version, Download-URL, Notizen) oder None."""
    if not getattr(sys, "frozen", False) or "OWNER" in GITHUB_REPO:
        return None
    import urllib.request
    req = urllib.request.Request(f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest",
                                 headers={"Accept": "application/vnd.github+json", "User-Agent": "mafs-updater"})
    with urllib.request.urlopen(req, timeout=10) as r:
        data = json.load(r)
    tag = data.get("tag_name", "")
    if _version_tuple(tag) <= _version_tuple(APP_VERSION):
        return None
    arch = build_arch()
    asset = next((a for a in data.get("assets", []) if a.get("name", "").endswith(".zip") and arch in a["name"]), None)
    if not asset:
        return None
    return tag.lstrip("v"), asset["browser_download_url"], data.get("body", "")


def install_update(url):
    """ZIP laden, entpacken und ein kleines Skript starten, das nach dem Beenden von mafs die Dateien ersetzt
    und mafs neu startet. Einstellungen/Verlauf liegen in %APPDATA% und bleiben erhalten."""
    import urllib.request, zipfile, tempfile, subprocess
    work = tempfile.mkdtemp(prefix="mafs_update_")
    zpath = os.path.join(work, "update.zip")
    req = urllib.request.Request(url, headers={"User-Agent": "mafs-updater"})
    with urllib.request.urlopen(req, timeout=60) as r, open(zpath, "wb") as f:
        f.write(r.read())
    with zipfile.ZipFile(zpath) as z:
        z.extractall(work)
    src = next((os.path.join(root) for root, _dirs, files in os.walk(work) if "mafs.exe" in files), None)
    if not src:
        raise RuntimeError("mafs.exe nicht im Update gefunden")
    target = os.path.dirname(sys.executable)
    script = os.path.join(work, "update.cmd")
    with open(script, "w", encoding="utf-8") as f:
        f.write(f"""@echo off
chcp 65001 >nul
:wait
tasklist /FI "PID eq {os.getpid()}" | find "{os.getpid()}" >nul && (timeout /t 1 /nobreak >nul & goto wait)
robocopy "{src}" "{target}" /MIR /R:3 /W:1 /NFL /NDL /NJH /NJS >nul
start "" "{os.path.join(target, 'mafs.exe')}"
rd /s /q "{work}"
""")
    subprocess.Popen(["cmd", "/c", script], creationflags=0x08000000)  # ohne Konsolenfenster
DATA_DIR = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), APP_NAME)
DATA_FILE = os.path.join(DATA_DIR, "verlauf.json")

MAX_ITEMS = 100          # ungepinnte Einträge, ältere fallen hinten raus
TILE_MAX_WIDTH = 320     # breiter werden Kacheln nicht, langer Text bricht um
TILE_MIN_WIDTH = 56
TILE_PAD = 4
PREVIEW_LINES = 3
POLL_MS = 150
MIN_W, MIN_H = 1, 1          # keine Mindestgröße
COORDS_MIN_W, COORDS_MIN_H = 420, 460  # Mindestgröße nur im Koordinatensystem-Modus
EDGE = 6                 # Breite der Griffzonen zum Größe-Ändern (Pixel)
UNDO_MAX = 50
EXPORT_SIZE = (400, 300)  # Größe der in OneNote eingefügten Bilder (Pixel)
HOTKEY_LABEL = "Strg+Alt+V"

BG = "#121212"
BAR = "#181818"
TILE = "#1E1E1E"
TILE_HOVER = "#272727"
BORDER = "#2B2B2B"
ACCENT = "#3B8ED0"
PIN = "#D9A23A"
TEXT = "#E6E6E6"
MUTED = "#808080"
DANGER = "#C42B1C"

# --- Win32 ------------------------------------------------------------------

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", wt.RECT), ("rcWork", wt.RECT), ("dwFlags", wt.DWORD)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class INPUT(ctypes.Structure):
    class _U(ctypes.Union):
        # MOUSEINPUT ist das größte Element – nur für die richtige Struct-Größe
        _fields_ = [("ki", KEYBDINPUT), ("_pad", ctypes.c_byte * 32)]
    _anonymous_ = ("u",)
    _fields_ = [("type", wt.DWORD), ("u", _U)]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wt.DWORD), ("scanCode", wt.DWORD), ("flags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wt.WPARAM, wt.LPARAM)

for _func, _args, _res in (
    (user32.GetForegroundWindow, [], wt.HWND),
    (user32.SetForegroundWindow, [wt.HWND], None),
    (user32.IsWindow, [wt.HWND], None),
    (user32.GetAncestor, [wt.HWND, wt.UINT], wt.HWND),
    (user32.GetWindowLongPtrW, [wt.HWND, ctypes.c_int], ctypes.c_ssize_t),
    (user32.SetWindowLongPtrW, [wt.HWND, ctypes.c_int, ctypes.c_ssize_t], ctypes.c_ssize_t),
    (user32.SetWindowPos, [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT], None),
    (user32.GetWindowThreadProcessId, [wt.HWND, ctypes.POINTER(wt.DWORD)], wt.DWORD),
    (user32.GetClassNameW, [wt.HWND, wt.LPWSTR, ctypes.c_int], None),
    (user32.GetClipboardSequenceNumber, [], wt.DWORD),
    (user32.RegisterClipboardFormatW, [wt.LPCWSTR], wt.UINT),
    (user32.IsClipboardFormatAvailable, [wt.UINT], None),
    (user32.OpenClipboard, [wt.HWND], None),
    (user32.SetClipboardData, [wt.UINT, wt.HANDLE], wt.HANDLE),
    (user32.RegisterHotKey, [wt.HWND, ctypes.c_int, wt.UINT, wt.UINT], None),
    (user32.UnregisterHotKey, [wt.HWND, ctypes.c_int], None),
    (user32.GetMessageW, [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT], None),
    (user32.PostThreadMessageW, [wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM], None),
    (user32.MonitorFromPoint, [wt.POINT, wt.DWORD], wt.HANDLE),
    (user32.MonitorFromWindow, [wt.HWND, wt.DWORD], wt.HANDLE),
    (user32.GetMonitorInfoW, [wt.HANDLE, ctypes.POINTER(MONITORINFO)], None),
    (user32.SendInput, [wt.UINT, ctypes.POINTER(INPUT), ctypes.c_int], None),
    (user32.AttachThreadInput, [wt.DWORD, wt.DWORD, wt.BOOL], None),
    (user32.BringWindowToTop, [wt.HWND], None),
    (user32.SetWindowsHookExW, [ctypes.c_int, HOOKPROC, wt.HINSTANCE, wt.DWORD], wt.HHOOK),
    (user32.CallNextHookEx, [wt.HHOOK, ctypes.c_int, wt.WPARAM, wt.LPARAM], ctypes.c_ssize_t),
    (user32.ToUnicodeEx, [wt.UINT, wt.UINT, ctypes.POINTER(ctypes.c_ubyte), wt.LPWSTR, ctypes.c_int, wt.UINT, wt.HKL], None),
    (user32.GetKeyboardLayout, [wt.DWORD], wt.HKL),
    (user32.GetAsyncKeyState, [ctypes.c_int], ctypes.c_short),
    (user32.GetKeyState, [ctypes.c_int], ctypes.c_short),
    (kernel32.CreateMutexW, [ctypes.c_void_p, wt.BOOL, wt.LPCWSTR], wt.HANDLE),
    (kernel32.CreateEventW, [ctypes.c_void_p, wt.BOOL, wt.BOOL, wt.LPCWSTR], wt.HANDLE),
    (kernel32.SetEvent, [wt.HANDLE], None),
    (kernel32.WaitForSingleObject, [wt.HANDLE, wt.DWORD], None),
    (kernel32.GetModuleHandleW, [wt.LPCWSTR], wt.HMODULE),
    (kernel32.OpenProcess, [wt.DWORD, wt.BOOL, wt.DWORD], wt.HANDLE),
    (kernel32.QueryFullProcessImageNameW, [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)], None),
    (kernel32.CloseHandle, [wt.HANDLE], None),
    (kernel32.GlobalAlloc, [wt.UINT, ctypes.c_size_t], wt.HGLOBAL),
    (kernel32.GlobalLock, [wt.HGLOBAL], ctypes.c_void_p),
    (kernel32.GlobalUnlock, [wt.HGLOBAL], None),
):
    _func.argtypes = _args
    if _res is not None:
        _func.restype = _res

SHOW_EVENT_NAME = "Local\\mafs.Show"  # zweiter Start signalisiert hierüber: Fenster zeigen
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"

GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW, WS_EX_APPWINDOW, WS_EX_NOACTIVATE = 0x00000080, 0x00040000, 0x08000000
SWP_FLAGS = 0x0001 | 0x0002 | 0x0004 | 0x0010 | 0x0020  # NOSIZE|NOMOVE|NOZORDER|NOACTIVATE|FRAMECHANGED
GA_ROOT = 2
CF_DIB = 8
MOD_ALT, MOD_CONTROL, MOD_NOREPEAT = 0x1, 0x2, 0x4000
WM_HOTKEY, WM_APP, WM_KEYDOWN, WM_SYSKEYDOWN = 0x0312, 0x8000, 0x0100, 0x0104
WH_KEYBOARD_LL, LLKHF_INJECTED = 13, 0x10
KEYEVENTF_KEYUP, KEYEVENTF_UNICODE = 0x2, 0x4

VK_BACK, VK_RETURN, VK_SHIFT, VK_CONTROL, VK_MENU, VK_ESCAPE, VK_SPACE = 0x08, 0x0D, 0x10, 0x11, 0x12, 0x1B, 0x20
VK_PRIOR = 0x21     # Bild auf: Hochstellen (Strg+Umschalt++)
VK_NEXT = 0x22      # Bild ab: mafs mit Suche öffnen
VK_LEFT, VK_DELETE = 0x25, 0x2E
VK_A, VK_V, VK_Z = 0x41, 0x56, 0x5A
VK_OEM_PLUS = 0xBB
VK_F23 = 0x86       # die Copilot-Taste sendet Win + Shift + F23
VK_CAPITAL = 0x14   # Feststelltaste: frei belegbar (fügt eigenen Text ein)
ARROW_PAN = {0x25: (-1, 0), 0x26: (0, 1), 0x27: (1, 0), 0x28: (0, -1)}  # Pfeiltasten -> Koordinatensystem schieben
VK_DUMMY = 0xE8     # unbelegt; verhindert, dass das Loslassen von Win das Startmenü öffnet
RESET_KEYS = {0x0D, 0x09, 0x1B, 0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2E}  # Enter, Tab, Esc, Navigation
MODIFIER_KEYS = {0x10, 0x11, 0x12, 0x14, 0x5B, 0x5C, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5}

# Passwort-Manager markieren ihre Einträge so – die landen nicht im Verlauf
PRIVATE_FORMATS = [user32.RegisterClipboardFormatW(name) for name in (
    "ExcludeClipboardContentFromMonitorProcessing",
    "Clipboard Viewer Ignore",
)]
# Fenster, in die nie eingefügt werden soll (Taskleiste, Tray-Überlauf, Desktop)
IGNORED_CLASSES = {"Shell_TrayWnd", "Shell_SecondaryTrayWnd", "NotifyIconOverflowWindow",
                   "TopLevelWindowForOverflowXamlIsland", "Progman", "WorkerW"}
# OneNote setzt eingefügten Klartext in seiner Standardschrift ein – dort wird stattdessen "getippt"
ONENOTE_APPS = {"onenote.exe", "onenoteim.exe"}
TYPE_MAX_CHARS = 5000

# True: unsichtbaren Platzhalter markieren und nur den hochstellen (OneNote nimmt sonst das Wort davor mit).
# False: altes Verhalten – nur Strg+Umschalt++ senden.
SUPERSCRIPT_PLACEHOLDER = True


# --- Tastendrücke senden (alles über SendInput, je Aktion ein Aufruf) --------

MAFS_MARK = 0x4D414653  # dwExtraInfo eigener Eingaben: der Tasten-Hook lässt sie in Ruhe


def send_input(seq, mark=True):
    """seq: [(vk, scan, flags)] – kommt am Stück und in genau dieser Reihenfolge an."""
    if seq:
        extra = MAFS_MARK if mark else 0
        events = (INPUT * len(seq))(*[INPUT(type=1, ki=KEYBDINPUT(vk, scan, flags, 0, extra))
                                      for vk, scan, flags in seq])
        user32.SendInput(len(seq), events, ctypes.sizeof(INPUT))


def _tap(vk):
    return [(vk, 0, 0), (vk, 0, KEYEVENTF_KEYUP)]


def _with(modifiers, vk):
    """Tastenkombination, z. B. _with([VK_CONTROL], VK_V)."""
    return ([(m, 0, 0) for m in modifiers] + _tap(vk)
            + [(m, 0, KEYEVENTF_KEYUP) for m in reversed(modifiers)])


def _unicode(text):
    """Text als Unicode-Tastendrücke (Emoji = 2 UTF-16-Einheiten); Zeilenumbruch/Tab als echte Tasten."""
    seq = []
    for ch in text.replace("\r\n", "\n").replace("\r", "\n"):
        if ch == "\n":
            seq += _tap(VK_RETURN)
        elif ch == "\t":
            seq += _tap(0x09)
        else:
            data = ch.encode("utf-16-le")
            for i in range(0, len(data), 2):
                unit = int.from_bytes(data[i:i + 2], "little")
                seq += [(0, unit, KEYEVENTF_UNICODE), (0, unit, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)]
    return seq


def send_ctrl(vk):
    send_input(_with([VK_CONTROL], vk))


def send_ctrl_v():
    send_ctrl(VK_V)


def tap_key(vk):
    send_input(_tap(vk))


def type_text(text):
    """Tippt den Text als Unicode-Tastendrücke – übernimmt so exakt die Formatierung am Cursor."""
    seq = _unicode(text)
    for i in range(0, len(seq), 800):
        send_input(seq[i:i + 800])


def replace_typed(count, text):
    """count Zeichen per Rücktaste löschen und text tippen."""
    send_input(_tap(VK_BACK) * count + _unicode(text))


# Programme zum Programmieren: dort bleibt * ein Stern
CODE_APPS = {"windowsterminal.exe", "cmd.exe", "powershell.exe", "pwsh.exe", "code.exe", "python.exe", "pythonw.exe",
             "idle.exe", "pycharm64.exe", "idea64.exe", "devenv.exe", "notepad++.exe", "wt.exe", "conhost.exe",
             "openconsole.exe", "excel.exe", "claude.exe"}
BROWSER_APPS = {"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe", "vivaldi.exe", "arc.exe"}


def send_superscript_shortcut():
    """Bild auf: Hochstellen an/aus – OneNote/Word: Strg+Umschalt++, Browser (Google Docs): Strg+."""
    fg = user32.GetForegroundWindow()
    if process_name(fg) in BROWSER_APPS:
        send_input(_with([VK_CONTROL], 0xBE))  # Google Docs: Strg+. = hochgestellt
        return
    seq = []
    if SUPERSCRIPT_PLACEHOLDER:
        # Null-Breite-Leerzeichen tippen und mit Umschalt+Links markieren: formatiert wird nur diese
        # Markierung, das nächste getippte Zeichen ersetzt sie und übernimmt die Formatierung
        seq += _unicode("​") + _with([VK_SHIFT], VK_LEFT)
    send_input(seq + _with([VK_CONTROL, VK_SHIFT], VK_OEM_PLUS))


def send_dummy_key():
    send_input(_tap(VK_DUMMY))


def force_foreground(hwnd):
    """Fenster in den Vordergrund holen, auch wenn der Auslöser eine abgefangene Taste war
    (Windows erlaubt SetForegroundWindow sonst nur dem Prozess mit der letzten Eingabe)."""
    fg = user32.GetForegroundWindow()
    fg_thread = user32.GetWindowThreadProcessId(fg, None) if fg else 0
    me = kernel32.GetCurrentThreadId()
    attached = bool(fg_thread and fg_thread != me and user32.AttachThreadInput(me, fg_thread, True))
    try:
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
    finally:
        if attached:
            user32.AttachThreadInput(me, fg_thread, False)


def window_pid(hwnd):
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def key_to_char(vk, scan):
    """Welches Zeichen erzeugt diese Taste gerade (inkl. Umschalt/AltGr)? Ändert den Tastaturzustand nicht."""
    state = (ctypes.c_ubyte * 256)()
    for key in (0x10, 0x11, 0x12, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5):
        if user32.GetAsyncKeyState(key) & 0x8000:
            state[key] = 0x80
    if user32.GetKeyState(0x14) & 1:
        state[0x14] = 0x01  # Feststelltaste
    fg = user32.GetForegroundWindow()
    layout = user32.GetKeyboardLayout(user32.GetWindowThreadProcessId(fg, None) if fg else 0)
    buf = ctypes.create_unicode_buffer(8)
    n = user32.ToUnicodeEx(vk, scan, state, buf, 8, 0x4, layout)  # 0x4: Tastaturzustand nicht verändern
    return buf.value[:n] if n > 0 else ""


def process_name(hwnd):
    handle = kernel32.OpenProcess(0x1000, False, window_pid(hwnd))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(260)
        size = wt.DWORD(260)
        return os.path.basename(buf.value).lower() if kernel32.QueryFullProcessImageNameW(
            handle, 0, buf, ctypes.byref(size)) else ""
    finally:
        kernel32.CloseHandle(handle)


# --- Hoch-/Tiefgestelltes beim Kopieren erhalten (OneNote: f<sup>-1</sup> -> f⁻¹) -------------
CF_HTML = user32.RegisterClipboardFormatW("HTML Format")
_GetClipboardData = ctypes.WINFUNCTYPE(wt.HANDLE, wt.UINT)(("GetClipboardData", user32))
_GlobalSize = ctypes.WINFUNCTYPE(ctypes.c_size_t, wt.HGLOBAL)(("GlobalSize", kernel32))
SUP_MAP = str.maketrans("0123456789+-−=()niabcdefghjklmoprstuvwxyzABDEGHIJKLMNOPRTUVW",
                        "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁻⁼⁽⁾ⁿⁱᵃᵇᶜᵈᵉᶠᵍʰʲᵏˡᵐᵒᵖʳˢᵗᵘᵛʷˣʸᶻᴬᴮᴰᴱᴳᴴᴵᴶᴷᴸᴹᴺᴼᴾᴿᵀᵁⱽᵂ")
SUB_MAP = str.maketrans("0123456789+-−=()aehijklmnoprstuvx", "₀₁₂₃₄₅₆₇₈₉₊₋₋₌₍₎ₐₑₕᵢⱼₖₗₘₙₒₚᵣₛₜᵤᵥₓ")


_SetClipboardData = ctypes.WINFUNCTYPE(wt.HANDLE, wt.UINT, wt.HANDLE)(("SetClipboardData", user32))


def set_clipboard_html(text, font="Calibri"):
    """Text + 'HTML Format' mit fester Schrift in die Zwischenablage."""
    import html as _html
    fragment = f'<span style="font-family:{font}">{_html.escape(text)}</span>'
    pre, post = "<html><body><!--StartFragment-->", "<!--EndFragment--></body></html>"
    head = "Version:0.9\r\nStartHTML:{:010d}\r\nEndHTML:{:010d}\r\nStartFragment:{:010d}\r\nEndFragment:{:010d}\r\n"
    hb = len(head.format(0, 0, 0, 0).encode())
    frag = fragment.encode("utf-8")
    sf = hb + len(pre.encode())
    ef = sf + len(frag)
    data_html = head.format(hb, ef + len(post.encode()), sf, ef).encode() + pre.encode() + frag + post.encode() + b"\0"
    for _ in range(20):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.01)
    else:
        return False
    try:
        user32.EmptyClipboard()
        for fmt, data in ((CF_HTML, data_html), (13, text.encode("utf-16-le") + b"\0\0")):
            handle = kernel32.GlobalAlloc(0x0002, len(data))
            ctypes.memmove(kernel32.GlobalLock(handle), data, len(data))
            kernel32.GlobalUnlock(handle)
            _SetClipboardData(fmt, handle)
    finally:
        user32.CloseClipboard()
    return True


CF_MATHML = user32.RegisterClipboardFormatW("MathML")
CF_MATHML_P = user32.RegisterClipboardFormatW("MathML Presentation")
LABEL_ARROWS = {"<==>": "⟺", "==>": "⟹", "<==": "⟸", "-->": "⟶", "<--": "⟵", "<=>": "⇔", "=>": "⇒", "<=": "⇐", "->": "→", "<-": "←", "<->": "↔", "==": "=", "=": "=",
                "⇔": "⇔", "⇒": "⇒", "⇐": "⇐", "→": "→", "←": "←", "↔": "↔"}
# Brüche mit Variablen: Zähler/Nenner = Zahl oder höchstens 2 Buchstaben (x/2, a/b, dx/dt, km/h – nicht „und/oder“)
_VAR_FRACTION = re.compile(r"([A-Za-z]{1,2}|\d+(?:,\d+)?)/([A-Za-z]{1,2}|\d+(?:,\d+)?)")


def _mfrac(num, den):
    tag = lambda t: f"<mml:mn>{t}</mml:mn>" if t.replace(",", "").isdigit() else f"<mml:mi>{t}</mml:mi>"
    return f"<mml:mfrac>{tag(num)}{tag(den)}</mml:mfrac>"


def small_fraction(num, den):
    """'x/y' -> 'ˣ⁄ᵧ' (nur wenn alle Zeichen hoch/tief existieren), sonst None."""
    if all(c in mapping_keys(SUP_MAP) for c in num) and all(c in mapping_keys(SUB_MAP) for c in den):
        return num.translate(SUP_MAP) + "⁄" + den.translate(SUB_MAP)
    return None


PLAIN_ARROWS = {"=>": "⇒", "<=>": "⇔", "==>": "⟹", "<==>": "⟺"}
# „=(“ nur ohne Leerzeichen dazwischen (und nicht als Teil von <=, >=, != …): x = (a+b) bleibt normal
_LABEL_RE = re.compile(r"(<==>|==>|<==|-->|<--|<=>|<->|=>|<=|->|<-|==|(?<![<>!:=])=|[⇔⇒⇐→←↔⟹⟸⟺⟶⟵])\(([^()]{1,30})$")
# Quantoren wie in der Vorlesung: /A(a∈G) -> ⋀ mit „a∈G“ darunter, /E(x∈ℕ) -> ⋁
_QUANT_RE = re.compile(r"/([AE])\(([^()]{1,40})$")
QUANTORS = {"A": "⋀", "E": "⋁"}
# „=>(“ … noch ohne „)“ – man schreibt gerade die Begründung (auch /A( und /E()
_OPEN_LABEL_RE = re.compile(r"(/[AE]|<==>|==>|<==|-->|<--|<=>|<->|=>|<=|->|<-|==|(?<![<>!:=])=|[⇔⇒⇐→←↔⟹⟸⟺⟶⟵])\([^()]{0,30}$")


ENCLOSE = {"\u20de": "box", "\u20dd": "circle"}  # Zeichen + umschließendes Zeichen -> Rahmen/Kreis
_ENCLOSED_RE = re.compile("(.)([\u20de\u20dd])")


def enclosed_mathml(text, plain_tag="mtext"):
    """Text -> MathML; „<⃞“ / „∼⃝“ werden zu normal großem Zeichen mit Rahmen bzw. Kreis."""
    import html as _html
    out, pos = [], 0
    for m in _ENCLOSED_RE.finditer(text):
        if m.start() > pos:
            out.append(f"<mml:{plain_tag}>{_html.escape(text[pos:m.start()])}</mml:{plain_tag}>")
        out.append(f'<mml:menclose notation="{ENCLOSE[m.group(2)]}"><mml:mo>{_html.escape(m.group(1))}</mml:mo>'
                   '</mml:menclose>')
        pos = m.end()
    if pos < len(text):
        out.append(f"<mml:{plain_tag}>{_html.escape(text[pos:])}</mml:{plain_tag}>")
    return "<mml:mrow>" + "".join(out) + "</mml:mrow>" if len(out) != 1 else out[0]


def enclosed_html(text):
    """Für Word/Google Docs & Co.: Zeichen mit Rahmen als HTML (normal groß, dünner Rahmen)."""
    import html as _html
    out, pos = [], 0
    for m in _ENCLOSED_RE.finditer(text):
        out.append(_html.escape(text[pos:m.start()]))
        radius = "50%" if m.group(2) == "\u20dd" else "0"
        out.append(f'<span style="border:1px solid currentColor;border-radius:{radius};padding:0 2px">'
                   f'{_html.escape(m.group(1))}</span>')
        pos = m.end()
    return "".join(out) + _html.escape(text[pos:])


def quantor_mathml(symbol, label):
    """⋀/⋁ groß mit der Variablen (z. B. „a,b∈M“) direkt darunter – wie an der Tafel."""
    import html as _html
    # Basis als <mi>: sonst macht OneNote daraus einen n-stelligen Operator mit leerem Kästchen ⬚
    return f'<mml:munder><mml:mi>{_html.escape(symbol)}</mml:mi>{math_tokens(label)}</mml:munder>'


def math_tokens(text):
    """„a,b∈M“ -> <mi>a</mi><mo>,</mo>… (Buchstaben kursiv, Zeichen als Operatoren, wie OneNote selbst)."""
    import html as _html
    out = []
    for tok in re.findall(r"\d+(?:[.,]\d+)?|[^\W\d_]|\S", text):
        tag = "mn" if tok[0].isdigit() else "mi" if tok.isalpha() else "mo"
        out.append(f"<mml:{tag}>{_html.escape(tok)}</mml:{tag}>")
    return "<mml:mrow>" + "".join(out) + "</mml:mrow>"


def set_clipboard_mathml(symbol, label=None, inner=None):
    """Formel als MathML (OneNote baut daraus eine Formel in Cambria Math) + Symbol als Text-Ersatz.
    label: Beschriftung über dem Symbol (Pfeil mit Begründung); ohne label nur das Symbol."""
    import html as _html
    label = label.replace("~", "∼") if label else label  # „~“ ist in OneNote-Formeln ein Leerzeichen
    if inner is None:
        inner = (f'<mml:mover><mml:mo>{_html.escape(symbol)}</mml:mo>{enclosed_mathml(label)}</mml:mover>'
                 if label else f'<mml:mo>{_html.escape(symbol)}</mml:mo>')
    mml = (f'<mml:math xmlns:mml="http://www.w3.org/1998/Math/MathML">{inner}</mml:math>').encode("utf-8") + b"\0"
    text = symbol.encode("utf-16-le") + b"\0\0"  # nur das Symbol als Ersatz – sonst nimmt OneNote den Text
    for _ in range(20):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.01)
    else:
        return False
    try:
        user32.EmptyClipboard()
        for fmt, data in ((CF_MATHML, mml), (CF_MATHML_P, mml), (13, text)):
            handle = kernel32.GlobalAlloc(0x0002, len(data))
            ctypes.memmove(kernel32.GlobalLock(handle), data, len(data))
            kernel32.GlobalUnlock(handle)
            _SetClipboardData(fmt, handle)
    finally:
        user32.CloseClipboard()
    return True


def set_clipboard_fragment(text, fragment):
    """Text + ein vorhandenes HTML-Fragment (Originalformatierung) in die Zwischenablage."""
    pre, post = "<html><body><!--StartFragment-->", "<!--EndFragment--></body></html>"
    head = "Version:0.9\r\nStartHTML:{:010d}\r\nEndHTML:{:010d}\r\nStartFragment:{:010d}\r\nEndFragment:{:010d}\r\n"
    hb = len(head.format(0, 0, 0, 0).encode())
    frag = fragment.encode("utf-8")
    sf = hb + len(pre.encode())
    ef = sf + len(frag)
    data_html = head.format(hb, ef + len(post.encode()), sf, ef).encode() + pre.encode() + frag + post.encode() + b"\0"
    for _ in range(20):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.01)
    else:
        return False
    try:
        user32.EmptyClipboard()
        for fmt, data in ((CF_HTML, data_html), (13, text.encode("utf-16-le") + b"\0\0")):
            handle = kernel32.GlobalAlloc(0x0002, len(data))
            ctypes.memmove(kernel32.GlobalLock(handle), data, len(data))
            kernel32.GlobalUnlock(handle)
            _SetClipboardData(fmt, handle)
    finally:
        user32.CloseClipboard()
    return True


_gdi32 = ctypes.WinDLL("gdi32")


@functools.lru_cache(maxsize=1024)
def font_has_char(ch, face="Calibri"):
    """Hat die Schrift ein Zeichen für ch? (GDI GetGlyphIndicesW, fehlend = 0xFFFF)"""
    if ch.isascii():
        return True
    hdc = user32.GetDC(None)
    try:
        font = _gdi32.CreateFontW(-20, 0, 0, 0, 400, 0, 0, 0, 1, 0, 0, 0, 0, ctypes.c_wchar_p(face))
        old = _gdi32.SelectObject(hdc, font)
        out = (wt.WORD * len(ch))()
        _gdi32.GetGlyphIndicesW(hdc, ctypes.c_wchar_p(ch), len(ch), out, 1)  # 1 = GGI_MARK_NONEXISTING_GLYPHS
        _gdi32.SelectObject(hdc, old)
        _gdi32.DeleteObject(font)
        return all(g != 0xFFFF for g in out)
    finally:
        user32.ReleaseDC(None, hdc)


def shift_pressed():
    return bool(user32.GetAsyncKeyState(0x10) & 0x8000)


def get_clipboard_html():
    """Fragment aus 'HTML Format' der Zwischenablage (oder None)."""
    if not user32.IsClipboardFormatAvailable(CF_HTML):
        return None
    for _ in range(10):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.02)
    else:
        return None
    try:
        handle = _GetClipboardData(CF_HTML)
        if not handle:
            return None
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return None
        try:
            raw = ctypes.string_at(ptr, _GlobalSize(handle))
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()
    text = raw.split(b"\0", 1)[0].decode("utf-8", "replace")
    m = re.search(r"<!--StartFragment-->(.*)<!--EndFragment-->", text, re.S)
    return m.group(1) if m else text


def _script_segments(fragment):
    """HTML -> [(text, 'sup'|'sub'|'')] – erkennt <sup>/<sub> und vertical-align:super/sub."""
    import html as _html
    out, stack = [], []
    for tag, body in re.findall(r"(<[^>]+>)|([^<]+)", fragment):
        if body:
            kind = next((k for k in reversed(stack) if k), "")
            out.append((_html.unescape(body), kind))
            continue
        m = re.match(r"<\s*(/)?\s*([a-zA-Z0-9]+)([^>]*)>", tag)
        if not m:
            continue
        closing, name, attrs = m.group(1), m.group(2).lower(), m.group(3).lower()
        if name in ("br", "img", "meta", "hr") or attrs.rstrip().endswith("/"):
            continue
        if closing:
            if stack:
                stack.pop()
            continue
        kind = name if name in ("sup", "sub") else ""
        if re.search(r"vertical-align\s*:\s*super", attrs):
            kind = "sup"
        elif re.search(r"vertical-align\s*:\s*sub", attrs):
            kind = "sub"
        stack.append(kind)
    return out


def apply_html_scripts(plain, fragment):
    """Im reinen Text die hoch-/tiefgestellten Stellen aus dem HTML durch Unicode-Zeichen ersetzen."""
    if not fragment or not re.search(r"<su[pb]|vertical-align\s*:\s*su[pb]", fragment, re.I):
        return plain
    result, pos = [], 0
    for text, kind in _script_segments(fragment):
        chunk = text.replace("\r\n", "\n").replace("\xa0", " ")
        if not chunk.strip() and kind:
            continue
        probe = chunk.strip() if kind else chunk
        if not probe:
            continue
        at = plain.find(probe, pos)
        if at < 0 or (kind and at - pos > 200):
            continue
        if kind:
            mapping = SUP_MAP if kind == "sup" else SUB_MAP
            converted = probe.translate(mapping)
            if converted != probe and all(c in mapping_keys(mapping) or c == " " for c in probe):  # nur ganz umwandelbar
                result.append(plain[pos:at])
                result.append(converted)
                pos = at + len(probe)
                continue
        result.append(plain[pos:at + len(probe)])
        pos = at + len(probe)
    result.append(plain[pos:])
    return "".join(result)


def script_token(token):
    """'x_1' -> 'x₁', 'a_(n+1)' -> 'aₙ₊₁', 'f^-1' -> 'f⁻¹', 'x^2' -> 'x²'; None, wenn nicht alles umwandelbar."""
    m = re.fullmatch(r"(.*?[^_^\s])([_^])\(?([^()_^\s]+)\)?", token)
    if not m:
        return None
    mapping = SUB_MAP if m.group(2) == "_" else SUP_MAP
    if not all(c in mapping_keys(mapping) for c in m.group(3)):
        return None
    return m.group(1) + m.group(3).translate(mapping)


def mapping_keys(mapping):
    return {chr(k) for k in mapping}


def set_clipboard_image(img):
    """Bild als CF_DIB (Bitmap ohne Dateikopf) in die Zwischenablage legen."""
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "BMP")
    data = buf.getvalue()[14:]
    for _ in range(20):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.02)
    else:
        return False
    try:
        user32.EmptyClipboard()
        handle = kernel32.GlobalAlloc(0x0002, len(data))  # GMEM_MOVEABLE
        ctypes.memmove(kernel32.GlobalLock(handle), data, len(data))
        kernel32.GlobalUnlock(handle)
        user32.SetClipboardData(CF_DIB, handle)
    finally:
        user32.CloseClipboard()
    return True


def autostart_command():
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --tray'
    pythonw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    exe = pythonw if os.path.exists(pythonw) else sys.executable
    return f'"{exe}" "{os.path.abspath(__file__)}" --tray'


def autostart_enabled():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            winreg.QueryValueEx(key, APP_NAME)
        return True
    except OSError:
        return False


def set_autostart(enabled):
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, autostart_command())
        else:
            try:
                winreg.DeleteValue(key, APP_NAME)
            except FileNotFoundError:
                pass


def make_icon(size=64):
    """Tray-/Programm-Icon: blaues Quadrat mit Klemmbrett."""
    s = size / 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([1 * s, 1 * s, 63 * s, 63 * s], radius=14 * s, fill=(59, 142, 208, 255))
    d.rounded_rectangle([16 * s, 13 * s, 48 * s, 54 * s], radius=4 * s, fill=(255, 255, 255, 255))
    d.rounded_rectangle([24 * s, 8 * s, 40 * s, 19 * s], radius=3 * s, fill=(22, 62, 102, 255))
    for top, right in ((27, 41), (35, 41), (43, 34)):
        d.rounded_rectangle([22 * s, top * s, right * s, (top + 3) * s], radius=1.5 * s, fill=(59, 142, 208, 255))
    return img


def _longest_prefix(text, font, width):
    lo, hi = 1, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if font.measure(text[:mid]) <= width:
            lo = mid
        else:
            hi = mid - 1
    return lo


def fit_preview(text, font, width, max_lines=PREVIEW_LINES):
    """Bricht den Text selbst um und kürzt sauber mit '…', statt mitten in einer Zeile abzuschneiden."""
    lines = []
    truncated = len(text) > 2000
    for para in text[:2000].replace("\t", "    ").splitlines():
        if not para.strip():
            continue
        line = ""
        for word in para.rstrip().split(" "):
            candidate = f"{line} {word}" if line else word
            if font.measure(candidate) <= width:
                line = candidate
                continue
            if line:
                lines.append(line)
            line = word
            while font.measure(line) > width and len(lines) <= max_lines:  # überlange URLs/Pfade
                cut = _longest_prefix(line, font, width)
                lines.append(line[:cut])
                line = line[cut:]
            if len(lines) > max_lines:
                break
        lines.append(line)
        if len(lines) > max_lines:
            break

    if (len(lines) > max_lines or truncated) and lines:
        lines = lines[:max_lines]
        last = lines[-1]
        while last and font.measure(last + " …") > width:
            last = last[:-1]
        lines[-1] = last.rstrip() + " …"
    return "\n".join(lines)



# --- Symbolnamen für die Suche ----------------------------------------------
# Zuerst die eigene Liste (genau diese Zeichen), danach weitere gängige Mathe-Zeichen.
SYMBOL_NAMES = {
    "¬": "Negation nicht",
    "^": "Konjunktion und",
    "v": "Disjunktion oder",
    "->": "Subjunktion Pfeil wenn dann",
    "<->": "Bijunktion Doppelpfeil genau dann",
    "∈": "Element",
    "∉": "kein Element nicht Element",
    "∅": "leere Menge",
    "ℕ": "natürliche Zahlen",
    "ℕ₀": "natürliche Zahlen mit 0 null",
    "ℤ": "ganze Zahlen",
    "ℚ": "rationale Zahlen",
    "ℝ": "reelle Zahlen",
    "⋀": "Allquantor für alle",
    "⋁": "Existenzquantor es existiert",
    "≠": "ungleich nicht gleich",
    "⊆": "Teilmenge",
    "⊇": "Teilmenge umgekehrt Obermenge",
    "⊊": "echte Teilmenge",
    "∪": "Vereinigung",
    "∩": "Schnittmenge Schnitt",
    "\\": "Differenzmenge ohne Backslash",
    "≥": "größer gleich",
    "≤": "kleiner gleich",
    "∗": "Verknüpfung Stern",
    "∼\u20dd": "umkreiste Tilde Tilde im Kreis Verknüpfung Kreis",
    "⊞": "Plus im Quadrat Quadrat Plus Verknüpfung Kasten Addition im Kasten",
    "⊟": "Minus im Quadrat Quadrat Minus Verknüpfung Kasten",
    "⊠": "Mal im Quadrat Quadrat Kreuz Verknüpfung Kasten Multiplikation im Kasten mal Kasten",
    "⊡": "Punkt im Quadrat Quadrat Punkt Verknüpfung Kasten Multiplikation im Kasten mal Kasten",
    "<\u20de": "kleiner im Kasten kleiner im Quadrat Quadrat Kasten Ordnung Relation",
    ">\u20de": "größer im Kasten größer im Quadrat Quadrat Kasten Ordnung Relation",
    # weitere gängige Zeichen
    "ℂ": "komplexe Zahlen", "ℙ": "Primzahlen", "∀": "für alle Allquantor", "∃": "existiert Existenzquantor",
    "∄": "existiert nicht", "∧": "und Konjunktion", "∨": "oder Disjunktion", "⊕": "exklusives oder xor",
    "⇒": "Implikation folgt daraus", "⇐": "folgt aus", "⇔": "Äquivalenz genau dann wenn",
    "→": "Pfeil rechts Abbildung", "←": "Pfeil links", "↔": "Doppelpfeil", "↦": "wird abgebildet auf Mapsto",
    "↑": "Pfeil hoch", "↓": "Pfeil runter", "⊂": "echte Teilmenge", "⊃": "Obermenge", "⊄": "keine Teilmenge",
    "∋": "enthält als Element", "△": "symmetrische Differenz Dreieck", "×": "kartesisches Produkt mal Kreuz",
    "≈": "ungefähr circa", "≡": "identisch kongruent äquivalent", "≢": "nicht identisch", "≅": "isomorph kongruent",
    "∼": "ähnlich Tilde", "≃": "asymptotisch gleich", "∝": "proportional", "≪": "viel kleiner", "≫": "viel größer",
    "<": "kleiner", ">": "größer", "≔": "definiert als", "≝": "per Definition gleich",
    "±": "plus minus", "∓": "minus plus", "·": "mal Punkt Malpunkt", "÷": "geteilt durch", "∕": "Bruchstrich",
    "√": "Wurzel Quadratwurzel", "∛": "Kubikwurzel dritte Wurzel", "∞": "unendlich", "∑": "Summe Summenzeichen",
    "∏": "Produkt Produktzeichen", "∫": "Integral", "∬": "Doppelintegral", "∮": "Kurvenintegral Ringintegral",
    "∂": "partielle Ableitung partiell", "∇": "Nabla Gradient", "Δ": "Delta Differenz", "′": "Strich Ableitung",
    "∘": "Verkettung Komposition Kringel", "⊥": "senkrecht orthogonal falsch", "∥": "parallel", "∠": "Winkel",
    "°": "Grad", "%": "Prozent", "‰": "Promille", "|": "teilt Betrag senkrechter Strich", "∤": "teilt nicht",
    "⌊": "abrunden Gaußklammer unten", "⌈": "aufrunden Gaußklammer oben", "⟨": "spitze Klammer links",
    "⟩": "spitze Klammer rechts", "∴": "also folglich", "∵": "weil", "□": "qed Beweisende Quadrat", "∎": "qed Beweisende",
    "⊤": "wahr top", "⊢": "ableitbar", "⊨": "folgt semantisch", "ℵ": "Aleph", "ℏ": "h quer", "℘": "Potenzmenge Weierstrass",
    "⁰": "hoch 0", "¹": "hoch 1", "²": "hoch 2 Quadrat", "³": "hoch 3 Kubik", "⁴": "hoch 4", "ⁿ": "hoch n",
    "⁻¹": "hoch minus 1 Inverse", "₀": "Index 0", "₁": "Index 1", "₂": "Index 2", "ₙ": "Index n",
    "½": "ein halb", "⅓": "ein drittel", "¼": "ein viertel", "¾": "drei viertel",
    "α": "alpha", "β": "beta", "γ": "gamma", "δ": "delta", "ε": "epsilon", "ζ": "zeta", "η": "eta", "θ": "theta",
    "ι": "iota", "κ": "kappa", "λ": "lambda", "μ": "my mu", "ν": "ny nu", "ξ": "xi", "π": "pi", "ρ": "rho",
    "σ": "sigma", "τ": "tau", "υ": "ypsilon", "φ": "phi", "χ": "chi", "ψ": "psi", "ω": "omega",
    "Γ": "Gamma groß", "Θ": "Theta groß", "Λ": "Lambda groß", "Ξ": "Xi groß", "Π": "Pi groß", "Σ": "Sigma groß",
    "Φ": "Phi groß", "Ψ": "Psi groß", "Ω": "Omega groß",
}


def _norm(text):
    text = text.lower()
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        text = text.replace(a, b)
    return text


@functools.lru_cache(maxsize=4096)
def symbol_names(text):
    """Deutsche Namen (aus SYMBOL_NAMES) und englische Unicode-Namen eines kurzen Textes."""
    if text in SYMBOL_NAMES:  # bekannte Einträge (auch "->" usw.) nur über ihren eigenen Namen
        names = [SYMBOL_NAMES[text]] + [unicodedata.name(ch, "") for ch in text if not ch.isascii()]
        return _norm(" ".join(names))
    names = []
    for ch in text:
        names.append(SYMBOL_NAMES.get(ch, ""))
        if not ch.isascii():
            names.append(unicodedata.name(ch, ""))
    return _norm(" ".join(names))


def matches(text, query):
    """Treffer im Text selbst oder – bei kurzen Texten wie Symbolen – in den Symbolnamen."""
    if not query:
        return True
    stripped = text.strip()
    if query in _norm(text):
        return True
    if len(stripped) > 10:
        return False
    return name_match(symbol_names(stripped), query) or (len(query) >= 2 and symbol_initials(stripped).startswith(query))


def symbol_initials(text):
    """Anfangsbuchstaben der Symbolnamen einer Zeichenfolge: "∈ℕ" -> "en" (Element, natürliche Zahlen)."""
    parts = []
    for ch in text:
        name = SYMBOL_NAMES.get(ch)
        if name:
            parts.append(_norm(name)[0])
        elif not ch.isspace():
            return ""  # nur reine Symbolfolgen bekommen ein Kürzel
    return "".join(parts) if len(parts) >= 2 else ""


def similarity(text, query):
    """Wie nah kommt die Suche einem Wort im Text? 0…1 – fängt Tippfehler wie "ratonal" ab."""
    best = 0.0
    for word in re.findall(r"\w+", text):
        for candidate in (word, word[:len(query)], word[:len(query) + 1]):
            if candidate:
                best = max(best, difflib.SequenceMatcher(None, query, candidate).ratio())
    return best


@functools.lru_cache(maxsize=4096)
def symbol_label(text):
    """Anzeigename für Symbol-Kacheln (bekanntes Symbol oder kurzer Text mit Sonderzeichen), sonst ''."""
    text = text.strip()
    name = SYMBOL_NAMES.get(text)
    if not name and 0 < len(text) <= 3 and not text.isascii():
        name = " / ".join(SYMBOL_NAMES.get(ch) or unicodedata.name(ch, "").title() for ch in text if not ch.isspace())
    return f"{name[:1].upper()}{name[1:]}" if name else ""


def name_match(names, query):
    """Symbolnamen passen nur am Wortanfang ("ungl" -> ungleich, aber "p" nicht -> "Subjunktion")."""
    return (" " + names).find(" " + query) >= 0


# --- Text-Kürzel (überall: Kürzel + Leertaste -> Symbol) --------------------
SHORTCUTS = {
    "/in": "∈", "/nin": "∉", "/empty": "∅", "/N": "ℕ", "/N0": "ℕ₀", "/Z": "ℤ", "/Q": "ℚ", "/R": "ℝ", "/C": "ℂ",
    "/sub": "⊆", "/sup": "⊇", "/ssub": "⊊", "/ssup": "⊋", "/cup": "∪", "/cap": "∩", "/setminus": "\\",
    "/neq": "≠", "/leq": "≤", "/geq": "≥", "/approx": "≈", "/equiv": "≡", "/not": "¬", "/and": "∧", "/or": "∨",
    "/all": "⋀", "/ex": "⋁", "/forall": "∀", "/exists": "∃", "/to": "→", "/gets": "←", "/impl": "⇒", "/iff": "⇔",
    "/mapsto": "↦", "/circ": "∘", "/Inv": "⁻¹", "/oo": "∞", "/sum": "∑", "/prod": "∏", "/Int": "∫", "/partial": "∂",
    "/nabla": "∇", "/sqrt": "√", "/pm": "±", "/cdot": "·", "/times": "×", "/div": "÷", "/deg": "°", "/ast": "∗",
    "/alpha": "α", "/beta": "β", "/gamma": "γ", "/delta": "δ", "/epsilon": "ε", "/zeta": "ζ", "/eta": "η",
    "/theta": "θ", "/iota": "ι", "/kappa": "κ", "/lambda": "λ", "/mu": "μ", "/nu": "ν", "/xi": "ξ", "/pi": "π",
    "/rho": "ρ", "/sigma": "σ", "/tau": "τ", "/phi": "φ", "/chi": "χ", "/psi": "ψ", "/omega": "ω",
    "/Gamma": "Γ", "/Delta": "Δ", "/Theta": "Θ", "/Lambda": "Λ", "/Pi": "Π", "/Sigma": "Σ", "/Phi": "Φ",
    "/Psi": "Ψ", "/Omega": "Ω", "/otilde": "∼\u20dd", "/sim": "∼",
    "/splus": "⊞", "/sminus": "⊟", "/stimes": "⊠", "/sdot": "⊡", "/slt": "<\u20de", "/sgt": ">\u20de",
}
SHORTCUT_OF = {}
for _key, _symbol in SHORTCUTS.items():
    SHORTCUT_OF.setdefault(_symbol, _key)


# --- Automatische Brüche (2/3 + Leertaste -> ⅔) -------------------------------
VULGAR_FRACTIONS = {"1/2": "½", "1/3": "⅓", "2/3": "⅔", "1/4": "¼", "3/4": "¾", "1/5": "⅕", "2/5": "⅖",
                    "3/5": "⅗", "4/5": "⅘", "1/6": "⅙", "5/6": "⅚", "1/7": "⅐", "1/8": "⅛", "3/8": "⅜",
                    "5/8": "⅝", "7/8": "⅞", "1/9": "⅑", "1/10": "⅒"}


def unicode_fraction(token):
    """'2/3' -> '⅔', '17/23' -> '¹⁷⁄₂₃', sonst None."""
    m = re.fullmatch(r"(\d{1,4})/(\d{1,4})", token)
    if not m:
        return None
    return VULGAR_FRACTIONS.get(token) or (m.group(1).translate(str.maketrans("0123456789", "⁰¹²³⁴⁵⁶⁷⁸⁹"))
                                           + "⁄" + m.group(2).translate(str.maketrans("0123456789", "₀₁₂₃₄₅₆₇₈₉")))


# --- Mini-Rechner (Suche mit "=") --------------------------------------------
CALC_FUNCS = {"sin": math.sin, "cos": math.cos, "tan": math.tan, "asin": math.asin, "acos": math.acos,
              "atan": math.atan, "sqrt": math.sqrt, "ln": math.log, "log": math.log10, "exp": math.exp,
              "abs": abs, "round": round, "fact": math.factorial}
CALC_CONSTS = {"pi": math.pi, "e": math.e}


def _calc_node(node, env=None):
    if isinstance(node, ast.Expression):
        return _calc_node(node.body, env)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.Name) and env and node.id in env:
        return env[node.id]
    if isinstance(node, ast.Name) and node.id in CALC_CONSTS:
        return CALC_CONSTS[node.id]
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        value = _calc_node(node.operand, env)
        return -value if isinstance(node.op, ast.USub) else value
    if isinstance(node, ast.BinOp):
        left, right = _calc_node(node.left, env), _calc_node(node.right, env)
        if isinstance(node.op, ast.Pow) and abs(right) > 1000:
            raise ValueError("zu groß")
        ops = {ast.Add: lambda a, b: a + b, ast.Sub: lambda a, b: a - b, ast.Mult: lambda a, b: a * b,
               ast.Div: lambda a, b: a / b, ast.Pow: lambda a, b: a ** b, ast.Mod: lambda a, b: a % b}
        for kind, func in ops.items():
            if isinstance(node.op, kind):
                return func(left, right)
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in CALC_FUNCS
            and not node.keywords and len(node.args) <= 2):
        args = [_calc_node(arg, env) for arg in node.args]
        if node.func.id == "fact" and (args[0] > 170 or args[0] != int(args[0])):
            raise ValueError("Fakultät")
        return CALC_FUNCS[node.func.id](*([int(a) for a in args] if node.func.id == "fact" else args))
    raise ValueError("nicht erlaubt")


def calculate(expression):
    """Rechnet sicher (nur Zahlen, Grundrechenarten, ^, !, Whitelist-Funktionen). Ergebnis als Text oder None."""
    expr = expression.strip().replace(" ", "")
    if not expr:
        return None
    expr = re.sub(r"(\d),(\d)", r"\1.\2", expr)  # deutsches Komma
    for a, b in (("^", "**"), ("·", "*"), ("×", "*"), ("÷", "/"), ("π", "pi"), ("√", "sqrt")):
        expr = expr.replace(a, b)
    expr = re.sub(r"(\d+)!", r"fact(\1)", expr)
    try:
        value = _calc_node(ast.parse(expr, mode="eval"))
    except Exception:
        return None
    if isinstance(value, complex) or value != value or value in (float("inf"), float("-inf")):
        return None
    if float(value).is_integer() and abs(value) < 1e15:
        return str(int(value))
    text = f"{value:.10f}".rstrip("0").rstrip(".")
    return text.replace(".", ",")


# --- Koordinatensystem: Punkte parsen, zeichnen, als Bild in die Zwischenablage -------
_NUM = r"[-−]?\d+(?:[.,]\d+)?"
SUBSCRIPT_DIGITS = str.maketrans("0123456789", "₀₁₂₃₄₅₆₇₈₉")


def _num(text):
    return float(text.replace("−", "-").replace(",", "."))


def fmt_num(value):
    """Zahl mit deutschem Komma, ohne überflüssige Nullen."""
    if abs(value - round(value)) < 1e-9:
        return str(int(round(value)))
    return f"{value:.4f}".rstrip("0").rstrip(".").replace(".", ",")


def parse_point(text):
    """Punkte: 'A(1|2)', 'A 1/2', 'A 1 2', '3(1|2)', '(1|2)', '(1, 2)', '1/2', '1 2', 'B(-1,5|3)' -> ("point", name, x, y)
    Funktionen: 'f(x)=x²', 'g(x) = sin(2x)', 'y = 1/x' -> ("function", name, ausdruck)
    Bereich: 'x -5..5' / 'y 0..8' -> ("range", achse, a, b). Sonst None."""
    t = text.strip()
    m = re.fullmatch(r"(?:([A-Za-zÄÖÜäöü][\w']*)\s*\(\s*x\s*\)|y)\s*=\s*(.+)", t)
    if m and compile_function(m.group(2)):
        return ("function", m.group(1) or "", m.group(2).strip())
    # Kurven mit x und y: 'x²+y²=4', 'k: y² = x', 'x²+y² ≤ 4'
    m = re.fullmatch(r"(?:([A-Za-z]\w*)\s*:\s*)?(.*[<>=≤≥].*)", t)
    if m and "y" in m.group(2) and compile_curve(m.group(2)):
        return ("curve", m.group(1) or "", m.group(2).strip())
    if m and re.search(r"[<>=≤≥]", t):
        return None
    m = re.fullmatch(rf"([xyXY])\s*:?\s*({_NUM})\s*\.\.\s*({_NUM})", t)
    if m:
        a, b = sorted((_num(m.group(2)), _num(m.group(3))))
        return ("range", m.group(1).lower(), a, b) if b > a else None
    m = re.fullmatch(r"([^\s(|;/]+)?\s*\((.*)\)", t)
    if m:
        name, inner = (m.group(1) or ""), m.group(2).strip()
    else:
        # "A 1/2", "3 1|2", "A 1 2" -> Name + Koordinaten; "1 2" / "1/2" -> ohne Namen
        m = re.fullmatch(rf"(\S+)\s+({_NUM}\s*[|;/]\s*{_NUM}|{_NUM}\s+{_NUM})", t)
        name, inner = m.groups() if m else ("", t)
    if any(sep in inner for sep in "|;/"):
        parts = re.split(r"\s*[|;/]\s*", inner)
    elif ", " in inner:
        parts = inner.split(", ")
    elif inner.count(",") == 1 and "(" in t:
        parts = inner.split(",")
    else:
        parts = inner.split()
    parts = [p.strip() for p in parts if p.strip()]
    if len(parts) != 2 or not all(re.fullmatch(_NUM, p) for p in parts):
        return None
    return ("point", name, _num(parts[0]), _num(parts[1]))

# --- Funktionen für das Koordinatensystem ------------------------------------
SUPERSCRIPT_TO_ASCII = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁻", "0123456789-")
ASCII_TO_SUPERSCRIPT = str.maketrans("0123456789-", "⁰¹²³⁴⁵⁶⁷⁸⁹⁻")
_TOKEN = re.compile(r"\d+(?:\.\d+)?|[A-Za-z_]+|\*\*|[()+\-*/%,]")


def _insert_implicit_mult(expr):
    """2x -> 2*x, 3(x+1) -> 3*(x+1), x(x-1) -> x*(x-1), (x+1)(x-1) -> (x+1)*(x-1), 2sin(x) -> 2*sin(x), xy -> x*y."""
    tokens = _TOKEN.findall(expr)
    if "".join(tokens) != expr.replace(" ", ""):
        return None  # unbekannte Zeichen
    tokens = [part for tok in tokens for part in (list(tok) if re.fullmatch(r"[xy]{2,}", tok) else [tok])]
    out = []
    for tok in tokens:
        if out:
            prev = out[-1]
            prev_value = prev[0].isdigit() or prev in ("x", "y", "pi", "e", ")")
            next_value = tok[0].isdigit() or tok in ("x", "y", "pi", "e", "(") or tok in CALC_FUNCS
            if prev_value and next_value and not (prev[0].isdigit() and tok[0].isdigit()):
                out.append("*")
        out.append(tok)
    return "".join(out)


_ALLOWED_NODES = (ast.Expression, ast.BinOp, ast.UnaryOp, ast.Call, ast.Name, ast.Load, ast.Constant, ast.Add,
                  ast.Sub, ast.Mult, ast.Div, ast.Pow, ast.Mod, ast.UAdd, ast.USub)


def _safe_fact(v):
    if v != int(v) or not 0 <= v <= 170:
        raise ValueError("Fakultät")
    return float(math.factorial(int(v)))


def _prep_expr(text):
    """Schreibweise vereinheitlichen: x² -> x**(2), 0,5 -> 0.5, √ -> sqrt, 2x -> 2*x."""
    expr = text.strip()
    missing = expr.count("(") - expr.count(")")
    if 0 < missing <= 3:  # vergessene Klammern am Ende ergänzen
        expr += ")" * missing
    # hochgestellte Zeichen (x², eˣ, 2⁻ˣ, xⁿ⁺¹) -> ^(...)
    sup_back = {v: k for k, v in zip("0123456789+-=()nixyabcdefghjklmoprstuvwz", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿⁱˣʸᵃᵇᶜᵈᵉᶠᵍʰʲᵏˡᵐᵒᵖʳˢᵗᵘᵛʷᶻ")}
    expr = re.sub("[" + "".join(sup_back) + "]+", lambda m: "^(" + "".join(sup_back[c] for c in m.group(0)) + ")", expr)
    expr = re.sub(r"(\d),(\d)", r"\1.\2", expr)
    expr = re.sub(r"√\s*([A-Za-z]|\d+(?:\.\d+)?)", r"√(\1)", expr)  # √x -> √(x)
    for a, b in (("·", "*"), ("×", "*"), ("÷", "/"), ("π", "pi"), ("√", "sqrt"), ("−", "-"), ("^", "**")):
        expr = expr.replace(a, b)
    expr = re.sub(r"\|([^|]+)\|", r"abs(\1)", expr)  # |x| -> abs(x)
    expr = expr.replace("|", "")
    return _insert_implicit_mult(expr)


def _compile_expr(text, variables):
    """Ausdruck -> schnelle Python-Funktion der Variablen (nur Whitelist: Zahlen, + - * / ^ %, CALC_FUNCS)."""
    expr = _prep_expr(text)
    if not expr:
        return None
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError:
        return None
    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED_NODES):
            return None
        if isinstance(node, ast.Name) and node.id not in variables and node.id not in CALC_CONSTS \
                and node.id not in CALC_FUNCS:
            return None
        if isinstance(node, ast.Call) and (not isinstance(node.func, ast.Name) or node.func.id not in CALC_FUNCS
                                           or node.keywords or len(node.args) > 2):
            return None
        if isinstance(node, ast.Constant):
            if not isinstance(node.value, (int, float)) or isinstance(node.value, bool):
                return None
            node.value = float(node.value)  # Gleitkomma: riesige Potenzen laufen über statt ewig zu rechnen
    args = ast.arguments(posonlyargs=[], args=[ast.arg(arg=v) for v in variables], vararg=None, kwonlyargs=[],
                         kw_defaults=[], kwarg=None, defaults=[])
    lam = ast.fix_missing_locations(ast.Expression(body=ast.Lambda(args=args, body=tree.body)))
    env = {"__builtins__": {}, **CALC_FUNCS, **CALC_CONSTS, "fact": _safe_fact}
    raw = eval(compile(lam, "<mafs>", "eval"), env)

    def f(*values):
        try:
            value = raw(*values)
            return float(value) if isinstance(value, (int, float)) and math.isfinite(value) else None
        except Exception:
            return None
    return f


@functools.lru_cache(maxsize=256)
def compile_function(text):
    """Text wie 'x²-2x+1', '1/x', 'sin(2x)', '√(x+1)', '0,5x^3' -> f(x) oder None (ungültig)."""
    f = _compile_expr(text, ("x",))
    if not f:
        return None
    if any(f(x) is not None for x in (-2.3, -0.7, 0.4, 1.3, 3.1, 7.9)):
        return f
    if sum(f(float(n)) is not None for n in range(-3, 8)) >= 3:  # nur für ganze Zahlen definiert, z. B. (-1)^x
        f.integers_only = True
        return f
    return None


CURVE_OPS = {"<=": "≤", ">=": "≥", "≤": "≤", "≥": "≥", "=": "=", "<": "<", ">": ">"}


@functools.lru_cache(maxsize=128)
def compile_curve(text):
    """'x²+y²=4', 'y² = x', 'x²+y² ≤ 4' -> (F(x, y) = links − rechts, Vergleich) oder None."""
    m = re.fullmatch(r"\s*([^=<>≤≥]+?)\s*(<=|>=|≤|≥|=|<|>)\s*([^=<>≤≥]+?)\s*", text)
    if not m or "y" not in text:
        return None
    f = _compile_expr(f"({m.group(1)})-({m.group(3)})", ("x", "y"))
    probes = [(a, b) for a in (-2.3, -0.7, 0.4, 1.3, 3.1) for b in (-1.9, 0.3, 1.7, 2.6)]
    if not f or not any(f(a, b) is not None for a, b in probes):
        return None
    return f, CURVE_OPS[m.group(2)]


def mapping_report(f, name, a=None, b=None):
    """Injektiv/surjektiv (Ziel ℝ) numerisch prüfen – auf ℝ (a=None) oder auf [a, b]. -> Text für einen Chip."""
    lo, hi = (-100.0, 100.0) if a is None else (a, b)
    n = 20000
    xs = [lo + (hi - lo) * i / n for i in range(n + 1)]
    # Stücke: (Punkte, Richtung, Lücke links, Lücke rechts); Lücke = x einer Definitionslücke oder "jump"
    pieces, cur, direction, flat, gaps = [], [], 0, None, False
    prev_dy, start_gap, last_none = 0.0, None, None
    for x in xs:
        y = f(x)
        if y is None:
            gaps = True
            if cur:
                pieces.append((cur, direction, start_gap, x))
            cur, direction, prev_dy, start_gap, last_none = [], 0, 0.0, None, x
            continue
        if not cur and last_none is not None and start_gap is None:
            start_gap = last_none
        if cur:
            x0, y0 = cur[-1]
            dy = y - y0
            d = (dy > 0) - (dy < 0)
            if abs(dy) <= 1e-12 * max(abs(y), abs(y0)) and flat is None:
                flat = (x0, x, y)  # konstantes Stück -> nicht injektiv
            if (d and direction and d != direction) or abs(dy) > 3 * abs(prev_dy) + 1e-9:
                ym = f((x0 + x) / 2)
                dev = 0.0 if ym is None else max(min(y0, y) - ym, ym - max(y0, y), 0.0)
                # Polstelle/Sprung: Mitte liegt deutlich außerhalb (bei Hoch-/Tiefpunkten nur winzig daneben)
                jump = ym is None or (dev > 0.05 * abs(dy) and dev > 1e-3 * (1 + abs(ym)))
                if jump:  # neues Stück ohne Verbindung
                    pieces.append((cur, direction, start_gap, "jump"))
                    cur, direction, prev_dy, start_gap = [], 0, 0.0, "jump"
                    gaps = True
                elif d and direction and d != direction:  # Hoch-/Tiefpunkt: neues Stück, Punkt gehört zu beiden
                    pieces.append((cur, direction, start_gap, None))
                    cur, direction, start_gap = [cur[-1]], d, None
                elif d and not direction:
                    direction = d
            elif d and not direction:
                direction = d
            prev_dy = dy
        cur.append((x, y))
    if cur:
        pieces.append((cur, direction, start_gap, None))
    if not pieces:
        return f"{name}: keine Funktionswerte im Bereich"

    def unbounded(piece, at_start):
        pts = piece[0]
        x_end, y_end = pts[0] if at_start else pts[-1]
        gap = piece[2] if at_start else piece[3]
        if gap == "jump":  # Sprung (z. B. tan): Randwert viel größer als typische Werte -> Polstelle
            typical = sorted(abs(y) for _, y in pts)[len(pts) // 2]
            return abs(y_end) > 20 * (typical + 1e-9)
        if gap is not None:  # an eine Definitionslücke heranrücken: wachsen die Werte immer weiter?
            v = [f(gap + (x_end - gap) * 10.0 ** -k) for k in (2, 4, 6)]
            if None in v:
                return False
            d1, d2 = v[1] - v[0], v[2] - v[1]
            return d1 * d2 > 0 and abs(d2) >= 0.6 * abs(d1) and abs(d1) > 1e-9
        at_domain_edge = abs(x_end - (lo if at_start else hi)) < 1e-9
        if not at_domain_edge or a is not None:
            return False
        sign = -1 if at_start else 1
        y1, y2, y3 = f(sign * 25.0), f(sign * 50.0), f(sign * 100.0)
        if None in (y1, y2, y3):
            return False
        d1, d2 = y2 - y1, y3 - y2
        return d1 * d2 > 0 and abs(d2) > 0.6 * abs(d1)

    intervals = []
    for piece in pieces:
        ys = [y for _, y in piece[0]]
        p_lo, p_hi = min(ys), max(ys)
        first, last = piece[0][0][1], piece[0][-1][1]
        for at_start, y_end in ((True, first), (False, last)):
            if unbounded(piece, at_start):
                if y_end == p_hi and y_end > 0:
                    p_hi = math.inf
                elif y_end == p_lo and y_end < 0:
                    p_lo = -math.inf
                elif y_end == p_hi:
                    p_hi = math.inf
                elif y_end == p_lo:
                    p_lo = -math.inf
        intervals.append((p_lo, p_hi))

    # injektiv?
    inj_reason = None
    if flat:
        x1, x2 = flat[0], flat[1]
        for k in sorted(range(int(math.ceil(lo)), int(math.floor(hi))), key=abs):  # glatte Zahlen bevorzugen
            y1, y2 = f(float(k)), f(float(k + 1))
            if y1 is not None and y2 is not None and abs(y1 - y2) <= 1e-12 * max(abs(y1), 1e-300):
                x1, x2 = k, k + 1
                break
        inj_reason = f"{name}({fmt_num(round(x1, 2))}) = {name}({fmt_num(round(x2, 2))})".replace("-", "−")
    else:
        overlapping = []
        for i in range(len(pieces)):
            for j in range(i + 1, len(pieces)):
                (ai, bi), (aj, bj) = intervals[i], intervals[j]
                o_lo, o_hi = max(ai, aj), min(bi, bj)
                tol = 1e-6 * (1 + min(abs(o_lo), abs(o_hi)) if math.isfinite(o_lo) and math.isfinite(o_hi) else 1)
                if o_hi - o_lo > tol:
                    near = max(min(abs(x) for x, _ in pieces[k][0]) for k in (i, j))
                    overlapping.append((near, i, j, o_lo, o_hi))
        if overlapping:  # Gegenbeispiel möglichst nahe bei 0
            _, i, j, o_lo, o_hi = min(overlapping)
            inj_reason = _same_value_example(f, name, pieces[i][0], pieces[j][0], o_lo, o_hi)

    # Wertebereich (Vereinigung der Intervalle)
    merged = []
    for i_lo, i_hi in sorted(intervals):
        if merged and i_lo <= merged[-1][1] + 1e-6 * (1 + abs(i_lo) if math.isfinite(i_lo) else 1):
            merged[-1][1] = max(merged[-1][1], i_hi)
        else:
            merged.append([i_lo, i_hi])
    surj = len(merged) == 1 and merged[0][0] == -math.inf and merged[0][1] == math.inf

    def bound(v, left):
        if math.isinf(v):
            return ("(−∞" if left else "∞)")
        text = fmt_num(round(v, 2)).replace("-", "−")
        return ("[" + text) if left else (text + "]")
    W = " ∪ ".join(f"{bound(l, True)}; {bound(h, False)}" for l, h in merged)
    domain = (("ℝ" if not gaps else "D") if a is None
              else f"[{fmt_num(round(a, 2))}; {fmt_num(round(b, 2))}]".replace("-", "−"))
    parts = [f"{name}: {domain} → ℝ", "injektiv ✓" if not inj_reason else f"injektiv ✗ ({inj_reason})",
             "surjektiv ✓" if surj else f"surjektiv ✗ (W = {W})"]
    if surj and not inj_reason:
        parts.append("bijektiv ✓")
    return "  ·  ".join(parts)


def _solve_on_piece(f, pts, v):
    """x auf einem monotonen Stück mit f(x) = v (Bisektion zwischen den Stützstellen)."""
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if min(y0, y1) <= v <= max(y0, y1):
            lo, hi, flo = x0, x1, y0 - v
            for _ in range(60):
                mid = (lo + hi) / 2
                fm = f(mid)
                if fm is None:
                    break
                if (fm - v < 0) == (flo < 0):
                    lo, flo = mid, fm - v
                else:
                    hi = mid
            return (lo + hi) / 2
    return None


def _same_value_example(f, name, p1, p2, o_lo, o_hi):
    """Gegenbeispiel f(x₁) = f(x₂) – möglichst mit glatten Zahlen."""
    lo = max(o_lo, min(y for _, y in p1 + p2))
    hi = min(o_hi, max(y for _, y in p1 + p2))
    candidates = sorted((x for x, y in p2 if lo < y < hi and abs(x * 2 - round(x * 2)) < 1e-9),
                        key=lambda x: (abs(x - round(x)) > 1e-9, abs(x)))  # ganze Zahlen zuerst
    for x2 in candidates[:50]:
        v = f(x2)
        x1 = _solve_on_piece(f, p1, v)
        if x1 is not None and abs(x1 - x2) > 1e-6:
            return (f"{name}({fmt_num(round(x1, 2))}) = {name}({fmt_num(round(x2, 2))})"
                    f" = {fmt_num(round(v, 2))}").replace("-", "−")
    v = (lo + hi) / 2
    x1, x2 = _solve_on_piece(f, p1, v), _solve_on_piece(f, p2, v)
    if x1 is None or x2 is None:
        return "Werte doppelt"
    return f"{name}({fmt_num(round(x1, 2))}) = {name}({fmt_num(round(x2, 2))})".replace("-", "−")


def pretty_expr(text):
    """x^2 -> x², * -> ·, sqrt -> √ (für Anzeige)."""
    text = re.sub(r"\^\(?(-?\d+)\)?", lambda m: m.group(1).translate(ASCII_TO_SUPERSCRIPT), text.strip())
    return text.replace("*", "·").replace("sqrt", "√").replace("pi", "π")


FUNC_COLORS = [(220, 38, 38), (22, 163, 74), (234, 88, 12), (147, 51, 234), (8, 145, 178), (219, 39, 119)]

# --- Analyse (numerisch): Nullstellen, Extrem-/Wendestellen, Flächen ----------

def _refine_root(f, lo, hi, flo):
    """Bisektion auf [lo, hi] mit Vorzeichenwechsel."""
    for _ in range(60):
        mid = (lo + hi) / 2
        fm = f(mid)
        if fm is None:
            return None
        if fm != 0 and (fm < 0) == (flo < 0):
            lo, flo = mid, fm
        else:
            hi = mid
    return (lo + hi) / 2


def find_roots(f, a, b, n=2000, touching=True):
    """Nullstellen von f in [a, b]. Vorzeichenwechsel per Bisektion; Polstellen (Sprung) werden verworfen.
    touching=True findet zusätzlich Berührstellen ohne Vorzeichenwechsel (z. B. x² bei 0)."""
    step = (b - a) / n
    xs = [a + step * i for i in range(n + 1)]
    ys = [f(x) for x in xs]
    roots = []
    for i in range(n):
        y0, y1 = ys[i], ys[i + 1]
        if y0 is None or y1 is None:
            continue
        if y0 == 0:
            roots.append(xs[i])
        elif y0 * y1 < 0:
            x = _refine_root(f, xs[i], xs[i + 1], y0)
            fx = None if x is None else f(x)
            if fx is not None and abs(fx) <= min(abs(y0), abs(y1)):  # sonst Polstelle wie bei 1/x
                roots.append(x)
    if touching:
        for i in range(1, n):
            y_prev, y, y_next = ys[i - 1], ys[i], ys[i + 1]
            if None in (y_prev, y, y_next) or y == 0 or y_prev * y <= 0 or y_next * y <= 0:
                continue
            if abs(y) <= abs(y_prev) and abs(y) <= abs(y_next):  # lokales Minimum von |f|
                lo, hi = xs[i - 1], xs[i + 1]
                for _ in range(80):
                    m1, m2 = lo + (hi - lo) / 3, hi - (hi - lo) / 3
                    f1, f2 = f(m1), f(m2)
                    if f1 is None or f2 is None:
                        break
                    if abs(f1) < abs(f2):
                        hi = m2
                    else:
                        lo = m1
                x = (lo + hi) / 2
                fx = f(x)
                if fx is not None and abs(fx) < 1e-6:
                    roots.append(x)
    merged = []
    for r in sorted(roots):
        if not merged or r - merged[-1] > step * 1.5:
            merged.append(r)
    return merged


def derivative(f, order=1):
    """Numerische 1. bzw. 2. Ableitung (zentrale Differenzen)."""
    def d1(x):
        h = 1e-5 * (1 + abs(x))
        p, m = f(x + h), f(x - h)
        return None if p is None or m is None else (p - m) / (2 * h)

    def d2(x):
        h = 1e-3 * (1 + abs(x))
        p, c, m = f(x + h), f(x), f(x - h)
        return None if None in (p, c, m) else (p - 2 * c + m) / (h * h)
    return d1 if order == 1 else d2


def sign_change_roots(g, a, b, n=2000):
    """Stellen, an denen g das Vorzeichen deutlich wechselt. Werte nahe 0 (Rechenrauschen, z. B. die
    2. Ableitung einer Geraden) zählen nicht – sonst gäbe es dort tausende Schein-Lösungen."""
    step = (b - a) / n
    xs = [a + step * i for i in range(n + 1)]
    ys = [g(x) for x in xs]
    scale = max((abs(y) for y in ys if y is not None), default=0)
    if scale < 1e-6:
        return []  # g ist praktisch überall 0
    tol = scale * 1e-4
    roots, last = [], None  # last = (x, y) des letzten deutlich von 0 verschiedenen Werts
    for x, y in zip(xs, ys):
        if y is None:
            last = None
            continue
        if abs(y) <= tol:
            continue
        if last and (last[1] < 0) != (y < 0):
            root = _refine_root(g, last[0], x, last[1])
            if root is not None:
                roots.append(root)
        last = (x, y)
    return roots


def find_extrema(f, a, b):
    """[(\"H\"/\"T\", x, y)] – Hoch- und Tiefpunkte."""
    d1, d2 = derivative(f), derivative(f, 2)
    out = []
    for x in sign_change_roots(d1, a, b):
        y, c = f(x), d2(x)
        if y is not None and c is not None and abs(c) > 1e-6:
            out.append(("H" if c < 0 else "T", x, y))
    return out


def find_inflections(f, a, b):
    d2 = derivative(f, 2)
    return [(x, f(x)) for x in sign_change_roots(d2, a, b) if f(x) is not None]


def integrate(f, a, b, n=1000):
    """Simpson-Regel; Lücken zählen als 0."""
    h = (b - a) / n
    total = 0.0
    for i in range(n + 1):
        v = f(a + i * h) or 0.0
        total += v * (1 if i in (0, n) else 4 if i % 2 else 2)
    return total * h / 3


def polygon_metrics(coords):
    """(Umfang, Fläche) eines geschlossenen Polygons."""
    n = len(coords)
    perimeter = sum(math.dist(coords[i], coords[(i + 1) % n]) for i in range(n))
    area = abs(sum(coords[i][0] * coords[(i + 1) % n][1] - coords[(i + 1) % n][0] * coords[i][1]
                   for i in range(n))) / 2
    return perimeter, area


def _nice_step(span, target):
    raw = span / max(target, 1)
    magnitude = 10 ** math.floor(math.log10(raw)) if raw > 0 else 1
    for factor in (1, 2, 5, 10):
        if factor * magnitude >= raw:
            return factor * magnitude
    return 10 * magnitude


@functools.lru_cache(maxsize=32)
def _font(size, face=None):
    """face: bevorzugte Schrift – Cambria hat ∪ ∩ Δ ᶜ Ω ∅, Segoe UI Symbol hat ✓ ✗ ↦ (Segoe UI nicht)."""
    for name in ((face,) if face else ()) + ("segoeui.ttf", "arial.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def render_coords(points, x_range=None, y_range=None, size=(800, 600), view=None, functions=(),
                  segments=(), areas=(), curves=(), ss=2, equal=None, mirror=False):
    """Koordinatensystem mit Punkten als Bild (weiß, Karo-Gitter, gleiche Einheit auf beiden Achsen).
    curves: [(Beschriftung, F(x, y), Vergleich)] – implizite Kurven bzw. Ungleichungen. ss=1: schnell (beim Ziehen)."""
    W, H = size[0] * ss, size[1] * ss  # ss=2: doppelt so groß zeichnen, dann glatt verkleinern
    margin = 28 * ss
    xs = [p[1] for p in points] + [0] + ([-5, 5] if functions or curves else [])  # Graphen mind. von -5 bis 5
    ys = [p[2] for p in points] + [0] + ([-5, 5] if curves and not functions else [])
    x_lo, x_hi = x_range or (math.floor(min(xs)) - 1, math.ceil(max(xs)) + 1)
    if not x_range:
        x_lo, x_hi = min(x_lo, x_hi - 2), max(x_hi, x_lo + 2)
    x_hi = max(x_hi, x_lo + 1e-6)
    if functions and not y_range:  # y-Bereich aus den Funktionswerten (Ausreißer wie bei 1/x abschneiden)
        values = sorted(v for _, f in functions for i in range(201)
                        for v in [f(x_lo + (x_hi - x_lo) * i / 200)] if v is not None)
        if values:
            ys += [values[int(len(values) * 0.05)], values[int(len(values) * 0.95) - 1]]
    y_lo, y_hi = y_range or (min(ys), max(ys))
    if not y_range:
        pad = max((y_hi - y_lo) * 0.1, 1)
        y_lo, y_hi = math.floor(y_lo - pad), math.ceil(y_hi + pad)
    if not y_range:
        y_lo, y_hi = min(y_lo, y_hi - 2), max(y_hi, y_lo + 2)
    y_hi = max(y_hi, y_lo + 1e-6)
    # gleiche Einheit für x und y (nur ohne Funktionen – sonst würden steile Graphen winzig)
    unit = min((W - 2 * margin) / (x_hi - x_lo), (H - 2 * margin) / (y_hi - y_lo))
    # equal: True = immer 1:1, None = automatisch (bei Kurven mit y oder ohne Funktionen) – auch für gespeicherte Bereiche
    if equal or (equal is None and (curves or not functions)):
        extra = ((W - 2 * margin) / unit - (x_hi - x_lo)) / 2
        x_lo, x_hi = x_lo - extra, x_hi + extra
        extra = ((H - 2 * margin) / unit - (y_hi - y_lo)) / 2
        y_lo, y_hi = y_lo - extra, y_hi + extra
    sx = (W - 2 * margin) / (x_hi - x_lo)
    sy = (H - 2 * margin) / (y_hi - y_lo)

    def px(x, y):
        return margin + (x - x_lo) * sx, H - margin - (y - y_lo) * sy

    if view is not None:  # sichtbarer Bereich + Maßstab in End-Pixeln (für Rechtsklick und Zoom)
        view.update(x_lo=x_lo, x_hi=x_hi, y_lo=y_lo, y_hi=y_hi, margin=margin / ss, sx=sx / ss, sy=sy / ss,
                    height=H / ss)

    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    tick_font, label_font, axis_font = _font(12 * ss), _font(14 * ss), _font(15 * ss)
    # Abstand der Gitterlinien mind. ~45 px -> bei normalen Bereichen ganze Zahlen
    step_x = max(_nice_step(x_hi - x_lo, (W - 2 * margin) / (45 * ss)), 1 if x_hi - x_lo >= 4 else 0)
    step_y = max(_nice_step(y_hi - y_lo, (H - 2 * margin) / (45 * ss)), 1 if y_hi - y_lo >= 4 else 0)

    # Karo-Gitter
    k = math.ceil(x_lo / step_x)
    while k * step_x <= x_hi:
        X = px(k * step_x, 0)[0]
        d.line([(X, margin), (X, H - margin)], fill=(226, 230, 236), width=ss)
        k += 1
    k = math.ceil(y_lo / step_y)
    while k * step_y <= y_hi:
        Y = px(0, k * step_y)[1]
        d.line([(margin, Y), (W - margin, Y)], fill=(226, 230, 236), width=ss)
        k += 1

    # Spiegelachse y = x (bei Umkehrfunktionen), gestrichelt
    if mirror:
        lo_, hi_ = max(x_lo, y_lo), min(x_hi, y_hi)
        if hi_ > lo_:
            (ax_, ay_), (bx_, by_) = px(lo_, lo_), px(hi_, hi_)
            n_dash = max(1, int(math.dist((ax_, ay_), (bx_, by_)) / (14 * ss)))
            for i in range(n_dash):
                t0, t1 = i / n_dash, (i + 0.55) / n_dash
                d.line([(ax_ + (bx_ - ax_) * t0, ay_ + (by_ - ay_) * t0), (ax_ + (bx_ - ax_) * t1, ay_ + (by_ - ay_) * t1)],
                       fill=(150, 150, 150), width=ss)
            d.text((bx_ - 6 * ss, by_ + 4 * ss), "y = x", font=_font(12 * ss), fill=(130, 130, 130), anchor="ra")

    # Flächen (halbtransparent, unter Achsen und Graphen)
    if areas:
        overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
        od = ImageDraw.Draw(overlay)
        for f, g, a, b, color, _label in areas:
            xs = [a + (b - a) * i / 300 for i in range(301)]
            top = [px(x, f(x)) for x in xs if f(x) is not None]
            bottom = [px(x, g(x) if g else 0) for x in reversed(xs) if not g or g(x) is not None]
            if len(top) > 1:
                od.polygon(top + bottom, fill=color + (70,))
        img.paste(overlay, (0, 0), overlay)

    # Kurven mit x und y: Raster auswerten (Marching Squares); Ungleichungen als Fläche
    curve_lines = []
    if curves:
        cell = (6 if ss > 1 else 5) * ss
        nx, ny = max(2, int((W - 2 * margin) / cell)), max(2, int((H - 2 * margin) / cell))
        gx = [x_lo + (x_hi - x_lo) * i / nx for i in range(nx + 1)]
        gy = [y_lo + (y_hi - y_lo) * j / ny for j in range(ny + 1)]
        overlay = None
        for index, (_label, F, op) in enumerate(curves):
            color = FUNC_COLORS[(len(functions) + index) % len(FUNC_COLORS)]
            grid = [[F(x, y) for x in gx] for y in gy]
            lines = []
            if op != "=":
                if overlay is None:
                    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
                    od = ImageDraw.Draw(overlay)
                want_neg = op in ("<", "≤")
            for j in range(ny):
                for i in range(nx):
                    c = (grid[j][i], grid[j][i + 1], grid[j + 1][i + 1], grid[j + 1][i])
                    if None in c:
                        continue
                    if op != "=":
                        mean = sum(c) / 4
                        if (mean < 0) == want_neg and mean != 0:
                            X0_, Y1_ = px(gx[i], gy[j])
                            X1_, Y0_ = px(gx[i + 1], gy[j + 1])
                            od.rectangle([X0_, Y0_, X1_, Y1_], fill=color + (60,))
                    corners = ((gx[i], gy[j]), (gx[i + 1], gy[j]), (gx[i + 1], gy[j + 1]), (gx[i], gy[j + 1]))
                    cross = []
                    for k in range(4):
                        v0, v1 = c[k], c[(k + 1) % 4]
                        if (v0 < 0) != (v1 < 0):
                            t = v0 / (v0 - v1)
                            (ax_, ay_), (bx_, by_) = corners[k], corners[(k + 1) % 4]
                            cross.append(px(ax_ + (bx_ - ax_) * t, ay_ + (by_ - ay_) * t))
                    if len(cross) >= 2:
                        lines.append((cross[0], cross[1]))
                    if len(cross) == 4:
                        lines.append((cross[2], cross[3]))
            curve_lines.append((lines, color))
        if overlay is not None:
            img.paste(overlay, (0, 0), overlay)

    # Achsen (am Rand, falls der Ursprung außerhalb liegt)
    ax_y = min(max(0, y_lo), y_hi)
    ax_x = min(max(0, x_lo), x_hi)
    X0, Y0 = px(ax_x, ax_y)
    black, arrow = (30, 30, 30), 9 * ss
    d.line([(margin - 6 * ss, Y0), (W - margin + 10 * ss, Y0)], fill=black, width=2 * ss)
    d.line([(X0, H - margin + 6 * ss), (X0, margin - 10 * ss)], fill=black, width=2 * ss)
    xe, ye = W - margin + 10 * ss, margin - 10 * ss
    d.polygon([(xe + arrow, Y0), (xe, Y0 - arrow / 2), (xe, Y0 + arrow / 2)], fill=black)
    d.polygon([(X0, ye - arrow), (X0 - arrow / 2, ye), (X0 + arrow / 2, ye)], fill=black)
    d.text((xe + arrow - 4 * ss, Y0 + 6 * ss), "x", font=axis_font, fill=black, anchor="ra")
    d.text((X0 + 8 * ss, ye - arrow + 2 * ss), "y", font=axis_font, fill=black, anchor="la")

    # Achsenzahlen
    k = math.ceil(x_lo / step_x)
    while k * step_x <= x_hi:
        v = k * step_x
        if abs(v) > 1e-9:
            X = px(v, 0)[0]
            d.line([(X, Y0 - 4 * ss), (X, Y0 + 4 * ss)], fill=black, width=ss)
            d.text((X, Y0 + 7 * ss), fmt_num(v), font=tick_font, fill=(70, 70, 70), anchor="ma")
        k += 1
    k = math.ceil(y_lo / step_y)
    while k * step_y <= y_hi:
        v = k * step_y
        if abs(v) > 1e-9:
            Y = px(0, v)[1]
            d.line([(X0 - 4 * ss, Y), (X0 + 4 * ss, Y)], fill=black, width=ss)
            d.text((X0 - 7 * ss, Y), fmt_num(v), font=tick_font, fill=(70, 70, 70), anchor="rm")
        k += 1
    if x_lo <= 0 <= x_hi and y_lo <= 0 <= y_hi:
        d.text((X0 - 6 * ss, Y0 + 6 * ss), "0", font=tick_font, fill=(70, 70, 70), anchor="ra")

    # Funktionsgraphen (an Polstellen/Lücken unterbrochen)
    plot_box = (margin, margin, W - margin, H - margin)
    for index, (label, f) in enumerate(functions):
        color = FUNC_COLORS[index % len(FUNC_COLORS)]
        if getattr(f, "integers_only", False):  # Folge: nur an ganzen Zahlen definiert -> Punkte
            r_dot = 3.5 * ss
            for n in range(math.ceil(x_lo), math.floor(x_hi) + 1):
                y = f(float(n))
                if y is not None and y_lo <= y <= y_hi:
                    X, Y = px(n, y)
                    d.ellipse([X - r_dot, Y - r_dot, X + r_dot, Y + r_dot], fill=color)
            continue
        segment, prev_y = [], None
        steps = int((W - 2 * margin) / ss)
        for i in range(steps + 1):
            x = x_lo + (x_hi - x_lo) * i / steps
            y = f(x)
            Y = None if y is None else px(x, y)[1]
            if Y is None or abs(Y) > 20 * H or (prev_y is not None and abs(Y - prev_y) > H * 0.9):
                if len(segment) > 1:
                    d.line(segment, fill=color, width=int(2.5 * ss), joint="curve")
                segment = []
            if Y is not None and abs(Y) <= 20 * H:
                segment.append((px(x, 0)[0], Y))
            prev_y = Y
        if len(segment) > 1:
            d.line(segment, fill=color, width=int(2.5 * ss), joint="curve")
    for lines, color in curve_lines:
        width = int(2.5 * ss)
        for a_, b_ in lines:
            d.line([a_, b_], fill=color, width=width)
            d.ellipse([a_[0] - width / 2 + 0.5, a_[1] - width / 2 + 0.5, a_[0] + width / 2 - 0.5,
                       a_[1] + width / 2 - 0.5], fill=color)  # runde Stöße, keine Lücken
    # weißer Rahmen außerhalb des Zeichenbereichs, damit Kurven nicht über die Ränder ragen
    if functions or curves:
        for box in ((0, 0, W, plot_box[1] - 12 * ss), (0, plot_box[3] + 12 * ss, W, H),
                    (0, 0, plot_box[0] - 12 * ss, H), (plot_box[2] + 12 * ss, 0, W, H)):
            d.rectangle(box, fill="white")
        d.line([(margin - 6 * ss, Y0), (W - margin + 10 * ss, Y0)], fill=black, width=2 * ss)
        d.polygon([(xe + arrow, Y0), (xe, Y0 - arrow / 2), (xe, Y0 + arrow / 2)], fill=black)
        d.text((xe + arrow - 4 * ss, Y0 + 6 * ss), "x", font=axis_font, fill=black, anchor="ra")
        # Achsen-Enden neu zeichnen (wurden vom Rahmen evtl. überdeckt)
        d.line([(X0, H - margin + 6 * ss), (X0, margin - 10 * ss)], fill=black, width=2 * ss)
        d.polygon([(X0, ye - arrow), (X0 - arrow / 2, ye), (X0 + arrow / 2, ye)], fill=black)
        d.text((X0 + 8 * ss, ye - arrow + 2 * ss), "y", font=axis_font, fill=black, anchor="la")
        # Legende oben rechts
        legend = [(label, FUNC_COLORS[i % len(FUNC_COLORS)]) for i, (label, _) in enumerate(functions)]
        legend += [(label, FUNC_COLORS[(len(functions) + i) % len(FUNC_COLORS)]) for i, (label, _, _) in enumerate(curves)]
        lw = max(d.textlength(l, font=label_font) for l, _ in legend) + 34 * ss
        lx, ly = W - margin - lw - 6 * ss, margin + 4 * ss
        d.rounded_rectangle([lx, ly, lx + lw, ly + len(legend) * 22 * ss + 8 * ss], radius=6 * ss,
                            fill=(255, 255, 255), outline=(210, 214, 220), width=ss)
        for i, (label, color) in enumerate(legend):
            yy = ly + 15 * ss + i * 22 * ss
            d.line([(lx + 8 * ss, yy), (lx + 24 * ss, yy)], fill=color, width=3 * ss)
            d.text((lx + 30 * ss, yy), label, font=label_font, fill=(40, 40, 40), anchor="lm")

    # Strecken und Polygone
    for coords, label in segments:
        pts = [px(x, y) for x, y in coords]
        d.line(pts + ([pts[0]] if len(pts) > 2 else []), fill=(70, 70, 70), width=2 * ss, joint="curve")
        cx, cy = sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)
        d.text((cx + 6 * ss, cy - 6 * ss), label, font=tick_font, fill=(50, 50, 50), anchor="ls")
    # Beschriftung der Flächen
    for f, g, a, b, color, label in areas:
        xm = (a + b) / 2
        ym = ((f(xm) or 0) + ((g(xm) or 0) if g else 0)) / 2
        X, Y = px(xm, ym)
        d.text((X, Y), label, font=label_font, fill=tuple(int(c * 0.6) for c in color), anchor="mm")

    # Punkte
    blue, r = (37, 99, 235), 5 * ss
    for name, x, y in points:
        if not (x_lo <= x <= x_hi and y_lo <= y <= y_hi):
            continue
        X, Y = px(x, y)
        d.ellipse([X - r, Y - r, X + r, Y + r], fill=blue)
        label = f"{name}({fmt_num(x)}|{fmt_num(y)})"
        right = X + 9 * ss + d.textlength(label, font=label_font) < W - 4 * ss
        d.text((X + 9 * ss if right else X - 9 * ss, Y - 8 * ss), label, font=label_font,
               fill=(25, 60, 160), anchor="ls" if right else "rs")
    return img.resize(size, Image.LANCZOS)



# --- Venn-Diagramme -----------------------------------------------------------
# Teilflächen ("Bereiche") werden als Bits gezählt: Bereich r enthält Menge i, wenn Bit i von r gesetzt ist.
# Eine Menge von Bereichen ist eine Bitmaske über alle 2^n Bereiche (Bereich 0 = außerhalb aller Kreise).
VENN_SETS = "ABC"
_VENN_OPS = {"∪": "∪", "∩": "∩", "\\": "\\", "Δ": "Δ", "+": "∪", "|": "∪", "&": "∩", "-": "\\"}


def venn_base(n, names=VENN_SETS):
    """Bereichsmasken für die n Mengen (unter ihren Namen), Ω und ∅."""
    regions = 1 << n
    full = (1 << regions) - 1
    masks = {names[i]: sum(1 << r for r in range(regions) if r >> i & 1) for i in range(n)}
    masks.update({"Ω": full, "∅": 0})
    return masks, full


def parse_venn(text, n, names=VENN_SETS):
    """Mengen-Ausdruck -> Bereichsmaske (oder None). Präzedenz: ᶜ/' > ∩ \\ > ∪ Δ (gleiche Stufe: links nach rechts),
    damit A \\ B ∪ B \\ A = (A \\ B) ∪ (B \\ A) wie gemeint gelesen wird.
    names: Namen der Mengen (frei wählbar, z. B. "M", "N", "Gerade"); Groß/klein egal."""
    t = text.replace(" ", "")
    lowered = [nm.lower() for nm in names[:n]]
    for word, sym in (("cup", "∪"), ("cap", "∩"), ("setminus", "\\"), ("delta", "Δ"), ("^c", "ᶜ"), ("/", "")):
        if not any(word in nm for nm in lowered):  # Wörter nur ersetzen, wenn kein Mengenname sie enthält
            t = t.replace(word, sym)
    masks, full = venn_base(n, names)
    by_name = sorted(((nm.lower(), m) for nm, m in masks.items()), key=lambda item: -len(item[0]))
    pos = 0

    def peek():
        return t[pos] if pos < len(t) else ""

    def atom():
        nonlocal pos
        ch = peek()
        if ch == "(":
            pos += 1
            value = expr()
            if peek() != ")":
                raise ValueError
            pos += 1
        else:
            hit = next(((nm, m) for nm, m in by_name if t[pos:pos + len(nm)].lower() == nm), None)
            if not hit:
                raise ValueError
            pos += len(hit[0])
            value = hit[1]
        while peek() in ("ᶜ", "'", "′"):
            pos += 1
            value = full & ~value
        return value

    def term():
        nonlocal pos
        value = atom()
        while _VENN_OPS.get(peek()) in ("∩", "\\"):
            op = _VENN_OPS[peek()]
            pos += 1
            right = atom()
            value = value & right if op == "∩" else value & ~right
        return value

    def expr():
        nonlocal pos
        value = term()
        while _VENN_OPS.get(peek()) in ("∪", "Δ"):
            op = _VENN_OPS[peek()]
            pos += 1
            right = term()
            value = value | right if op == "∪" else value ^ right
        return value

    try:
        result = expr()
        return result if pos == len(t) and t else None
    except (ValueError, IndexError):
        return None


@functools.lru_cache(maxsize=8)
def venn_table(n, delta=True, comp=True):
    """Kürzester Ausdruck je Bereichsmaske (zum Zurückübersetzen angeklickter Flächen)."""
    masks, full = venn_base(n)
    # Eintrag: maske -> (größe, text, präzedenz, operator) – präzedenz: 3 Atom/Komplement, 2 ∩, 1 ∪ \ Δ
    best = {m: (1, s, 3, "") for s, m in masks.items()}

    def side(entry, op, left):
        """Klammern nur wo nötig – und bei gemischten ∪/\\/Δ immer, damit es eindeutig lesbar bleibt."""
        if entry[2] == 3 or (entry[3] == op and (op in "∪∩Δ" or left)):
            return entry[1]
        return f"({entry[1]})"

    for _ in range(3):
        items = list(best.items())
        found = {}

        def offer(mask, size, text, prec, op):
            current = best.get(mask) or found.get(mask)
            if current is None or size < current[0]:
                found[mask] = (size, text, prec, op)

        for m, e in items if comp else ():
            offer(full & ~m, e[0] + 1, (e[1] if e[2] == 3 else f"({e[1]})") + "ᶜ", 3, "ᶜ")
        for m1, e1 in items:
            for m2, e2 in items:
                size = e1[0] + e2[0] + 1
                if size > 9:
                    continue
                for op, value in (("∩", m1 & m2), ("∪", m1 | m2), ("\\", m1 & ~m2)) + ((("Δ", m1 ^ m2),) if delta else ()):
                    offer(value, size, f"{side(e1, op, True)} {op} {side(e2, op, False)}", 2 if op == "∩" else 1, op)
        for m, e in found.items():
            if m not in best or e[0] < best[m][0]:
                best[m] = e
    return {m: e[1] for m, e in best.items()}


def venn_expression(mask, n, names=VENN_SETS, delta=True, comp=True):
    """Bereichsmaske -> möglichst kurzer Ausdruck (Fallback: Vereinigung der Einzelbereiche). delta=False: ohne Δ."""
    table = venn_table(n, delta, comp)
    if mask in table:  # Tabelle ist mit A, B, C gebaut -> auf die eigenen Namen umschreiben
        return re.sub(r"[ABC]", lambda m: names[VENN_SETS.index(m.group())], table[mask])
    parts = []
    for r in range(1 << n):
        if mask >> r & 1:
            parts.append(" ∩ ".join(names[i] if r >> i & 1 else names[i] + "ᶜ" for i in range(n)))
    return " ∪ ".join(f"({p})" for p in parts)


def venn_layout(n, size):
    """Mittelpunkte und Radius der Kreise sowie das Ω-Rechteck (in Pixeln)."""
    W, H = size
    margin = min(W, H) * 0.06
    box = (margin, margin * 1.8, W - margin, H - margin)
    bw, bh = box[2] - box[0], box[3] - box[1]
    cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    if n == 2:
        r = min(bw * 0.28, bh * 0.42)
        centers = [(cx - r * 0.55, cy), (cx + r * 0.55, cy)]
    else:
        r = min(bw * 0.24, bh * 0.3)
        centers = [(cx - r * 0.55, cy - r * 0.35), (cx + r * 0.55, cy - r * 0.35), (cx, cy + r * 0.6)]
    return centers, r, box


def venn_region_at(x, y, n, size):
    """Welcher Bereich liegt an Pixel (x, y)? None außerhalb von Ω."""
    centers, r, box = venn_layout(n, size)
    if not (box[0] <= x <= box[2] and box[1] <= y <= box[3]):
        return None
    return sum(1 << i for i, (cx, cy) in enumerate(centers) if (x - cx) ** 2 + (y - cy) ** 2 <= r * r)


def render_venn(n, mask, title="", size=(800, 600), diff_mask=0, names=VENN_SETS):
    from PIL import ImageChops
    ss = 2
    W, H = size[0] * ss, size[1] * ss
    centers, r, box = venn_layout(n, (W, H))
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)

    circles = []
    for cx, cy in centers:
        m = Image.new("L", (W, H), 0)
        ImageDraw.Draw(m).ellipse([cx - r, cy - r, cx + r, cy + r], fill=255)
        circles.append(m)
    omega = Image.new("L", (W, H), 0)
    ImageDraw.Draw(omega).rectangle(box, fill=255)

    def region_mask(regions):
        out = Image.new("L", (W, H), 0)
        for reg in range(1 << n):
            if regions >> reg & 1:
                part = omega
                for i, c in enumerate(circles):
                    part = ImageChops.multiply(part, c if reg >> i & 1 else ImageChops.invert(c))
                out = ImageChops.lighter(out, part)
        return out

    if mask:
        img.paste(Image.new("RGB", (W, H), (147, 197, 253)), (0, 0), region_mask(mask))
    if diff_mask:  # abweichende Bereiche beim Vergleich schraffieren
        hatch = Image.new("L", (W, H), 0)
        hd = ImageDraw.Draw(hatch)
        for k in range(-H, W, 14 * ss):
            hd.line([(k, 0), (k + H, H)], fill=255, width=3 * ss)
        img.paste(Image.new("RGB", (W, H), (220, 38, 38)), (0, 0), ImageChops.multiply(hatch, region_mask(diff_mask)))

    d.rectangle(box, outline=(40, 40, 40), width=2 * ss)
    big, small = _font(22 * ss, "cambria.ttc"), _font(16 * ss, "cambria.ttc")
    d.text((box[2] - 10 * ss, box[1] + 8 * ss), "Ω", font=small, fill=(40, 40, 40), anchor="ra")
    for i, (cx, cy) in enumerate(centers):
        d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=(40, 40, 40), width=2 * ss)
        lx = cx + (-1 if i == 0 else 1 if i == 1 else 0) * r * 0.75
        ly = cy - r * 0.95 if i < 2 else cy + r * 1.0
        d.text((lx, ly), names[i], font=big, fill=(30, 30, 30), anchor="md" if i < 2 else "ma")
    if title:
        d.text((W / 2, box[1] / 2), title, font=big, fill=(30, 30, 30), anchor="mm")
    return img.resize(size, Image.LANCZOS)


# --- Relationen ---------------------------------------------------------------

def _elements(text):
    return [e.strip() for e in re.split(r"[,;]", text) if e.strip()]


def parse_relation(text):
    """'R = {(1,2),(2,3)}', '1-2, 2-3', 'M = {1,2,3}', 'A = {1,2}', 'B = {a,b}' -> (paare, sets) oder None."""
    sets = {}
    for name, body in re.findall(r"\b([MAB])\s*=\s*\{([^{}]*)\}", text):
        sets[name] = _elements(body)
    rest = re.sub(r"\b[MAB]\s*=\s*\{[^{}]*\}", " ", text)
    pairs = re.findall(r"\(\s*([^,;|()]+?)\s*[,;|]\s*([^,;|()]+?)\s*\)", rest)
    if not pairs:
        pairs = re.findall(r"([^\s,;{}()=]+)\s*(?:->|→|-|↦)\s*([^\s,;{}()=]+)", rest)
    pairs = list(dict.fromkeys((a.strip(), b.strip()) for a, b in pairs))
    if not pairs and not sets:
        return None
    return pairs, sets


def _ordered(values):
    return list(dict.fromkeys(values))


def relation_mode(pairs, sets):
    """('on', M) für eine Relation auf M oder ('between', A, B) für A × B."""
    if "A" in sets and "B" in sets:
        return ("between", sets["A"], sets["B"])
    if "M" in sets:
        return ("on", _ordered(sets["M"] + [x for p in pairs for x in p]))
    firsts, seconds = _ordered(a for a, _ in pairs), _ordered(b for _, b in pairs)
    if set(firsts) & set(seconds) or not firsts:
        return ("on", _ordered(firsts + seconds))
    return ("between", firsts, seconds)


def relation_properties(pairs, mode):
    """[(Eigenschaft, erfüllt, Gegenbeispiel-Text)] plus Fazit."""
    rel = set(pairs)
    props = []
    if mode[0] == "on":
        M = mode[1]
        refl = next((f"({x},{x}) fehlt" for x in M if (x, x) not in rel), None)
        sym = next((f"({a},{b}) ohne ({b},{a})" for a, b in pairs if (b, a) not in rel), None)
        anti = next((f"({a},{b}) und ({b},{a})" for a, b in pairs if a != b and (b, a) in rel), None)
        trans = next((f"({a},{b}),({b},{c}) ohne ({a},{c})" for a, b in pairs for b2, c in pairs
                      if b == b2 and (a, c) not in rel), None)
        props = [("reflexiv", refl), ("symmetrisch", sym), ("antisymmetrisch", anti), ("transitiv", trans)]
        ok = {name: reason is None for name, reason in props}
        if ok["reflexiv"] and ok["symmetrisch"] and ok["transitiv"]:
            verdict = "Äquivalenzrelation"
        elif ok["reflexiv"] and ok["antisymmetrisch"] and ok["transitiv"]:
            verdict = "Halbordnung (partielle Ordnung)"
        else:
            verdict = ""
    else:
        _, A, B = mode
        images = {a: [b for x, b in pairs if x == a] for a in A}
        pre = {b: [a for a, y in pairs if y == b] for b in B}
        total = next((f"{a} hat kein Bild" for a in A if not images[a]), None)
        unique = next((f"{a} ↦ {', '.join(images[a])}" for a in A if len(images[a]) > 1), None)
        inj = next((f"{', '.join(pre[b])} ↦ {b}" for b in B if len(pre[b]) > 1), None)
        props = [("linkstotal", total), ("rechtseindeutig", unique), ("injektiv", inj)]
        verdict = "Funktion" if total is None and unique is None else "keine Funktion"
        if verdict == "Funktion":  # surjektiv/bijektiv nur bei Funktionen
            surj = next((f"{b} hat kein Urbild" for b in B if not pre[b]), None)
            props.append(("surjektiv", surj))
            if surj is None and inj is None:
                verdict = "bijektive Funktion"
    return props, verdict


def _arrow(d, start, end, color, width, head):
    d.line([start, end], fill=color, width=width)
    ang = math.atan2(end[1] - start[1], end[0] - start[0])
    left = (end[0] - head * math.cos(ang - 0.4), end[1] - head * math.sin(ang - 0.4))
    right = (end[0] - head * math.cos(ang + 0.4), end[1] - head * math.sin(ang + 0.4))
    d.polygon([end, left, right], fill=color)


def render_relation(pairs, mode, size=(800, 600), show_props=True, classes=None):
    ss = 2
    W, H = size[0] * ss, size[1] * ss
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    font, small = _font(16 * ss, "seguisym.ttf"), _font(13 * ss, "seguisym.ttf")
    dark, arrow_c, node_c = (30, 30, 30), (37, 99, 235), (25, 25, 25)
    props, verdict = relation_properties(pairs, mode) if show_props else ([], "")
    class_lines = []
    if classes and show_props:
        class_lines = ["Klassen: " + ",  ".join(f"[{c[0]}] = {{{', '.join(c)}}}" for c in classes),
                       "M/~ = {" + ", ".join(f"[{c[0]}]" for c in classes) + "}"]
    text_h = (len(props) + (2 if verdict else 1) + len(class_lines)) * 20 * ss if props else 0
    color_of = {}
    for k, cls in enumerate(classes or []):
        for x in cls:
            color_of[x] = CLASS_COLORS[k % len(CLASS_COLORS)]
    area_h = H - text_h
    r_node = 5 * ss
    pos = {}
    if mode[0] == "on":
        M = mode[1]
        cx, cy = W / 2, area_h / 2 + 10 * ss
        R = min(W, area_h) * 0.36
        for i, x in enumerate(M):
            a = -math.pi / 2 + 2 * math.pi * i / max(1, len(M))
            pos[x] = (cx + R * math.cos(a), cy + R * math.sin(a))
        for a, b in pairs:
            (x1, y1), (x2, y2) = pos[a], pos[b]
            if a == b:  # Schleife außen am Punkt
                ox, oy = x1 - cx, y1 - cy
                norm = math.hypot(ox, oy) or 1
                lx, ly = x1 + ox / norm * 16 * ss, y1 + oy / norm * 16 * ss
                d.ellipse([lx - 13 * ss, ly - 13 * ss, lx + 13 * ss, ly + 13 * ss], outline=arrow_c, width=2 * ss)
                continue
            dist = math.hypot(x2 - x1, y2 - y1) or 1
            ux, uy = (x2 - x1) / dist, (y2 - y1) / dist
            shift = 5 * ss if (b, a) in pairs else 0  # Hin- und Rückpfeil nebeneinander
            sx, sy = -uy * shift, ux * shift
            _arrow(d, (x1 + ux * 10 * ss + sx, y1 + uy * 10 * ss + sy), (x2 - ux * 10 * ss + sx, y2 - uy * 10 * ss + sy),
                   arrow_c, 2 * ss, 12 * ss)
        if not M:
            d.text((cx, cy), "∅", font=_font(40 * ss, "seguisym.ttf"), fill=(150, 150, 150), anchor="mm")
        for x, (px_, py_) in pos.items():
            c = color_of.get(x, node_c)
            d.ellipse([px_ - r_node * (1.3 if x in color_of else 1), py_ - r_node * (1.3 if x in color_of else 1),
                       px_ + r_node * (1.3 if x in color_of else 1), py_ + r_node * (1.3 if x in color_of else 1)], fill=c)
            ox, oy = px_ - cx, py_ - cy
            norm = math.hypot(ox, oy) or 1
            d.text((px_ + ox / norm * 36 * ss, py_ + oy / norm * 36 * ss), x, font=font, fill=color_of.get(x, dark),
                   anchor="mm")
    else:
        _, A, B = mode
        # Abstand der Elemente so wählen, dass beide Mengen samt Beschriftung ins Bild passen
        step = min(40 * ss, (area_h - 70 * ss) / max(len(A), len(B), 1))
        for col, items, label in ((0.27, A, "A"), (0.73, B, "B")):
            x0 = W * col
            h = max(len(items), 1) * step + 30 * ss
            top = area_h / 2 - h / 2 + 14 * ss
            d.ellipse([x0 - 70 * ss, top, x0 + 70 * ss, top + h], outline=dark, width=2 * ss)
            d.text((x0, top - 8 * ss), label, font=font, fill=dark, anchor="md")
            if not items:
                d.text((x0, top + h / 2), "∅", font=font, fill=(150, 150, 150), anchor="mm")
            for i, e in enumerate(items):
                pos[(label, e)] = (x0, top + 15 * ss + step / 2 + i * step)
                d.ellipse([x0 - r_node, pos[(label, e)][1] - r_node, x0 + r_node, pos[(label, e)][1] + r_node], fill=node_c)
                d.text((x0 + (-14 if label == "A" else 14) * ss, pos[(label, e)][1]), e, font=font, fill=dark,
                       anchor="rm" if label == "A" else "lm")
        for a, b in pairs:
            if ("A", a) in pos and ("B", b) in pos:
                (x1, y1), (x2, y2) = pos[("A", a)], pos[("B", b)]
                _arrow(d, (x1 + 9 * ss, y1), (x2 - 9 * ss, y2), arrow_c, 2 * ss, 12 * ss)
    y = area_h + 6 * ss
    for name, reason in props:
        mark, color = ("✓", (22, 130, 60)) if reason is None else ("✗", (200, 40, 40))
        d.text((24 * ss, y), f"{mark}  {name}" + (f"   (z. B. {reason})" if reason else ""), font=small, fill=color)
        y += 20 * ss
    if verdict:
        d.text((24 * ss, y + 4 * ss), f"→ {verdict}", font=font, fill=dark)
        y += 24 * ss
    for line in class_lines:
        while d.textlength(line, font=small) > W - 40 * ss and len(line) > 10:
            line = line[:-2].rstrip("…") + "…"
        d.text((24 * ss, y + 4 * ss), line, font=small, fill=dark)
        y += 20 * ss
    return img.resize(size, Image.LANCZOS)


def render_classes(classes, size=(800, 600), title="", lines=()):
    """Große Äquivalenzrelation: statt Pfeilen je Klasse ein Kreis mit ihren Elementen."""
    ss = 2
    W, H = size[0] * ss, size[1] * ss
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    font, small = _font(15 * ss, "seguisym.ttf"), _font(12 * ss, "seguisym.ttf")
    text_h = (len(lines) + 1) * 20 * ss
    n = max(len(classes), 1)
    cols = min(n, 4)
    rows = math.ceil(n / cols)
    cw, ch = W / cols, (H - text_h - 20 * ss) / rows
    for k, cls in enumerate(classes):
        cx, cy = cw * (k % cols + 0.5), 14 * ss + ch * (k // cols + 0.5)
        r = min(cw, ch) * 0.42
        color = CLASS_COLORS[k % len(CLASS_COLORS)]
        d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=color, width=2 * ss)
        d.text((cx, cy - r - 4 * ss), f"[{cls[0]}]", font=small, fill=color, anchor="md")
        items = ", ".join(cls)
        words, rows_txt, line = items.split(" "), [], ""
        for w_ in words:
            if line and d.textlength(line + " " + w_, font=font) > 1.6 * r:
                rows_txt.append(line)
                line = w_
            else:
                line = (line + " " + w_).strip()
        rows_txt.append(line)
        for j, t in enumerate(rows_txt[:6]):
            d.text((cx, cy + (j - (min(len(rows_txt), 6) - 1) / 2) * 18 * ss), t, font=font, fill=(30, 30, 30), anchor="mm")
    y = H - text_h
    for line in lines:
        d.text((24 * ss, y), line, font=small, fill=(30, 30, 30))
        y += 20 * ss
    return img.resize(size, Image.LANCZOS)


# --- Aussagenlogik: Wahrheitstabellen ------------------------------------------
LOGIC_PREC = {"↔": 1, "→": 2, "⊕": 3, "∨": 4, "∧": 5}
_LOGIC_WORDS = [(r"\bv\b", "∨"), (r"<->|<=>|⇔|⟺", "↔"), (r"->|=>|⇒|⟹", "→"), (r"&&|&", "∧"), (r"\|\||\|", "∨"),
                (r"[!~¬]", "¬"), (r"\bxor\b", "⊕"), (r"\band\b|\bund\b", "∧"), (r"\bor\b|\boder\b", "∨"),
                (r"\bnot\b|\bnicht\b", "¬"), (r"\bwahr\b|\btrue\b", "⊤"), (r"\bfalsch\b|\bfalse\b", "⊥")]


def parse_logic(text):
    """'(p ∧ q) → r', 'p and not q', 'p -> q' -> Baum oder None.
    Knoten: ("var", name) | ("const", bool) | ("¬", x) | (op, a, b). Präzedenz ¬ > ∧ > ∨ > ⊕ > → > ↔."""
    t = text
    for pattern, sym in _LOGIC_WORDS:
        t = re.sub(pattern, sym, t)
    tokens = re.findall(r"[a-z][₀-₉0-9']*|[⊤⊥10]|[¬∧∨⊕→↔()]|\S", t.replace(" ", ""))
    if not tokens:
        return None
    pos = 0

    def peek():
        return tokens[pos] if pos < len(tokens) else None

    def take():
        nonlocal pos
        pos += 1
        return tokens[pos - 1]

    def unary():
        tok = peek()
        if tok == "¬":
            take()
            return ("¬", unary())
        if tok == "(":
            take()
            node = binary(1)
            if take() != ")":
                raise ValueError
            return node
        if tok is None:
            raise ValueError
        take()
        if tok in ("⊤", "1"):
            return ("const", True)
        if tok in ("⊥", "0"):
            return ("const", False)
        if re.fullmatch(r"[a-z][₀-₉0-9']*", tok) and tok != "v":
            return ("var", tok)
        raise ValueError

    def binary(level):
        if level > 5:
            return unary()
        op = next(o for o, p in LOGIC_PREC.items() if p == level)
        left = binary(level + 1)
        if op == "→":  # rechtsassoziativ: p → q → r = p → (q → r)
            if peek() == "→":
                take()
                return ("→", left, binary(level))
            return left
        while peek() == op:
            take()
            left = (op, left, binary(level + 1))
        return left

    try:
        node = binary(1)
        if pos != len(tokens):
            return None
        return node
    except (ValueError, IndexError, StopIteration):
        return None


def eval_logic(node, env):
    kind = node[0]
    if kind == "var":
        return env[node[1]]
    if kind == "const":
        return node[1]
    if kind == "¬":
        return not eval_logic(node[1], env)
    a, b = eval_logic(node[1], env), eval_logic(node[2], env)
    return {"∧": a and b, "∨": a or b, "⊕": a != b, "→": (not a) or b, "↔": a == b}[kind]


def logic_vars(node, out=None):
    out = [] if out is None else out
    if node[0] == "var" and node[1] not in out:
        out.append(node[1])
    for child in node[1:]:
        if isinstance(child, tuple):
            logic_vars(child, out)
    return out


def _var_key(name):
    m = re.fullmatch(r"([a-z])(.*)", name)
    return (m.group(1), m.group(2)) if m else (name, "")


def logic_str(node, parent=None, side=None):
    """Baum -> Text mit nur nötigen Klammern."""
    kind = node[0]
    if kind == "var":
        return node[1]
    if kind == "const":
        return "⊤" if node[1] else "⊥"
    if kind == "¬":
        inner = logic_str(node[1], "¬")
        return "¬" + (f"({inner})" if node[1][0] in LOGIC_PREC else inner)
    text = f"{logic_str(node[1], kind, 'l')} {kind} {logic_str(node[2], kind, 'r')}"
    if parent in LOGIC_PREC:
        p, c = LOGIC_PREC[parent], LOGIC_PREC[kind]
        same_ok = c == p and parent == kind and parent in ("∧", "∨") and side == "l"
        if c < p or (c == p and not same_ok) or parent in ("→", "↔", "⊕"):  # (p ∧ q) → r: lesbarer mit Klammern
            return f"({text})"
    elif parent == "¬":
        return text
    return text


def logic_columns(node, limit=6):
    """Spalten der Tabelle: Teilausdrücke (innen nach außen), der Gesamtausdruck zuletzt."""
    seen, cols = set(), []

    def walk(n):
        for child in n[1:]:
            if isinstance(child, tuple):
                walk(child)
        if n[0] in LOGIC_PREC or n[0] == "¬":
            s = logic_str(n)
            if s not in seen:
                seen.add(s)
                cols.append(n)
    walk(node)
    if not cols:
        cols = [node]
    inner = cols[:-1][-(limit - 1):] if limit > 1 else []
    return inner + [cols[-1]]


def logic_rows(names):
    """Alle Belegungen, Konvention: oben alles wahr."""
    n = len(names)
    return [{v: not (i >> (n - 1 - k)) & 1 for k, v in enumerate(names)} for i in range(1 << n)]


def logic_verdict(node, names=None):
    names = names or sorted(logic_vars(node), key=_var_key)
    values = [eval_logic(node, env) for env in logic_rows(names)]
    k = sum(values)
    if k == len(values):
        return "Tautologie", values
    if k == 0:
        return "Kontradiktion (unerfüllbar)", values
    return f"erfüllbar ({k} von {len(values)} Zeilen wahr)", values


def render_truth_table(node, size=None, digits=False, compare=None, hide_result=False, title=""):
    """Wahrheitstabelle als Bild. size=None: natürliche Größe (für OneNote). compare: zweiter Baum (Vergleichsspalte).
    hide_result: letzte Spalte mit '?' (für Übungen)."""
    ss = 2
    names = sorted(set(logic_vars(node)) | (set(logic_vars(compare)) if compare else set()), key=_var_key)
    cols = [("var", v) for v in names] + logic_columns(node)
    if compare is not None:
        cols.append(compare)
    rows = logic_rows(names)
    font, bold = _font(15 * ss, "seguisym.ttf"), _font(15 * ss, "seguisym.ttf")
    tmp = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    headers = [logic_str(c) for c in cols]
    widths = [max(tmp.textlength(h, font=bold), tmp.textlength("w", font=font)) + 22 * ss for h in headers]
    row_h, head_h, pad = 24 * ss, 30 * ss, 12 * ss
    verdict, values = logic_verdict(node, names)
    W = int(sum(widths) + 2 * pad)
    title_h = 30 * ss if title else 0
    H = int(title_h + head_h + row_h * len(rows) + 2 * pad + (34 * ss if not hide_result else 0))
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    dark, grid = (30, 30, 30), (200, 204, 210)
    if title:
        d.text((W / 2, pad + title_h / 2 - 4 * ss), title, font=bold, fill=dark, anchor="mm")
    top = pad + title_h
    main_index = len(names) + len(logic_columns(node)) - 1
    x = pad
    other = [eval_logic(compare, env) for env in rows] if compare is not None else None
    for ci, (col, w) in enumerate(zip(cols, widths)):
        is_main = ci == main_index
        is_cmp = compare is not None and ci == len(cols) - 1
        if is_main or is_cmp:
            d.rectangle([x, top, x + w, top + head_h + row_h * len(rows)], fill=(238, 244, 253))
        d.text((x + w / 2, top + head_h / 2), headers[ci], font=bold, fill=dark, anchor="mm")
        for ri, env in enumerate(rows):
            y = top + head_h + ri * row_h
            if other is not None and (is_main or is_cmp) and values[ri] != other[ri]:
                d.rectangle([x, y, x + w, y + row_h], fill=(253, 226, 226))
            if is_main and hide_result:
                text, color = "?", (150, 150, 150)
            else:
                v = env[col[1]] if col[0] == "var" else eval_logic(col, env)
                text = ("1" if v else "0") if digits else ("w" if v else "f")
                color = ((22, 130, 60) if v else (200, 40, 40)) if (is_main or is_cmp) else dark
            d.text((x + w / 2, y + row_h / 2), text, font=font, fill=color, anchor="mm")
        x += w
    # Gitter
    y_end = top + head_h + row_h * len(rows)
    d.line([(pad, top + head_h), (W - pad, top + head_h)], fill=dark, width=ss)
    for ri in range(1, len(rows)):
        y = top + head_h + ri * row_h
        d.line([(pad, y), (W - pad, y)], fill=grid, width=1)
    x = pad
    for ci, w in enumerate(widths[:-1]):
        x += w
        d.line([(x, top), (x, y_end)], fill=dark if ci == len(names) - 1 else grid, width=ss if ci == len(names) - 1 else 1)
    d.rectangle([pad, top, W - pad, y_end], outline=dark, width=ss)
    if not hide_result:
        d.text((pad, y_end + 10 * ss), f"→ {verdict}", font=font, fill=dark)
    if size is None:
        return img.resize((W // ss, H // ss), Image.LANCZOS)
    # in die Vorschau einpassen (nicht größer als natürlich)
    canvas = Image.new("RGB", size, "white")
    scale = min(size[0] / W, size[1] / H, 1 / ss * 1.3)
    small = img.resize((max(1, int(W * scale)), max(1, int(H * scale))), Image.LANCZOS)
    canvas.paste(small, ((size[0] - small.width) // 2, (size[1] - small.height) // 2))
    return canvas


def _props_line(name, pairs, A, B):
    """Kurzfassung für eine Abbildung: 'f: Funktion ✓ · injektiv ✗ (…) · surjektiv ✓'."""
    props = dict(relation_properties(pairs, ("between", A, B))[0])
    if props.get("linkstotal") or props.get("rechtseindeutig"):
        return f"{name}: keine Funktion ({props.get('linkstotal') or props.get('rechtseindeutig')})", False
    parts = [f"{name}: Funktion ✓"]
    for key in ("injektiv", "surjektiv"):
        parts.append(f"{key} ✓" if props.get(key) is None else f"{key} ✗ ({props[key]})")
    if props.get("injektiv") is None and props.get("surjektiv") is None:
        parts.append("bijektiv ✓")
    return "  ·  ".join(parts), True


def compose_pairs(p1, p2):
    """g∘f als Paare: (a, c), wenn a f b und b g c."""
    return list(dict.fromkeys((a, c) for a, b in p1 for b2, c in p2 if b == b2))


CHAIN_SETS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
CHAIN_MAPS = "fghkpqrsuvw"
CHAIN_COLORS = [(37, 99, 235), (22, 150, 80), (147, 51, 234), (8, 145, 178), (219, 39, 119), (161, 98, 7)]


def chain_names(n_maps):
    return [CHAIN_MAPS[i] if i < len(CHAIN_MAPS) else f"f{i + 1}" for i in range(n_maps)]


def chain_compose(maps):
    """Paare der Gesamtverkettung (letzte ∘ … ∘ erste)."""
    total = maps[0] if maps else []
    for nxt in maps[1:]:
        total = compose_pairs(total, nxt)
    return total


def render_chain(sets, maps, size=(800, 600), show_props=True):
    """Verkettung über beliebig viele Mengen: sets[i] → sets[i+1] über maps[i]; die Gesamtverkettung
    (z. B. h∘g∘f) als orange gestrichelte Bögen von der ersten zur letzten Menge."""
    ss = 2
    W, H = size[0] * ss, size[1] * ss
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    n = len(sets)
    labels = [CHAIN_SETS[i] if i < len(CHAIN_SETS) else f"M{i + 1}" for i in range(n)]
    names = chain_names(n - 1)
    comp_name = "∘".join(reversed(names))
    scale = max(0.6, min(1.0, 4 / n))  # viele Mengen: Schrift etwas kleiner
    font, small = _font(int(16 * ss * scale), "seguisym.ttf"), _font(int(13 * ss * scale), "seguisym.ttf")
    dark, orange = (30, 30, 30), (225, 115, 20)
    comp = chain_compose(maps)
    lines = []
    if show_props:
        for i, (name, pairs) in enumerate(zip(names, maps)):
            lines.append((_props_line(name, pairs, sets[i], sets[i + 1])[0], CHAIN_COLORS[i % len(CHAIN_COLORS)]))
        if n > 2:
            lines.append((f"{comp_name} = {{" + ", ".join(f"({a},{c})" for a, c in comp) + "}  (orange)", dark))
            lines.append((_props_line(comp_name, comp, sets[0], sets[-1])[0], dark))
    line_h = int(20 * ss * scale)
    text_h = len(lines) * line_h + (10 * ss if lines else 0)
    area_h = H - text_h
    step = min(40 * ss, (area_h - 70 * ss) / max(max((len(x) for x in sets), default=1), 1))
    xs = [W * (0.12 + 0.76 * i / max(n - 1, 1)) for i in range(n)]
    rx = min(60 * ss, (xs[1] - xs[0]) * 0.32 if n > 1 else 60 * ss)
    pos, tops = {}, []
    for i, (items, label) in enumerate(zip(sets, labels)):
        x0 = xs[i]
        h = max(len(items), 1) * step + 30 * ss
        top = area_h / 2 - h / 2 + 14 * ss
        tops.append(top)
        d.ellipse([x0 - rx, top, x0 + rx, top + h], outline=dark, width=2 * ss)
        d.text((x0, top - 8 * ss), label, font=font, fill=dark, anchor="md")
        if not items:
            d.text((x0, top + h / 2), "∅", font=font, fill=(150, 150, 150), anchor="mm")
        for k, e in enumerate(items):
            y = top + 15 * ss + step / 2 + k * step
            pos[(i, e)] = (x0, y)
            d.ellipse([x0 - 5 * ss, y - 5 * ss, x0 + 5 * ss, y + 5 * ss], fill=(25, 25, 25))
            if i == 0:  # Beschriftung so, dass keine Pfeile darüber laufen
                d.text((x0 - 12 * ss, y), e, font=font, fill=dark, anchor="rm")
            elif i == n - 1:
                d.text((x0 + 12 * ss, y), e, font=font, fill=dark, anchor="lm")
            else:
                d.text((x0, y - 8 * ss), e, font=small, fill=dark, anchor="mb")
    for i, (name, pairs) in enumerate(zip(names, maps)):
        color = CHAIN_COLORS[i % len(CHAIN_COLORS)]
        for a, b2 in pairs:
            if (i, a) in pos and (i + 1, b2) in pos:
                (x1, y1), (x2, y2) = pos[(i, a)], pos[(i + 1, b2)]
                _arrow(d, (x1 + 9 * ss, y1), (x2 - 9 * ss, y2), color, 2 * ss, 12 * ss)
        d.text(((xs[i] + xs[i + 1]) / 2, 14 * ss), name, font=font, fill=color, anchor="mt")
    # Gesamtverkettung: gestrichelte Bögen von der ersten zur letzten Menge (über die mittleren hinweg)
    if n > 2:
        drawn = [(a, c) for a, c in comp if (0, a) in pos and (n - 1, c) in pos]
        for k, (a, c) in enumerate(drawn):
            (x1, y1), (x2, y2) = pos[(0, a)], pos[(n - 1, c)]
            x1, x2 = x1 + 9 * ss, x2 - 9 * ss
            cy = max(34 * ss, min(tops[1:-1]) - 26 * ss - k * 7 * ss)
            cx = (x1 + x2) / 2
            pts = [((1 - t) ** 2 * x1 + 2 * (1 - t) * t * cx + t * t * x2,
                    (1 - t) ** 2 * y1 + 2 * (1 - t) * t * cy + t * t * y2) for t in [j / 60 for j in range(61)]]
            for j in range(0, 58, 4):
                d.line(pts[j:j + 3], fill=orange, width=2 * ss)
            _arrow(d, pts[-4], pts[-1], orange, 2 * ss, 12 * ss)
        if drawn:
            d.text((W / 2, 14 * ss + line_h), comp_name, font=font, fill=orange, anchor="mt")
    y = area_h + 4 * ss
    for line, color in lines:
        while d.textlength(line, font=small) > W - 30 * ss and len(line) > 10:
            line = line[:-2].rstrip("…") + "…"
        d.text((18 * ss, y), line, font=small, fill=color)
        y += line_h
    return img.resize(size, Image.LANCZOS)


# --- Geometrie: Polygone mit Beschriftung --------------------------------------
GREEK = "αβγδεζηθικλμνξοπρστυφχψω"
POLY_NAMES = {3: "Dreieck", 4: "Viereck", 5: "Fünfeck", 6: "Sechseck", 7: "Siebeneck", 8: "Achteck"}


def poly_side_names(n):
    """Dreieck: a gegenüber A (a = BC, b = CA, c = AB); sonst a = AB, b = BC, …"""
    letters = "abcdefghijklmnopqrstuvwxyz"
    if n == 3:
        return ["c", "a", "b"]  # Seiten AB, BC, CA
    return [letters[i % 26] for i in range(n)]


def poly_angles(coords):
    """Innenwinkel (Grad) an jeder Ecke – auch bei nicht konvexen Polygonen."""
    n = len(coords)
    area2 = sum(coords[i][0] * coords[(i + 1) % n][1] - coords[(i + 1) % n][0] * coords[i][1] for i in range(n))
    orient = 1 if area2 > 0 else -1
    out = []
    for i in range(n):
        (px_, py_), (x, y), (nx_, ny_) = coords[i - 1], coords[i], coords[(i + 1) % n]
        v1, v2 = (px_ - x, py_ - y), (nx_ - x, ny_ - y)
        ang = math.degrees(math.atan2(v1[0] * v2[1] - v1[1] * v2[0], v1[0] * v2[0] + v1[1] * v2[1]))
        # Innenwinkel: bei Gegenuhrzeigersinn ist der Winkel von v2 nach v1 (mathematisch positiv) innen
        inner = (-ang * orient) % 360
        out.append(inner)
    return out


def geo_view(points):
    """Sichtbarer Bereich (Einheiten): Polygon mittig mit Rand; ohne/zu wenige Punkte ein Standard-Gitter."""
    if len(points) < 2:
        xs = [p[1] for p in points] + [-1, 8]
        ys = [p[2] for p in points] + [-1, 6]
        return min(xs) - 1, max(xs) + 1, min(ys) - 1, max(ys) + 1
    xs, ys = [p[1] for p in points], [p[2] for p in points]
    span = max(max(xs) - min(xs), max(ys) - min(ys), 3)
    pad = span * 0.28  # Platz für Beschriftungen
    cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
    hx, hy = (max(xs) - min(xs)) / 2 + pad, (max(ys) - min(ys)) / 2 + pad
    return cx - hx, cx + hx, cy - hy, cy + hy


def label_number(text):
    """Zahl aus einer Beschriftung: '60°' -> 60, 'c = 6 cm' -> 6, 'x' -> None."""
    m = re.findall(r"\d+(?:[.,]\d+)?", text or "")
    return _num(m[-1]) if m else None


def _solve_linear(A, b):
    """Gauß-Elimination (kleine Systeme) -> x oder None."""
    n = len(b)
    M = [row[:] + [b[i]] for i, row in enumerate(A)]
    for c in range(n):
        piv = max(range(c, n), key=lambda r: abs(M[r][c]))
        if abs(M[piv][c]) < 1e-14:
            return None
        M[c], M[piv] = M[piv], M[c]
        for r in range(n):
            if r != c:
                f = M[r][c] / M[c][c]
                if f:
                    M[r] = [a - f * b_ for a, b_ in zip(M[r], M[c])]
    return [M[i][n] / M[i][i] for i in range(n)]


def solve_polygon(coords, sides, angles, weights=None, reg=0.02, _polish=True):
    """Ecken so wenig wie möglich verschieben, bis Seitenlängen {i: L} (Seite i = Ecke i -> i+1) und
    Innenwinkel {i: Grad} stimmen (Levenberg-Marquardt). -> (neue Ecken, größte Abweichung)."""
    n = len(coords)
    x0 = [v for pt in coords for v in pt]
    w = weights or [1.0] * n
    scale = max(1e-9, max(math.dist(coords[i], coords[(i + 1) % n]) for i in range(n)))

    def residuals(x):
        pts = [(x[2 * i], x[2 * i + 1]) for i in range(n)]
        r = []
        for i, L in sides.items():
            r.append((math.dist(pts[i], pts[(i + 1) % n]) - L) / scale)
        if angles:
            inner = poly_angles(pts)
            for i, a in angles.items():
                r.append(math.radians(inner[i] - a))
        for k in range(2 * n):
            r.append(reg * w[k // 2] * (x[k] - x0[k]) / scale)
        return r

    x, lam = x0[:], 1e-3
    cur = residuals(x)
    cost = sum(v * v for v in cur)
    for _ in range(200):
        J = []
        for k in range(2 * n):  # numerische Ableitung
            h = 1e-6 * scale
            xk = x[:]
            xk[k] += h
            J.append([(a - b_) / h for a, b_ in zip(residuals(xk), cur)])
        JTJ = [[sum(J[i][m] * J[j][m] for m in range(len(cur))) for j in range(2 * n)] for i in range(2 * n)]
        JTr = [sum(J[i][m] * cur[m] for m in range(len(cur))) for i in range(2 * n)]
        while True:
            A = [[JTJ[i][j] + (lam * (JTJ[i][i] + 1e-9) if i == j else 0) for j in range(2 * n)] for i in range(2 * n)]
            step = _solve_linear(A, [-v for v in JTr])
            if step is None:
                lam *= 10
                if lam > 1e8:
                    break
                continue
            xn = [a + b_ for a, b_ in zip(x, step)]
            rn = residuals(xn)
            cn = sum(v * v for v in rn)
            if cn < cost:
                x, cur, cost, lam = xn, rn, cn, max(lam / 3, 1e-9)
                break
            lam *= 4
            if lam > 1e8:
                break
        if lam > 1e8 or cost < 1e-20:
            break
    pts = [(x[2 * i], x[2 * i + 1]) for i in range(n)]
    if _polish:  # zweiter Durchgang fast ohne Bremse: Vorgaben exakt treffen
        return solve_polygon(pts, sides, angles, weights, reg=1e-5, _polish=False)
    err = 0.0
    for i, L in sides.items():
        err = max(err, abs(math.dist(pts[i], pts[(i + 1) % n]) - L) / max(L, 1e-9))
    inner = poly_angles(pts)
    for i, a in angles.items():
        err = max(err, abs(inner[i] - a) / 180)
    return pts, err


def render_geometry(points, size, view=None, show=("ecken", "seiten", "laengen", "winkel"), transform=None,
                    side_labels=None, angle_labels=None):
    """points: [(Name, x, y)]. Zeichnet das Polygon mit Gitter und Beschriftungen.
    side_labels / angle_labels: {Index: eigener Text} ersetzen die automatische Beschriftung."""
    side_labels, angle_labels = side_labels or {}, angle_labels or {}
    hits = []  # (Art, Index, x, y) in End-Pixeln – zum Anklicken der Beschriftungen
    ss = 2
    W, H = size[0] * ss, size[1] * ss
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    x_lo, x_hi, y_lo, y_hi = view or geo_view(points)
    margin = 18 * ss
    unit = min((W - 2 * margin) / (x_hi - x_lo), (H - 2 * margin) / (y_hi - y_lo))
    ox = (W - unit * (x_hi - x_lo)) / 2 - x_lo * unit
    oy = (H + unit * (y_hi - y_lo)) / 2 + y_lo * unit

    def px(x, y):
        return ox + x * unit, oy - y * unit

    if transform is not None:  # für Klicks: Pixel (Endgröße) <-> Einheiten
        transform.update(ox=ox / ss, oy=oy / ss, unit=unit / ss)
    # Karo-Gitter (ganze Einheiten)
    for gx in range(math.floor(x_lo), math.ceil(x_hi) + 1):
        X = px(gx, 0)[0]
        d.line([(X, 0), (X, H)], fill=(232, 236, 241), width=1)
    for gy in range(math.floor(y_lo), math.ceil(y_hi) + 1):
        Y = px(0, gy)[1]
        d.line([(0, Y), (W, Y)], fill=(232, 236, 241), width=1)
    font, small = _font(15 * ss, "seguisym.ttf"), _font(12 * ss, "seguisym.ttf")
    dark, blue, red, green = (30, 30, 30), (37, 99, 235), (200, 60, 40), (22, 130, 60)
    coords = [(x, y) for _, x, y in points]
    pts = [px(x, y) for x, y in coords]
    n = len(points)
    if n >= 3:
        overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
        ImageDraw.Draw(overlay).polygon(pts, fill=(37, 99, 235, 28))
        img.paste(overlay, (0, 0), overlay)
    if n >= 2:
        d.line(pts + ([pts[0]] if n >= 3 else []), fill=blue, width=int(2.5 * ss), joint="curve")
    cx = sum(p[0] for p in pts) / n if n else 0
    cy = sum(p[1] for p in pts) / n if n else 0
    # Winkel (Bogen + Wert)
    if n >= 3 and "winkel" in show:
        angles = poly_angles(coords)
        for i in range(n):
            (x0, y0) = pts[i]
            a1 = math.degrees(math.atan2(pts[i - 1][1] - y0, pts[i - 1][0] - x0))
            a2 = math.degrees(math.atan2(pts[(i + 1) % n][1] - y0, pts[(i + 1) % n][0] - x0))
            sweep = angles[i]
            # Bogen innen: Start so wählen, dass der Bogen die Länge des Innenwinkels hat
            start, end = (a1, a1 + sweep) if abs(((a2 - a1) % 360) - sweep) < 1e-6 else (a2, a2 + sweep)
            r = min(22 * ss, 0.35 * min(math.dist(pts[i], pts[i - 1]), math.dist(pts[i], pts[(i + 1) % n])))
            if abs(sweep - 90) < 0.05:  # rechter Winkel: Quadrat mit Punkt
                q = r * 0.6
                ux = (math.cos(math.radians(start)), math.sin(math.radians(start)))
                vx = (math.cos(math.radians(end)), math.sin(math.radians(end)))
                c1 = (x0 + ux[0] * q, y0 + ux[1] * q)
                c3 = (x0 + vx[0] * q, y0 + vx[1] * q)
                c2 = (c1[0] + vx[0] * q, c1[1] + vx[1] * q)
                d.line([c1, c2, c3], fill=red, width=ss)
                mid = ((x0 + c2[0]) / 2, (y0 + c2[1]) / 2)
                d.ellipse([mid[0] - 2 * ss, mid[1] - 2 * ss, mid[0] + 2 * ss, mid[1] + 2 * ss], fill=red)
            else:
                d.arc([x0 - r, y0 - r, x0 + r, y0 + r], start, end, fill=red, width=ss)
            bis = math.radians(start + sweep / 2)
            label = angle_labels.get(i) or f"{GREEK[i % len(GREEK)]} = {fmt_num(round(sweep, 1))}°"
            dist = r + 8 * ss + d.textlength(label, font=small) / 2 * abs(math.cos(bis)) + 6 * ss * abs(math.sin(bis))
            lx, ly = x0 + math.cos(bis) * dist, y0 + math.sin(bis) * dist
            d.text((lx, ly), label, font=small, fill=red, anchor="mm")
            hits.append(("winkel", i, lx / ss, ly / ss))
    # Seiten: Name und/oder Länge außen an der Kantenmitte
    if n >= 2 and ("seiten" in show or "laengen" in show):
        names = poly_side_names(n) if n >= 3 else ["a"]
        for i in range(n if n >= 3 else 1):
            (x1, y1), (x2, y2) = pts[i], pts[(i + 1) % n]
            mx, my = (x1 + x2) / 2, (y1 + y2) / 2
            nx_, ny_ = -(y2 - y1), x2 - x1
            norm = math.hypot(nx_, ny_) or 1
            nx_, ny_ = nx_ / norm, ny_ / norm
            if (mx + nx_ - cx) ** 2 + (my + ny_ - cy) ** 2 < (mx - cx) ** 2 + (my - cy) ** 2:
                nx_, ny_ = -nx_, -ny_  # nach außen
            length = math.dist(coords[i], coords[(i + 1) % n])
            parts = []
            if "seiten" in show:
                parts.append(names[i])
            if "laengen" in show:
                parts.append(fmt_num(round(length, 2)))
            text = side_labels.get(i) or " = ".join(parts)
            off = 6 * ss + d.textlength(text, font=small) / 2 * abs(nx_) + 9 * ss * abs(ny_)  # Text ganz neben die Kante
            d.text((mx + nx_ * off, my + ny_ * off), text, font=small, fill=green, anchor="mm")
            hits.append(("seite", i, (mx + nx_ * off) / ss, (my + ny_ * off) / ss))
    # Ecken
    for i, ((name, _, _), (x, y)) in enumerate(zip(points, pts)):
        d.ellipse([x - 4 * ss, y - 4 * ss, x + 4 * ss, y + 4 * ss], fill=dark)
        if "ecken" in show:
            dx, dy = x - cx, y - cy
            norm = math.hypot(dx, dy) or 1
            d.text((x + dx / norm * 16 * ss, y + dy / norm * 16 * ss), name, font=font, fill=dark, anchor="mm")
            hits.append(("ecke", i, (x + dx / norm * 16 * ss) / ss, (y + dy / norm * 16 * ss) / ss))
    if not points:
        d.text((W / 2, H / 2), "Ins Gitter klicken, um Ecken zu setzen", font=font, fill=(150, 150, 150), anchor="mm")
    if transform is not None:
        transform["hits"] = hits
    return img.resize(size, Image.LANCZOS)


# --- Äquivalenzrelationen: aus Vorschrift, Zerlegung oder als Hülle ------------------
CLASS_COLORS = [(37, 99, 235), (22, 150, 80), (225, 115, 20), (147, 51, 234), (219, 39, 119), (8, 145, 178),
                (161, 98, 7), (90, 90, 90)]


INFINITE_SETS = {"ℝ": "ℝ", "R": "ℝ", "ℚ": "ℚ", "Q": "ℚ", "ℤ": "ℤ", "Z": "ℤ", "ℕ": "ℕ", "N": "ℕ", "ℕ₀": "ℕ₀", "N0": "ℕ₀"}
INFINITE_SAMPLE = {"ℤ": [str(i) for i in range(-5, 6)], "ℕ": [str(i) for i in range(1, 11)],
                   "ℕ₀": [str(i) for i in range(0, 10)]}
_REAL_SAMPLE = [-3, -2, -1.5, -1, -0.5, -0.25, 0, 0.25, 0.5, 1, 1.5, 2, 3, math.sqrt(2), -math.pi]


def real_relation_properties(pred):
    """Eigenschaften einer Relation auf ℝ an Beispielzahlen prüfen -> ([(Name, Gegenbeispiel)], Fazit)."""
    S = _REAL_SAMPLE
    f = lambda v: fmt_num(round(v, 2)).replace("-", "−")

    def P(x, y):  # Paar; bei Kommazahlen mit „;“ trennen, sonst lesbar „(1,2)“
        a, b = f(x), f(y)
        return f"({a}; {b})" if "," in a + b else f"({a},{b})"
    refl = next((f"{P(x, x)} fehlt" for x in S if not pred(x, x)), None)
    sym = next((f"{P(x, y)} ohne {P(y, x)}" for x in S for y in S if pred(x, y) and not pred(y, x)), None)
    anti = next((f"{P(x, y)} und {P(y, x)}" for x in S for y in S if x != y and pred(x, y) and pred(y, x)), None)
    trans = next((f"{P(x, y)}, {P(y, z)} ohne {P(x, z)}" for x in S for y in S if pred(x, y)
                  for z in S if pred(y, z) and not pred(x, z)), None)
    props = [("reflexiv", refl), ("symmetrisch", sym), ("antisymmetrisch", anti), ("transitiv", trans)]
    ok = {n: r is None for n, r in props}
    if ok["reflexiv"] and ok["symmetrisch"] and ok["transitiv"]:
        verdict = "Äquivalenzrelation"
    elif ok["reflexiv"] and ok["antisymmetrisch"] and ok["transitiv"]:
        verdict = "Halbordnung (partielle Ordnung)"
    else:
        verdict = ""
    return props, verdict


def render_relation_plane(pred, size, desc, name="ℝ", show_props=True, eq=None):
    """Relation auf ℝ als Relationsgraph: alle (x, y) mit x ~ y eingefärbt (-4 … 4)."""
    ss = 2
    W, H = size[0] * ss, size[1] * ss
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    font, small = _font(15 * ss, "seguisym.ttf"), _font(12 * ss, "seguisym.ttf")
    props, verdict = real_relation_properties(pred) if show_props else ([], "")
    text_h = (len(props) + 2) * 19 * ss if props else 10 * ss
    side = min(W * 0.55, H - text_h - 20 * ss)
    left, top = 30 * ss, 12 * ss
    lo, hi = -4.0, 4.0
    unit = side / (hi - lo)
    px = lambda x, y: (left + (x - lo) * unit, top + (hi - y) * unit)
    cell = 3 * ss
    n = int(side / cell)
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    for i in range(n):
        for j in range(n):
            x = lo + (i + 0.5) * cell / unit
            y = hi - (j + 0.5) * cell / unit
            try:
                if eq and eq["op"] in ("=", "≠"):  # Gleichung: Zelle färben, wenn die Differenz darin das Vorzeichen wechselt
                    h = cell / unit / 2
                    vals = [eq["diff"](x + dx, y + dy) for dx in (-h, h) for dy in (-h, h)]
                    vals = [v for v in vals if v is not None]
                    on_line = bool(vals) and (min(vals) <= 0 <= max(vals))
                    inside = on_line if eq["op"] == "=" else not on_line
                else:
                    inside = pred(x, y)
            except Exception:
                inside = False
            if inside:
                X, Y = left + i * cell, top + j * cell
                od.rectangle([X, Y, X + cell, Y + cell], fill=(37, 99, 235, 110))
    img.paste(overlay, (0, 0), overlay)
    dark, grid = (30, 30, 30), (225, 229, 235)
    for k in range(int(lo), int(hi) + 1):
        X, _ = px(k, 0)
        _, Y = px(0, k)
        d.line([(X, top), (X, top + side)], fill=grid, width=1)
        d.line([(left, Y), (left + side, Y)], fill=grid, width=1)
    X0, Y0 = px(0, 0)
    d.line([(left, Y0), (left + side, Y0)], fill=dark, width=ss)
    d.line([(X0, top), (X0, top + side)], fill=dark, width=ss)
    for k in (-3, -2, -1, 1, 2, 3):
        d.text((px(k, 0)[0], Y0 + 4 * ss), str(k).replace("-", "−"), font=small, fill=(90, 90, 90), anchor="ma")
        d.text((X0 - 4 * ss, px(0, k)[1]), str(k).replace("-", "−"), font=small, fill=(90, 90, 90), anchor="rm")
    d.text((left + side + 4 * ss, Y0), "x", font=small, fill=dark, anchor="lm")
    d.text((X0 + 4 * ss, top), "y", font=small, fill=dark, anchor="lt")
    # Beschreibung rechts neben dem Bild
    tx = left + side + 22 * ss
    lines = [f"Relation auf {name}:", f"x ~ y ⇔ {desc}", "", "blau: alle (x, y) mit x ~ y"]
    for i, line in enumerate(lines):
        while d.textlength(line, font=small) > W - tx - 8 * ss and len(line) > 8:
            line = line[:-2].rstrip("…") + "…"
        d.text((tx, top + i * 20 * ss), line, font=font if i == 1 else small, fill=dark)
    y = top + side + 10 * ss
    for pname, reason in props:
        mark, color = ("✓", (22, 130, 60)) if reason is None else ("✗", (200, 40, 40))
        d.text((24 * ss, y), f"{mark}  {pname}" + (f"   (z. B. {reason})" if reason else ""), font=small, fill=color)
        y += 19 * ss
    if props:
        d.text((24 * ss, y + 2 * ss), f"→ {verdict}" if verdict else "→ keine Äquivalenzrelation", font=font, fill=dark)
    return img.resize(size, Image.LANCZOS)


def ab_rule(text):
    """'a ~ b ⇔ a+b gerade', '3 | a-b', 'a-b durch 3 teilbar', 'a ≡ b mod 3', 'a² = b²', '|a| = |b|'
    -> (Beschreibung, Prädikat(a, b)) oder None."""
    t = text.strip()
    # Anzeige: so wie getippt, ohne Vorspann „x ~ y ⇔“
    shown = re.sub(r"^\s*\w\s*[~∼R]\s*\w\s*(?::?⇔|<=>|:<=>|⟺|genau dann wenn|gdw\.?|wenn|:)?\s*", "", t) or t
    # Variablen frei wählbar: x,y / m,n / n,m / k,l / a,b -> intern a,b (erste = linkes Element)
    for v1, v2 in (("x", "y"), ("n", "m"), ("m", "n"), ("k", "l"), ("u", "v")):
        found = [v for v in (v1, v2) if re.search(rf"(?<![A-Za-z]){v}(?![A-Za-z])", t)]
        if len(found) == 2 and not re.search(r"(?<![A-Za-z])[ab](?![A-Za-z])", t):
            head = re.match(rf"^\s*({v1}|{v2})\s*[~∼R]\s*({v1}|{v2})", t)
            first, second = (head.group(1), head.group(2)) if head else (v1, v2)
            t = re.sub(rf"(?<![A-Za-z]){first}(?![A-Za-z])", "\0A", t)
            t = re.sub(rf"(?<![A-Za-z]){second}(?![A-Za-z])", "\0B", t)
            t = t.replace("\0A", "a").replace("\0B", "b")
            break
    t = re.sub(r"^\s*a\s*[~∼R]\s*b\s*(?::?⇔|<=>|:<=>|⟺|genau dann wenn|gdw\.?|wenn|:)?\s*", "", t)
    if not re.search(r"(?<![A-Za-z])[ab](?![A-Za-z])", t) or re.search(r"\(\s*[^,()]+\s*,\s*[^,()]+\s*\)", t):
        return None

    def num_fn(expr):
        e = re.sub(r"(?<![A-Za-z])a(?![A-Za-z])", "x", expr)
        e = re.sub(r"(?<![A-Za-z])b(?![A-Za-z])", "y", e).replace("mod", "%")
        return _compile_expr(e, ("x", "y"))

    def divisible(expr, n):
        f = num_fn(expr)
        return f and (lambda a, b: (v := f(a, b)) is not None and abs(v / n - round(v / n)) < 1e-9)

    m = re.fullmatch(r"(.+?)\s*(?:ist\s*)?(gerade|ungerade)", t, re.I)
    if m:
        f = num_fn(m.group(1))
        odd = m.group(2).lower() == "ungerade"
        return f and (shown, lambda a, b: (v := f(a, b)) is not None and abs(v - round(v)) < 1e-9 and (round(v) % 2 == 1) == odd)
    m = re.fullmatch(r"(.+?)\s*∈\s*V\s*_?\s*(?:₂|2)", t)
    if m:
        g = divisible(m.group(1), 2)
        return g and (shown, g)
    m = re.fullmatch(r"(\d+)\s*[|∣]\s*(.+)", t)
    if m:
        g = divisible(m.group(2), int(m.group(1)))
        return g and (shown, g)
    m = re.fullmatch(r"(.+?)\s*(?:ist\s*)?durch\s*(\d+)\s*teilbar", t, re.I)
    if m:
        g = divisible(m.group(1), int(m.group(2)))
        return g and (shown, g)
    m = re.fullmatch(r"(.+?)\s*≡\s*(.+?)\s*\(?\s*mod\s*(\d+)\s*\)?", t)
    if m:
        g = divisible(f"({m.group(1)})-({m.group(2)})", int(m.group(3)))
        return g and (shown, g)
    m = re.fullmatch(r"(.+?)\s*(=|≠|!=|<=|>=|≤|≥|<|>)\s*(.+)", t)
    if m:
        f = num_fn(f"({m.group(1)})-({m.group(3)})")
        op = {"!=": "≠", "<=": "≤", ">=": "≥"}.get(m.group(2), m.group(2))
        tests = {"=": lambda d: abs(d) < 1e-9, "≠": lambda d: abs(d) >= 1e-9, "<": lambda d: d < -1e-12,
                 ">": lambda d: d > 1e-12, "≤": lambda d: d <= 1e-12, "≥": lambda d: d >= -1e-12}[op]
        if not f:
            return None
        pred = lambda a, b: (d := f(a, b)) is not None and tests(d)
        pred_eq = {"diff": f, "op": op}  # für den Relationsgraphen (Gleichungen als Linie)
        return (shown, pred, pred_eq)
    return None


def partition_classes(text):
    """'{1,3,5},{2,4}' -> [['1','3','5'], ['2','4']] oder None."""
    t = text.strip()
    blocks = re.findall(r"\{([^{}]*)\}", t)
    if len(blocks) < 1 or re.sub(r"\{[^{}]*\}|[,;\s]", "", t):
        return None
    classes = [_elements(b) for b in blocks]
    return classes if all(classes) else None


def equivalence_hull(pairs, M):
    """Kleinste Äquivalenzrelation, die die Paare enthält (Warshall). -> Paare."""
    idx = {x: i for i, x in enumerate(M)}
    n = len(M)
    R = [[i == j for j in range(n)] for i in range(n)]
    for a, b in pairs:
        if a in idx and b in idx:
            R[idx[a]][idx[b]] = R[idx[b]][idx[a]] = True
    for k in range(n):
        for i in range(n):
            if R[i][k]:
                for j in range(n):
                    if R[k][j]:
                        R[i][j] = True
    return [(M[i], M[j]) for i in range(n) for j in range(n) if R[i][j]]


def equivalence_classes(pairs, M):
    """Klassen einer Äquivalenzrelation (in der Reihenfolge von M)."""
    rel = set(pairs)
    classes, seen = [], set()
    for x in M:
        if x not in seen:
            cls = [y for y in M if (x, y) in rel]
            seen.update(cls)
            classes.append(cls)
    return classes


ACTIONS = {"calibri": "Calibri"}  # feste Aktions-Kacheln: Name -> Beschriftung


class Clip:
    __slots__ = ("text", "pinned", "tile", "action", "suggestion", "html")

    def __init__(self, text, pinned=False, action=None, suggestion=False):
        self.text = ACTIONS[action] if action else text
        self.html = None  # Originalformatierung (z. B. Tiefgestelltes aus OneNote) zum Wiedereinfügen
        self.pinned = pinned
        self.action = action  # Aktions-Kachel: nicht löschbar, nur verschiebbar
        self.suggestion = suggestion  # Symbol-Vorschlag aus der Suche, noch nicht im Verlauf
        self.tile = None

    @property
    def fixed(self):
        return self.pinned or bool(self.action)


class Tile(ctk.CTkFrame):
    """Eine Kachel im Grid. Klick fügt ein, Ziehen sortiert um, Rechtsklick öffnet das Menü."""

    def __init__(self, master, app, clip):
        super().__init__(master, height=40, corner_radius=8, border_width=1,
                         fg_color=TILE, border_color=BORDER)
        self.pack_propagate(False)
        self.app = app
        self.clip = clip
        self.hovered = self.dragging = self.flashing = self.removing = self.selected = False
        self.flash_color = None
        self.pos = self.target = None  # aktuelle / Ziel-Position im Scrollbereich (Pixel)

        self.label = ctk.CTkLabel(self, text="", anchor="nw", justify="left", width=1, height=1,
                                  font=app.tile_font,
                                  text_color=ACCENT if clip.action else MUTED if clip.suggestion else TEXT)
        self.label.pack(fill="both", expand=True, padx=(10, 10), pady=7)
        self.update_text()

        for w in (self, self.label):
            w.bind("<Enter>", self._hover_changed, add="+")
            w.bind("<Leave>", self._hover_changed, add="+")
        for w in (self, self.label):
            w.bind("<ButtonPress-1>", lambda e: app.drag_start(e, clip), add="+")
            w.bind("<B1-Motion>", app.drag_motion, add="+")
            w.bind("<ButtonRelease-1>", app.drag_end, add="+")
            w.bind("<Button-3>", lambda e: app.tile_menu(e, clip), add="+")
        self.refresh()

    def update_text(self):
        """Text kürzen und die Kachelgröße danach bemessen."""
        app, font = self.app, self.app.measure_font
        key = (self.clip.text, app.max_text_w)
        text = app.fit_cache.get(key)
        if text is None:
            text = app.fit_cache[key] = fit_preview(self.clip.text, font, app.max_text_w)
        self.label.configure(text=text)
        lines = text.split("\n")
        w = max(font.measure(line) for line in lines) + round(22 * app.scale) + 4
        h = len(lines) * font.metrics("linespace") + round(14 * app.scale) + 4
        self.size = (max(round(TILE_MIN_WIDTH * app.scale), w), max(round(34 * app.scale), h))

    def move_to(self, x, y):
        tk.Frame.place_configure(self, x=round(x), y=round(y))

    def contains(self, widget):
        me, name = str(self), str(widget)
        return name == me or name.startswith(me + ".")

    def _hover_changed(self, _event=None):
        self.after_idle(self._check_hover)

    def _check_hover(self):
        try:
            inside = self.contains(self.winfo_containing(*self.winfo_pointerxy()))
        except Exception:
            inside = False
        if inside == self.hovered:
            return
        self.hovered = inside
        self.refresh()
        if inside and symbol_label(self.clip.text):
            self.app.tooltip_for(self.clip, source="hover")
        elif not inside and self.app._tooltip_clip is self.clip and self.app._tooltip_source == "hover":
            # nur den eigenen, per Maus geöffneten Namen ausblenden (Pfeiltasten-Auswahl bleibt)
            self.app.tooltip_for(None, source="hover")

    def flash(self, color=None):
        self.flash_color = color
        self.flashing = True
        self.refresh()
        self.after(250, self._unflash)

    def _unflash(self):
        self.flashing = False
        self.refresh()

    def refresh(self):
        if self.removing:
            border = DANGER
        elif self.flashing:
            border = self.flash_color or ACCENT
        elif self.selected:
            border = ACCENT
        elif self.dragging:
            border = "#4A4A4A"  # dezent; die blaue Kontur flackerte beim schnellen Ziehen
        elif self.clip.action:
            border = "#2C4A66"
        elif self.clip.suggestion:
            border = "#3A3A3A"
        elif self.clip.pinned:
            border = PIN
        else:
            border = BORDER
        fg = ("#2A1A18" if self.removing else "#2C2C2C" if self.dragging
              else TILE_HOVER if self.hovered or self.selected else TILE)
        self.configure(fg_color=fg, border_color=border)


class CoordsView(ctk.CTkFrame):
    """Koordinatensystem-Ansicht: oben die Grafik, unten Eingabe, Punkte-Liste und Knöpfe."""

    def __init__(self, master, app):
        super().__init__(master, fg_color=BG, corner_radius=0)
        self.app = app
        self.points = []           # [(name, x, y)]
        self.x_range = self.y_range = None
        self._redraw_job = None

        self.preview = ctk.CTkLabel(self, text="")
        self.preview.pack(fill="both", expand=True, padx=6, pady=(6, 4))
        self.preview.bind("<Configure>", lambda e: self.schedule_redraw(), add="+")
        self.preview.bind("<Button-3>", self._add_at_click, add="+")
        self.view = {}
        self._chip_drag = None  # gerade gezogener Chip
        self._edit = None       # (Chip, Eingabefeld) während ein Chip bearbeitet wird

        row = ctk.CTkFrame(self, fg_color="transparent")
        row.pack(fill="x", padx=6)
        self.entry = ctk.CTkEntry(row, height=30, corner_radius=6, border_width=1, fg_color="#1A1A1A",
                                  border_color="#333333", text_color=TEXT, font=ctk.CTkFont(size=12),
                                  placeholder_text="A 1/2  ·  f(x)=x²  ·  x -5..5")
        self.entry.pack(side="left", fill="x", expand=True)
        self.entry.bind("<Return>", self._add_from_entry)
        self.entry.bind("<Escape>", lambda e: app.close_view())
        ctk.CTkButton(row, text="+", width=30, height=30, corner_radius=6, fg_color="#2A2A2A",
                      hover_color="#3A3A3A", command=self._add_from_entry).pack(side="left", padx=(4, 0))

        self.chips = ctk.CTkFrame(self, height=30, fg_color="transparent")
        self.chips.bind("<Configure>", lambda e: self._flow_chips(), add="+")
        self.chips.pack(fill="x", padx=4, pady=(4, 0))

        buttons = ctk.CTkFrame(self, fg_color="transparent")
        buttons.pack(fill="x", padx=6, pady=(2, 6))
        style = dict(height=28, corner_radius=6, font=ctk.CTkFont(size=12))
        ctk.CTkButton(buttons, text="In OneNote einfügen", fg_color="#2A2A2A", hover_color="#3A3A3A",
                      command=lambda: app.insert_image(self.export_image()), **style).pack(side="left")
        ctk.CTkButton(buttons, text="Leeren", width=70, fg_color="#2A2A2A", hover_color="#3A3A3A",
                      command=self.clear, **style).pack(side="left", padx=4)
        self.equal_scale = False  # 1:1 erzwingen (sonst automatisch)
        self.equal_btn = ctk.CTkButton(buttons, text="1:1", width=40, fg_color="#2A2A2A", hover_color="#3A3A3A",
                                       command=self.toggle_equal, **style)
        self.equal_btn.pack(side="left", padx=(4, 0))
        ctk.CTkButton(buttons, text="⟲", width=30, fg_color="#2A2A2A", hover_color="#3A3A3A",
                      command=self.reset_zoom, **style).pack(side="left", padx=(4, 0))
        # Schließen oben links über dem Koordinatensystem
        self.close_btn = ctk.CTkButton(self, text="✕", width=24, height=24, corner_radius=12, fg_color="white",
                                       bg_color="white", hover_color="#E5E7EB", text_color="#8A8A8A",
                                       font=ctk.CTkFont(size=13), command=app.close_view)
        self.close_btn.place(x=12, y=12)
        self.functions = []  # [(name, ausdruck)]
        self.curves = []     # [(name, 'x²+y²=4')] – Kurven/Ungleichungen mit x und y
        self.notes = []      # [(schlüssel, text)] – Ergebnisse wie „injektiv ✗ …“ (nur als Chip)
        self._pan = None
        self._fast_job = None
        self.preview.bind("<ButtonPress-1>", self._pan_start, add="+")
        self.preview.bind("<B1-Motion>", self._pan_move, add="+")
        self.preview.bind("<ButtonRelease-1>", self._pan_end, add="+")
        self.segments = []   # [(schlüssel, (punktnamen …))] – Strecken und Polygone
        self.areas = []      # [(schlüssel, f, g oder "", a, b)]
        self.results = set()  # Namen der über das Analyse-Menü berechneten Punkte
        self._build_menu()

        # Eingabe, Chips und Knöpfe von unten anordnen und die Grafik zuletzt packen:
        # So schrumpft bei wenig Platz die Grafik, und die Eingabefläche bleibt immer sichtbar
        for widget in (self.preview, row, self.chips, buttons):
            widget.pack_forget()
        buttons.pack(side="bottom", fill="x", padx=6, pady=(2, 6))
        self.chips.pack(side="bottom", fill="x", padx=4, pady=(4, 0))
        row.pack(side="bottom", fill="x", padx=6)
        self.preview.pack(side="top", fill="both", expand=True, padx=6, pady=(6, 4))

    # --- Daten ---------------------------------------------------------------
    def load(self, data):
        self.points = [(str(n), float(x), float(y)) for n, x, y in data.get("points", [])]
        self.functions = [(str(n), str(e)) for n, e in data.get("functions", []) if compile_function(str(e))]
        self.curves = [(str(n), str(e)) for n, e in data.get("curves", []) if compile_curve(str(e))]
        self.notes = [(str(k), str(t)) for k, t in data.get("notes", [])]
        self.segments = [(str(k), tuple(str(n) for n in names)) for k, names in data.get("segments", [])]
        self.areas = [(str(k), str(f), str(g), float(a), float(b)) for k, f, g, a, b in data.get("areas", [])]
        self.results = {str(n) for n in data.get("results", [])}
        self.x_range = tuple(data["x_range"]) if data.get("x_range") else None
        self.y_range = tuple(data["y_range"]) if data.get("y_range") else None
        if bool(data.get("equal")) != self.equal_scale:
            self.toggle_equal()
        self._rebuild_chips()

    def dump(self):
        return {"points": [list(p) for p in self.points], "functions": [list(f) for f in self.functions],
                "curves": [list(c) for c in self.curves], "notes": [list(n) for n in self.notes],
                "segments": [[k, list(names)] for k, names in self.segments], "areas": [list(a) for a in self.areas],
                "results": sorted(self.results), "x_range": self.x_range, "y_range": self.y_range,
                "equal": self.equal_scale}

    def _next_function_name(self):
        used = {f[0] for f in self.functions}
        return next((n for n in "fghkpqrst" if n not in used), f"f{len(self.functions) + 1}")

    def _compiled(self):
        return [(f"{n}(x) = {pretty_expr(e)}", compile_function(e)) for n, e in self.functions]

    def _compiled_curves(self):
        return [(f"{n}: {pretty_expr(e)}", *compile_curve(e)) for n, e in self.curves]

    def _next_curve_name(self):
        used = {c[0] for c in self.curves} | {f[0] for f in self.functions}
        return next((n for n in "abcdkmnuvw" if n not in used), f"k{len(self.curves) + 1}")

    def _next_name(self, prefix="P"):
        used = {p[0] for p in self.points}
        i = 1
        while prefix + str(i).translate(SUBSCRIPT_DIGITS) in used:
            i += 1
        return prefix + str(i).translate(SUBSCRIPT_DIGITS)

    def _apply(self, result, replace=None):
        """Ergebnis von parse_point übernehmen. replace=(art, name): diesen Eintrag an seiner Stelle ersetzen."""
        kind = result[0]
        if kind == "range":
            _, axis, a, b = result
            setattr(self, f"{axis}_range", (a, b))
            return True
        if replace and replace[0] != kind:  # beim Bearbeiten bleibt ein Punkt ein Punkt (und umgekehrt)
            return False
        old = replace[1] if replace else None
        if kind == "segment":
            names = result[1]
            key = "".join(names)
            items, new, name = self.segments, (key, names), key
        elif kind == "area":
            _, f, g, a, b = result
            if a is None:
                bounds = self._default_bounds(f, g)
                if not bounds:
                    return False
                a, b = bounds
            key = f"{f}|{g}|{fmt_num(a)}|{fmt_num(b)}"
            items, new, name = self.areas, (key, f, g, a, b), key
        elif kind == "function":
            _, name, expr = result
            name = name or old or self._next_function_name()
            items, new = self.functions, (name, expr)
        elif kind == "curve":
            _, name, expr = result
            name = name or old or self._next_curve_name()
            items, new = self.curves, (name, expr)
        else:
            _, name, x, y = result
            name = name or old or self._next_name()
            items, new = self.points, (name, x, y)
        index = next((i for i, item in enumerate(items) if item[0] in (old, name)), len(items))
        items[:] = [item for item in items if item[0] not in (old, name)]
        items.insert(min(index, len(items)), new)
        return True

    def _add_from_entry(self, _event=None):
        result = self._parse(self.entry.get())
        if not result or not self._apply(result):
            self.entry.configure(border_color=DANGER)
            self.after(700, lambda: self.entry.configure(border_color="#333333"))
            return "break"
        self.entry.delete(0, "end")
        self._changed()
        return "break"

    KINDS = {"function": "functions", "point": "points", "segment": "segments", "area": "areas", "curve": "curves",
             "note": "notes"}

    def remove(self, kind, name):
        attr = self.KINDS[kind]
        setattr(self, attr, [item for item in getattr(self, attr) if item[0] != name])
        self.results.discard(name)
        self._changed()

    def clear(self):
        self.points, self.functions, self.x_range, self.y_range = [], [], None, None
        self.segments, self.areas, self.results, self.curves, self.notes = [], [], set(), [], []
        self._changed()

    def _changed(self):
        self._rebuild_chips()
        self.schedule_redraw()
        self.app._save_later()

    # --- Chips: ziehen zum Umsortieren, aus dem Fenster ziehen zum Löschen, Klick zum Bearbeiten ----
    CHIP_BG = "#232323"

    def _rebuild_chips(self):
        self._edit = None
        for child in self.chips.winfo_children():
            if isinstance(child, ctk.CTkFrame):  # nur Chips, nicht die interne Zeichenfläche
                child.destroy()
        items = ([("function", n, f"{n}(x) = {pretty_expr(e)}", f"{n}(x)={e}") for n, e in self.functions]
                 + [("curve", n, f"{n}: {pretty_expr(e)}", f"{n}: {e}") for n, e in self.curves]
                 + [("note", k, t, t) for k, t in self.notes]
                 + [("point", n, f"{n}({fmt_num(x)}|{fmt_num(y)})", f"{n}({fmt_num(x)}|{fmt_num(y)})")
                    for n, x, y in self.points]
                 + [("segment", k, self._segment_label(names)[0],
                     ("Strecke " if len(names) == 2 else "Polygon ") + "".join(names)) for k, names in self.segments]
                 + [("area", k, self._area_info(f, g, a, b)[0],
                     f"Fläche {f} {g + ' ' if g else ''}{fmt_num(a)}..{fmt_num(b)}") for k, f, g, a, b in self.areas])
        self._chip_order = []
        for kind, name, label, raw in items:
            chip = ctk.CTkFrame(self.chips, fg_color=self.CHIP_BG, border_color=self.CHIP_BG, border_width=1,
                                corner_radius=12, height=26)
            chip.key, chip.raw = (kind, name), raw
            chip.label = ctk.CTkLabel(chip, text=label, height=22, text_color=TEXT, font=ctk.CTkFont(size=11))
            chip.label.pack(padx=10, pady=1)
            for widget in (chip, chip.label):
                widget.bind("<ButtonPress-1>", lambda e, c=chip: self._chip_press(e, c), add="+")
                widget.bind("<B1-Motion>", self._chip_motion, add="+")
                widget.bind("<ButtonRelease-1>", self._chip_release, add="+")
            self._chip_order.append(chip)
        self._flow_chips()

    def _flow_chips(self):
        """Chips zeilenweise umbrechen, damit immer alle Punkte und Funktionen sichtbar sind;
        die Grafik darüber bekommt den restlichen Platz."""
        chips = getattr(self, "_chip_order", [])
        self.chips.update_idletasks()
        width = self.chips.winfo_width()
        if width <= 1:
            return
        dragged = self._chip_drag["chip"] if self._chip_drag and self._chip_drag["active"] else None
        gap = 4
        x = y = row_h = 0
        for chip in chips:
            w, h = chip.winfo_reqwidth(), chip.winfo_reqheight()
            if x and x + w > width:
                x, y = 0, y + row_h + gap
            chip.slot = (x, y, w, h)
            if chip is not dragged:  # die gezogene Kachel hängt an der Maus
                tk.Frame.place(chip, x=x, y=y)
            x += w + gap
            row_h = max(row_h, h)
        height = y + row_h if chips else 1
        if tk.Frame.cget(self.chips, "height") != height:
            tk.Frame.configure(self.chips, height=height)

    def _chip_press(self, event, chip):
        if self._edit and self._edit[0] is chip:
            return  # Klick ins eigene Bearbeitungsfeld
        self._chip_drag = {"chip": chip, "x": event.x_root, "y": event.y_root, "active": False, "outside": False,
                           "dx": event.x_root - chip.winfo_rootx(), "dy": event.y_root - chip.winfo_rooty()}

    def _chip_motion(self, event):
        d = self._chip_drag
        if not d:
            return
        chip = d["chip"]
        if not d["active"]:
            if abs(event.x_root - d["x"]) + abs(event.y_root - d["y"]) < 6:
                return
            d["active"] = True
            chip.lift()
        tk.Frame.place(chip, x=event.x_root - self.chips.winfo_rootx() - d["dx"],
                       y=event.y_root - self.chips.winfo_rooty() - d["dy"])
        app = self.app
        outside = not (app.winfo_rootx() <= event.x_root < app.winfo_rootx() + app.winfo_width()
                       and app.winfo_rooty() <= event.y_root < app.winfo_rooty() + app.winfo_height())
        if outside != d["outside"] or not d.get("styled"):
            d["outside"], d["styled"] = outside, True
            chip.configure(border_color=DANGER if outside else ACCENT, fg_color="#2A1A18" if outside else "#2C2C2C")
        if outside:
            return
        # Chip unter dem Mauszeiger (gleiche Art) tauscht den Platz
        px, py = event.x_root - self.chips.winfo_rootx(), event.y_root - self.chips.winfo_rooty()
        for other in self._chip_order:
            if other is chip or other.key[0] != chip.key[0]:
                continue
            ox, oy, ow, oh = other.slot
            if ox <= px < ox + ow and oy <= py < oy + oh:
                if d.get("last") is not other:
                    index = self._chip_order.index(other)
                    self._chip_order.remove(chip)
                    self._chip_order.insert(index, chip)
                    d["last"] = other
                    self._flow_chips()
                break
        else:
            d["last"] = None

    def _chip_release(self, _event):
        d, self._chip_drag = self._chip_drag, None
        if not d:
            return
        chip = d["chip"]
        kind, name = chip.key
        if not d["active"]:
            if kind != "note":  # Ergebnis-Chips sind nicht bearbeitbar (nur wegziehen)
                self._edit_chip(chip)
            return
        if d["outside"]:  # aus dem Fenster gezogen -> löschen
            self.remove(kind, name)
            return
        order = [c.key[1] for c in self._chip_order if c.key[0] == kind]
        getattr(self, self.KINDS[kind]).sort(key=lambda item: order.index(item[0]))
        self._changed()

    def _edit_chip(self, chip):
        """Klick auf einen Chip: direkt im Chip bearbeiten (Enter = speichern, Esc = abbrechen)."""
        if self._edit:
            self._finish_edit(commit=True)
            if self._edit or chip not in self._chip_order:  # ungültige Eingabe bleibt offen / Chips neu gebaut
                return
        scale = ctk.ScalingTracker.get_widget_scaling(self)
        chip.label.pack_forget()
        entry = ctk.CTkEntry(chip, height=22, width=max(int(chip.winfo_reqwidth() / scale), 150), corner_radius=10,
                             border_width=1, border_color=ACCENT, fg_color="#1A1A1A", text_color=TEXT,
                             font=ctk.CTkFont(size=11))
        entry.insert(0, chip.raw)
        entry.pack(padx=2, pady=1)
        entry.bind("<Return>", lambda e: (self._finish_edit(commit=True), "break")[1])
        entry.bind("<Escape>", lambda e: (self._finish_edit(commit=False), "break")[1])
        entry.bind("<FocusOut>", lambda e: self.after_idle(lambda: self._finish_edit(commit=True)))
        self._edit = (chip, entry)
        self._flow_chips()
        entry.focus_force()
        entry.icursor("end")

    def _finish_edit(self, commit):
        if not self._edit:
            return
        chip, entry = self._edit
        text = entry.get().strip()
        if commit and text != chip.raw:
            result = self._parse(text)
            if not result or result[0] == "range" or not self._apply(result, replace=chip.key):
                entry.configure(border_color=DANGER)  # ungültig: Feld bleibt zum Korrigieren offen
                return
        self._edit = None
        self._changed()

    def _to_coords(self, event):
        v = self.view
        if not v:
            return None
        ex = event.x_root - self.preview.winfo_rootx() if hasattr(event, "x_root") else event.x
        ey = event.y_root - self.preview.winfo_rooty() if hasattr(event, "x_root") else event.y
        x = v["x_lo"] + (ex - v["margin"]) / v["sx"]
        y = v["y_lo"] + (v["height"] - v["margin"] - ey) / v["sy"]
        return x, y

    def _add_at_click(self, event):
        """Rechtsklick ins Koordinatensystem: Punkt an dieser Stelle (auf ganze Zahlen gerundet)."""
        pos = self._to_coords(event)
        if pos is None:
            return
        x, y = round(pos[0]), round(pos[1])
        if any(p[1] == x and p[2] == y for p in self.points):
            return
        self.points.append((self._next_name(), float(x), float(y)))
        self._changed()

    def _ranges(self):
        v = self.view
        return (v["x_lo"], v["x_hi"], v["y_lo"], v["y_hi"]) if v else None

    def zoom(self, factor, center=None):
        """factor < 1 = hineinzoomen. center: Koordinate, die an ihrer Stelle bleibt (Mausposition)."""
        r = self._ranges()
        if not r:
            return
        x_lo, x_hi, y_lo, y_hi = r
        if factor < 1 and (x_hi - x_lo) * factor < 1e-4:
            return  # nicht unendlich tief hinein
        if factor > 1 and (x_hi - x_lo) * factor > 1e6:
            return
        cx, cy = center or ((x_lo + x_hi) / 2, (y_lo + y_hi) / 2)
        self.x_range = (cx - (cx - x_lo) * factor, cx + (x_hi - cx) * factor)
        self.y_range = (cy - (cy - y_lo) * factor, cy + (y_hi - cy) * factor)
        self._set_view(self.x_range + self.y_range)
        self._view_changed()

    def zoom_wheel(self, event, delta):
        """Stufenlos: kleine Touchpad-/Pinch-Schritte zoomen fein, ein Mausrad-Klick (120) um ~16 %."""
        pos = self._to_coords(event) if event is not None else None
        self.zoom(0.9986 ** delta, pos)

    def pan(self, dx_units, dy_units):
        r = self._ranges()
        if not r:
            return
        x_lo, x_hi, y_lo, y_hi = r
        self.x_range = (x_lo + dx_units, x_hi + dx_units)
        self.y_range = (y_lo + dy_units, y_hi + dy_units)
        self._set_view(self.x_range + self.y_range)
        self._view_changed()

    def pan_key(self, sx, sy):
        """Pfeiltaste: um 8 % des Ausschnitts schieben."""
        r = self._ranges()
        if r:
            self.pan(sx * (r[1] - r[0]) * 0.08, sy * (r[3] - r[2]) * 0.08)

    def _set_view(self, ranges):
        """Sichtbaren Bereich sofort übernehmen (für die nächsten Schritte, bevor neu gezeichnet ist)."""
        v = self.view
        if v:
            v["x_lo"], v["x_hi"], v["y_lo"], v["y_hi"] = ranges
            w, h = v["width"], v["height"]
            v["sx"] = (w - 2 * v["margin"]) / (ranges[1] - ranges[0])
            v["sy"] = (h - 2 * v["margin"]) / (ranges[3] - ranges[2])

    def _pan_start(self, event):
        r = self._ranges()
        if r:
            self._pan = (event.x_root, event.y_root, r, self.view["sx"], self.view["sy"])

    def _pan_move(self, event):
        if not self._pan:
            return
        x0, y0, (x_lo, x_hi, y_lo, y_hi), sx, sy = self._pan
        dx, dy = (event.x_root - x0) / sx, (event.y_root - y0) / sy
        self.x_range = (x_lo - dx, x_hi - dx)
        self.y_range = (y_lo + dy, y_hi + dy)
        self._set_view(self.x_range + self.y_range)
        self._view_changed()

    def _pan_end(self, _event):
        self._pan = None

    def _view_changed(self):
        """Beim Ziehen/Zoomen: schnell grob zeichnen, nach kurzer Ruhe scharf."""
        if not self._fast_job:
            self._fast_job = self.after(16, self._fast_redraw)
        if self._redraw_job:
            self.after_cancel(self._redraw_job)
        self._redraw_job = self.after(180, self.redraw)
        self.app._save_later()

    def _fast_redraw(self):
        self._fast_job = None
        self.redraw(fast=True)

    def toggle_equal(self):
        """x und y gleich skalieren (Kreise rund) – auch wenn normale Funktionen eingetragen sind."""
        self.equal_scale = not self.equal_scale
        self.equal_btn.configure(fg_color=ACCENT if self.equal_scale else "#2A2A2A",
                                 text_color="#FFFFFF" if self.equal_scale else TEXT)
        self._changed()

    def reset_zoom(self):
        self.x_range = self.y_range = None
        self._changed()

    # --- Bild ----------------------------------------------------------------
    def schedule_redraw(self):
        if self._redraw_job:
            self.after_cancel(self._redraw_job)
        self._redraw_job = self.after(60, self.redraw)

    def redraw(self, fast=False):
        if not fast:
            self._redraw_job = None
        w, h = self.preview.winfo_width(), self.preview.winfo_height()
        if w < 40 or h < 40:
            return
        scale = ctk.ScalingTracker.get_widget_scaling(self)
        self.view = {}
        segments, areas = self._render_extras()
        img = render_coords(self.points, self.x_range, self.y_range, size=(w, h), view=self.view,
                            functions=self._compiled(), segments=segments, areas=areas,
                            curves=self._compiled_curves(), ss=1 if fast else 2, equal=self.equal_scale or None, mirror=self._has_inverse())
        self.view["width"] = w
        self.app._coords_rect = (self.preview.winfo_rootx(), self.preview.winfo_rooty(),
                                 self.preview.winfo_rootx() + w, self.preview.winfo_rooty() + h)
        self.close_btn.lift()
        self.menu_btn.lift()
        self._image = ctk.CTkImage(light_image=img, dark_image=img, size=(w / scale, h / scale))
        self.preview.configure(image=self._image)

    def export_image(self):
        segments, areas = self._render_extras()
        return render_coords(self.points, self.x_range, self.y_range, size=EXPORT_SIZE, functions=self._compiled(),
                             segments=segments, areas=areas, curves=self._compiled_curves(),
                             equal=self.equal_scale or None, mirror=self._has_inverse())

    # --- Analyse-Menü (••• neben dem ✕) --------------------------------------
    def _build_menu(self):
        self.menu_btn = ctk.CTkButton(self, text="•••", width=28, height=24, corner_radius=12, fg_color="white",
                                      bg_color="white", hover_color="#E5E7EB", text_color="#8A8A8A",
                                      font=ctk.CTkFont(size=10), command=self.toggle_menu)
        self.menu_btn.place(x=40, y=12)
        self.menu = ctk.CTkFrame(self, fg_color="#222222", bg_color="white", border_color="#333333",
                                 border_width=1, corner_radius=8)
        self.hint = tk.Label(self, bg="#2A2A2A", fg=TEXT, font=("Segoe UI", 9), padx=8, pady=3)
        self.app.bind_all("<ButtonPress-1>", self._click_outside_menu, add="+")

    def toggle_menu(self):
        if self.menu.place_info():
            self.menu.place_forget()
        else:
            self._menu_page(self._main_menu())

    def _click_outside_menu(self, event):
        if self.menu.place_info():
            name = str(event.widget)
            if not any(name == str(w) or name.startswith(str(w) + ".") for w in (self.menu, self.menu_btn)):
                self.menu.place_forget()

    def _menu_page(self, entries, back=False):
        """entries: [(Text, Aktion oder Liste von Untereinträgen, aktiv)]"""
        for child in self.menu.winfo_children():
            if isinstance(child, (ctk.CTkButton, ctk.CTkFrame)):  # auch alte Abstandshalter, sonst wächst oben eine Lücke
                child.destroy()
        style = dict(anchor="w", width=210, height=28, corner_radius=6, fg_color="transparent",
                     hover_color="#2E2E2E", font=ctk.CTkFont(size=12))
        if back:
            ctk.CTkButton(self.menu, text="‹  Zurück", text_color=MUTED,
                          command=lambda: self._menu_page(self._main_menu()), **style).pack(padx=4, pady=(4, 0))
        for label, action, enabled in entries:
            if isinstance(action, list):
                command = (lambda sub=action: self._menu_page(sub, back=True))
                label += "  ›"
            else:
                command = (lambda act=action: (self.menu.place_forget(), act()))
            ctk.CTkButton(self.menu, text=label, text_color=TEXT if enabled else "#5A5A5A",
                          state="normal" if enabled else "disabled", command=command, **style).pack(padx=4, pady=(4, 0))
        ctk.CTkFrame(self.menu, height=4, fg_color="transparent").pack()
        tk.Frame.place(self.menu, x=12, y=40)
        self.menu.lift()

    def _main_menu(self):
        funcs = [n for n, _ in self.functions]
        pairs = [(a, b) for i, a in enumerate(funcs) for b in funcs[i + 1:]]
        names = [p[0] for p in self.points]
        point_pairs = [(a, b) for i, a in enumerate(names) for b in names[i + 1:]][:30]

        def per_func(kind):
            return [(f"{n}(x)", lambda n=n: self.analyze(kind, n), True) for n in funcs]

        def per_pair(kind):
            return [(f"{a} und {b}", lambda a=a, b=b: self.analyze(kind, a, b), True) for a, b in pairs]

        return [
            ("Nullstellen", per_func("roots"), bool(funcs)),
            ("Extremstellen", per_func("extrema"), bool(funcs)),
            ("Wendepunkte", per_func("inflections"), bool(funcs)),
            ("Schnittpunkt mit y-Achse", per_func("yaxis"), bool(funcs)),
            ("Schnittpunkte zweier Graphen", per_pair("intersections"), bool(pairs)),
            ("Injektiv / surjektiv?", [(f"{n}(x) auf {where}", lambda n=n, k=k: self.analyze(k, n), True)
                                       for n in funcs for k, where in (("map_r", "ℝ"), ("map_v", "sichtb. Bereich"))],
             bool(funcs)),
            ("Umkehrfunktion f⁻¹", [(f"{n}(x)", lambda n=n: self.add_inverse(n), True) for n in funcs
                                    if not n.endswith("⁻¹")], bool(funcs)),
            ("Fläche unter Graph", per_func("area"), bool(funcs)),
            ("Fläche zwischen Graphen", per_pair("area"), bool(pairs)),
            ("Strecke", [(f"{a}{b}", lambda a=a, b=b: self._add_segment((a, b)), True) for a, b in point_pairs],
             len(names) >= 2),
            ("Polygon aus allen Punkten", lambda: self._add_segment(tuple(names)), len(names) >= 3),
            ("Ergebnisse entfernen", self.clear_results, bool(self.results or self.segments or self.areas or self.notes)),
        ]

    def _show_hint(self, text):
        self.hint.configure(text=text)
        self.hint.place(x=14, rely=1.0, y=-8, anchor="sw", in_=self.preview)
        self.hint.lift()
        self.after(2500, self.hint.place_forget)

    def _visible_x(self):
        v = self.view
        return (v["x_lo"], v["x_hi"]) if v else (-5.0, 5.0)

    def _func(self, name):
        expr = next((e for n, e in self.functions if n == name), None)
        return compile_function(expr) if expr else None

    def analyze(self, kind, f_name, g_name=None):
        f, g = self._func(f_name), self._func(g_name) if g_name else None
        if not f or (g_name and not g):
            return
        if kind == "area":
            if not self._apply(("area", f_name, g_name or "", None, None)):
                self._show_hint("Kein abgeschlossener Bereich im sichtbaren Ausschnitt")
            self._changed()
            return
        a, b = self._visible_x()
        if kind in ("map_r", "map_v"):
            text = mapping_report(f, f_name, *((None, None) if kind == "map_r" else (a, b)))
            key = f"{kind}|{f_name}|{fmt_num(round(a, 2))}|{fmt_num(round(b, 2))}" if kind == "map_v" else f"{kind}|{f_name}"
            self.notes = [nt for nt in self.notes if nt[0] != key] + [(key, text)]
            self._changed()
            return
        if kind == "roots":
            found = [("N", x, 0.0) for x in find_roots(f, a, b)]
        elif kind == "extrema":
            found = find_extrema(f, a, b)
        elif kind == "inflections":
            found = [("W", x, y) for x, y in find_inflections(f, a, b)]
        elif kind == "yaxis":
            found = [("Sy", 0.0, f(0.0))] if f(0.0) is not None else []
        else:  # Schnittpunkte
            found = [("S", x, f(x)) for x in find_roots(lambda x: (f(x) - g(x)) if None not in (f(x), g(x)) else None, a, b)]
        if len(found) > 25:
            self._show_hint("Unendlich viele Lösungen (z. B. identische Graphen) – nichts eingetragen")
            return
        if not found:
            what = {"roots": "Nullstellen", "extrema": "Extremstellen", "inflections": "Wendepunkte",
                    "yaxis": "Schnittpunkt mit der y-Achse", "intersections": "Schnittpunkte"}[kind]
            self._show_hint(f"Keine {what} im sichtbaren Bereich")
            return
        for prefix, x, y in found:
            x, y = round(x, 2) + 0.0, round(y, 2) + 0.0
            if any(abs(p[1] - x) < 1e-9 and abs(p[2] - y) < 1e-9 for p in self.points):
                continue
            name = self._next_name(prefix)
            self.points.append((name, x, y))
            self.results.add(name)
        self._changed()

    def _has_inverse(self):
        return any(n.endswith("⁻¹") for n, _ in self.functions + self.curves)

    def add_inverse(self, f_name):
        """Umkehrfunktion bzw. Umkehrrelation von f einzeichnen (Spiegelung an y = x)."""
        expr = next((e for n, e in self.functions if n == f_name), None)
        f = compile_function(expr) if expr else None
        if not f:
            return
        name = f_name + "⁻¹"
        self.functions = [x for x in self.functions if x[0] != name]
        self.curves = [c for c in self.curves if c[0] != name]
        report = mapping_report(f, f_name)
        injective = "injektiv ✓" in report
        b, a = f(0.0), None
        if b is not None and f(1.0) is not None:
            a = f(1.0) - b
            if any(f(t) is None or abs(f(t) - (a * t + b)) > 1e-9 * (1 + abs(a * t + b)) for t in (-3.7, 2.2, 5.9)):
                a = None
        if a and abs(a) > 1e-12:  # linear: f⁻¹(x) = (x − b)/a als echte Funktion
            c, d0 = 1 / a, -b / a
            c, d0 = round(c, 4) + 0.0, round(d0, 4) + 0.0
            text = "x" if c == 1 else "-x" if c == -1 else f"{fmt_num(c)}x"
            if d0:
                text += f" {'+' if d0 > 0 else '-'} {fmt_num(abs(d0))}"
            self.functions.append((name, text))
        else:
            swapped = re.sub(r"(?<![A-Za-z])x(?![A-Za-z])", "y", expr)
            if "y" not in swapped or not compile_curve(f"x = {swapped}"):
                self._show_hint("Keine Umkehrung möglich (konstante Funktion)")
                return
            self.curves.append((name, f"x = {swapped}"))
        if injective:
            self._show_hint(f"{f_name} ist injektiv – {name} ist eine Funktion")
        else:
            why = re.search(r"injektiv ✗ \((.*?)\)  ·", report)
            self._show_hint(f"{f_name} nicht injektiv" + (f" ({why.group(1)})" if why else "")
                            + f" – {name} ist nur eine Umkehrrelation")
        self._changed()

    def _add_segment(self, names):
        self._apply(("segment", names))
        self._changed()

    def clear_results(self):
        self.points = [p for p in self.points if p[0] not in self.results]
        self.results.clear()
        self.segments, self.areas, self.notes = [], [], []
        self.functions = [f for f in self.functions if not f[0].endswith("⁻¹")]  # erzeugte Umkehrfunktionen
        self.curves = [c for c in self.curves if not c[0].endswith("⁻¹")]
        self._changed()

    # --- Strecken/Flächen: Text, Beschriftung, Zeichnen ------------------------
    def _point_coords(self, name):
        return next(((x, y) for n, x, y in self.points if n == name), None)

    def _split_names(self, text):
        """'ABC', 'A B C', 'P₁-P₂' -> Punktnamen (längste bekannte Namen zuerst) oder None."""
        known = sorted((p[0] for p in self.points), key=len, reverse=True)
        names = []
        for token in re.split(r"[\s,\-–]+", text.strip()):
            while token:
                hit = next((k for k in known if token.startswith(k)), None)
                if not hit:
                    return None
                names.append(hit)
                token = token[len(hit):]
        return names if len(names) >= 2 else None

    def _parse(self, text):
        """Wie parse_point, zusätzlich 'Strecke AB', 'Dreieck ABC', 'Polygon ABCD', 'AB', 'Fläche f 0..2', 'Fläche f g'."""
        result = parse_point(text)
        if result:
            return result
        t = text.strip()
        funcs = {n for n, _ in self.functions}
        m = re.fullmatch(rf"(?i)fl(?:ä|ae)che\s+(\S+?)(?:\s+(?!{_NUM}\s*\.\.)(\S+?))?(?:\s+({_NUM})\s*\.\.\s*({_NUM}))?", t)
        if m and m.group(1) in funcs and (not m.group(2) or m.group(2) in funcs):
            a, b = (_num(m.group(3)), _num(m.group(4))) if m.group(3) else (None, None)
            return ("area", m.group(1), m.group(2) or "", a, b)
        m = re.fullmatch(r"(?i)(strecke|dreieck|viereck|polygon)?\s*(.+)", t)
        names = self._split_names(m.group(2)) if m else None
        if not names:
            return None
        low, high = {"strecke": (2, 2), "dreieck": (3, 3), "viereck": (4, 4)}.get((m.group(1) or "").lower(), (2, 99))
        return ("segment", tuple(names)) if low <= len(names) <= high else None

    def _default_bounds(self, f_name, g_name):
        """Fläche: zwischen den ersten zwei Null- bzw. Schnittstellen im sichtbaren Bereich."""
        f, g = self._func(f_name), self._func(g_name) if g_name else None
        h = (lambda x: (f(x) - g(x)) if None not in (f(x), g(x)) else None) if g else f
        zeros = find_roots(h, *self._visible_x())
        if len(zeros) >= 2:
            return round(zeros[0], 2) + 0.0, round(zeros[1], 2) + 0.0
        return None if g else tuple(round(v, 2) + 0.0 for v in self._visible_x())

    def _segment_label(self, names):
        coords = [self._point_coords(n) for n in names]
        if None in coords:
            return "".join(names) + " (Punkt fehlt)", None
        if len(names) == 2:
            return f"{''.join(names)} = {fmt_num(round(math.dist(*coords), 2))}", coords
        perimeter, area = polygon_metrics(coords)
        shape = {3: "Dreieck", 4: "Viereck"}.get(len(names), "Polygon")
        return f"{shape} {''.join(names)} · A = {fmt_num(round(area, 2))} · U = {fmt_num(round(perimeter, 2))}", coords

    def _area_info(self, f_name, g_name, a, b):
        f, g = self._func(f_name), self._func(g_name) if g_name else None
        if not f or (g_name and not g):
            return f"Fläche {f_name} (Funktion fehlt)", None
        h = (lambda x: abs(f(x) - g(x)) if None not in (f(x), g(x)) else None) if g else (
            lambda x: abs(f(x)) if f(x) is not None else None)
        value = round(integrate(h, a, b), 2)
        name = f"{f_name}−{g_name}" if g_name else f_name
        return f"∫ {name} von {fmt_num(a)} bis {fmt_num(b)} = {fmt_num(value)}", (f, g, value)

    def _render_extras(self):
        segments = []
        for _key, names in self.segments:
            label, coords = self._segment_label(names)
            if coords:
                segments.append((coords, label.split(" = ")[-1] if len(names) == 2 else label.split(" · ", 1)[1]))
        areas = []
        func_names = [n for n, _ in self.functions]
        for _key, f_name, g_name, a, b in self.areas:
            _label, info = self._area_info(f_name, g_name, a, b)
            if info:
                f, g, value = info
                color = FUNC_COLORS[func_names.index(f_name) % len(FUNC_COLORS)]
                areas.append((f, g, a, b, color, f"A = {fmt_num(value)}"))
        return segments, areas


class DiagramView(ctk.CTkFrame):
    """Gemeinsamer Rahmen für Venn- und Relationsdiagramm: Grafik oben, Eingabe und Knöpfe unten, ✕ oben links."""
    PLACEHOLDER = ""

    def __init__(self, master, app):
        super().__init__(master, fg_color=BG, corner_radius=0)
        self.app = app
        self._redraw_job = None
        self._image = None
        style = dict(height=28, corner_radius=6, font=ctk.CTkFont(size=12), fg_color="#2A2A2A", hover_color="#3A3A3A")

        buttons = ctk.CTkFrame(self, fg_color="transparent")
        buttons.pack(side="bottom", fill="x", padx=6, pady=(2, 6))
        ctk.CTkButton(buttons, text="In OneNote einfügen", command=lambda: app.insert_image(self.export_image()),
                      **style).pack(side="left")
        ctk.CTkButton(buttons, text="Leeren", width=70, command=self.clear, **style).pack(side="left", padx=4)
        self.extra_buttons(buttons, style)

        self.info = ctk.CTkLabel(self, text="", anchor="w", height=20, text_color=MUTED, font=ctk.CTkFont(size=12))
        self.info.pack(side="bottom", fill="x", padx=10)
        self.rows = ctk.CTkFrame(self, fg_color="transparent")
        self.rows.pack(side="bottom", fill="x", padx=6)
        self.entry = self._make_entry(self.PLACEHOLDER)

        self.preview = ctk.CTkLabel(self, text="")
        self.preview.pack(side="top", fill="both", expand=True, padx=6, pady=(6, 4))
        self.preview.bind("<Configure>", lambda e: self.schedule_redraw(), add="+")
        self.preview.bind("<Button-1>", self.on_click, add="+")
        self.close_btn = ctk.CTkButton(self, text="✕", width=24, height=24, corner_radius=12, fg_color="white",
                                       bg_color="white", hover_color="#E5E7EB", text_color="#8A8A8A",
                                       font=ctk.CTkFont(size=13), command=app.close_view)
        self.close_btn.place(x=12, y=12)

    def _make_entry(self, placeholder):
        entry = ctk.CTkEntry(self.rows, height=30, corner_radius=6, border_width=1, fg_color="#1A1A1A",
                             border_color="#333333", text_color=TEXT, font=ctk.CTkFont(size=12),
                             placeholder_text=placeholder)
        entry.pack(fill="x", pady=(0, 4))
        entry.bind("<KeyRelease>", lambda e: self.text_changed(), add="+")
        entry.bind("<Escape>", lambda e: self.app.close_view())
        return entry

    @staticmethod
    def _set_text(entry, text):
        entry.delete(0, "end")
        if text:
            entry.insert(0, text)
        elif entry.focus_get() is not entry._entry:
            entry._activate_placeholder()  # leeres Feld zeigt wieder seinen grauen Hinweis

    def extra_buttons(self, frame, style):
        pass

    def text_changed(self):
        self.schedule_redraw()
        self.app._save_later()

    def on_click(self, event):
        pass

    def clear(self):
        self._set_text(self.entry, "")
        self.text_changed()

    def schedule_redraw(self):
        if self._redraw_job:
            self.after_cancel(self._redraw_job)
        self._redraw_job = self.after(60, self.redraw)

    def redraw(self):
        self._redraw_job = None
        w, h = self.preview.winfo_width(), self.preview.winfo_height()
        if w < 40 or h < 40:
            return
        scale = ctk.ScalingTracker.get_widget_scaling(self)
        img = self.render((w, h))
        self._image = ctk.CTkImage(light_image=img, dark_image=img, size=(w / scale, h / scale))
        self.preview.configure(image=self._image)
        self.close_btn.lift()

    def export_image(self):
        return self.render(EXPORT_SIZE)


class VennView(DiagramView):
    """Venn-Diagramm: Ausdruck tippen oder Flächen anklicken (beides synchron), dazu ein Vergleich."""
    PLACEHOLDER = "Mengen-Ausdruck, z. B. (A ∪ B)ᶜ  oder  A' ∩ B'"

    SYMBOLS = ["∪", "∩", "\\", "Δ", "ᶜ", "(", ")", "Ω", "∅"]

    def __init__(self, master, app):
        self.n, self.mask = 2, 0
        self.names = list(VENN_SETS)
        super().__init__(master, app)
        # Namen der Mengen (frei wählbar)
        self.names_entry = self._make_entry("Namen der Mengen, z. B. M, N, K  (Standard: A, B, C)")
        self.names_entry.pack_forget()
        self.names_entry.pack(fill="x", pady=(0, 4), before=self.entry)
        self.names_entry.unbind("<KeyRelease>")
        self.names_entry.bind("<KeyRelease>", lambda e: self.names_changed(), add="+")
        self.compare = self._make_entry("Vergleichen mit …  z. B. Aᶜ ∩ Bᶜ")
        self._target = self.entry  # Feld, in das die Symbol-Knöpfe schreiben (zuletzt benutztes)
        for entry in (self.entry, self.compare):
            entry.bind("<FocusIn>", lambda e, en=entry: setattr(self, "_target", en), add="+")
        # Symbolleiste: Klick fügt das Zeichen an der Cursorposition ein
        bar = ctk.CTkFrame(self.rows, fg_color="transparent")
        bar.pack(fill="x", pady=(0, 4), before=self.entry)
        self.name_btns = []
        for i in range(3):  # Knöpfe mit den aktuellen Mengennamen
            btn = ctk.CTkButton(bar, text=self.names[i], width=30, height=28, corner_radius=6, fg_color="#2A2A2A",
                                hover_color="#3A3A3A", font=ctk.CTkFont(family="Segoe UI Symbol", size=14),
                                command=lambda i=i: self.insert_symbol(self.names[i]))
            btn.pack(side="left", padx=(0, 3))
            self.name_btns.append(btn)
        for symbol in self.SYMBOLS:
            ctk.CTkButton(bar, text=symbol, width=30, height=28, corner_radius=6, fg_color="#2A2A2A",
                          hover_color="#3A3A3A", font=ctk.CTkFont(family="Segoe UI Symbol", size=14),
                          command=lambda sym=symbol: self.insert_symbol(sym)).pack(side="left", padx=(0, 3))

    def names_changed(self):
        """Neue Namen übernehmen; Ausdrücke werden auf die neuen Namen umgeschrieben."""
        raw = [nm for nm in re.split(r"[,;\s]+", self.names_entry.get().strip()) if nm]
        valid = (2 <= len(raw) <= 3 and len({nm.lower() for nm in raw}) == len(raw)
                 and all(re.fullmatch(r"[^\W_][\w′'₀-₉]*", nm) and "'" not in nm for nm in raw))
        if raw and not valid:
            self.names_entry.configure(border_color=DANGER)
            return
        self.names_entry.configure(border_color="#333333")
        new = raw + [d for d in VENN_SETS if d.lower() not in {nm.lower() for nm in raw}][:3 - len(raw)] if raw else list(VENN_SETS)
        if new == self.names:
            return
        old, self.names = self.names, new
        for entry in (self.entry, self.compare):  # vorhandene Ausdrücke mitnehmen
            mask = parse_venn(entry.get(), self.n, old) if entry.get().strip() else None
            if mask is not None:
                self._set_text(entry, venn_expression(mask, self.n, self.names) if mask else "∅")
        for btn, name in zip(self.name_btns, self.names):
            btn.configure(text=name)
        self.text_changed()

    def insert_symbol(self, symbol):
        entry = self._target
        spaced = f" {symbol} " if symbol in ("∪", "∩", "\\", "Δ") else symbol
        pos = entry.index("insert") if entry.get() else 0
        text = entry.get()
        before = re.sub(r"\s+", " ", (text[:pos] + spaced).lstrip())
        after = re.sub(r"\s+", " ", text[pos:])
        if before.endswith(" ") and after.startswith(" "):
            after = after[1:]
        self._set_text(entry, before + after)
        entry.icursor(len(before))
        entry.focus_set()
        self.text_changed()

    def extra_buttons(self, frame, style):
        self.n_btn = ctk.CTkButton(frame, text="3 Mengen", width=90, command=self.toggle_n, **style)
        self.n_btn.pack(side="left")

    def toggle_n(self):
        self.n = 3 if self.n == 2 else 2
        if self.n == 2:
            self.mask = parse_venn(self.entry.get(), 2, self.names) or 0
            if self.mask == 0:
                self._set_text(self.entry, "")
        self.text_changed()

    def _parse(self, entry):
        text = entry.get().strip()
        if not text:
            return None
        mask = parse_venn(text, self.n, self.names)
        if mask is None and self.n == 2:  # kommt die dritte Menge vor? -> 3 Kreise
            mask = parse_venn(text, 3, self.names)
            if mask is not None:
                self.n = 3
        return mask

    def text_changed(self):
        mask = self._parse(self.entry)
        if self.entry.get().strip() and mask is None:
            self.entry.configure(border_color=DANGER)
        else:
            self.entry.configure(border_color="#333333")
            if mask is not None:
                self.mask = mask
            elif not self.entry.get().strip():
                self.mask = 0
        self._update_compare()
        super().text_changed()

    def _update_compare(self):
        other = self._parse(self.compare)
        self.diff = 0
        if not self.compare.get().strip():
            self.compare.configure(border_color="#333333")
            self.info.configure(text="")
        elif other is None:
            self.compare.configure(border_color=DANGER)
            self.info.configure(text="Vergleich: Ausdruck ungültig", text_color=MUTED)
        else:
            self.compare.configure(border_color="#333333")
            mine = parse_venn(self.entry.get(), self.n, self.names) if self.entry.get().strip() else self.mask
            self.diff = (mine or 0) ^ other
            self.info.configure(text="gleich ✓" if not self.diff else "verschieden ✗ – abweichende Flächen sind rot",
                                text_color="#22A55A" if not self.diff else "#E05050")

    def on_click(self, event):
        """Fläche anklicken: an/aus – der Ausdruck wird passend neu geschrieben."""
        w, h = self.preview.winfo_width(), self.preview.winfo_height()
        x = event.x_root - self.preview.winfo_rootx()
        y = event.y_root - self.preview.winfo_rooty()
        region = venn_region_at(x, y, self.n, (w, h))
        if region is None:
            return
        self.mask ^= 1 << region
        self._set_text(self.entry, venn_expression(self.mask, self.n, self.names) if self.mask else "")
        self.text_changed()

    def clear(self):
        self.mask = 0
        self._set_text(self.compare, "")
        super().clear()

    def render(self, size):
        self.n_btn.configure(text="2 Mengen" if self.n == 3 else "3 Mengen")
        title = self.entry.get().strip() if self.mask else ""
        return render_venn(self.n, self.mask, title, size, getattr(self, "diff", 0), self.names)

    def dump(self):
        return {"n": self.n, "text": self.entry.get(), "compare": self.compare.get(), "names": self.names_entry.get()}

    def load(self, data):
        self.n = 3 if data.get("n") == 3 else 2
        self._set_text(self.names_entry, str(data.get("names", "")))
        self.names_changed()
        self._set_text(self.entry, str(data.get("text", "")))
        self._set_text(self.compare, str(data.get("compare", "")))
        self.text_changed()


class RelationView(DiagramView):
    """Relationsdiagramm: Mengen A (und B) festlegen, Paare eingeben -> Pfeil-Graph bzw. Pfeildiagramm A → B."""
    PLACEHOLDER = "Paare, z. B. (1,2), (2,3)  oder  1-a, 2-b"

    def __init__(self, master, app):
        self.show_props = True
        self.chain = False  # Verkettung A → B → C
        super().__init__(master, app)
        # Mengen über den Paaren: ihre Elemente stehen in den Kreisen (auch ohne Pfeil)
        self.set_a = self._make_entry("Menge A, z. B. 1, 2, 3")
        self.set_b = self._make_entry("Menge B, z. B. a, b  (leer = Relation auf A)")
        for entry in (self.set_a, self.set_b):
            entry.pack_forget()
            entry.pack(fill="x", pady=(0, 4), before=self.entry)
        # nur bei der Verkettung: weitere Mengen C, D, … mit je einer Abbildung g, h, …
        self.links = []  # [(Mengen-Feld, Abbildungs-Feld)]

    def extra_buttons(self, frame, style):
        for child in frame.winfo_children():  # Platz sparen: hier stehen mehr Knöpfe als in den anderen Ansichten
            if isinstance(child, ctk.CTkButton) and child.cget("text") == "In OneNote einfügen":
                child.configure(text="Einfügen", width=80)
        self.props_btn = ctk.CTkButton(frame, text="Eigenschaften", width=100, command=self.toggle_props, **style)
        self.props_btn.configure(fg_color=ACCENT)
        self.props_btn.pack(side="left")
        self.chain_btn = ctk.CTkButton(frame, text="Verkettung", width=86, command=self.toggle_chain, **style)
        self.chain_btn.pack(side="left", padx=(4, 0))
        self._btn_frame = frame
        # zweite Knopfreihe ohne Verkettung: Umkehrrelation und Äquivalenzhülle
        self.rel_row = ctk.CTkFrame(frame.master, fg_color="transparent")
        self.inv_btn = ctk.CTkButton(self.rel_row, text="R⁻¹", width=44, command=self.invert, **style)
        self.inv_btn.pack(side="left")
        ctk.CTkButton(self.rel_row, text="~ Hülle", width=70, command=self.equivalence_hull,
                      **style).pack(side="left", padx=(4, 0))
        self.rel_row.pack(side="bottom", fill="x", padx=6, pady=(2, 0), after=frame)
        # zweite Knopfreihe (nur bei der Verkettung), damit nichts abgeschnitten wird
        self.chain_row = ctk.CTkFrame(frame.master, fg_color="transparent")
        self.add_btn = ctk.CTkButton(self.chain_row, text="+ Menge", width=80, command=self.add_link, **style)
        self.add_btn.pack(side="left")
        self.del_btn = ctk.CTkButton(self.chain_row, text="− Menge", width=80, command=self.remove_link, **style)
        self.del_btn.pack(side="left", padx=(4, 0))
        self.comp_btn = ctk.CTkButton(self.chain_row, text="g∘f", width=44, command=self.show_composition, **style)
        self.comp_btn.pack(side="left", padx=(4, 0))

    def add_link(self, set_text="", map_text=""):
        """Weitere Menge ans Ende der Kette hängen (mit Abbildung von der bisher letzten Menge)."""
        i = len(self.links) + 2  # A, B sind fest; das hier ist die Menge Nr. i (C = 2)
        label, prev = CHAIN_SETS[i] if i < len(CHAIN_SETS) else f"M{i + 1}", CHAIN_SETS[i - 1]
        name = chain_names(i)[-1]
        set_e = self._make_entry(f"Menge {label}, z. B. x, y  (leer = Werte von {name})")
        map_e = self._make_entry(f"{name}: Paare {prev} → {label}, z. B. (a,x)  oder  {name}(x) = x + 1")
        for entry in (set_e, map_e):
            entry.pack_forget()
        self._set_text(set_e, set_text)
        self._set_text(map_e, map_text)
        self.links.append((set_e, map_e))
        if self.chain:
            self._pack_links()
            self.text_changed()

    def remove_link(self):
        if len(self.links) > 1:
            for entry in self.links.pop():
                entry.destroy()
            self._update_comp_label()
            self.text_changed()

    def _pack_links(self):
        last = self.entry
        for set_e, map_e in self.links:
            set_e.pack(fill="x", pady=(0, 4), after=last)
            map_e.pack(fill="x", pady=(0, 4), after=set_e)
            last = map_e
        self._update_comp_label()

    def _update_comp_label(self):
        self.comp_btn.configure(text="∘".join(reversed(chain_names(len(self.links) + 1))),
                                width=max(44, 14 * (len(self.links) + 2)))

    def toggle_chain(self):
        """Verkettung A → B → C → … ein/aus (mit + / − weitere Mengen anhängen bzw. entfernen)."""
        self.chain = not self.chain
        if self.chain:
            if not self.links:
                self.add_link()
            self._pack_links()
            self.rel_row.pack_forget()
            self.chain_row.pack(side="bottom", fill="x", padx=6, pady=(2, 0), after=self._btn_frame)
            self.entry.configure(placeholder_text="f: Paare A → B, z. B. (1,a), (2,b)  oder  f(x) = x²")
        else:
            for set_e, map_e in self.links:
                set_e.pack_forget()
                map_e.pack_forget()
            self.chain_row.pack_forget()
            self.rel_row.pack(side="bottom", fill="x", padx=6, pady=(2, 0), after=self._btn_frame)
            self.entry.configure(placeholder_text=self.PLACEHOLDER)
        self.chain_btn.configure(fg_color=ACCENT if self.chain else "#2A2A2A")
        self.text_changed()

    def equivalence_hull(self):
        """Kleinste Äquivalenzrelation, die die eingegebenen Paare enthält."""
        last = getattr(self, "_last", None)
        if not last or last[1][0] != "on":
            self.info.configure(text="Äquivalenzhülle: Menge A angeben, B leer lassen", text_color="#E05050")
            return
        pairs, (_, M) = last
        hull = equivalence_hull(pairs, M)
        added = [p for p in hull if p not in set(pairs)]
        self._set_text(self.entry, "".join(f"({a},{b})" for a, b in hull))
        self._hull_note = (f"Ergänzt ({len(added)}): " + ", ".join(f"({a},{b})" for a, b in added)) if added else \
            "War schon eine Äquivalenzrelation"
        self.text_changed()

    def _equiv_source(self, text, A):
        """Zerlegung {…},{…} oder Vorschrift in a und b -> (Paare, Menge, Hinweis) oder None."""
        classes = partition_classes(text)
        if classes:
            M = A if A else _ordered(x for c in classes for x in c)
            pairs = [(x, y) for c in classes for x in c for y in c]
            return pairs, M, f"Relation aus der Zerlegung {text.strip()} erzeugt"
        rule = ab_rule(text) if A else None
        if rule and all(re.fullmatch(_NUM, x) for x in A):
            desc, pred = rule[0], rule[1]
            pairs = [(x, y) for x in A for y in A if pred(_num(x), _num(y))]
            return pairs, A, f"{len(pairs)} Paare aus a ~ b ⇔ {desc} erzeugt"
        return None

    def show_composition(self):
        """Gesamtverkettung (z. B. h∘g∘f) als eigenes Pfeildiagramm erste → letzte Menge übernehmen."""
        last = getattr(self, "_chain_last", None)
        if not last:
            return
        A, Z, comp = last
        self.toggle_chain()
        self._set_text(self.set_a, ", ".join(A) or "∅")
        self._set_text(self.set_b, ", ".join(Z) or "∅")
        self._set_text(self.entry, "".join(f"({a},{c})" for a, c in comp))
        self.text_changed()

    def _pairs_from(self, entry, src, dst, name):
        """Paare aus Paar-Text oder Vorschrift (auf die Elemente von src angewandt)."""
        text = entry.get().strip()
        if not text:
            return [], dst, ""
        rule = self._rule(text)
        if rule and src and all(re.fullmatch(_NUM, a) for a in src):
            pairs, dst, _ = self._apply_rule((rule[0].replace("f(x)", f"{name}(x)"), rule[1]), src, dst)
            return pairs, dst, ""
        parsed = parse_relation(text)
        if parsed is None:
            return None, dst, ""
        return parsed[0], dst, ""

    def _render_chain(self, size):
        set_entries = [self.set_a, self.set_b] + [se for se, _ in self.links]
        map_entries = [self.entry] + [me for _, me in self.links]
        names = chain_names(len(map_entries))
        sets = [self._set_of(e) for e in set_entries]
        maps = []
        for i, (entry, name) in enumerate(zip(map_entries, names)):
            pairs, dst, _ = self._pairs_from(entry, sets[i] or [], sets[i + 1], name)
            if sets[i + 1] is None:
                sets[i + 1] = dst
            entry.configure(border_color=DANGER if pairs is None else "#333333")
            maps.append(pairs or [])
        # nicht angegebene Mengen aus den Paaren ableiten
        for i in range(len(sets)):
            if sets[i] is None:
                incoming = [b for _, b in maps[i - 1]] if i > 0 else []
                outgoing = [a for a, _ in maps[i]] if i < len(maps) else []
                sets[i] = _ordered(incoming + outgoing)
        outside = []
        for i, pairs in enumerate(maps):
            outside += [f"({a},{b})" for a, b in pairs if a not in sets[i] or b not in sets[i + 1]]
            maps[i] = [(a, b) for a, b in pairs if a in sets[i] and b in sets[i + 1]]
        self.info.configure(text=f"nicht in den Mengen: {', '.join(outside)}" if outside else "",
                            text_color="#E05050")
        self._chain_last = (sets[0], sets[-1], chain_compose(maps))
        self._last = None
        return render_chain(sets, maps, size, self.show_props)

    def invert(self):
        """Umkehrrelation: Paare umdrehen, A und B tauschen."""
        last = getattr(self, "_last", None)
        if not last:
            return
        pairs, mode = last
        if mode[0] == "between":
            self._set_text(self.set_a, ", ".join(mode[2]) or "∅")
            self._set_text(self.set_b, ", ".join(mode[1]) or "∅")
        self._set_text(self.entry, "".join(f"({b},{a})" for a, b in pairs))
        self.text_changed()

    def toggle_props(self):
        """Eigenschaften (reflexiv, injektiv …) unten links im Bild ein-/ausblenden."""
        self.show_props = not self.show_props
        self.props_btn.configure(fg_color=ACCENT if self.show_props else "#2A2A2A")
        self.text_changed()

    @staticmethod
    def _set_of(entry):
        """None = Feld leer (nicht angegeben); [] = ausdrücklich leere Menge (∅ oder {})."""
        text = entry.get().strip()
        if not text:
            return None
        if text in ("∅", "{}", "{ }", "Ø", "ø"):
            return []
        return _elements(text.strip("{}"))

    @staticmethod
    def _rule(text):
        """Funktionsvorschrift wie 'f(x) = x²', 'x²', 'y = 2x+1', 'x ↦ x mod 3', '|x|' -> (Anzeigename, f) oder None."""
        m = re.fullmatch(r"\s*(?:[A-Za-z]\w*\s*\(\s*x\s*\)\s*=|y\s*=|x\s*(?:↦|->|→))?\s*(.+?)\s*", text)
        expr = m.group(1) if m else ""
        if "x" not in expr or re.search(r"\(\s*[^,()]+\s*[,;|]\s*[^,()]+\s*\)", expr):
            return None
        expr = re.sub(r"\|([^|]+)\|", r"abs(\1)", expr).replace("mod", "%")
        f = compile_function(expr)
        return (f"f(x) = {pretty_expr(expr)}", f) if f else None

    def _apply_rule(self, rule, A, B):
        """Paare (a, f(a)) für alle a ∈ A; B leer -> B = sortierte Funktionswerte."""
        label, f = rule
        by_value = {round(_num(b), 6): b for b in B or [] if re.fullmatch(_NUM, b)}
        pairs, values = [], []
        for a in A:
            y = f(_num(a))
            if y is None:
                continue  # kein Bild (z. B. 1/x bei 0) -> linkstotal ✗
            y = round(y, 2) + 0.0
            pairs.append((a, by_value.get(round(y, 6), fmt_num(y))))
            values.append(y)
        if B is None:
            B = [fmt_num(v) for v in sorted(set(values))]
        return pairs, B, f"Paare aus {label} erzeugt"

    def render(self, size):
        if self.chain:
            return self._render_chain(size)
        text = self.entry.get().strip()
        infinite = INFINITE_SETS.get(self.set_a.get().strip().strip("{}"))
        inf_note = ""
        if infinite in ("ℝ", "ℚ") and not self.set_b.get().strip():
            rule = ab_rule(text) if text else None
            self._last = None
            if not rule:
                self.entry.configure(border_color=DANGER if text else "#333333")
                self.info.configure(text=f"Für {infinite}: Formel in x und y angeben, z. B. x*y > 0", text_color=MUTED)
                img = Image.new("RGB", size, "white")
                ImageDraw.Draw(img).text((size[0] / 2, size[1] / 2), "Formel eingeben, z. B. x*y > 0",
                                         font=_font(14), fill=(140, 140, 140), anchor="mm")
                return img
            self.entry.configure(border_color="#333333")
            self.info.configure(text=f"Eigenschaften an Beispielzahlen aus {infinite} geprüft", text_color=MUTED)
            return render_relation_plane(rule[1], size, rule[0], infinite, self.show_props,
                                         rule[2] if len(rule) > 2 else None)
        A, B = self._set_of(self.set_a), self._set_of(self.set_b)
        if infinite in INFINITE_SAMPLE:  # ℤ, ℕ: Ausschnitt zeigen
            A = INFINITE_SAMPLE[infinite]
            inf_note = f"Ausschnitt von {infinite}: {A[0]} … {A[-1]}".replace("-", "−") + " · "
        eq = self._equiv_source(text, A) if text and B is None else None
        rule = None if eq else (self._rule(self.entry.get()) if text else None)
        note = getattr(self, "_hull_note", "")
        self._hull_note = ""
        if eq:
            pairs, A, note = eq
            parsed = (pairs, {})
        elif rule and A is not None and all(re.fullmatch(_NUM, a) for a in A):
            pairs, B, note = self._apply_rule(rule, A, B)
            parsed = (pairs, {})
        elif rule and A is not None:
            parsed, note = ([], {}), "f(x) braucht Zahlen in A"
        else:
            parsed = parse_relation(self.entry.get()) if self.entry.get().strip() else ([], {})
        if parsed is None or not (parsed[0] or A is not None or parsed[1]):
            self._last = None
            self.entry.configure(border_color=DANGER if self.entry.get().strip() else "#333333")
            self.info.configure(text="")
            img = Image.new("RGB", size, "white")
            ImageDraw.Draw(img).text((size[0] / 2, size[1] / 2), "Mengen und Paare eingeben, z. B. A = 1, 3 · (1,2)",
                                     font=_font(14), fill=(140, 140, 140), anchor="mm")
            return img
        self.entry.configure(border_color="#333333")
        pairs, sets = parsed
        if A is not None:  # Felder haben Vorrang vor Mengen im Paar-Text; Vorschrift -> immer A → B
            sets = {"A": A, "B": B} if B is not None or rule else {"M": A}
        elif B is not None:
            sets = {"A": _ordered(a for a, _ in pairs), "B": B}
        mode = relation_mode(pairs, sets)
        # Paare mit Elementen außerhalb der Mengen melden (sie werden nicht gezeichnet)
        if mode[0] == "between":
            outside = [f"({a},{b})" for a, b in pairs if a not in mode[1] or b not in mode[2]]
            pairs = [(a, b) for a, b in pairs if a in mode[1] and b in mode[2]]
        else:
            outside = [f"({a},{b})" for a, b in pairs if A is not None and (a not in A or b not in A)]
            pairs = [(a, b) for a, b in pairs if A is None or (a in A and b in A)]
            if A is not None:
                mode = ("on", A)
        if outside and not inf_note:
            self.info.configure(text=f"nicht in den Mengen: {', '.join(outside)}", text_color="#E05050")
        else:
            self.info.configure(text=inf_note + note, text_color=MUTED)
        self._last = (pairs, mode)
        classes = None
        if mode[0] == "on" and mode[1]:
            _, verdict = relation_properties(pairs, mode)
            if verdict == "Äquivalenzrelation":
                classes = equivalence_classes(pairs, mode[1])
                if len(mode[1]) > 12:  # zu viele Pfeile: Klassen-Ansicht
                    return render_classes(classes, size, lines=[
                        f"Äquivalenzrelation auf {len(mode[1])} Elementen, {len(classes)} Klassen",
                        "M/~ = {" + ", ".join(f"[{c[0]}]" for c in classes) + "}"])
        return render_relation(pairs, mode, size, self.show_props, classes)

    def clear(self):
        self._set_text(self.set_a, "")
        self._set_text(self.set_b, "")
        for set_e, map_e in self.links:
            self._set_text(set_e, "")
            self._set_text(map_e, "")
        super().clear()

    def dump(self):
        return {"text": self.entry.get(), "a": self.set_a.get(), "b": self.set_b.get(), "props": self.show_props,
                "chain": self.chain, "links": [[se.get(), me.get()] for se, me in self.links]}

    def load(self, data):
        self._set_text(self.entry, str(data.get("text", "")))
        self._set_text(self.set_a, str(data.get("a", "")))
        self._set_text(self.set_b, str(data.get("b", "")))
        links = data.get("links")
        if not isinstance(links, list):  # ältere Speicherstände: nur C und g
            links = [[data.get("c", ""), data.get("text2", "")]] if data.get("c") or data.get("text2") else []
        for set_text, map_text in links:
            self.add_link(str(set_text), str(map_text))
        if data.get("chain") and not self.chain:
            self.toggle_chain()
        if data.get("props") is False:
            self.toggle_props()
        self.schedule_redraw()

class LogicView(DiagramView):
    """Wahrheitstabelle: Aussage tippen -> Tabelle mit Teilausdrücken, Tautologie-Check, Vergleich auf Äquivalenz."""
    PLACEHOLDER = "Aussage, z. B. (p ∧ q) → r   oder   p and not q"
    SYMBOLS = ["¬", "∧", "∨", "→", "↔", "(", ")", "⊤", "⊥"]

    def __init__(self, master, app):
        self.digits = False
        super().__init__(master, app)
        self.compare = self._make_entry("Vergleichen mit …  z. B. ¬p ∨ q")
        self._target = self.entry
        for entry in (self.entry, self.compare):
            entry.bind("<FocusIn>", lambda e, en=entry: setattr(self, "_target", en), add="+")
        bar = ctk.CTkFrame(self.rows, fg_color="transparent")
        bar.pack(fill="x", pady=(0, 4), before=self.entry)
        for symbol in ["p", "q", "r"] + self.SYMBOLS:
            ctk.CTkButton(bar, text=symbol, width=30, height=28, corner_radius=6, fg_color="#2A2A2A",
                          hover_color="#3A3A3A", font=ctk.CTkFont(family="Segoe UI Symbol", size=14),
                          command=lambda sym=symbol: self.insert_symbol(sym)).pack(side="left", padx=(0, 3))

    def insert_symbol(self, symbol):
        entry = self._target
        spaced = f" {symbol} " if symbol in ("∧", "∨", "→", "↔", "⊕") else symbol
        pos = entry.index("insert") if entry.get() else 0
        text = entry.get()
        before = re.sub(r"\s+", " ", (text[:pos] + spaced).lstrip())
        after = re.sub(r"\s+", " ", text[pos:])
        if before.endswith(" ") and after.startswith(" "):
            after = after[1:]
        self._set_text(entry, before + after)
        entry.icursor(len(before))
        entry.focus_set()
        self.text_changed()

    def extra_buttons(self, frame, style):
        self.digits_btn = ctk.CTkButton(frame, text="w/f", width=50, command=self.toggle_digits, **style)
        self.digits_btn.pack(side="left")

    def toggle_digits(self):
        self.digits = not self.digits
        self.digits_btn.configure(text="1/0" if self.digits else "w/f")
        self.text_changed()

    def _nodes(self):
        main = parse_logic(self.entry.get()) if self.entry.get().strip() else None
        other = parse_logic(self.compare.get()) if self.compare.get().strip() else None
        return main, other

    def render(self, size, natural=False):
        main, other = self._nodes()
        for entry, node in ((self.entry, main), (self.compare, other)):
            entry.configure(border_color=DANGER if entry.get().strip() and node is None else "#333333")
        if main is None:
            self.info.configure(text="")
            if natural:
                return None
            img = Image.new("RGB", size, "white")
            ImageDraw.Draw(img).text((size[0] / 2, size[1] / 2), "Aussage eingeben, z. B. (p ∧ q) → r",
                                     font=_font(14, "seguisym.ttf"), fill=(140, 140, 140), anchor="mm")
            return img
        names = sorted(set(logic_vars(main)) | (set(logic_vars(other)) if other else set()), key=_var_key)
        if len(names) > 5:
            self.info.configure(text="Höchstens 5 Variablen (32 Zeilen)", text_color="#E05050")
            return Image.new("RGB", size or (10, 10), "white")
        if other is not None:
            rows = logic_rows(names)
            diff = next((env for env in rows if eval_logic(main, env) != eval_logic(other, env)), None)
            if diff is None:
                self.info.configure(text="äquivalent ✓", text_color="#22A55A")
            else:
                w = "".join(f"{v}={'1' if b else '0'}  " if self.digits else f"{v}={'w' if b else 'f'}  "
                            for v, b in diff.items())
                self.info.configure(text=f"nicht äquivalent ✗ – z. B. bei {w.strip()} (rot markiert)",
                                    text_color="#E05050")
        else:
            self.info.configure(text="")
        return render_truth_table(main, None if natural else size, self.digits, other)

    def export_image(self):
        return self.render(None, natural=True) or self.render(EXPORT_SIZE)

    def clear(self):
        self._set_text(self.compare, "")
        super().clear()

    def dump(self):
        return {"text": self.entry.get(), "compare": self.compare.get(), "digits": self.digits}

    def load(self, data):
        self._set_text(self.entry, str(data.get("text", "")))
        self._set_text(self.compare, str(data.get("compare", "")))
        if bool(data.get("digits")) != self.digits:
            self.toggle_digits()
        self.schedule_redraw()


class GeometryView(ctk.CTkFrame):
    """Kleiner Geometrie-Zeichner: Polygon per Klick oder Koordinaten, Beschriftung von Ecken, Seiten, Winkeln."""
    LABELS = (("ecken", "Ecken"), ("seiten", "Seiten"), ("laengen", "Längen"), ("winkel", "Winkel"))

    def __init__(self, master, app):
        super().__init__(master, fg_color=BG, corner_radius=0)
        self.app = app
        self.points = []  # [(Name, x, y)]
        self.side_labels, self.angle_labels = {}, {}  # eigene Beschriftungen {Index: Text}
        self._label_edit = None
        self.show = {"ecken", "seiten", "laengen", "winkel"}
        self._view = None
        self._drag = None
        self._redraw_job = None
        self._image = None
        self.transform = {}
        style = dict(height=28, corner_radius=6, font=ctk.CTkFont(size=12), fg_color="#2A2A2A", hover_color="#3A3A3A")

        buttons = ctk.CTkFrame(self, fg_color="transparent")
        buttons.pack(side="bottom", fill="x", padx=6, pady=(2, 6))
        ctk.CTkButton(buttons, text="Einfügen", width=80, command=lambda: app.insert_image(self.export_image()),
                      **style).pack(side="left")
        ctk.CTkButton(buttons, text="Leeren", width=64, command=self.clear, **style).pack(side="left", padx=4)
        ctk.CTkButton(buttons, text="↶", width=34, command=self.undo, **style).pack(side="left")
        toggles = ctk.CTkFrame(self, fg_color="transparent")
        toggles.pack(side="bottom", fill="x", padx=6, pady=(2, 0))
        self.toggle_btns = {}
        for key, label in self.LABELS:
            btn = ctk.CTkButton(toggles, text=label, width=10, command=lambda k=key: self.toggle(k), **style)
            btn.pack(side="left", padx=(0, 4))
            self.toggle_btns[key] = btn
        self.info = ctk.CTkLabel(self, text="", anchor="w", height=20, text_color=MUTED, font=ctk.CTkFont(size=12))
        self.info.pack(side="bottom", fill="x", padx=10)
        self.entry = ctk.CTkEntry(self, height=30, corner_radius=6, border_width=1, fg_color="#1A1A1A",
                                  border_color="#333333", text_color=TEXT, font=ctk.CTkFont(size=12),
                                  placeholder_text="Ecken: A(0|0) B(4|0) C(1|3)  – oder ins Gitter klicken")
        self.entry.pack(side="bottom", fill="x", padx=6, pady=(2, 2))
        self.entry.bind("<Return>", self._from_entry)
        self.entry.bind("<Escape>", lambda e: app.close_view())
        self.preview = ctk.CTkLabel(self, text="")
        self.preview.pack(side="top", fill="both", expand=True, padx=6, pady=(6, 4))
        self.preview.bind("<Configure>", lambda e: self.schedule_redraw(), add="+")
        self.preview.bind("<ButtonPress-1>", self._press, add="+")
        self.preview.bind("<B1-Motion>", self._motion, add="+")
        self.preview.bind("<ButtonRelease-1>", self._release, add="+")
        self.preview.bind("<Button-3>", self._delete_at, add="+")
        self.close_btn = ctk.CTkButton(self, text="✕", width=24, height=24, corner_radius=12, fg_color="white",
                                       bg_color="white", hover_color="#E5E7EB", text_color="#8A8A8A",
                                       font=ctk.CTkFont(size=13), command=app.close_view)
        self.close_btn.place(x=12, y=12)
        self._style_toggles()

    # --- Eingabe -------------------------------------------------------------
    def _next_name(self):
        used = {p[0] for p in self.points}
        return next((c for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ" if c not in used), f"P{len(self.points) + 1}")

    def _from_entry(self, _event=None):
        """'A(0|0) B(4|0) C(1|3)' oder '0 0, 4 0, 1 3' -> Ecken (ersetzt das Polygon)."""
        text = self.entry.get().strip()
        found = re.findall(rf"([A-Za-z]\w*)?\s*\(\s*({_NUM})\s*[|;/,]\s*({_NUM})\s*\)", text)
        if not found:
            found = [("", a, b) for a, b in re.findall(rf"({_NUM})\s+({_NUM})", text)]
        if not found:
            self.entry.configure(border_color=DANGER)
            self.after(700, lambda: self.entry.configure(border_color="#333333"))
            return "break"
        self.points = []
        for name, x, y in found:
            self.points.append((name or self._next_name(), _num(x), _num(y)))
        self.entry.delete(0, "end")
        self._view = None
        self._changed()
        return "break"

    def _to_units(self, event):
        t = self.transform
        if not t:
            return None
        x = (event.x_root - self.preview.winfo_rootx() - t["ox"]) / t["unit"]
        y = (t["oy"] - (event.y_root - self.preview.winfo_rooty())) / t["unit"]
        return round(x * 2) / 2, round(y * 2) / 2  # auf halbe Einheiten einrasten

    def _vertex_at(self, event):
        t = self.transform
        if not t:
            return None
        ex, ey = event.x_root - self.preview.winfo_rootx(), event.y_root - self.preview.winfo_rooty()
        for i, (_, x, y) in enumerate(self.points):
            if math.hypot(t["ox"] + x * t["unit"] - ex, t["oy"] - y * t["unit"] - ey) < 12:
                return i
        return None

    def _label_at(self, event):
        ex, ey = event.x_root - self.preview.winfo_rootx(), event.y_root - self.preview.winfo_rooty()
        best = None
        for kind, i, x, y in self.transform.get("hits", []):
            dist = math.hypot(x - ex, (y - ey) * 1.6)
            if dist < 26 and (best is None or dist < best[0]):
                best = (dist, kind, i, x, y)
        return best[1:] if best else None

    def _edit_label(self, kind, i, x, y):
        """Kleines Eingabefeld direkt an der Beschriftung; Enter = übernehmen, leer = automatisch."""
        self._finish_label(False)
        current = {"ecke": lambda: self.points[i][0], "seite": lambda: self.side_labels.get(i, ""),
                   "winkel": lambda: self.angle_labels.get(i, "")}[kind]()
        entry = ctk.CTkEntry(self, width=110, height=26, corner_radius=6, border_width=1, border_color=ACCENT,
                             fg_color="#1A1A1A", text_color=TEXT, font=ctk.CTkFont(size=12),
                             placeholder_text={"ecke": "Name", "seite": "z. B. x, 3 cm", "winkel": "z. B. φ, 60°"}[kind])
        if current:
            entry.insert(0, current)
        scale = ctk.ScalingTracker.get_widget_scaling(self)
        px_ = self.preview.winfo_x() + x
        py_ = self.preview.winfo_y() + y
        tk.Frame.place(entry, x=max(0, px_ - 55 * scale), y=max(0, py_ - 13 * scale))
        entry.lift()
        entry.bind("<Return>", lambda e: self._finish_label(True))
        entry.bind("<Escape>", lambda e: self._finish_label(False))
        entry.bind("<FocusOut>", lambda e: self.after_idle(lambda: self._finish_label(True)))
        self._label_edit = (entry, kind, i)
        entry.focus_force()
        entry.select_range(0, "end")

    def _finish_label(self, commit):
        if not self._label_edit:
            return "break"
        entry, kind, i = self._label_edit
        self._label_edit = None
        text = entry.get().strip()
        entry.destroy()
        if commit and i < len(self.points):
            if kind == "ecke":
                if text:
                    self.points[i] = (text, *self.points[i][1:])
            else:
                table = self.side_labels if kind == "seite" else self.angle_labels
                if text:
                    table[i] = text
                else:
                    table.pop(i, None)
                self._apply_constraints()
            self._changed()
        return "break"

    def _constraints(self):
        """Zahlen in den eigenen Beschriftungen = Vorgaben (Seite: Länge, Winkel: Grad)."""
        n = len(self.points)
        sides = {i: v for i, t in self.side_labels.items() if i < n and (v := label_number(t)) and v > 0}
        angles = {i: v for i, t in self.angle_labels.items() if i < n and (v := label_number(t)) and 0 < v < 360}
        return sides, angles

    def _apply_constraints(self, fixed=None):
        """Ecken so anpassen, dass die angegebenen Längen/Winkel stimmen (fixed: diese Ecke möglichst nicht bewegen)."""
        n = len(self.points)
        sides, angles = self._constraints()
        self._conflict = ""
        if n < 3 or not (sides or angles):
            return
        if n == 3 and len(angles) == 3 and abs(sum(angles.values()) - 180) > 0.05:
            self._conflict = f"Winkelsumme im Dreieck muss 180° sein (angegeben: {fmt_num(round(sum(angles.values()), 2))}°)"
        weights = [10.0 if i == fixed else 1.0 for i in range(n)]
        coords, err = solve_polygon([(x, y) for _, x, y in self.points], sides, angles, weights)
        if err > 0.01 and not self._conflict:
            self._conflict = "Die Angaben passen nicht zusammen – so gut wie möglich angenähert"
        self.points = [(name, round(x, 4) + 0.0, round(y, 4) + 0.0) for (name, _, _), (x, y) in zip(self.points, coords)]

    def _press(self, event):
        i = self._vertex_at(event)
        if i is not None:
            self._drag = i
            return
        label = self._label_at(event)
        if label:
            self._edit_label(*label)
            return
        pos = self._to_units(event)
        if pos:
            self.points.append((self._next_name(), *pos))
            self._changed()

    def _motion(self, event):
        if self._drag is None:
            return
        pos = self._to_units(event)
        if pos:
            name = self.points[self._drag][0]
            self.points[self._drag] = (name, *pos)
            self._changed(keep_view=True)

    def _release(self, _event):
        if self._drag is not None:
            dragged, self._drag = self._drag, None
            self._view = None
            self._apply_constraints(fixed=dragged)  # Vorgaben bleiben erfüllt, die gezogene Ecke bleibt möglichst stehen
            self._changed()

    def _delete_at(self, event):
        i = self._vertex_at(event)
        if i is not None:
            del self.points[i]
            self.side_labels, self.angle_labels = {}, {}  # Indizes verschieben sich
            self._view = None
            self._changed()

    def undo(self):
        if self.points:
            self.points.pop()
            self._view = None
            self._changed()

    def clear(self):
        self.points = []
        self.side_labels, self.angle_labels = {}, {}
        self._conflict = ""
        self._view = None
        self._changed()

    def toggle(self, key):
        self.show ^= {key}
        self._style_toggles()
        self._changed()

    def _style_toggles(self):
        for key, btn in self.toggle_btns.items():
            btn.configure(fg_color=ACCENT if key in self.show else "#2A2A2A")

    def _changed(self, keep_view=False):
        if not keep_view:
            self._view = None
        coords = [(x, y) for _, x, y in self.points]
        n = len(coords)
        if getattr(self, "_conflict", ""):
            self.info.configure(text="⚠ " + self._conflict, text_color="#E0A040")
        elif n >= 3:
            self.info.configure(text_color=MUTED)
            perimeter, area = polygon_metrics(coords)
            kind = POLY_NAMES.get(n, f"{n}-Eck")
            self.info.configure(text=f"{kind} {''.join(p[0] for p in self.points)}  ·  U = {fmt_num(round(perimeter, 2))}"
                                     f"  ·  A = {fmt_num(round(area, 2))}  ·  Winkelsumme {fmt_num(round(sum(poly_angles(coords)), 1))}°")
        elif n == 2:
            self.info.configure(text_color=MUTED)
            self.info.configure(text=f"Strecke {self.points[0][0]}{self.points[1][0]} = "
                                     f"{fmt_num(round(math.dist(*coords), 2))}")
        else:
            self.info.configure(text="Klick = Ecke setzen · ziehen = verschieben · Rechtsklick = löschen · "
                                     "Beschriftung anklicken = ändern")
        self.schedule_redraw()
        self.app._save_later()

    # --- Bild ----------------------------------------------------------------
    def schedule_redraw(self):
        if self._redraw_job:
            self.after_cancel(self._redraw_job)
        self._redraw_job = self.after(30, self.redraw)

    def redraw(self):
        self._redraw_job = None
        w, h = self.preview.winfo_width(), self.preview.winfo_height()
        if w < 40 or h < 40:
            return
        if self._view is None or self._drag is None:
            self._view = geo_view(self.points)
        scale = ctk.ScalingTracker.get_widget_scaling(self)
        self.transform = {}
        img = render_geometry(self.points, (w, h), self._view, self.show, self.transform,
                              self.side_labels, self.angle_labels)
        self._image = ctk.CTkImage(light_image=img, dark_image=img, size=(w / scale, h / scale))
        self.preview.configure(image=self._image)
        self.close_btn.lift()

    def export_image(self):
        return render_geometry(self.points, EXPORT_SIZE, None, self.show, None, self.side_labels, self.angle_labels)

    def dump(self):
        return {"points": [list(p) for p in self.points], "show": sorted(self.show),
                "sides": {str(k): v for k, v in self.side_labels.items()},
                "angles": {str(k): v for k, v in self.angle_labels.items()}}

    def load(self, data):
        self.points = [(str(n), float(x), float(y)) for n, x, y in data.get("points", [])]
        self.side_labels = {int(k): str(v) for k, v in (data.get("sides") or {}).items()}
        self.angle_labels = {int(k): str(v) for k, v in (data.get("angles") or {}).items()}
        if isinstance(data.get("show"), list):
            self.show = {k for k in data["show"] if k in dict(self.LABELS)}
        self._style_toggles()
        self._changed()


class Mafs(ctk.CTk):
    def __init__(self, start_hidden=False):
        super().__init__(fg_color=BORDER)
        # CTk setzt bei jedem Klick den Tastaturfokus – das würde dem Zielprogramm den Fokus stehlen
        self.unbind_all("<Button-1>")
        self.title(APP_NAME)
        self.overrideredirect(True)
        self.attributes("-topmost", True)

        self.events = queue.Queue()
        self.clips = []
        self.max_text_w = 200  # maximale Textbreite pro Kachel in echten Pixeln
        self.scale = ctk.ScalingTracker.get_widget_scaling(self)
        self.content_h = 0
        self.drag = None
        self.hwnd = None
        self.target_hwnd = None
        self.hide_after_paste = False
        self.known_seq = None
        self._save_job = None
        self._layout_job = None
        self._anim_job = None
        self._scrollbar_shown = True
        self.pad = TILE_PAD
        self.undo_stack = []           # Gruppen gelöschter Einträge: [(index, text, pinned), ...]
        self._hotkey_thread = None
        self._undo_armed = False       # Strg+Z gerade registriert (Maus über mafs)
        self._busy = False             # Calibri-Aktion läuft gerade
        self.search_query = ""         # normalisierter Suchtext, leer = keine Suche
        self._search_opened = 0.0
        self._view_geometry = None
        self.active_view = None        # offene Ansicht (Koordinatensystem, Venn, Relation) oder None
        self._typed = ""               # zuletzt getippte Zeichen (für Kürzel wie /in)
        self._script = None            # laufende Hoch-/Tiefstellung: ("sup"|"sub", Klammergruppe?)
        self._caret = False            # ^ wurde gedrückt, nächstes Zeichen wird hochgestellt
        self._last_fg = None
        self._selected = None          # per Pfeiltaste ausgewählte Kachel in der Suche
        self._tooltip_job = None
        self._tooltip_clip = None
        self._tooltip_source = None
        self._focusable = False        # True, solange die Suchleiste Tastatureingaben braucht
        self._suggestions = {}         # Symbol -> Vorschlags-Clip (Kacheln werden wiederverwendet)
        self._shown = []               # aktuell angezeigte Clips (gefiltert + Vorschläge)
        self._jump_origin = None       # (x, y, war_sichtbar) solange das Fenster zur Maus gesprungen ist
        self.caps_text = ""             # Text für die Feststelltaste ("" = normale Feststelltaste)
        self.auto_fractions = True       # 2/3 + Leertaste -> ⅔ (Einstellungen)
        self.auto_mult = True            # * -> · (Einstellungen)
        self.caps_enabled = True         # Caps-Taste fügt caps_text ein (Einstellungen)
        self.calibri_after_enter = True  # OneNote: nach Enter hinter ∈ & Co. wieder Calibri
        self._held = None                # während eine Formel eingefügt wird: zurückgehaltene Tasten (Text)
        self._coords_rect = None         # Bildschirmbereich des Koordinatensystems (für Pfeiltasten)
        self._hook_accept_injected = False  # nur für Tests: eingeschleuste Tasten wie echte behandeln
        self.max_height = None         # Höchstens so hoch wächst das Fenster von selbst (setzt der User per Ziehen)
        self._rows = None
        self._clear_armed = None
        self._clear_label = "Verlauf löschen"
        self._popover_grow = None      # ursprüngliche Fensterhöhe, falls das Dropdown mehr Platz brauchte
        self.fit_cache = {}            # (Text, Breite) -> umgebrochener Kacheltext
        self.tile_font = ctk.CTkFont(family="Segoe UI", size=12)
        # CTk skaliert Schriften intern auf Pixelgröße – zum Ausmessen dieselbe Schrift nachbauen
        self.measure_font = tkfont.Font(family="Segoe UI",
                                        size=-round(12 * ctk.ScalingTracker.get_widget_scaling(self)))
        if autostart_enabled():
            set_autostart(True)  # Pfad aktualisieren, falls die .exe verschoben wurde

        self._build_ui()
        self._load()
        self._layout()

        self._setup_tray()
        threading.Thread(target=self._hotkey_loop, daemon=True).start()
        threading.Thread(target=self._show_signal_loop, daemon=True).start()

        if start_hidden:
            self.withdraw()
        self.after(200, self._apply_win_styles)
        self.after(POLL_MS, self._poll)
        self.update_info = None
        self.after(8000, self._check_update_later)

    # --- Aufbau -------------------------------------------------------------

    def _build_ui(self):
        body = ctk.CTkFrame(self, fg_color=BG, corner_radius=0)
        body.pack(fill="both", expand=True, padx=1, pady=1)

        bar = self.bar = ctk.CTkFrame(body, height=34, fg_color=BAR, corner_radius=0)
        bar.pack(fill="x")
        bar.pack_propagate(False)
        title = self.title_label = ctk.CTkLabel(bar, text=APP_NAME, font=ctk.CTkFont(size=13, weight="bold"),
                                                text_color=TEXT)
        title.pack(side="left", padx=12)
        for w in (bar, title):
            w.bind("<ButtonPress-1>", self._move_start, add="+")
            w.bind("<B1-Motion>", self._move, add="+")
            w.bind("<Double-Button-1>", self.fit_to_content, add="+")

        self.close_btn = self._bar_button(bar, "✕", self.hide, hover="#C42B1C")
        self.min_btn = self._bar_button(bar, "—", self.hide)
        self.menu_btn = self._bar_button(bar, "•••", self.open_main_menu, size=10)
        self.search_btn = self._bar_button(bar, "⌕", self.toggle_search, size=16)
        for btn in (self.close_btn, self.min_btn, self.menu_btn, self.search_btn):  # rechts, von außen nach innen
            btn.pack(side="right")
        self._bar_visible = None
        bar.bind("<Configure>", lambda e: self._fit_titlebar(), add="+")

        self.search_frame = ctk.CTkFrame(bar, fg_color=BAR, corner_radius=0)
        self.search_entry = ctk.CTkEntry(self.search_frame, height=28, corner_radius=6, border_width=1,
                                         fg_color="#1A1A1A", border_color="#333333", text_color=TEXT,
                                         placeholder_text="Suchen … z. B. ungleich", font=ctk.CTkFont(size=12))
        self.search_entry.pack(side="left", fill="x", expand=True, padx=(6, 2), pady=3)
        self.search_close = ctk.CTkButton(self.search_frame, text="✕", width=28, height=28, corner_radius=6, fg_color="transparent",
                      hover_color="#333333", text_color=MUTED, command=self.close_search)
        self.search_close.pack(side="right", padx=(0, 4), pady=3)
        # Name eines Symbol-Vorschlags (erscheint nach 1 s Hover/Auswahl)
        self.tooltip = tk.Label(self, bg="#2A2A2A", fg=TEXT, font=("Segoe UI", 9), padx=6, pady=2,
                                bd=0, highlightthickness=1, highlightbackground="#3A3A3A")
        self.similar_label = ctk.CTkLabel(self.search_frame, text="≈", text_color=MUTED,  # nur ähnliche Treffer
                                          font=ctk.CTkFont(size=16))
        # Leiste zum Belegen der Caps-Taste (mafs bleibt benutzbar: Kachelklick fügt hier ein)
        self.caps_frame = ctk.CTkFrame(bar, fg_color=BAR, corner_radius=0)
        ctk.CTkLabel(self.caps_frame, text="Caps:", text_color=MUTED, font=ctk.CTkFont(size=12)).pack(side="left", padx=(8, 0))
        self.caps_entry = ctk.CTkEntry(self.caps_frame, height=28, corner_radius=6, border_width=1, fg_color="#1A1A1A",
                                       border_color=ACCENT, text_color=TEXT, font=ctk.CTkFont(size=12),
                                       placeholder_text="Text oder Kacheln anklicken – leer = normal")
        self.caps_entry.pack(side="left", fill="x", expand=True, padx=(6, 2), pady=3)
        ctk.CTkButton(self.caps_frame, text="✕", width=28, height=28, corner_radius=6, fg_color="transparent",
                      hover_color="#333333", text_color=MUTED, command=lambda: self.close_caps(False)).pack(side="right", padx=(0, 4), pady=3)
        ctk.CTkButton(self.caps_frame, text="✓", width=28, height=28, corner_radius=6, fg_color="transparent",
                      hover_color="#333333", text_color=ACCENT, command=lambda: self.close_caps(True)).pack(side="right", pady=3)
        self.caps_entry.bind("<Return>", lambda e: self.close_caps(True))
        self.caps_entry.bind("<Escape>", lambda e: self.close_caps(False))
        self.search_entry.bind("<Control-BackSpace>", self._delete_word)
        self.search_entry.bind("<KeyRelease>", self._search_changed)  # sofort filtern; _poll fängt den Rest ab
        self.search_entry.bind("<Escape>", lambda e: self.close_search())
        self.search_entry.bind("<Return>", self._search_enter)
        for key, step in (("<Left>", "left"), ("<Right>", "right"), ("<Up>", "up"), ("<Down>", "down")):
            self.search_entry.bind(key, lambda e, step=step: self._move_selection(step))

        self.scroll = ctk.CTkScrollableFrame(body, fg_color=BG, corner_radius=0,
                                             scrollbar_button_color="#2A2A2A",
                                             scrollbar_button_hover_color="#3A3A3A")
        self.scroll.pack(fill="both", expand=True, padx=(4, 5), pady=(4, 0))
        self.scroll._parent_canvas.bind("<Configure>", self._schedule_layout, add="+")
        # Eigenes, pixelgenaues Scrollen statt CTk's grobem 120er-Raster (Touchpads liefern kleine Schritte)
        self.unbind_all("<MouseWheel>")
        self.bind_all("<MouseWheel>", self._on_wheel, add="+")
        try:
            self.bind_all("<TouchpadScroll>", self._on_touchpad, add="+")
        except tk.TclError:
            pass

        self.empty = ctk.CTkLabel(self.scroll, text="Noch nichts kopiert.\nEinfach irgendwo Strg+C drücken.",
                                  text_color=MUTED, font=ctk.CTkFont(size=13))

        ctk.CTkFrame(body, height=10, fg_color=BG, corner_radius=0).pack(fill="x")
        self.coords = CoordsView(self.scroll._parent_frame, self)
        self.venn = VennView(self.scroll._parent_frame, self)
        self.relation = RelationView(self.scroll._parent_frame, self)
        self.logic = LogicView(self.scroll._parent_frame, self)
        self.geometry_view = GeometryView(self.scroll._parent_frame, self)
        self._add_resize_edges()
        self._build_popover()

    def _build_popover(self):
        """Dropdown unter '•••' als eigenes kleines Fenster: darf über mafs hinausragen, wird nie abgeschnitten."""
        self._pop_win = tk.Toplevel(self, bg="#222222")
        self._pop_win.withdraw()
        self._pop_win.overrideredirect(True)
        self._pop_win.attributes("-topmost", True)
        self.popover = ctk.CTkFrame(self._pop_win, fg_color="#222222", bg_color="#222222", border_color="#333333",
                                    border_width=1, corner_radius=8)
        self.popover.pack(fill="both", expand=True)
        self.clear_btn = ctk.CTkButton(self.popover, text="Verlauf löschen", anchor="w", width=160, height=30,
                                       corner_radius=6, fg_color="transparent", hover_color="#2E2E2E",
                                       text_color=TEXT, font=ctk.CTkFont(size=12), command=self._clear_clicked)
        self.update_btn = ctk.CTkButton(self.popover, text="", anchor="w", width=180, height=30, corner_radius=6,
                                        fg_color="#24324A", hover_color="#2F4466", text_color="#CFE0FF",
                                        font=ctk.CTkFont(size=12, weight="bold"), command=self.start_update)
        self.view_btns = []
        for view in (self.coords, self.venn, self.relation, self.logic, self.geometry_view):
            btn = ctk.CTkButton(self.popover, text="", anchor="w", width=160, height=30, corner_radius=6,
                                fg_color="transparent", hover_color="#2E2E2E", text_color=TEXT,
                                font=ctk.CTkFont(size=12), command=lambda v=view: self.open_view(v))
            btn.pack(padx=4, pady=(4, 0))
            self.view_btns.append(btn)
        # Einstellungen: aufklappbar, mit Schaltern
        ctk.CTkFrame(self.popover, height=1, fg_color="#333333").pack(fill="x", padx=8, pady=(6, 0))
        self.settings_btn = ctk.CTkButton(self.popover, text="⚙  Einstellungen  ▸", anchor="w", width=180, height=30,
                                          corner_radius=6, fg_color="transparent", hover_color="#2E2E2E",
                                          text_color=TEXT, font=ctk.CTkFont(size=12), command=self.toggle_settings)
        self.settings_btn.pack(padx=4, pady=(4, 0))
        self.settings_frame = ctk.CTkFrame(self.popover, fg_color="transparent")
        self.setting_switches = {}
        for key, text in (("caps_enabled", "Caps-Taste"), ("auto_mult", "* → Malpunkt ·"),
                          ("auto_fractions", "Brüche automatisch")):
            sw = ctk.CTkSwitch(self.settings_frame, text=text, width=180, font=ctk.CTkFont(size=12), text_color=TEXT,
                               progress_color=ACCENT, command=lambda k=key: self.toggle_setting(k))
            sw.pack(anchor="w", padx=14, pady=(6, 0))
            self.setting_switches[key] = sw
        self.popover_pad = ctk.CTkFrame(self.popover, height=4, fg_color="transparent")
        self.popover_pad.pack()  # Abstand unten
        self.bind_all("<ButtonPress-1>", self._click_outside_popover, add="+")

    def _add_resize_edges(self):
        """Griffzonen an allen Rändern und Ecken, damit sich das Fenster wie ein normales ziehen lässt."""
        e, c = EDGE, EDGE * 2
        bar_h = round(34 * ctk.ScalingTracker.get_widget_scaling(self)) + 1
        # Richtung, Farbe (passend zum Hintergrund darunter), Position – 1 px Abstand lässt den Rahmen sichtbar
        zones = [
            ("n", BAR, dict(x=c, y=1, relwidth=1, width=-2 * c, height=e)),
            ("nw", BAR, dict(x=1, y=1, width=c, height=c)),
            ("ne", BAR, dict(relx=1, x=-c - 1, y=1, width=c, height=c)),
            ("w", BAR, dict(x=1, y=c + 1, width=e, height=bar_h - c - 1)),
            ("e", BAR, dict(relx=1, x=-e - 1, y=c + 1, width=e, height=bar_h - c - 1)),
            ("w", BG, dict(x=1, y=bar_h, relheight=1, height=-bar_h - c, width=e)),
            ("e", BG, dict(relx=1, x=-e - 1, y=bar_h, relheight=1, height=-bar_h - c, width=e)),
            ("s", BG, dict(x=c, rely=1, y=-e - 1, relwidth=1, width=-2 * c, height=e)),
            ("sw", BG, dict(x=1, rely=1, y=-c - 1, width=c, height=c)),
            ("se", BG, dict(relx=1, x=-c - 1, rely=1, y=-c - 1, width=c, height=c)),
        ]
        cursors = {"n": "size_ns", "s": "size_ns", "w": "size_we", "e": "size_we",
                   "nw": "size_nw_se", "se": "size_nw_se", "ne": "size_ne_sw", "sw": "size_ne_sw"}
        for edge, color, place in zones:
            zone = tk.Label(self, bg=color, bd=0, cursor=cursors[edge], text="◢" if edge == "se" else "",
                            fg="#4A4A4A", font=("Segoe UI", 6), anchor="se")
            zone.place(**place)
            zone.bind("<ButtonPress-1>", lambda ev, edge=edge: self._resize_start(ev, edge))
            zone.bind("<B1-Motion>", self._resize)

    def _fit_titlebar(self):
        """Schmales Fenster: erst den Schriftzug, dann —, •••, ✕ ausblenden – die Lupe bleibt am längsten."""
        width = self.bar.winfo_width()
        if width <= 1:
            return
        scale = ctk.ScalingTracker.get_widget_scaling(self)
        button_w = 40 * scale
        priority = [self.search_btn, self.close_btn, self.menu_btn, self.min_btn]  # wichtigste zuerst
        visible, used = set(), 0
        for btn in priority:
            if used + button_w > width and visible:
                break
            visible.add(btn)
            used += button_w
        show_title = len(visible) == len(priority) and used + self.title_label.winfo_reqwidth() + 24 * scale <= width
        state = (frozenset(visible), show_title)
        if state == self._bar_visible:
            return
        self._bar_visible = state
        for widget in (self.title_label, self.close_btn, self.min_btn, self.menu_btn, self.search_btn):
            widget.pack_forget()
        if show_title:
            self.title_label.pack(side="left", padx=12)
        for btn in (self.close_btn, self.min_btn, self.menu_btn, self.search_btn):  # feste Reihenfolge
            if btn in visible:
                btn.pack(side="right")

    def _bar_button(self, master, text, command, hover="#333333", size=13):
        return ctk.CTkButton(master, text=text, width=40, height=34, corner_radius=0,
                             fg_color="transparent", hover_color=hover, text_color=TEXT,
                             font=ctk.CTkFont(size=size), command=command)

    def _apply_win_styles(self):
        """Kein Taskleisten-Eintrag, kein Fokus-Klau beim Anklicken, runde Ecken (Win 11)."""
        hwnd = user32.GetAncestor(self.winfo_id(), GA_ROOT)
        if not hwnd:
            return
        self.hwnd = hwnd
        ex = user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
        new = (ex | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW
        if self._focusable:  # Suche/Koordinatensystem offen: mafs darf den Tastaturfokus bekommen
            new &= ~WS_EX_NOACTIVATE
        if new != ex:
            user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, new)
            user32.SetWindowPos(hwnd, None, 0, 0, 0, 0, SWP_FLAGS)
        try:
            round_corners = ctypes.c_int(2)  # DWMWCP_ROUND
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(round_corners), 4)
        except OSError:
            pass

    def _check_update_later(self):
        def worker():
            try:
                info = check_for_update()
            except Exception:
                info = None
            if info:
                self.events.put(("update", info))
        threading.Thread(target=worker, daemon=True).start()
        self.after(UPDATE_CHECK_HOURS * 3600 * 1000, self._check_update_later)

    def _update_available(self, info):
        if self.update_info and self.update_info[0] == info[0]:
            return
        self.update_info = info
        self.update_btn.configure(text=f"⬆  Update auf {info[0]}")
        self.update_btn.pack(padx=4, pady=(4, 0), before=self.view_btns[0])
        self.menu_btn.configure(text_color=ACCENT)  # ••• leuchtet: im Menü wartet ein Update
        try:
            self.tray.notify(f"Version {info[0]} ist da – im •••-Menü auf „Update“ klicken.", "mafs-Update")
        except Exception:
            pass

    def start_update(self):
        if not self.update_info:
            return
        self._close_popover()
        self.update_btn.configure(text="Update wird geladen …", state="disabled")

        def worker():
            try:
                install_update(self.update_info[1])
                self.events.put("quit")
            except Exception as err:
                self.events.put(("update_failed", str(err)))
        threading.Thread(target=worker, daemon=True).start()

    def _setup_tray(self):
        menu = pystray.Menu(
            pystray.MenuItem("Ein-/Ausblenden", lambda: self.events.put("toggle"), default=True),
            pystray.MenuItem("Mit Windows starten", lambda: set_autostart(not autostart_enabled()),
                             checked=lambda _item: autostart_enabled()),
            pystray.MenuItem(f"mafs {APP_VERSION}", None, enabled=False),
            pystray.MenuItem("Beenden", lambda: self.events.put("quit")),
        )
        self.tray = pystray.Icon(APP_NAME, make_icon(64), f"{APP_NAME} – {HOTKEY_LABEL} · Copilot-Taste", menu)
        threading.Thread(target=self.tray.run, daemon=True).start()

    def _show_signal_loop(self):
        event = kernel32.CreateEventW(None, False, False, SHOW_EVENT_NAME)
        while event and kernel32.WaitForSingleObject(event, 0xFFFFFFFF) == 0:
            self.events.put("show")

    def _hotkey_loop(self):
        """Globale Hotkeys: Strg+Alt+V immer; Strg+Z nur solange die Maus über mafs ist
        (der Hauptthread schickt WM_APP+1/+2 zum An-/Abmelden)."""
        user32.RegisterHotKey(None, 1, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_V)
        self._hotkey_thread = kernel32.GetCurrentThreadId()
        # Copilot-Taste per Low-Level-Hook abfangen und verschlucken, damit Copilot nicht startet
        self._hook_proc = HOOKPROC(self._keyboard_hook)  # Referenz halten, sonst räumt Python sie weg
        self._hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._hook_proc, kernel32.GetModuleHandleW(None), 0)
        msg = wt.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == WM_HOTKEY:
                self.events.put("hotkey" if msg.wParam == 1 else "undo")
            elif msg.message == WM_APP + 1:
                user32.RegisterHotKey(None, 2, MOD_CONTROL | MOD_NOREPEAT, VK_Z)
            elif msg.message == WM_APP + 2:
                user32.UnregisterHotKey(None, 2)

    def _keyboard_hook(self, code, wparam, lparam):
        if code == 0:
            info = KBDLLHOOKSTRUCT.from_address(lparam)
            real = ((self._hook_accept_injected or not info.flags & LLKHF_INJECTED)
                    and info.dwExtraInfo != MAFS_MARK)  # eigene Eingaben nie selbst auswerten
            if info.vkCode == VK_PRIOR and real:
                if wparam in (WM_KEYDOWN, WM_SYSKEYDOWN):
                    send_superscript_shortcut()
                return 1  # Bild auf ersetzt durch Strg+Umschalt++
            if info.vkCode == VK_NEXT and real:
                if wparam in (WM_KEYDOWN, WM_SYSKEYDOWN):
                    self.events.put("search")
                return 1  # Bild ab gehört mafs
            if info.vkCode == VK_CAPITAL and real and self.caps_text and self.caps_enabled and not self._mafs_in_front():
                if wparam in (WM_KEYDOWN, WM_SYSKEYDOWN):
                    send_input(_unicode(self.caps_text))
                    # mitzählen: sonst fehlt das Zeichen z. B. in der Begründung über einem Pfeil (=>(Def ⊞))
                    self._typed = (self._typed + self.caps_text)[-48:]
                return 1  # Feststelltaste schaltet nicht um, sondern fügt den eigenen Text ein
            if info.vkCode in ARROW_PAN and real and self._arrows_for_coords():
                if wparam in (WM_KEYDOWN, WM_SYSKEYDOWN):
                    self.events.put(("pan",) + ARROW_PAN[info.vkCode])
                return 1  # Maus über dem Koordinatensystem: Pfeiltasten verschieben es
            if info.vkCode == VK_F23 and real:
                if wparam in (WM_KEYDOWN, WM_SYSKEYDOWN):
                    self.events.put("jump")
                    send_dummy_key()
                return 1  # verschlucken: Windows sieht nur Win+Shift -> kein Copilot
            if real and wparam in (WM_KEYDOWN, WM_SYSKEYDOWN) and self._track_shortcut(info):
                return 1  # Leertaste nach Kürzel verschluckt (wurde durch Symbol + Leerzeichen ersetzt)
        return user32.CallNextHookEx(None, code, wparam, lparam)

    def _mafs_in_front(self):
        """Tippt der Nutzer gerade in mafs (Suche, Eingabefelder der Ansichten)? Dann Kürzel/Caps nicht anwenden."""
        fg = user32.GetForegroundWindow()
        return bool(fg) and (fg == self.hwnd or window_pid(fg) == os.getpid())

    def _arrows_for_coords(self):
        rect = self._coords_rect
        if not rect or self.active_view is not self.coords or not self.is_visible():
            return False
        pt = wt.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        return rect[0] <= pt.x < rect[2] and rect[1] <= pt.y < rect[3]

    def _track_shortcut(self, info):
        """Merkt sich die zuletzt getippten Zeichen und ersetzt Kürzel sofort (ohne Leertaste):
        /R -> ℝ, x_1 -> x₁, x^2 -> x², f^-1 -> f⁻¹; Brüche 2/3 erst mit Leertaste. True = Taste verschlucken."""
        vk = info.vkCode
        if vk in MODIFIER_KEYS or vk == 0xE7:  # 0xE7 = VK_PACKET (Unicode-Eingabe)
            return False
        if self._mafs_in_front():  # in mafs selbst (Suche, Ansichten) wird normal getippt
            self._reset_typing()
            return False
        ctrl = user32.GetAsyncKeyState(0x11) & 0x8000
        alt = user32.GetAsyncKeyState(0x12) & 0x8000
        win = (user32.GetAsyncKeyState(0x5B) | user32.GetAsyncKeyState(0x5C)) & 0x8000
        if win or (ctrl and not alt):  # Tastenkombinationen (AltGr = Strg+Alt ist erlaubt)
            self._reset_typing()
            return False
        if self._held is not None:  # Formel wird gerade eingefügt: Tippen merken und danach nachtippen
            if vk == VK_BACK:
                self._held = self._held[:-1]
                return True
            if vk == VK_RETURN:
                self._held += "\n"
                return True
            if vk not in RESET_KEYS:
                ch = " " if vk == VK_SPACE else key_to_char(vk, info.scanCode)
                if ch and ch.isprintable():
                    self._held += ch
                    return True
        if vk == VK_BACK:
            self._typed = self._typed[:-1]
            self._script, self._caret = None, False
            return False
        if vk in RESET_KEYS:
            # Enter in OneNote direkt hinter einem Zeichen, das Calibri nicht hat (∈, ℝ …): OneNote würde die
            # neue Zeile in Cambria Math weiterschreiben -> danach wieder Calibri setzen
            if (vk == VK_RETURN and self.calibri_after_enter and self._typed and not shift_pressed()
                    and not font_has_char(self._typed[-1]) and process_name(user32.GetForegroundWindow()) in ONENOTE_APPS):
                self.after(80, self._calibri_after_enter)
            self._reset_typing()
            return False
        auto = True  # Pfeile, Kürzel usw. immer an; Brüche/Malpunkt haben eigene Schalter
        shift = user32.GetAsyncKeyState(VK_SHIFT) & 0x8000
        dead_caret = vk == 0xDC and not shift and not alt  # deutsche Tottaste ^
        char = " " if vk == VK_SPACE else ("^" if dead_caret else key_to_char(vk, info.scanCode))
        altgr = (ctrl and alt) or user32.GetAsyncKeyState(0xA5) & 0x8000
        if vk == 0xBB and altgr and not shift and auto:
            # AltGr + „+“ = ~ ist eine Tottaste (erscheint erst mit dem nächsten Zeichen). mafs setzt die Tilde sofort
            # selbst ein – so stimmen Anzeige und Zählung (wichtig für =>(Def~))
            send_input(_unicode("~"))
            self._typed = (self._typed + "~")[-48:]
            return True
        if vk == 0xBB and altgr:
            char = "~"
        if not char or not char.isprintable():
            self._reset_typing()
            return False

        # ^ (Tottaste): mafs nimmt sie ab und entscheidet beim nächsten Zeichen
        if dead_caret and auto and self._typed and (self._typed[-1].isalnum() or self._typed[-1] == ")"):
            self._caret = True
            return True
        if self._caret:
            self._caret = False
            if char == "(":
                self._script = ("sup", True)
                return True
            conv = char.translate(SUP_MAP)
            if conv != char:
                return self._emit(0, conv, script=("sup", False))
            return self._emit(0, "^" if char == " " else "^" + char)

        # unterstrichene Zahlen: /u4 -> 4̲ (= {1, …, 4}), weitere Ziffern bleiben unterstrichen
        if self._script and self._script[0] == "under":
            if char.isdigit():
                return self._emit(0, char + "\u0332", script=self._script)
            self._script = None
        number = re.search(r"(?:^|[^\w])(\d+)$", self._typed) if char == "_" and auto else None
        if number:  # 4_ -> 4̲ (allein stehende Zahl; x_1 bleibt tiefgestellt)
            digits = number.group(1)
            return self._emit(len(digits), "".join(c + "\u0332" for c in digits))
        if char.isdigit() and re.search(r"(?:^|[^:/])/u$", self._typed):
            return self._emit(2, char + "\u0332", script=("under", False))

        # laufende Hoch-/Tiefstellung fortsetzen
        if self._script:
            kind, group = self._script
            mapping = SUP_MAP if kind == "sup" else SUB_MAP
            if group and char == ")":
                self._script = None
                return True
            conv = char.translate(mapping)
            if conv != char and (group or char.isdigit()):
                return self._emit(0, conv, script=self._script)
            self._script = None

        # Quantor mit Variable darunter: /A(a∈G) -> ⋀ (OneNote: Formel; sonst ⋀ mit tiefgestellter Variable)
        if char == ")" and auto:
            q = _QUANT_RE.search(self._typed)
            if q:
                symbol, label = QUANTORS[q.group(1)], q.group(2).strip()
                if process_name(user32.GetForegroundWindow()) not in ONENOTE_APPS:
                    sub = label.translate(SUB_MAP)
                    ok = all(c in mapping_keys(SUB_MAP) or c in " ,∈" for c in label)
                    return self._emit(len(q.group(0)), symbol + (sub if ok else f"({label})"))
                delete = len(q.group(0))
                self._typed, self._held = "", ""
                self.after(3000, self._release_held)
                self.after(20, lambda: self._insert_labeled_arrow(delete + 1, symbol, None,
                                                                  inner=quantor_mathml(symbol, label)))
                return False

        # Pfeil mit Begründung darüber (nur OneNote): <=>(Def. 2.28) -> ⇔ mit „Def. 2.28“ darüber
        if char == ")" and auto:
            m = _LABEL_RE.search(self._typed)
            if m and process_name(user32.GetForegroundWindow()) not in ONENOTE_APPS:
                # andere Programme können keine Formel übernehmen: Pfeil + Begründung hochgestellt (wenn möglich)
                symbol, label = LABEL_ARROWS[m.group(1)], m.group(2).strip()
                sup = label.translate(SUP_MAP)
                fallback = sup if all(c in mapping_keys(SUP_MAP) or c == " " for c in label) else f"({label})"
                return self._emit(len(m.group(0)), symbol + fallback)
            if m:
                delete, symbol, label = len(m.group(0)), LABEL_ARROWS[m.group(1)], m.group(2).strip()
                self._typed = ""
                # Die „)“ wird durchgelassen und danach mit gelöscht – zuverlässiger als sie im Hook zu verschlucken
                # (Windows lässt Tasten durch, wenn der Hook zu lange braucht)
                self._held = ""
                self.after(3000, self._release_held)  # Sicherung: nie Tasten festhalten
                self.after(20, lambda: self._insert_labeled_arrow(delete + 1, symbol, label))
                return False

        # * -> · (Malpunkt), außer in Programmier-/Konsolenprogrammen und Excel
        if char == "*" and self.auto_mult and process_name(user32.GetForegroundWindow()) not in CODE_APPS:
            return self._emit(0, "·")

        # => ohne Klammer -> ⇒ (sobald das nächste Zeichen zeigt, dass weder „(“ noch ein längerer Pfeil kommt)
        if auto and char != "(":
            m = re.search(r"(<==>|==>|<=>|=>)$", self._typed)
            longer = m and any(k.startswith(m.group(1) + char) for k in ("<==>", "==>", "<=>"))
            if m and not longer:
                return self._emit(len(m.group(1)), PLAIN_ARROWS[m.group(1)] + char)

        # x_1 -> x₁ (das _ steht schon da und wird ersetzt)
        if auto and self._typed.endswith("_") and len(self._typed) >= 2 and (
                self._typed[-2].isalnum() or self._typed[-2] == ")"):
            if char == "(":
                return self._emit(1, "", script=("sub", True))
            conv = char.translate(SUB_MAP)
            if conv != char:
                return self._emit(1, conv, script=("sub", False))

        # /-Kürzel: sofort, sobald eindeutig – auch direkt hinter anderem Text (x/in -> x∈),
        # nur nicht in Pfaden/Links (C:/…, https://…)
        word = self._typed.rsplit(" ", 1)[-1]
        if ":/" not in word:
            pattern = r"(?:^|[^:/])(/[^\s/]*)$"
            m = re.search(pattern, self._typed + char) if char != " " else None
            if m:
                token = m.group(1)
                longer = any(k != token and k.startswith(token) for k in SHORTCUTS)
                if token in SHORTCUTS and not longer:
                    return self._emit(len(token) - 1, SHORTCUTS[token])
            continuing = bool(m) and any(k.startswith(m.group(1)) for k in SHORTCUTS)  # Kürzel noch unvollständig
            if not continuing:
                prev = re.search(pattern, self._typed)
                if prev and prev.group(1) in SHORTCUTS:  # z. B. "/in" + Leertaste oder "/in" + "A"
                    return self._emit(len(prev.group(1)), SHORTCUTS[prev.group(1)] + char)

        # Leertaste: Brüche (2/3 -> ⅔) und übrige Fälle wie bisher
        if char == " ":
            token = self._typed.rsplit(" ", 1)[-1]
            frac = _VAR_FRACTION.fullmatch(token) if self.auto_fractions else None
            if frac and not (frac.group(1).replace(",", "").isdigit() and frac.group(2).replace(",", "").isdigit()):
                num, den = frac.group(1), frac.group(2)
                if process_name(user32.GetForegroundWindow()) in ONENOTE_APPS:
                    # echter Bruch als Formel; Leertaste durchlassen, danach mitlöschen und hinter der Formel nachtippen
                    self._typed, self._held = "", " "
                    self.after(3000, self._release_held)
                    self.after(20, lambda: self._insert_labeled_arrow(len(token) + 1, token, None,
                                                                      inner=_mfrac(num, den)))
                    return False
                small = small_fraction(num, den)
                if small:
                    return self._emit(len(token), small + " ")
            symbol = SHORTCUTS.get(token) or (((self.auto_fractions and unicode_fraction(token)) or script_token(token)) if auto else None)
            if symbol:
                return self._emit(len(token), symbol + " ")
        self._typed = (self._typed + char)[-48:]
        return False

    def _emit(self, delete, text, script=None):
        """delete Zeichen löschen, text tippen; die auslösende Taste wird verschluckt."""
        if ("\u20dd" in text or "\u20de" in text) and not _OPEN_LABEL_RE.search(self._typed) and process_name(user32.GetForegroundWindow()) in ONENOTE_APPS:
            # Zeichen mit umschließendem Kreis (∼⃝): als Formel einfügen -> Cambria Math setzt es in den Kreis
            # Taste durchlassen und danach alles zusammen löschen (wie beim Pfeil mit Begründung – zuverlässiger)
            self._typed = ""
            self._held = ""
            self.after(3000, self._release_held)
            sym = text.strip()
            # Zeichen im Kasten/Kreis: OneNote-Rahmen um das normale Zeichen (normal groß statt riesigem ⃞)
            self.after(20, lambda: self._insert_labeled_arrow(delete + 1, sym, None,
                                                              inner=enclosed_mathml(sym, "mo")))
            if text.endswith(" "):
                self.after(450, lambda: send_input(_unicode(" ")))
            return False
        if delete or text:
            replace_typed(delete, text)
        self._typed = ((self._typed[:-delete] if delete else self._typed) + text)[-48:]
        self._script = script
        return True

    def _insert_labeled_arrow(self, delete, symbol, label, waited=0, inner=None):
        """Getipptes löschen, Formel (Pfeil + Beschriftung) einfügen, Formel verlassen, Zwischenablage zurück."""
        # „)“ = Umschalt+9: solange Umschalt gedrückt ist, wäre Strg+V = Strg+Umschalt+V = „nur Text einfügen“
        if shift_pressed() and waited < 1000:
            self.after(20, lambda: self._insert_labeled_arrow(delete, symbol, label, waited + 20, inner))
            return
        try:
            backup = pyperclip.paste()
        except Exception:
            backup = None
        if delete:
            send_input(_tap(VK_BACK) * delete)
        if not set_clipboard_mathml(symbol, label, inner):
            self._release_held()
            return True
        self.known_seq = user32.GetClipboardSequenceNumber()
        send_input(_with([VK_CONTROL], VK_V))
        # hinter der Formel steht (gleich) ein unsichtbares Zeichen: so wird „⇒(“ beim Weiterschreiben mit Klammern
        # nicht erneut als Kürzel erkannt
        self._typed = symbol + "\u200b"

        def leave_formula():
            # Unsichtbares Zeichen in Calibri hinter die Formel: der Cursor steht danach sicher AUSSERHALB der Formel
            # (Pfeil rechts würde am Zeilenende in die nächste Zeile springen, ohne ginge Text in die Formel)
            if set_clipboard_html("\u200b"):
                self.known_seq = user32.GetClipboardSequenceNumber()
                send_input(_with([VK_CONTROL], VK_V))
            self.after(150, self._release_held)
            if backup is not None:
                self.after(600, lambda: self._set_clipboard(backup))
        self.after(150, leave_formula)

    def _release_held(self):
        """Während des Einfügens Getipptes jetzt (hinter der Formel) tippen."""
        held, self._held = self._held, None
        if held:
            send_input(_unicode(held))
            self._typed = (self._typed + held.replace("\n", ""))[-48:]

    def _calibri_after_enter(self):
        """Unsichtbares Zeichen (U+200B) in Calibri einfügen: die Schreibmarke übernimmt Calibri."""
        try:
            backup = pyperclip.paste()
        except Exception:
            backup = None
        if not set_clipboard_html("\u200b"):
            return
        self.known_seq = user32.GetClipboardSequenceNumber()
        send_input(_with([VK_CONTROL], VK_V))
        if backup is not None:
            self.after(600, lambda: self._set_clipboard(backup))

    def toggle_calibri_enter(self):
        self.calibri_after_enter = not self.calibri_after_enter
        self._close_popover()
        self._save_later()

    def _reset_typing(self):
        self._typed, self._script, self._caret = "", None, False

    def _update_undo_hotkey(self):
        x, y = self.winfo_pointerxy()
        over = (self.is_visible() and self.winfo_rootx() <= x < self.winfo_rootx() + self.winfo_width()
                and self.winfo_rooty() <= y < self.winfo_rooty() + self.winfo_height())
        if over != self._undo_armed and self._hotkey_thread:
            if user32.PostThreadMessageW(self._hotkey_thread, WM_APP + (1 if over else 2), 0, 0):
                self._undo_armed = over

    # --- Hauptschleife ------------------------------------------------------

    def _poll(self):
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break
            if event == "quit":
                self.quit_app()
                return
            if isinstance(event, tuple) and event[0] == "update":
                self._update_available(event[1])
                continue
            if isinstance(event, tuple) and event[0] == "update_failed":
                self.update_btn.configure(text="Update fehlgeschlagen – später erneut", state="normal")
                continue
            if isinstance(event, tuple) and event[0] == "pan":
                self.coords.pan_key(event[1], event[2])
                continue
            if event == "show":
                self.show()
            elif event == "undo":
                self.undo()
            elif event == "search":
                self.search_hotkey()
            elif event == "jump":
                self.jump_back() if self._jump_origin else self.jump_to_mouse()
            else:
                self.toggle(via_hotkey=event == "hotkey")

        fg = user32.GetForegroundWindow()
        foreign = bool(fg) and fg != self.hwnd and window_pid(fg) != os.getpid()
        if foreign:
            self._remember_target(fg)
        if fg != self._last_fg:
            self._last_fg = fg
            self._reset_typing()
        self._update_undo_hotkey()
        if self._pop_win.winfo_viewable() and user32.GetAsyncKeyState(0x01) & 0x8000:
            x, y = self.winfo_pointerxy()
            inside = [(w.winfo_rootx(), w.winfo_rooty(), w.winfo_width(), w.winfo_height()) for w in (self, self._pop_win)]
            if not any(wx <= x < wx + ww and wy <= y < wy + wh for wx, wy, ww, wh in inside):
                self._close_popover()
        if self.search_frame.place_info():
            self._search_changed()
            # Woanders weitergemacht (z. B. in OneNote geklickt) -> Suche zurücksetzen und schließen
            if foreign and time.monotonic() - self._search_opened > 0.6:
                self.close_search()
        seq = user32.GetClipboardSequenceNumber()
        if seq != self.known_seq:
            self.known_seq = seq
            self._capture_clipboard()
        self.after(POLL_MS, self._poll)

    def _remember_target(self, fg):
        """Merkt sich das letzte fremde Fenster – dort wird beim Klick eingefügt."""
        if fg == self.target_hwnd:
            return
        cls = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(fg, cls, 64)
        if cls.value not in IGNORED_CLASSES:
            self.target_hwnd = fg

    def _capture_clipboard(self):
        if self._busy:  # eigene Kopier-Aktion der Calibri-Kachel nicht in den Verlauf
            return
        if any(user32.IsClipboardFormatAvailable(f) for f in PRIVATE_FORMATS):
            return
        try:
            text = pyperclip.paste()
        except Exception:
            return
        if isinstance(text, str) and text.strip():
            html = None
            try:  # OneNote/Word: hochgestellt nur im HTML -> f⁻¹ statt f-1 (Anzeige in der Kachel)
                html = get_clipboard_html()
                text = apply_html_scripts(text, html)
            except Exception:
                pass
            keep = html if html and re.search(r"vertical-align\s*:\s*su[pb]|<su[pb]", html, re.I) else None
            self.add_text(text, keep)
            self.after(50, self.fit_to_content)  # nach jedem Kopieren Fenster optimal anpassen

    def _set_clipboard(self, text):
        pyperclip.copy(text)
        self.known_seq = user32.GetClipboardSequenceNumber()  # eigene Kopie nicht neu einsortieren

    # --- Einträge -----------------------------------------------------------

    def _insert_index(self):
        """Neue Einträge landen direkt hinter den angehefteten Kacheln am Anfang."""
        return next((i for i, c in enumerate(self.clips) if not c.fixed), len(self.clips))

    def _new_clip(self, text, pinned=False, action=None):
        clip = Clip(text, pinned, action)
        clip.tile = Tile(self.scroll, self, clip)
        return clip

    def add_text(self, text, html=None):
        clip = next((c for c in self.clips if c.text == text and not c.action), None)
        if clip and clip.pinned:
            if html:
                clip.html = html
            return
        if clip:
            self.clips.remove(clip)
        else:
            clip = self._new_clip(text)
        if html:
            clip.html = html
        self.clips.insert(self._insert_index(), clip)

        for old in [c for c in self.clips if not c.fixed][MAX_ITEMS:]:
            self.clips.remove(old)
            old.tile.destroy()
        self._layout()
        self.scroll._parent_canvas.yview_moveto(0)
        self._save()

    def _remember_deleted(self, clips):
        self.undo_stack.append([(self.clips.index(c), c.text, c.pinned) for c in clips])
        del self.undo_stack[:-UNDO_MAX]

    def undo(self):
        """Strg+Z: zuletzt gelöschte Kachel(n) an ihrer alten Stelle zurückholen."""
        if not self.undo_stack:
            return
        for index, text, pinned in self.undo_stack.pop():
            if any(c.text == text for c in self.clips):
                continue
            clip = self._new_clip(text, pinned)
            self.clips.insert(min(index, len(self.clips)), clip)
            clip.tile.flash()
        self._layout()
        self._save()
        self.after(50, self.fit_to_content)  # wie beim Kopieren: Fenster optimal anpassen

    def delete(self, clip):
        if clip in self.clips and not clip.action:
            self._remember_deleted([clip])
            self.clips.remove(clip)
            clip.tile.destroy()
            self._layout()
            self._save()

    def clear(self):
        removed = [c for c in self.clips if not c.fixed]
        if removed:
            self._remember_deleted(removed)  # ein Strg+Z holt alles zurück
        for clip in removed:
            self.clips.remove(clip)
            clip.tile.destroy()
        self._layout()
        self._save()

    def toggle_pin(self, clip):
        clip.pinned = not clip.pinned
        if clip.pinned:
            self.clips.remove(clip)
            self.clips.insert(self._insert_index(), clip)
        clip.tile.refresh()
        self._layout()
        self._save()

    def paste(self, clip):
        if clip.suggestion:  # Vorschlag wird beim Einfügen zur normalen Kachel
            self.add_text(clip.text)
            clip = next(c for c in self.clips if c.text == clip.text and not c.action)
        if self.caps_frame.place_info():  # Caps-Leiste offen: Kachel in den Caps-Text einbauen
            if not clip.action:
                self.caps_entry.insert("insert", clip.text)
                clip.tile.flash()
            self.after(10, self.caps_entry.focus_force)
            return
        if self.search_frame.place_info():
            self.after(200, self.close_search)
        if clip.action == "calibri":
            self.apply_calibri(clip)
            return
        clip.tile.flash()
        target = self.target_hwnd
        if target and user32.IsWindow(target) and user32.GetForegroundWindow() != target:
            user32.SetForegroundWindow(target)
        if _ENCLOSED_RE.search(clip.text):
            in_label = _OPEN_LABEL_RE.search(self._typed)
            self._typed = (self._typed + clip.text)[-48:]
            if target and process_name(target) in ONENOTE_APPS:
                if in_label:  # in der Begründung über einem Pfeil: als Text, wird beim „)“ mit umgewandelt
                    self.after(40, lambda: type_text(clip.text))
                else:
                    self.after(40, lambda: self._insert_labeled_arrow(0, clip.text, None,
                                                                      inner=enclosed_mathml(clip.text, "mo")))
            else:
                set_clipboard_fragment(clip.text, enclosed_html(clip.text))
                self.known_seq = user32.GetClipboardSequenceNumber()
                self.after(40, send_ctrl_v)
            if self.hide_after_paste:
                self.after(120, self.hide)
            return
        self._set_clipboard(clip.text)
        self._typed = (self._typed + clip.text)[-48:]
        if target and clip.html and process_name(target) in ONENOTE_APPS:
            set_clipboard_fragment(clip.text, clip.html)  # mit Originalformatierung (Tief-/Hochgestelltes)
            self.known_seq = user32.GetClipboardSequenceNumber()
            self.after(40, send_ctrl_v)
        elif target and len(clip.text) <= TYPE_MAX_CHARS and process_name(target) in ONENOTE_APPS:
            self.after(40, lambda: type_text(clip.text))
        else:
            self.after(40, send_ctrl_v)
        if self.hide_after_paste:
            self.after(120, self.hide)

    def apply_calibri(self, clip):
        """Calibri-Kachel: im aktiven Programm alles markieren und über die eingebaute
        Schriftauswahl auf Calibri stellen. Der Text selbst wird nicht kopiert oder ersetzt."""
        target = self.target_hwnd
        if self._busy or not target or not user32.IsWindow(target):
            return
        if process_name(target) not in ONENOTE_APPS:
            clip.tile.flash(DANGER)  # nur OneNote wird unterstützt
            return
        # Strg+A erweitert in OneNote schrittweise bis zur ganzen Seite; dann Menüband: Alt, R, S, C = Schriftfeld
        steps = [(send_ctrl, VK_A)] * 4 + [(tap_key, VK_MENU), (tap_key, ord("R")), (tap_key, ord("S")), (tap_key, ord("C"))]
        clip.tile.flash()
        if user32.GetForegroundWindow() != target:
            user32.SetForegroundWindow(target)
        self._busy = True

        def run(i=0):
            if i < len(steps):
                func, vk = steps[i]
                func(vk)
                self.after(250 if func is not send_ctrl else 80, lambda: run(i + 1))
            else:
                type_text("Calibri")
                self.after(600, finish)

        def finish():
            # Das Schriftfeld vervollständigt "Calibri" automatisch zu "Calibri Light" (markierter Rest) –
            # Entf löscht diese Ergänzung, dann erst Enter
            tap_key(VK_DELETE)
            tap_key(VK_RETURN)
            # Markierung aufheben: Esc (Pfeiltasten würden in OneNote markierte Textblöcke verschieben)
            self.after(300, lambda: (tap_key(VK_ESCAPE), setattr(self, "_busy", False)))

        self.after(60, run)

    def jump_to_mouse(self):
        """Copilot-Taste: Fenster springt unter den Mauszeiger (ohne Fokus zu stehlen)."""
        self._jump_origin = (self.winfo_x(), self.winfo_y(), self.is_visible())
        mx, my = self.winfo_pointerxy()
        w, h = self.winfo_width(), self.winfo_height()
        x, y = mx - w // 2, my + 12
        info = MONITORINFO()
        info.cbSize = ctypes.sizeof(info)
        monitor = user32.MonitorFromPoint(wt.POINT(mx, my), 2)  # MONITOR_DEFAULTTONEAREST
        if monitor and user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
            r = info.rcWork
            x = max(r.left, min(x, r.right - w))
            y = max(r.top, min(y, r.bottom - h))
        self.wm_geometry(f"+{x}+{y}")
        self.show()

    def jump_back(self):
        if not self._jump_origin:
            return
        x, y, was_visible = self._jump_origin
        self._jump_origin = None
        self.wm_geometry(f"+{x}+{y}")
        if not was_visible:
            self.hide()

    # --- Layout & Animation -----------------------------------------------
    # Kacheln werden frei per place() positioniert und gleiten animiert an ihren Platz.

    def _schedule_layout(self, _event=None):
        if self._layout_job:
            self.after_cancel(self._layout_job)
        self._layout_job = self.after(30, lambda: self._layout(animate=False))

    def _layout(self, animate=True):
        """Fließ-Layout: Kacheln so breit wie ihr Text, nebeneinander bis die Zeile voll ist."""
        self._layout_job = None
        canvas = self.scroll._parent_canvas
        real_w = canvas.winfo_width()
        if real_w <= 1:
            real_w = self.winfo_width() - 30
        real_w = max(real_w, 60)
        self.scale = ctk.ScalingTracker.get_widget_scaling(self)
        pad = self.pad = TILE_PAD * self.scale

        max_text_w = max(40, int(min(real_w - 2 * pad, TILE_MAX_WIDTH * self.scale) - 22 * self.scale - 4))
        if max_text_w != self.max_text_w:
            self.max_text_w = max_text_w
            for clip in self.clips:
                clip.tile.update_text()

        self.tooltip_for(None)
        shown = self._shown = self._shown_clips()
        for clip in self.clips + list(self._suggestions.values()):  # nicht passende ausblenden
            if clip not in shown and clip.tile.place_info():
                clip.tile.place_forget()
                clip.tile.pos = None
        positions, _, content_h, rows = self._flow([c.tile.size for c in shown], real_w)
        for clip, position in zip(shown, positions):
            clip.tile.target = position
        self.content_h = content_h
        tk.Frame.configure(self.scroll, height=max(content_h, 1) if shown else round(130 * self.scale))

        # Scrollbar nur zeigen, wenn wirklich etwas zu scrollen ist
        # Während der Suche bleibt die Fenstergröße fest (sonst schrumpft es bei wenigen Treffern auf die Titelleiste)
        searching = bool(self.search_frame.place_info()) or self.active_view is not None
        view_h = (None if searching else self._fit_height(rows, content_h)) or canvas.winfo_height()
        need_scroll = content_h > view_h + 1
        if need_scroll and self._scrollbar_shown:
            # Passt es ohne Scrollbar (= etwas breiter)? Sonst hält sich die Scrollbar selbst am Leben.
            wider = self.winfo_width() - (canvas.winfo_rootx() - self.winfo_rootx()) - round(5 * self.scale) - 1
            need_scroll = self._flow([c.tile.size for c in shown], wider)[2] > view_h + 1
        if need_scroll != self._scrollbar_shown:
            self._scrollbar_shown = need_scroll
            if need_scroll:
                self.scroll._scrollbar.grid()
            else:
                self.scroll._scrollbar.grid_remove()
                canvas.yview_moveto(0)

        if shown:
            self.empty.place_forget()
        else:
            self.empty.configure(text="Keine Treffer." if self.search_query
                                 else "Noch nichts kopiert.\nEinfach irgendwo Strg+C drücken.")
            tk.Label.place(self.empty, relx=0.5, y=60 * self.scale, anchor="n")

        for clip in shown:
            tile = clip.tile
            if tile.dragging:
                continue
            if tile.pos is None or not animate:
                tile.pos = tile.target
            w, h = tile.size
            tk.Frame.place(tile, x=round(tile.pos[0]), y=round(tile.pos[1]), width=w, height=h)
        if animate and not self._anim_job:
            self._anim_job = self.after(0, self._animate)

    # --- Scrollen (Mausrad + Touchpad, pixelgenau) -----------------------

    def _on_wheel(self, event):
        try:
            widget = self.winfo_containing(event.x_root, event.y_root)
        except Exception:
            return
        if widget is not None and widget.winfo_toplevel() is self:
            if self.active_view is self.coords and str(widget).startswith(str(self.coords.preview)):
                local = tk.Event()
                local.x = event.x_root - self.coords.preview.winfo_rootx()
                local.y = event.y_root - self.coords.preview.winfo_rooty()
                self.coords.zoom_wheel(local, event.delta)
                return
            self._scroll_pixels(-event.delta * 0.6)

    def _on_touchpad(self, event):
        dy = event.delta & 0xFFFF
        if dy >= 0x8000:
            dy -= 0x10000
        self._scroll_pixels(-dy)

    def _scroll_pixels(self, pixels):
        if not self._scrollbar_shown or not self.content_h:
            return
        canvas = self.scroll._parent_canvas
        top = canvas.yview()[0] * self.content_h
        canvas.yview_moveto((top + pixels) / self.content_h)

    def _flow(self, sizes, width):
        """Zeilenumbruch: Kacheln nebeneinander, bis die Zeile voll ist.
        Liefert Positionen, genutzte Breite, Gesamthöhe und Zeilenzahl."""
        pad = self.pad
        x = y = pad
        row_h = rows = used_w = 0
        positions = []
        for w, h in sizes:
            if x > pad and x + w > width - pad:  # Zeile voll -> nächste Zeile
                x, y, row_h = pad, y + row_h + pad, 0
            if x == pad:
                rows += 1
            positions.append((x, y))
            x += w + pad
            used_w = max(used_w, x)
            row_h = max(row_h, h)
        return positions, used_w, (round(y + row_h + pad) if sizes else 0), rows

    def fit_to_content(self, _event=None, recheck=True):
        """Doppelklick auf die Titelleiste: Fenster genau so groß, dass alle Kacheln
        ohne Scrollen und ohne Leerraum passen – möglichst nah am jetzigen Seitenverhältnis."""
        if self.active_view:  # Koordinatensystem/Diagramm offen: Größe nicht anfassen
            return
        canvas = self.scroll._parent_canvas
        scale, pad = self.scale, self.pad
        if self._scrollbar_shown:  # erst ausblenden, damit Rand/Chrome ohne Scrollbar gemessen wird
            self._scrollbar_shown = False
            self.scroll._scrollbar.grid_remove()
            canvas.yview_moveto(0)
            self.update_idletasks()
        # Rand links (gemessen) + rechts (1 px Rahmen + 5er Innenabstand des Scrollbereichs);
        # nicht über die Canvasbreite, die bei sehr schmalem Fenster nicht schrumpft
        chrome_w = (canvas.winfo_rootx() - self.winfo_rootx()) + round(5 * scale) + 1
        chrome_h = self.winfo_height() - canvas.winfo_height()

        info = MONITORINFO()
        info.cbSize = ctypes.sizeof(info)
        monitor = user32.MonitorFromWindow(self.hwnd, 2)  # MONITOR_DEFAULTTONEAREST
        if not monitor or not user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
            return
        work = info.rcWork
        max_w, max_h = work.right - work.left - chrome_w, work.bottom - work.top - chrome_h

        # Kacheln in voller Breite messen (wie bei einem breiten Fenster)
        full = max(40, int(TILE_MAX_WIDTH * scale - 22 * scale - 4))
        if full != self.max_text_w:
            self.max_text_w = full
            for clip in self.clips:
                clip.tile.update_text()
        sizes = [c.tile.size for c in self._shown]

        if not sizes:
            content_w, content_h = round(260 * scale), round(110 * scale)
        else:
            # Kandidaten: jede Breite, bei der sich ein Zeilenumbruch ändert
            widest = max(w for w, _ in sizes) + 2 * pad
            candidates = {math.ceil(widest)}
            for i in range(len(sizes)):
                total = pad
                for w, _ in sizes[i:]:
                    total += w + pad
                    if total > max_w:
                        break
                    candidates.add(math.ceil(total))
            area = sum(w * h for w, h in sizes)
            aspect = self.winfo_width() / max(1, self.winfo_height())
            best = None
            for cand in sorted(c for c in candidates if c <= max_w or c == math.ceil(widest)):
                _, used_w, height, _ = self._flow(sizes, cand)
                used_w = math.ceil(used_w)
                too_tall = height > max_h
                ratio = (used_w + chrome_w) / (min(height, max_h) + chrome_h)
                score = (used_w * height - area) + area * 0.35 * abs(math.log(ratio / aspect))
                key = (too_tall, height if too_tall else score)
                if best is None or key < best[0]:
                    best = (key, used_w, height)
            _, content_w, content_h = best

        w = content_w + chrome_w
        h = min(content_h, max_h) + chrome_h
        x = min(max(self.winfo_x(), work.left), work.right - w)
        y = min(max(self.winfo_y(), work.top), work.bottom - h)
        self.max_height = h
        self._rows = None
        self.wm_geometry(f"{w}x{h}+{x}+{y}")
        self._save_later()
        if recheck:  # nach dem Neu-Layout noch einmal nachmessen (Scrollbar/Umbruch können sich verschoben haben)
            self.after(150, lambda: self.fit_to_content(recheck=False))

    def _fit_height(self, rows, content_h):
        """Passt die Höhe an die Kacheln an – aber nur, wenn sich die Zeilenzahl ändert.
        Zieht der User das Fenster selbst größer/kleiner, bleibt das so, und seine Höhe ist ab dann die Obergrenze."""
        canvas = self.scroll._parent_canvas
        win_h, view_h = self.winfo_height(), canvas.winfo_height()
        if rows == self._rows or win_h <= 1 or view_h <= 1:
            return None
        first_time, self._rows = self._rows is None and self.max_height is None, rows
        if first_time:
            self.max_height = win_h  # Start: bisherige Fenstergröße gilt als Obergrenze
        scale = ctk.ScalingTracker.get_window_scaling(self)
        chrome = win_h - view_h
        want = max(int(MIN_H * scale), min(self.max_height or win_h, chrome + content_h))
        if want != win_h:
            self.wm_geometry(f"{self.winfo_width()}x{want}")
        return want - chrome

    def _animate(self):
        moving = False
        for clip in self._shown:
            tile = clip.tile
            if tile.dragging or tile.pos == tile.target:
                continue
            (x, y), (tx, ty) = tile.pos, tile.target
            if abs(tx - x) < 0.6 and abs(ty - y) < 0.6:
                tile.pos = tile.target
            else:
                tile.pos = (x + (tx - x) * 0.3, y + (ty - y) * 0.3)
                moving = True
            tile.move_to(*tile.pos)
        self._anim_job = self.after(15, self._animate) if moving else None

    # --- Drag & Drop --------------------------------------------------------

    def drag_start(self, event, clip):
        tile = clip.tile
        self.drag = {"clip": clip, "x": event.x_root, "y": event.y_root, "active": False,
                     "dx": event.x_root - tile.winfo_rootx(), "dy": event.y_root - tile.winfo_rooty()}

    def drag_motion(self, event):
        d = self.drag
        if not d or self.search_query:  # während der Suche kein Umsortieren
            return
        clip, tile = d["clip"], d["clip"].tile
        if not d["active"]:
            if abs(event.x_root - d["x"]) + abs(event.y_root - d["y"]) < 8:
                return
            d["active"] = True
            tile.dragging = True
            tile.lift()
            tile.refresh()

        # Kachel hängt an der Maus …
        x = event.x_root - self.scroll.winfo_rootx() - d["dx"]
        y = event.y_root - self.scroll.winfo_rooty() - d["dy"]
        tile.pos = (x, y)
        tile.move_to(x, y)

        # Aus dem Fenster gezogen -> beim Loslassen löschen (Vorschau: roter Rand)
        outside = not (self.winfo_rootx() <= event.x_root < self.winfo_rootx() + self.winfo_width()
                       and self.winfo_rooty() <= event.y_root < self.winfo_rooty() + self.winfo_height())
        outside = outside and not clip.action  # Aktions-Kacheln lassen sich nicht wegwischen
        if outside != tile.removing:
            tile.removing = outside
            tile.refresh()
        if outside:
            return

        # … und die anderen machen ihr live Platz (Kachel unter dem Mauszeiger tauscht)
        px = event.x_root - self.scroll.winfo_rootx()
        py = event.y_root - self.scroll.winfo_rooty()
        for other in self.clips:
            if other is clip:
                continue
            (ox, oy), (ow, oh) = other.tile.target, other.tile.size
            if ox <= px < ox + ow and oy <= py < oy + oh:
                if d.get("last") is not other:  # nicht hin- und herspringen
                    index = self.clips.index(other)
                    self.clips.remove(clip)
                    self.clips.insert(index, clip)
                    d["last"] = other
                    self._layout()
                break
        else:
            d["last"] = None

        canvas = self.scroll._parent_canvas
        top, height = canvas.winfo_rooty(), canvas.winfo_height()
        if event.y_root < top + 30:
            canvas.yview_scroll(-1, "units")
        elif event.y_root > top + height - 30:
            canvas.yview_scroll(1, "units")

    def drag_end(self, _event):
        d, self.drag = self.drag, None
        if not d:
            return
        clip = d["clip"]
        if not d["active"]:
            self.paste(clip)
            return
        clip.tile.dragging = False
        if clip.tile.removing:
            self._swipe_out(clip, d)
            return
        clip.tile.refresh()
        self._layout()  # gleitet in seinen Platz
        self._save()

    def _swipe_out(self, clip, d, step=0):
        """Weggewischte Kachel gleitet in Zugrichtung weiter und verschwindet dann."""
        tile = clip.tile
        if step == 0:
            dx, dy = tile.pos[0] - tile.target[0], tile.pos[1] - tile.target[1]
            length = max(1.0, (dx * dx + dy * dy) ** 0.5)
            d["dir"] = (dx / length, dy / length)
        if step < 8:
            x, y = tile.pos
            tile.pos = (x + d["dir"][0] * 40, y + d["dir"][1] * 40)
            tile.move_to(*tile.pos)
            self.after(16, lambda: self._swipe_out(clip, d, step + 1))
        else:
            self.delete(clip)

    # --- Suche ----------------------------------------------------------------

    def _suggestion(self, symbol):
        clip = self._suggestions.get(symbol)
        if clip is None:
            clip = self._suggestions[symbol] = Clip(symbol, suggestion=True)
            clip.tile = Tile(self.scroll, self, clip)
        return clip

    def _symbol_clip(self, symbol):
        """Vorhandene Kachel mit diesem Text oder ein Vorschlag."""
        return next((c for c in self.clips if c.text == symbol and not c.action), None) or self._suggestion(symbol)

    def _shown_clips(self):
        q = self.search_query
        self.similar_label.pack_forget()
        if not q:
            return list(self.clips)
        if q.startswith("="):  # Mini-Rechner
            result = calculate(self.search_entry.get().strip()[1:])
            return [self._suggestion(result)] if result else []
        m = re.fullmatch(r"(?:unterstrichen|unterstrich|u)\s*(\d+)|(\d+)\s*(?:unterstrichen|_)", q)
        if m:  # unterstrichene Zahl, z. B. „u4“ oder „4_“ -> 4̲ (= {1, …, 4})
            digits = m.group(1) or m.group(2)
            return [self._suggestion("".join(c + "\u0332" for c in digits))]
        if q.startswith("/"):  # Kürzel
            symbols = []
            for key, symbol in SHORTCUTS.items():
                if key.lower().startswith(q) and symbol not in symbols:
                    symbols.append(symbol)
            return [self._symbol_clip(sym) for sym in symbols[:40]]
        shown = [c for c in self.clips if matches(c.text, q)]
        have = {c.text for c in self.clips}
        for symbol in SYMBOL_NAMES:  # passende Symbole, die noch keine Kachel haben
            if len(shown) >= 60:
                break
            if symbol not in have and name_match(symbol_names(symbol), q):
                shown.append(self._suggestion(symbol))
        if not shown and len(q) >= 3:
            shown = self._similar_clips(q, have)
            if shown:
                self.similar_label.pack(side="right", padx=(0, 2), after=self.search_close)
        return shown

    def _similar_clips(self, q, have):
        """Nur wenn es null Treffer gibt: die nächstliegenden Kacheln und Symbole (Tippfehler)."""
        scored = []
        for clip in self.clips:
            text = _norm(clip.text)
            if len(clip.text.strip()) <= 10:
                text += " " + symbol_names(clip.text.strip())
            scored.append((similarity(text, q), clip))
        for symbol in SYMBOL_NAMES:
            if symbol not in have:
                scored.append((similarity(symbol_names(symbol), q), symbol))
        scored = sorted((item for item in scored if item[0] >= 0.75), key=lambda item: -item[0])[:12]
        return [item if isinstance(item, Clip) else self._suggestion(item) for _, item in scored]

    def toggle_search(self):
        if self.search_frame.place_info():
            self.close_search()
        else:
            self.open_search()

    def open_search(self):
        self.close_caps(False)
        # Fenstergröße bleibt während der Suche exakt wie vorher (siehe _layout)
        self._search_opened = time.monotonic()
        tk.Frame.place(self.search_frame, x=0, y=0, relwidth=1, relheight=1)  # überdeckt die Titelleiste
        self.search_frame.lift()
        # Zum Tippen braucht mafs ausnahmsweise den Tastaturfokus
        self._focusable = True
        self._apply_win_styles()
        if self.hwnd:
            force_foreground(self.hwnd)
        self.after(30, self.search_entry.focus_force)

    def close_search(self):
        self.search_entry.delete(0, "end")
        self.search_frame.place_forget()
        self.search_query = ""
        self._select(None)
        self._focusable = False
        self._apply_win_styles()
        self._return_focus()
        self._layout()

    def search_hotkey(self):
        """Bild ab: mafs zur Maus holen und direkt die Suche öffnen; nochmal = schließen und zurück.
        Ist gerade Koordinatensystem/Venn/Relation offen, geht es zurück zu den Kacheln (nach oben gescrollt)."""
        if self.active_view:
            self.close_view()
            self.scroll._parent_canvas.yview_moveto(0)
            if not self._jump_origin:
                self.jump_to_mouse()
            self.open_search()
            return
        if self.search_frame.place_info():
            self.close_search()
            self.jump_back()
            return
        if not self._jump_origin:
            self.jump_to_mouse()
        self.open_search()

    def _delete_word(self, _event=None):
        """Strg+Rücktaste: ganzes Wort vor dem Cursor löschen."""
        entry = self.search_entry
        pos = entry.index("insert")
        text = entry.get()[:pos]
        start = len(text.rstrip())
        while start > 0 and not text[start - 1].isspace():
            start -= 1
        entry.delete(start, pos)
        self._search_changed()
        return "break"

    def _search_changed(self, _event=None):
        text = "".join(ch for ch in self.search_entry.get() if ch.isprintable())
        query = _norm(text.strip())
        if query != self.search_query:
            self.search_query = query
            self.scroll._parent_canvas.yview_moveto(0)
            self._layout()
            self._select(self._shown[0] if query and self._shown else None)

    def _search_enter(self, _event=None):
        if self._shown:
            self.paste(self._selected if self._selected in self._shown else self._shown[0])

    def tooltip_for(self, clip, source=None):
        """Nach 1 s Hover bzw. Pfeiltasten-Auswahl den Namen eines noch nicht eingefügten Symbols zeigen."""
        if clip is not None and clip is self._tooltip_clip:
            return
        self._tooltip_source = source
        if self._tooltip_job:
            self.after_cancel(self._tooltip_job)
            self._tooltip_job = None
        self.tooltip.place_forget()
        self._tooltip_clip = clip
        if clip is not None:
            self._tooltip_job = self.after(1000, lambda: self._show_tooltip(clip))

    def _show_tooltip(self, clip):
        self._tooltip_job = None
        tile = clip.tile
        if clip is not self._tooltip_clip or not tile.winfo_ismapped():
            return
        shortcut = SHORTCUT_OF.get(clip.text.strip())
        self.tooltip.configure(text=f"{clip.text.strip()}  {symbol_label(clip.text)}" + (f"  ·  {shortcut}" if shortcut else ""))
        self.update_idletasks()
        x = tile.winfo_rootx() - self.winfo_rootx()
        y = tile.winfo_rooty() - self.winfo_rooty() + tile.winfo_height() + 3
        x = max(2, min(x, self.winfo_width() - self.tooltip.winfo_reqwidth() - 2))
        if y + self.tooltip.winfo_reqheight() > self.winfo_height() - 2:  # unten kein Platz -> über der Kachel
            y = tile.winfo_rooty() - self.winfo_rooty() - self.tooltip.winfo_reqheight() - 3
        self.tooltip.place(x=x, y=y)
        self.tooltip.lift()

    def _select(self, clip):
        if self._selected is not None and self._selected.tile.winfo_exists():
            self._selected.tile.selected = False
            self._selected.tile.refresh()
        self._selected = clip
        if clip is None:
            self.tooltip_for(None, source="select")
            return
        clip.tile.selected = True
        clip.tile.refresh()
        self.tooltip_for(clip if symbol_label(clip.text) else None, source="select")
        # ausgewählte Kachel in den sichtbaren Bereich scrollen
        canvas = self.scroll._parent_canvas
        if self.content_h:
            top = canvas.yview()[0] * self.content_h
            view = canvas.winfo_height()
            y, h = clip.tile.target[1], clip.tile.size[1]
            if y < top:
                canvas.yview_moveto((y - self.pad) / self.content_h)
            elif y + h > top + view:
                canvas.yview_moveto((y + h + self.pad - view) / self.content_h)

    def _move_selection(self, step):
        """Pfeiltasten in der Suche: links/rechts = vorige/nächste Kachel, hoch/runter = Zeile darüber/darunter."""
        shown = self._shown
        if not shown:
            return "break"
        current = self._selected if self._selected in shown else None
        if current is None:
            self._select(shown[0])
            return "break"
        index = shown.index(current)
        if step == "left":
            target = shown[max(0, index - 1)]
        elif step == "right":
            target = shown[min(len(shown) - 1, index + 1)]
        else:
            (cx, cy), (cw, _) = current.tile.target, current.tile.size
            center = cx + cw / 2
            rows = [c for c in shown if (c.tile.target[1] < cy if step == "up" else c.tile.target[1] > cy)]
            if not rows:
                return "break"
            row_y = max(c.tile.target[1] for c in rows) if step == "up" else min(c.tile.target[1] for c in rows)
            row = [c for c in rows if c.tile.target[1] == row_y]
            target = min(row, key=lambda c: abs(c.tile.target[0] + c.tile.size[0] / 2 - center))
        self._select(target)
        return "break"

    # --- Koordinatensystem ------------------------------------------------------

    def open_view(self, view):
        """Koordinatensystem / Venn / Relation über die Kacheln legen (Wechsel direkt zwischen den Ansichten)."""
        self._close_popover()
        if self.active_view is view:
            return
        if self.search_frame.place_info():
            self.close_search()
        if self.active_view:
            self.active_view.place_forget()
        else:
            self._view_geometry = (self.winfo_width(), self.winfo_height())
        scale = ctk.ScalingTracker.get_window_scaling(self)
        w = max(self.winfo_width(), int(COORDS_MIN_W * scale))
        h = max(self.winfo_height(), int(COORDS_MIN_H * scale))
        if (w, h) != (self.winfo_width(), self.winfo_height()):
            self.wm_geometry(f"{w}x{h}")
        self.active_view = view
        tk.Frame.place(view, x=0, y=0, relwidth=1, relheight=1)
        view.lift()
        self._focusable = True
        self._apply_win_styles()
        if self.hwnd:
            force_foreground(self.hwnd)
        self.after(30, view.entry.focus_force)
        view.schedule_redraw()

    def close_view(self):
        if not self.active_view:
            return
        self.active_view.place_forget()
        self.active_view = None
        self._focusable = False
        self._apply_win_styles()
        self._return_focus()
        if self._view_geometry:
            w, h = self._view_geometry
            self.wm_geometry(f"{w}x{h}")
            self._view_geometry = None
        self._save_later()

    def insert_image(self, img):
        """Bild über die Zwischenablage ins zuletzt aktive Programm einfügen."""
        try:
            previous = pyperclip.paste()
        except Exception:
            previous = None
        if not set_clipboard_image(img):
            return
        self.known_seq = user32.GetClipboardSequenceNumber()  # nicht in den Verlauf aufnehmen
        target = self.target_hwnd
        if target and user32.IsWindow(target):
            force_foreground(target)
        self.after(80, send_ctrl_v)

        def restore():
            if previous:
                pyperclip.copy(previous)
                self.known_seq = user32.GetClipboardSequenceNumber()
        self.after(900, restore)

    # --- Menüs --------------------------------------------------------------

    def _menu(self):
        return tk.Menu(self, tearoff=0, bg="#202020", fg=TEXT, activebackground="#3A3A3A",
                       activeforeground="#FFFFFF", disabledforeground=MUTED, bd=0, relief="flat",
                       font=("Segoe UI", 10))

    def _popup(self, menu, x, y):
        # Menüs brauchen kurz den Fokus, sonst schließen sie nicht bei Klick daneben
        if self.hwnd:
            user32.SetForegroundWindow(self.hwnd)
        try:
            menu.tk_popup(x, y)
        finally:
            menu.grab_release()
        self.after(60, self._return_focus)

    def tile_menu(self, event, clip):
        if clip.action or clip.suggestion:
            return
        menu = self._menu()
        menu.add_command(label="Lösen" if clip.pinned else "Anheften", command=lambda: self.toggle_pin(clip))
        menu.add_command(label="Nur kopieren", command=lambda: (self._set_clipboard(clip.text), clip.tile.flash()))
        if self.caps_text and self.caps_text == clip.text:
            menu.add_command(label="Caps-Taste freigeben", command=lambda: (self.set_caps_text(""), clip.tile.flash()))
        else:
            menu.add_command(label="Auf Caps-Taste legen", command=lambda: (self.set_caps_text(clip.text), clip.tile.flash()))
        menu.add_separator()
        menu.add_command(label="Löschen", command=lambda: self.delete(clip))
        self._popup(menu, event.x_root, event.y_root)

    MENU_LABELS = ("Koordinatensystem", "Venn-Diagramm", "Relationsdiagramm", "Wahrheitstabelle", "Geometrie")

    def open_main_menu(self):
        """Dropdown immer vollständig und mit festen Namen – als eigenes Fenster unter dem •••-Knopf."""
        if self._pop_win.winfo_viewable():
            self._close_popover()
            return
        for btn, text in zip(self.view_btns, self.MENU_LABELS):
            btn.configure(text=text)
        for btn in self.view_btns:
            btn.configure(width=180, height=30)
        if self.settings_frame.winfo_ismapped():  # Einstellungen beim Öffnen zugeklappt
            self.settings_frame.pack_forget()
            self.settings_btn.configure(text="⚙  Einstellungen  ▸")
        self._place_popover()
        self._pop_win.deiconify()
        self._pop_win.lift()
        self._style_popup_window()

    def _place_popover(self):
        self.popover.update_idletasks()
        w, h = self.popover.winfo_reqwidth(), self.popover.winfo_reqheight()
        btn = self.menu_btn
        right = btn.winfo_rootx() + btn.winfo_width() if btn.winfo_ismapped() else self.winfo_rootx() + self.winfo_width()
        x, y = right - w, self.bar.winfo_rooty() + self.bar.winfo_height() + 2
        # im Bildschirm (Arbeitsbereich des Monitors) halten
        info = MONITORINFO()
        info.cbSize = ctypes.sizeof(MONITORINFO)
        mon = user32.MonitorFromPoint(wt.POINT(right, y), 2)
        if mon and user32.GetMonitorInfoW(mon, ctypes.byref(info)):
            area = info.rcWork
            x = min(max(x, area.left + 4), area.right - w - 4)
            if y + h > area.bottom - 4:  # unten kein Platz: über dem Knopf öffnen
                y = max(area.top + 4, btn.winfo_rooty() - h - 2)
        self._pop_win.geometry(f"{w}x{h}+{x}+{y}")

    def _style_popup_window(self):
        """Dropdown-Fenster: kein Fokus-Klau, kein Taskleisten-Eintrag, runde Ecken."""
        try:
            hwnd = user32.GetAncestor(self._pop_win.winfo_id(), GA_ROOT)
            ex = user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
            user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, ex | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(ctypes.c_int(2)), 4)
        except (OSError, AttributeError):
            pass

    def set_caps_text(self, text=None):
        """Text für die Feststelltaste festlegen (leer = normale Feststelltaste). Ohne Text: Leiste oben öffnen."""
        self._close_popover()
        if text is None:
            self.open_caps()
            return
        self.caps_text = text
        self._save_later()

    def open_caps(self):
        if self.search_frame.place_info():
            self.close_search()
        self.caps_entry.delete(0, "end")
        if self.caps_text:
            self.caps_entry.insert(0, self.caps_text)
        tk.Frame.place(self.caps_frame, x=0, y=0, relwidth=1, relheight=1)  # überdeckt die Titelleiste
        self.caps_frame.lift()
        self._focusable = True
        self._apply_win_styles()
        if self.hwnd:
            force_foreground(self.hwnd)
        self.after(30, lambda: (self.caps_entry.focus_force(), self.caps_entry.icursor("end")))

    def close_caps(self, save):
        if not self.caps_frame.place_info():
            return
        if save:
            self.caps_text = self.caps_entry.get()
            self._save_later()
        self.caps_frame.place_forget()
        self._focusable = False
        self._apply_win_styles()
        self._return_focus()
        return "break"

    def toggle_settings(self):
        """Einstellungen im Dropdown auf-/zuklappen."""
        if self.settings_frame.winfo_ismapped():
            self.settings_frame.pack_forget()
            self.settings_btn.configure(text="⚙  Einstellungen  ▸")
        else:
            for key, sw in self.setting_switches.items():
                sw.select() if getattr(self, key) else sw.deselect()
            caps = self.setting_switches["caps_enabled"]
            caps.configure(text=f"Caps-Taste ({self.caps_text})" if self.caps_text else "Caps-Taste (nichts belegt)")
            self.settings_frame.pack(fill="x", before=self.popover_pad, pady=(0, 4))
            self.settings_btn.configure(text="⚙  Einstellungen  ▾")
        self._place_popover()

    def toggle_setting(self, key):
        setattr(self, key, bool(self.setting_switches[key].get()))
        self._save_later()

    def _close_popover(self):
        self._pop_win.withdraw()
        self._disarm_clear()

    def _click_outside_popover(self, event):
        if not self._pop_win.winfo_viewable():
            return
        name = str(event.widget)
        if not any(name == str(w) or name.startswith(str(w) + ".") for w in (self.popover, self.menu_btn)):
            self._close_popover()

    def _clear_clicked(self):
        # Erster Klick fragt nach (rot), zweiter löscht – kein Dialogfenster nötig
        if self._clear_armed is None:
            self.clear_btn.configure(text="Wirklich löschen?", fg_color="#C42B1C", hover_color="#A82418",
                                     text_color="#FFFFFF")
            self._clear_armed = self.after(2500, self._disarm_clear)
            return
        self.clear()
        self._close_popover()

    def _disarm_clear(self):
        if self._clear_armed is not None:
            self.after_cancel(self._clear_armed)
            self._clear_armed = None
        self.clear_btn.configure(text=self._clear_label, fg_color="transparent", hover_color="#2E2E2E",
                                 text_color=TEXT)

    # --- Fenster ------------------------------------------------------------

    def _move_start(self, event):
        self._move_offset = (event.x_root - self.winfo_x(), event.y_root - self.winfo_y())

    def _move(self, event):
        self._jump_origin = None  # selbst verschoben -> neue Position gilt
        dx, dy = self._move_offset
        self.wm_geometry(f"+{event.x_root - dx}+{event.y_root - dy}")
        self._save_later()

    def _resize_start(self, event, edge):
        self._resize_origin = (edge, event.x_root, event.y_root,
                               self.winfo_x(), self.winfo_y(), self.winfo_width(), self.winfo_height())

    def _resize(self, event):
        edge, px, py, x, y, w, h = self._resize_origin
        scale = ctk.ScalingTracker.get_window_scaling(self)
        coords_open = self.active_view is not None  # in den Ansichten muss alles sichtbar bleiben
        min_w = int((COORDS_MIN_W if coords_open else MIN_W) * scale)
        min_h = int((COORDS_MIN_H if coords_open else MIN_H) * scale)
        dx, dy = event.x_root - px, event.y_root - py
        if "e" in edge:
            w = max(min_w, w + dx)
        if "s" in edge:
            h = max(min_h, h + dy)
        if "w" in edge:  # linke/obere Kante: Größe ändern und Position mitschieben
            new_w = max(min_w, w - dx)
            x, w = x + w - new_w, new_w
        if "n" in edge:
            new_h = max(min_h, h - dy)
            y, h = y + h - new_h, new_h
        self.max_height = h
        self.wm_geometry(f"{w}x{h}+{x}+{y}")
        self._save_later()

    def _return_focus(self):
        target = self.target_hwnd
        if self.hwnd and user32.GetForegroundWindow() == self.hwnd and target and user32.IsWindow(target):
            user32.SetForegroundWindow(target)

    def is_visible(self):
        return self.state() != "withdrawn"

    def show(self, via_hotkey=False):
        self.hide_after_paste = via_hotkey
        if not self.is_visible():
            self.deiconify()
            self.attributes("-topmost", True)
        self._apply_win_styles()
        self.after(50, self._return_focus)

    def hide(self):
        self.withdraw()
        self._save_later()

    def toggle(self, via_hotkey=False):
        if self.is_visible():
            self.hide()
        else:
            self.show(via_hotkey)

    def quit_app(self):
        self._save()
        try:
            self.tray.stop()
        except Exception:
            pass
        self.destroy()

    # --- Speichern ----------------------------------------------------------

    def _load(self):
        scale = ctk.ScalingTracker.get_window_scaling(self)
        w, h = int(560 * scale), int(460 * scale)
        geometry = f"{w}x{h}+{(self.winfo_screenwidth() - w) // 2}+{(self.winfo_screenheight() - h) // 2}"
        try:
            with open(DATA_FILE, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {}

        for entry in data.get("clips", []):
            if not isinstance(entry, dict):
                continue
            if entry.get("action") in ACTIONS:
                self.clips.append(self._new_clip("", action=entry["action"]))
                continue
            text = entry.get("text")
            if isinstance(text, str) and text.strip():
                clip = self._new_clip(text, bool(entry.get("pinned")))
                if isinstance(entry.get("html"), str):
                    clip.html = entry["html"]
                self.clips.append(clip)
        for action in ACTIONS:  # Aktions-Kacheln sind immer da
            if not any(c.action == action for c in self.clips):
                self.clips.insert(0, self._new_clip("", action=action))

        saved = re.fullmatch(r"(\d+)x(\d+)\+(-?\d+)\+(-?\d+)", str(data.get("geometry", "")))
        if saved:
            sw, sh, sx, sy = map(int, saved.groups())
            center = wt.POINT(sx + sw // 2, sy + 20)
            if sw >= MIN_W and sh >= MIN_H and user32.MonitorFromPoint(center, 0):  # 0 = nur wenn auf einem Monitor
                geometry = f"{sw}x{sh}+{sx}+{sy}"
        self.wm_geometry(geometry)
        for key, view in (("coords", self.coords), ("venn", self.venn), ("relation", self.relation),
                          ("logic", self.logic), ("geodraw", self.geometry_view)):
            if isinstance(data.get(key), dict):
                try:
                    view.load(data[key])
                except (TypeError, ValueError, KeyError):
                    pass
        if isinstance(data.get("max_height"), int):
            self.max_height = data["max_height"]
        self.caps_text = str(data.get("caps", ""))
        settings = data.get("settings", {}) if isinstance(data.get("settings"), dict) else {}
        self.auto_fractions = bool(settings.get("fractions", True))
        self.auto_mult = bool(settings.get("mult", True))
        self.caps_enabled = bool(settings.get("caps", True))
        self.calibri_after_enter = True

    def _save_later(self):
        if self._save_job:
            self.after_cancel(self._save_job)
        self._save_job = self.after(500, self._save)

    def _save(self):
        self._save_job = None
        data = {
            "geometry": (f"{self.winfo_width()}x{self.winfo_height()}+{self._jump_origin[0]}+{self._jump_origin[1]}"
                         if self._jump_origin else self.wm_geometry()),
            "max_height": self.max_height,
            "caps": self.caps_text,
            "settings": {"fractions": self.auto_fractions, "mult": self.auto_mult, "caps": self.caps_enabled},
            "coords": self.coords.dump(),
            "venn": self.venn.dump(),
            "relation": self.relation.dump(),
            "logic": self.logic.dump(),
            "geodraw": self.geometry_view.dump(),
            "clips": [{"action": c.action} if c.action else
                      dict({"text": c.text, "pinned": c.pinned}, **({"html": c.html} if c.html else {}))
                      for c in self.clips],
        }
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            tmp = DATA_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, DATA_FILE)
        except OSError:
            pass


def main():
    mutex = kernel32.CreateMutexW(None, False, "Local\\mafs.SingleInstance")
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS: läuft schon -> dort das Fenster zeigen
        event = kernel32.CreateEventW(None, False, False, SHOW_EVENT_NAME)
        if event:
            kernel32.SetEvent(event)
        return
    ctk.set_appearance_mode("Dark")
    ctk.set_default_color_theme("blue")
    app = Mafs(start_hidden="--tray" in sys.argv)
    app.mainloop()
    del mutex


if __name__ == "__main__":
    main()
