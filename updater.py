"""Self-update from GitHub: compares VERSION with the repo and swaps in new code. User data is never touched."""
import io
import json
import os
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

REPO = "SageHargrove/cliplock"
BRANCH = "main"
BASE = Path(__file__).resolve().parent
# never overwritten or deleted by an update
USER_DATA = {"shorts_config.json", "shorts_work", "shorts_out", "clips", "cliplock.log", ".shortcuts"}
NO_WINDOW = 0x08000000 if sys.platform.startswith("win") else 0


def _get(url, timeout=6, accept=None):
    req = urllib.request.Request(url, headers={"User-Agent": "cliplock-updater", **({"Accept": accept} if accept else {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def parse(v):
    """'1.2.3' -> (1, 2, 3); anything unreadable sorts lowest."""
    try:
        return tuple(int(x) for x in str(v).strip().lstrip("v").split("."))
    except Exception:
        return (0,)


def local_version():
    try:
        return (BASE / "VERSION").read_text().strip()
    except Exception:
        return "0"


def remote_version():
    raw = _get(f"https://api.github.com/repos/{REPO}/contents/VERSION?ref={BRANCH}", timeout=4,
               accept="application/vnd.github.raw")
    return raw.decode().strip()


def is_newer(remote, local):
    return remote is not None and parse(remote) > parse(local)


def console_python():
    """python.exe next to pythonw.exe, so pip runs without needing a visible window."""
    exe = Path(sys.executable)
    cand = exe.with_name("python.exe")
    return str(cand if cand.exists() else exe)


def pip_install(log=print):
    log("installing requirements")
    subprocess.run([console_python(), "-m", "pip", "install", "-q", "-r", str(BASE / "requirements.txt")],
                   check=False, creationflags=NO_WINDOW)


def apply_update(log=print):
    data = _get(f"https://codeload.github.com/{REPO}/zip/refs/heads/{BRANCH}", timeout=60)
    old_req = (BASE / "requirements.txt").read_bytes() if (BASE / "requirements.txt").exists() else b""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        root = z.namelist()[0].split("/")[0] + "/"
        for name in z.namelist():
            rel = name[len(root):]
            if not rel or name.endswith("/"):
                continue
            top = rel.split("/")[0]
            if top in USER_DATA or top.startswith(".git"):
                continue
            dst = BASE / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_suffix(dst.suffix + ".new")
            tmp.write_bytes(z.read(name))
            os.replace(tmp, dst)
    if (BASE / "requirements.txt").read_bytes() != old_req:
        pip_install(log)
    log(f"updated to v{local_version()}")


def check(log=print):
    """Returns (local, remote) versions; remote is None when offline or the repo can't be reached."""
    try:
        return local_version(), remote_version()
    except Exception as e:  # offline, rate-limited, repo not up yet: just run what we have
        log(f"update check skipped: {e}")
        return local_version(), None


if __name__ == "__main__":
    lv, rv = check()
    print(json.dumps({"local": lv, "remote": rv}))
    if is_newer(rv, lv):
        apply_update()
