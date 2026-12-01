"""cliplock desktop launcher: update check, then the app in its own window. Closing the window quits everything."""
import os
import socket
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

BASE = Path(__file__).resolve().parent
os.chdir(BASE)
sys.path.insert(0, str(BASE))

# pythonw has no console, so everything goes to a log file
_log = open(BASE / "cliplock.log", "a", encoding="utf-8", buffering=1)
sys.stdout = sys.stderr = _log
PORT = int(os.environ.get("CLIPLOCK_PORT", 8770))


def log(msg):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}")


class Splash:
    """Small status window shown only while updating or installing."""
    def __init__(self):
        self.root = None

    def show(self, text):
        try:
            import tkinter as tk
            if self.root is None:
                self.root = tk.Tk()
                self.root.title("cliplock")
                self.root.configure(bg="#16181b")
                self.root.resizable(False, False)
                self.root.attributes("-topmost", True)
                w, h = 360, 110
                x = (self.root.winfo_screenwidth() - w) // 2
                y = (self.root.winfo_screenheight() - h) // 2
                self.root.geometry(f"{w}x{h}+{x}+{y}")
                tk.Label(self.root, text="cliplock", fg="#e0b458", bg="#16181b", font=("Segoe UI", 16, "bold")).pack(pady=(16, 4))
                self.label = tk.Label(self.root, text="", fg="#e9e7e2", bg="#16181b", font=("Segoe UI", 10))
                self.label.pack()
            self.label.config(text=text)
            self.root.update()
        except Exception:
            pass

    def close(self):
        if self.root is not None:
            try:
                self.root.destroy()
            except Exception:
                pass
            self.root = None


def ensure_shortcuts():
    """Desktop + Start menu shortcuts that launch this file with pythonw (no console). Made once."""
    marker = BASE / ".shortcuts"
    if marker.exists() or not sys.platform.startswith("win"):
        return
    pyw = Path(sys.executable).with_name("pythonw.exe")
    pyw = pyw if pyw.exists() else Path(sys.executable)
    ps = (
        "$w=New-Object -ComObject WScript.Shell;"
        "foreach($d in @([Environment]::GetFolderPath('Desktop'),[Environment]::GetFolderPath('Programs'))){"
        "$s=$w.CreateShortcut((Join-Path $d 'cliplock.lnk'));"
        f"$s.TargetPath='{pyw}';$s.Arguments='\"{BASE / 'cliplock.pyw'}\"';"
        f"$s.WorkingDirectory='{BASE}';$s.IconLocation='{BASE / 'cliplock.ico'}';$s.Description='cliplock';$s.Save()}}"
    )
    r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
                       capture_output=True, text=True, creationflags=0x08000000)
    if r.returncode == 0:
        marker.write_text("ok")
        log("created desktop and start menu shortcuts")
    else:
        log(f"shortcut creation failed: {r.stderr.strip()}")


def missing_requirements():
    import importlib.util
    return [m for m in ("flask", "webview", "faster_whisper") if importlib.util.find_spec(m) is None]


def port_open():
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", PORT)) == 0


def main():
    import updater
    splash = Splash()
    lv, rv = updater.check(log)
    log(f"starting cliplock v{lv} (latest {rv})")
    if updater.is_newer(rv, lv):
        splash.show(f"Updating to v{rv}...")
        try:
            updater.apply_update(log)
        except Exception:
            log("update failed, starting the current version\n" + traceback.format_exc())
    if missing_requirements():
        splash.show("Installing components (first run only)...")
        updater.pip_install(log)
    splash.close()
    ensure_shortcuts()

    import app   # imported after updating so new code is what runs
    app.stop_old_instance(PORT)
    threading.Thread(target=app.worker, daemon=True).start()
    threading.Thread(target=lambda: app.app.run(host="127.0.0.1", port=PORT, debug=False, threaded=True),
                     daemon=True).start()
    for _ in range(100):
        if port_open():
            break
        time.sleep(0.1)

    import webview

    class Api:
        """Called from the page. The page reports unsaved changes as they happen, so closing never has to ask it."""
        def __init__(self):
            self._dirty = False
            self._force = False
            self._win = None

        def set_dirty(self, value):
            self._dirty = bool(value)

        def force_close(self):
            self._force = True
            threading.Thread(target=self._win.destroy, daemon=True).start()

    api = Api()
    win = webview.create_window(f"cliplock v{updater.local_version()}", f"http://127.0.0.1:{PORT}/", js_api=api,
                                width=1520, height=960, min_size=(1000, 680), background_color="#0e0f11")
    api._win = win

    def on_closing():
        # runs on the window's own thread: never call back into the page from here or it locks up
        if api._force or not api._dirty:
            return True
        threading.Thread(target=lambda: win.evaluate_js("askClose()"), daemon=True).start()
        return False

    win.events.closing += on_closing
    webview.start()
    log("window closed, exiting")
    os._exit(0)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log("crashed\n" + traceback.format_exc())
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, "cliplock hit an error. Details are in cliplock.log in the cliplock folder.",
                                             "cliplock", 0x10)
        except Exception:
            pass
        os._exit(1)
