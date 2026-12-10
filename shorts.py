"""cliplock core: turn clips into captioned 1080x1920 shorts.

Usually driven by the app (python app.py / cliplock.bat). CLI still works:
  python shorts.py prep [files/folders]   transcribe new clips
  python shorts.py render [name]          render prepped clips that changed
  python shorts.py frame <clip.mp4>       save a still with a grid + the items box
"""
import argparse
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

DEFAULTS = {
    "inbox": "",
    "clip_len": 10,                 # Clip this: grab this many seconds before the playhead
    "library": "",                  # where your videos live; empty = Videos/cliplock
    "recordings": "",               # where full stream recordings live (Pick game); empty = library/1 recordings
    "work_dir": "shorts_work",
    "output_dir": "",               # empty = library/3 ready to upload
    "upload_dir": "",               # dropped files land here; empty = library/1 recordings
    "ffmpeg": "ffmpeg",
    "ffprobe": "ffprobe",
    "layout": "crop",                 # crop (full screen) | stack (title + gameplay + items)
    "whisper_model": "large-v3-turbo",
    "whisper_device": "auto",
    "max_words": 3,
    "long_max_words": 10,
    "players": ["Me"],
    "game_tail": 60,
    "cam_dir": "",          # camera-only recordings (OBS Source Record); empty = library/1 recordings/cam
    "cam_width": 420,       # facecam width on the 1080x1920 short
    "cam_shape": "16:9",    # 16:9, 4:3 or 1:1 (the camera picture is cropped to this, centered)
    "cam_offset": 0.0,      # seconds to nudge every clip's cam (+ = later in the cam recording)      # seconds kept after a match ends (post-game stats)
    # captions
    "caption_upper": True,
    "caption_font": "Arial Black",
    "caption_size": 84,
    "speaker_colors": ["FFFFFF", "5CE1E6", "FF8FB1", "B9F27C", "FFB347", "C59BFF"],   # one per speaker; add more in Style
    "caption_highlight": "FFE600",
    "caption_outline": "000000",
    "caption_outline_w": 7,
    "caption_y": {"stack": 0.64, "crop": 0.72},
    # title
    "title_font": "Impact",
    "title_size": 150,
    "title_color": "D7261E",
    "title_outline": "FFFFFF",
    "title_y": 70,                  # stack: top of the title in the black bar
    "title_y_crop": 470,            # full screen: below the hero bar and rift/souls HUD
    "title_italic": True,
    "title_fade": 0,                # seconds the title stays before fading out; 0 = whole short
    "positions": {"crop": {}, "stack": {}},   # dragged spots per layout: title [x,y top], brand [cx,cy], caption_x, hp [x,y]
    # stack layout
    "stack_bg": "black",              # black | blur
    "game_panel_y": 400,
    "game_panel_h": 1150,
    "items_rect": [0.005, 0.86, 0.27, 0.135],
    "items_max_w": 1000,
    "items_max_h": 330,
    "items_gap": 20,
    "items_fit": "stretch",
    # stat-spikes HUD mod (gun / spirit / health): its own box, shown left of the items when they keep their shape.
    # Empty = no spikes. In the shop the row moves up by spikes_shop_dy.
    "spikes_rect": [],
    "spikes_since": 1796320000,     # clips recorded after this (unix time) have the spikes mod; per-clip override in the editor
    "spikes_shop_dy": -0.0278,           # stretch (fill the bottom) | fit (keep icon shape)
    # HP bar, overlaid on the left edge of the gameplay (keeps its shape)
    "hp_rect": [0.2083, 0.6157, 0.1042, 0.2639],
    "hp_height": 360,
    "hp_layouts": ["crop"],           # stack already shows most of the bar at the gameplay's left edge
    "hp_side": "right",
    # channel badge: optional logo image + handle text on every short
    "brand_enabled": True,
    "brand_text": "snairdl",
    "brand_logo": "brand_logo.png",
    "brand_size": 64,
    "brand_pos": {"crop": "bottom_right", "stack": "under_title"},
    "shop_detect": True,            # the shop moves the items panel up and covers the HP bar
    # in the shop the souls row moves up 32px and the item rows 40px (1080p), so each part is shifted on its own
    # In the shop the bottom-left panel doesn't move as one piece: each row moves its own amount (1080p, with the
    # stat-spikes HUD mod): spikes up 30 px, souls row up 50, item rows up 40. Bands: [top, bottom, shift] as screen-height
    # fractions in the normal view; anything in the items box below the bands uses shop_items_dy.
    "shop_bands": [[0.0, 0.8704, -0.0454]],   # souls row (the item rows below it use shop_items_dy)
    # clips from before the spikes mod: souls text moves 32 px, the level circle beside it 50 (4th value = right edge)
    "shop_bands_old": [[0.0, 0.8667, -0.0296], [0.8148, 0.8667, -0.0463, 0.0458]],
    # (None = a thin gap between rows where both neighbours are taken in the shop view; it repeats a clean row just above)
    "shop_items_dy": -0.0370,
}

VIDEO_EXT = {".mp4", ".mkv", ".mov", ".webm"}
MAX_CLIP_LEN = 91          # longer files in the clip folder are full recordings, not clips; folder scans skip them
_len_cache = {}
# keep ffmpeg/ffprobe from flashing console windows when the app runs without a console (pythonw)
NOWIN = {"creationflags": 0x08000000} if sys.platform.startswith("win") else {}
BASE = Path(__file__).resolve().parent
_MODEL = {}


# ---------- config ----------

def cfg_path(path=None):
    p = Path(path or "shorts_config.json")
    return p if p.is_absolute() else BASE / p


def load_cfg(path=None):
    cfg = json.loads(json.dumps(DEFAULTS))
    p = cfg_path(path)
    if p.exists():
        cfg.update(json.loads(p.read_text(encoding="utf-8")))
    sc = cfg.get("speaker_colors") or []
    if len(sc) < 6 and [x.upper() for x in sc] == DEFAULTS["speaker_colors"][:len(sc)]:
        cfg["speaker_colors"] = DEFAULTS["speaker_colors"]     # old 4-color default -> 6 (a team is 6 players)
    lib = Path(cfg.get("library") or Path.home() / "Videos" / "cliplock")
    cfg["library"] = str(lib)
    cfg["output_dir"] = cfg.get("output_dir") or str(lib / LIB["up"])
    cfg["upload_dir"] = cfg.get("upload_dir") or str(lib / LIB["rec"])
    cfg["recordings"] = cfg.get("recordings") or str(lib / LIB["rec"])
    for k in ("work_dir", "output_dir", "upload_dir"):
        d = Path(cfg[k])
        cfg[k] = str(d if d.is_absolute() else BASE / d)
        Path(cfg[k]).mkdir(parents=True, exist_ok=True)
    for d in (lib / LIB["games"], *(Path(cfg["output_dir"]) / x for x in UP_DIRS.values())):
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    return cfg


# your videos, kept apart by what they are
LIB = {"rec": "1 recordings", "games": "2 games", "up": "3 ready to upload"}
UP_DIRS = {"long": "youtube", "short": "shorts", "comp": "compilations"}


def games_dir(cfg):
    return Path(cfg["library"]) / LIB["games"]


def migrate_library(cfg, log=print):
    """Move videos from the old spots inside the app folder (clips/, clips/obs, clips/games, shorts_out) into the
    library, and point clips at their new files. Safe to run every start: a file that's still being recorded is
    locked and simply gets moved next time."""
    lib, moved = Path(cfg["library"]), {}
    rec, up = lib / LIB["rec"], Path(cfg["output_dir"])
    old_clips, old_out = BASE / "clips", BASE / "shorts_out"

    def mv(f, dest):
        if not f.is_file() or time.time() - f.stat().st_mtime < 20:
            return
        dest.mkdir(parents=True, exist_ok=True)
        to = dest / f.name
        if to.exists():
            return
        try:
            shutil.move(str(f), str(to))
            moved[os.path.normcase(str(f.resolve()))] = str(to)
        except OSError:
            pass   # in use (OBS still writing it): next start

    def up_dir(f):
        n = f.name
        if f.stem.endswith("_youtube"):
            return up / UP_DIRS["long"]
        return up / (UP_DIRS["comp"] if n.startswith("comp_") else UP_DIRS["short"])

    if old_clips.resolve() != rec.resolve():
        for sub in ("obs", ""):
            d = old_clips / sub if sub else old_clips
            if d.is_dir():
                for f in d.iterdir():
                    if f.suffix.lower() in VIDEO_EXT:
                        mv(f, rec)
        if (old_clips / "games").is_dir():
            for f in (old_clips / "games").iterdir():
                mv(f, games_dir(cfg))
        if (old_clips / "comps").is_dir():
            for f in (old_clips / "comps").iterdir():
                mv(f, Path(cfg["work_dir"]) / "_comp_src")
    if old_out.is_dir() and old_out.resolve() != up.resolve():
        for f in old_out.iterdir():
            mv(f, up_dir(f))
    # shorts rendered straight into the top of "ready to upload" by older versions
    for f in up.glob("*.*"):
        mv(f, up_dir(f))
    # clips point at their source by path: follow the move (or find a file that went missing by name)
    roots = [rec, games_dir(cfg), Path(cfg["upload_dir"]), Path(cfg["work_dir"]) / "_comp_src"]
    for mf in Path(cfg["work_dir"]).glob("*/clip.json"):
        try:
            meta = json.loads(mf.read_text(encoding="utf-8"))
            src = meta.get("source") or ""
            key = os.path.normcase(str(Path(src).resolve())) if src else ""
            new = moved.get(key)
            if not new and src and not Path(src).exists():
                new = next((str(r / Path(src).name) for r in roots if (r / Path(src).name).exists()), None)
            if new:
                meta["source"] = new
                mf.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        except (OSError, ValueError):
            continue
    q = Path(cfg["work_dir"]) / "_queue.json"
    if moved and q.exists():
        try:
            items = json.loads(q.read_text(encoding="utf-8"))
            for x in items:
                x["path"] = moved.get(os.path.normcase(str(Path(x["path"]).resolve())), x["path"])
            q.write_text(json.dumps(items), encoding="utf-8")
        except (OSError, ValueError):
            pass
    saved = json.loads(cfg_path().read_text(encoding="utf-8")) if cfg_path().exists() else {}
    r = saved.get("recordings") or ""
    if r and Path(r).resolve() in (old_clips.resolve(), (old_clips / "obs").resolve()):
        save_cfg({"recordings": ""})     # empty = the library's recordings folder
    for d in (old_clips / "obs", old_clips / "games", old_clips / "comps", old_clips, old_out):
        try:
            d.rmdir()   # only if empty
        except OSError:
            pass
    if moved:
        log(f"moved {len(moved)} file(s) into {lib}")
    return moved


def save_cfg(updates, path=None):
    p = cfg_path(path)
    cur = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    cur.update(updates)
    p.write_text(json.dumps(cur, indent=2), encoding="utf-8")


_probe_cache = {}


def probe(cfg, path):
    try:
        st = Path(path).stat()
        key = (str(path), st.st_mtime, st.st_size)
    except OSError:
        key = None
    if key and key in _probe_cache:
        return _probe_cache[key]
    r = subprocess.run([cfg["ffprobe"], "-v", "error", "-show_entries", "stream=codec_type,width,height:format=duration",
                        "-of", "json", str(path)], capture_output=True, text=True, check=True, **NOWIN)
    d = json.loads(r.stdout)
    v = next(s for s in d["streams"] if s.get("codec_type") == "video")
    has_audio = any(s.get("codec_type") == "audio" for s in d["streams"])
    out = int(v["width"]), int(v["height"]), float(d["format"]["duration"]), has_audio
    if key:
        _probe_cache[key] = out
    return out


def slug(p):
    return re.sub(r"[^A-Za-z0-9_-]+", "_", Path(p).stem)[:60]


# ---------- clip data ----------

def load_meta(wd):
    return json.loads((Path(wd) / "clip.json").read_text(encoding="utf-8"))


def save_meta(wd, meta):
    (Path(wd) / "clip.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")


def segments_of(meta, duration):
    """Contiguous list covering the whole source: [{s, e, keep, vol}]. Older clips used start/end."""
    segs = meta.get("segments")
    if segs:
        return segs
    s = float(meta.get("start") or 0)
    e = float(meta.get("end") or duration)
    out = []
    if s > 0.05:
        out.append({"s": 0.0, "e": s, "keep": False, "vol": 1.0})
    out.append({"s": s, "e": e, "keep": True, "vol": 1.0})
    if e < duration - 0.05:
        out.append({"s": e, "e": duration, "keep": False, "vol": 1.0})
    return out


def kept(segs):
    return [g for g in segs if g.get("keep", True) and g["e"] - g["s"] > 0.05]


def map_time(t, ks):
    """Source time -> output time, or None if t falls in a removed part."""
    off = 0.0
    for g in ks:
        if g["s"] <= t <= g["e"]:
            return off + t - g["s"]
        off += g["e"] - g["s"]
    return None


def remap_captions(caps, ks):
    out = []
    for c in caps:
        pieces = [(max(c["s"], g["s"]), min(c["e"], g["e"])) for g in ks if c["e"] > g["s"] and c["s"] < g["e"]]
        if not pieces:
            continue
        a, b = map_time(pieces[0][0], ks), map_time(pieces[-1][1], ks)
        if a is not None and b is not None and b > a:
            out.append({**c, "s": a, "e": b})
    return out


# ---------- fonts and looks ----------
LOOK_KEYS = ["caption_font", "caption_size", "caption_upper", "speaker_colors", "caption_highlight", "caption_outline",
             "caption_outline_w", "caption_y", "title_font", "title_size", "title_color", "title_outline", "title_italic",
             "title_fade", "brand_enabled", "brand_text", "brand_size", "brand_pos", "stack_bg", "items_fit", "positions"]
# per-tab saved presets live in cfg["saved"] = {"cap": {name: {...}}, "ttl": {...}, "brand": {...}}


def _font_info(path):
    """(family, line height in em) from a .ttf/.otf/.ttc (first face). libass sizes text so that
    usWinAscent + usWinDescent equals the font size, so the app's preview divides by that ratio to match renders."""
    import struct
    try:
        with open(path, "rb") as f:
            def rd(o, n):
                f.seek(o)
                return f.read(n)
            off = 0
            if rd(0, 4) == b"ttcf":
                off = struct.unpack(">I", rd(12, 4))[0]
            n = struct.unpack(">H", rd(off + 4, 2))[0]
            dirb = rd(off + 12, 16 * n)
            tables = {}
            for i in range(n):
                tag, _, toff, tlen = struct.unpack(">4sIII", dirb[16 * i:16 * i + 16])
                tables[tag] = (toff, tlen)
            fam = None
            if b"name" in tables:
                toff, tlen = tables[b"name"]
                data = rd(toff, min(tlen, 1 << 18))
                fmt, count, soff = struct.unpack(">HHH", data[:6])
                best = {}
                for j in range(count):
                    pid, eid, lid, nid, ln, so = struct.unpack(">6H", data[6 + 12 * j:18 + 12 * j])
                    if nid not in (1, 16):
                        continue
                    raw = data[soff + so:soff + so + ln]
                    if pid == 3 and lid in (0x409, 0):
                        best.setdefault(nid, raw.decode("utf-16-be", "ignore"))
                    elif pid == 1 and nid not in best:
                        best[nid] = raw.decode("latin-1", "ignore")
                fam = best.get(16) or best.get(1)
            k = None
            if b"head" in tables and b"OS/2" in tables:
                upem = struct.unpack(">H", rd(tables[b"head"][0] + 18, 2))[0]
                wa, wd = struct.unpack(">HH", rd(tables[b"OS/2"][0] + 74, 4))
                if upem and wa + wd:
                    k = round((wa + wd) / upem, 3)
            return fam, k
    except Exception:
        return None, None


def _font_family(path):
    return _font_info(path)[0]


_fonts = None


def installed_fonts():
    """{family: line-height ratio} for fonts installed on this machine."""
    global _fonts
    if _fonts is None:
        dirs = [Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts",
                Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/Windows/Fonts",
                Path("/usr/share/fonts"), Path.home() / ".fonts"]
        found = {}
        for d in dirs:
            if str(d) and d.is_dir():
                for f in d.rglob("*"):
                    if f.suffix.lower() in (".ttf", ".otf", ".ttc"):
                        n, k = _font_info(f)
                        if n and not n.startswith((".", "@")):
                            n = n.strip()
                            if n not in found or (found[n] is None and k):
                                found[n] = k
        _fonts = dict(sorted(found.items(), key=lambda x: x[0].lower()))
    return _fonts


# ---------- shop screens ----------
# The "ESC BACK" hint in the bottom-left only shows while the shop is open. Matching that small patch against a
# reference finds shop time ranges reliably (about 1.0 in the shop vs under 0.25 in normal gameplay).
SHOP_REGION = (0.005, 0.955, 0.065, 0.04)
SHOP_TPL = "ERERERARERERERAQEBAQEBAQEBAQEBAQERERERERERERERERERERERERERERERERERERERERERERERERERERERAQEBAQEBAQEBEREBAQEBAQEBAQEBAQEREREBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQDwwNDg0NDg4ODg4ODg4ODQ0ODg4ODxAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBksLigrLS0sLCwsLCwsLCwsLSwsLicSEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEA8PDxAQEBAQEBE9U1FQUVJUVFJSUlFRUVFSUlJSUVJRMQ8QERAPDA0NDAwPEBAODAwODxAPDQ0NDQ8PDQ0PEA0LDhAQEBAQEBERR1BOT1FSU1RSUVFQUE9PUlJRUE9OUDoQEQ8RKC8wMi8oFg4OHy8sFg4PFCo6OywUFCsvFBIrLRkQEBAQEBAQD0ZPTkszLDAvQEAvLzVLTzcqMEFRUVI5DxEPEUZbS0NSXT4QEUReXzgME0JdUEFRSCVWWyQ8XDwUEBAQEBEREA9GT09JFyE3N0ccGz4uQDUTOUErSVFTOQ4QDxFHW0U7TlkuCiVXQFZUEypbVyEJFTAnVVlOXkcRDxEREREQEBAPRlBQShkiO0JPOSokHzQhFU1SQ0pQUzkNDw8QR1xCMUBYOhVHW1FVXTMsX1UfCRcuJVRbVFZaMRARERAQEBAQEEZQT0gaGy0sOjIwNBkrPhcpLStNUVI5Dw8PEUZfSz1JXkcsXUAsMlpWI0VgSz5NTCRWXSMeVl0uEREQEBAQEBBHUE9NREA/PkhQQztCTlJGPUFPUVBQORAQDxItOjo7OjEWKTkYDA4sOh8UM0RCNBUVNTcWDSY8MREQEBAQEBAQSVFQUFFRUlNST1BSU1FQUVJTUVBQUjsPDxIPDAwLCwwMDg4NDxAQDQwODwwQDw4NDwwLEA8NDQ4PEBAQEBARETNKS0pNTUxMS0tMTU1LTExNTEtLTEopDg8QDw8QEBAQDw8QDw8QEBAQEBEQEBAQDw8QDxEQDxAPEBAQEBAQERAQGBoZGRgZGhkZGRkZGRgZGRgZGBcWDw8PERERERERERAQDw8PEBAQDxAQEA8PDw8QEBAREBAQEBAQEBAQEBAPDw4ODw8ODg8ODg4PDg4ODg4ODg4ODg8PEBAQEhEREREREREQEBAQDw8PDw8QEBAQEBAQEBAQEBAQEBAQEREREBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBEREREQEBAQEBARERERERAQEBAQEBAQEBAQEA=="


# With the stat-spikes HUD mod the shop hint just says "BACK", and the pause menu's "ESC RESUME" looks like the old
# "ESC BACK". The spikes row (gun / spirit / health) is a better tell: it jumps up 30 px while the shop is open.
SPIKE_REGION = (0.015625, 0.72685, 0.140625, 0.05185)   # x, y, w, h of the spikes row in normal view (1080p: 30,785,270x56)
SPIKE_SHOP_DY = -0.02778
SPIKE_TPL = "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KScmMF1ydF0tqOfV4erNQ0FfSFBrZnBwWDAaJFFqa29TKigpKikpKywsLCwsLS0uOWF3aTs0N83p56wYTNranKXkgDw5MSw6T2hVVGleMyosLS4tLi4tLigmgtTmuT13PGXl3c6qxLhvyeafs+bZUFRaUCwfMj1WbHJFLS8vMC8wMC4uLy8vKCgnKlBwdlo9zuRjZt/eSUywfoCFZW9dPysoN2V0c25GKioqKioqLCwtLS0tLCwsLk5xc1oxddbB37MZPtWZdl3VYE1iXUhObXVvbW9WLiosLS4uLi4uLSA3yeZ5cU+9S4Jtz794kzM+yuVSP93ZR1uLRF9Ng4OKcGw8LS4wMDAvLy8uMDAwKCgoJ0Vvd101xuhRKNbhTEmwnJ5lZF08KicsTXB1dGM3KSkqKywsLCwsLCwtLCsqLD1md2AtidGN3rscIYLX2dWrSUtwcnBvc3Vzcm9NLS0tLi4uLi4tLCQxgJNhJKfLcWmystCGdjIjxOlXK9fgSkmzhptSk4ijjF03LjAwMDAvLzAuMC8wKSgoJzVjd2AmvutbG9DlUi57o6GcSDIqKSxHanR1c1EtKysrLCwsLCwsKysqKyoqKi5LdFBa0sRb48YmGkaw1+TfbT9lcXJzdHV1c2A5LS4uLy4uLS0tLSsgVlfUs9PFh2RppOiEi0xh3OFZLNDYUz6qnppgop2hgkExLy4wLy8vLzAwMDAwKSgnKClDbWIjt+xnD8joZBhrfoKiNSUpL0dodHV0YzwsKywtLCwsKiopKSoqKioqKyo2XDdy4JCc4t6mV2c3Tp3PjEg4UlZfcHd4bEMtLS4uLSwtLSwtLCwhS2rRybvAjovBpbGOn3tit9ZxJMjiSzmkXJR1m4JxSDExLy8wMC8xMTAxMDAwKCgpKSgtT2IqqO2mUMvrbyiFMlSBLjA8UWp1dHNoQi0sLC0rLSsqKisqKSoqKioqLCssODKj2eXh4eXDctSUZq/EkkkfKC9McHl0US4sLS4tLS0tLSwsLCwqFB03S6m8kpqerOKTvtZim+TAjNDob1CFXWxqgHNZMTAwMDExMjIxMTAvLzExKikpKCkpMU0wa+Dp4ObERSo6KTA9SVlkbHJ0c2dHLSssLCwrKysqKioqKioqKikqKioqJjFfcmuT4eBkJYbk5Ny5TzArPFJqdnVZMystLy4uLSwsLCsrKywmN5S80N60SD/E2N6uxK8ze8bqoc6RQn5vZGt1eWM6Ly8wMTExMTIyMDAwMDAyKiopKSopKTE5J221z6c/Nl5aYGNoaWprbnFxY0QsKSssLCwsKyoqKyorKikpKSkpKyksKygqLjVYyLpELDBsq5JlLEFebHJzcFo1Ki0uMC8vLi0tKysrKiojXo3k4qBQVGtmon6NfE9QSz1ze0csVXZrdHh8ZTouLzExMDAxMDExMDAwMDEy"


def _gray_strips(cfg, src, regions, size, fps):
    import numpy as np
    out = []
    for x, y, w, h in regions:
        vf = f"fps={fps},crop=iw*{w}:ih*{h}:iw*{x}:ih*{y},scale={size[0]}:{size[1]},format=gray"
        r = subprocess.run([cfg["ffmpeg"], "-v", "error", "-i", str(src), "-vf", vf, "-f", "rawvideo", "-"],
                           capture_output=True, **NOWIN)
        a = np.frombuffer(r.stdout, np.uint8)
        n = a.size // (size[0] * size[1])
        out.append(a[:n * size[0] * size[1]].reshape(n, size[1], size[0]).astype(np.float32))
    n = min(len(o) for o in out) if out else 0
    return [o[:n] for o in out]


def _gray_strips_once(cfg, src, regions, size, fps):
    """Same as _gray_strips but decodes the bottom-left quarter once and cuts every region from it (much faster
    when there are several regions at a high frame rate)."""
    import numpy as np
    W, H = 640, 540            # the left third x bottom half of the screen, at about 1/3 scale
    vf = f"fps={fps},crop=iw/3:ih/2:0:ih/2,scale={W}:{H},format=gray"
    r = subprocess.run([cfg["ffmpeg"], "-v", "error", "-i", str(src), "-an", "-vf", vf, "-f", "rawvideo", "-"],
                       capture_output=True, **NOWIN)
    a = np.frombuffer(r.stdout, np.uint8)
    n = a.size // (W * H)
    a = a[:n * W * H].reshape(n, H, W)
    out = []
    for x, y, w, h in regions:       # fractions of the full screen
        x0, y0 = int(x * 3 * W), int((y - 0.5) * 2 * H)
        x1, y1 = int((x + w) * 3 * W), int((y + h - 0.5) * 2 * H)
        crop = a[:, max(0, y0):y1, max(0, x0):x1].astype(np.float32)
        ys = np.linspace(0, crop.shape[1] - 1, size[1]).astype(int)
        xs = np.linspace(0, crop.shape[2] - 1, size[0]).astype(int)
        out.append(crop[:, ys][:, :, xs])
    return out


def _ncc(frames, tpl):
    import numpy as np
    t = tpl - tpl.mean()
    f = frames - frames.mean(axis=(1, 2), keepdims=True)
    return (f * t).sum(axis=(1, 2)) / (np.sqrt((f * f).sum(axis=(1, 2)) * (t * t).sum()) + 1e-6)


def detect_shop(cfg, src, fps=None):
    """Shop-open time ranges. With the spikes mod: the spikes row jumps up 30 px AND the item rows up 40 px (both
    must match, flashes and transitions only fool one). Without it: the "ESC BACK" hint bottom-left."""
    try:
        import base64
        import numpy as np
    except ImportError:
        return []
    if fps is None:
        try:
            fps = 30 if probe(cfg, src)[2] < 150 else 4   # frame-accurate on clips: the shop can flicker open/closed
        except Exception:
            fps = 4
    if recorded_at(src) >= cfg.get("spikes_since", 1796320000):
        x, y, w, h = SPIKE_REGION
        ir = (0.0073, 0.8704, 0.199, 0.115)
        idy = cfg.get("shop_items_dy", -0.037)
        a, b, ia, ib = _gray_strips_once(cfg, src, [(x, y, w, h), (x, y + SPIKE_SHOP_DY, w, h), ir,
                                                    (ir[0], ir[1] + idy, ir[2], ir[3])], (135, 28), fps)
        if not len(a):
            return []
        # templates from this clip itself (the spikes' numbers and glow change with your build)
        T, U = np.median(a, 0), np.median(ia, 0)
        if np.median(_ncc(a, T)) < 0.6:
            T = np.frombuffer(base64.b64decode(SPIKE_TPL), np.uint8).reshape(28, 135).astype(np.float32)
        sa, sb, ua, ub = _ncc(a, T), _ncc(b, T), _ncc(ia, U), _ncc(ib, U)
        hit = (sb > 0.5) & (sb - sa > 0.3) & (ub > 0.9) & (ub - ua > 0.2)
        min_run = 1
    else:
        fps = 4
        (frames,) = _gray_strips(cfg, src, [SHOP_REGION], (64, 16), fps)
        if not len(frames):
            return []
        t = np.frombuffer(base64.b64decode(SHOP_TPL), np.uint8).reshape(16, 64).astype(np.float32)
        hit = _ncc(frames, t) > 0.75
        min_run = 2
    runs, i = [], 0
    while i < len(hit):
        if hit[i]:
            j = i
            while j + 1 < len(hit) and hit[j + 1]:
                j += 1
            if j - i + 1 >= min_run:
                pad = 0.5 / fps if fps >= 20 else 0.15
                runs.append([i / fps - pad, (j + 1) / fps + (pad if fps >= 20 else 0.1)])
            i = j + 1
        else:
            i += 1
    merged = []
    for a_, b_ in runs:
        if merged and a_ - merged[-1][1] < (0.01 if fps >= 20 else 0.3):
            merged[-1][1] = b_
        else:
            merged.append([a_, b_])
    return [[round(max(0.0, a_), 2), round(b_, 2)] for a_, b_ in merged]


def read_shop(wd):
    p = Path(wd) / "shop2.json"
    return json.loads(p.read_text()) if p.exists() else None


def recorded_at(src):
    """When a clip was recorded: Statlocker names end in a ms timestamp, otherwise the file's modified time."""
    m = re.search(r"-(1\d{12})$", Path(src).stem)
    if m:
        return int(m.group(1)) / 1000
    try:
        return Path(src).stat().st_mtime
    except OSError:
        return 0


# ---------- facecam: a camera-only recording running alongside, matched to each clip by time ----------
CAM_SHAPES = {"16:9": 16 / 9, "4:3": 4 / 3, "1:1": 1.0}
_cam_cache = {}


def cam_dir(cfg):
    return Path(cfg.get("cam_dir") or Path(cfg["library"]) / LIB["rec"] / "cam")


def cam_files(cfg):
    """Camera recordings with the wall-clock time they cover. Start comes from the OBS-style name
    (2026-12-06 12-00-00), else the file's creation time; a file still being recorded runs until its modified time."""
    d, out = cam_dir(cfg), []
    if not d.is_dir():
        return out
    for f in d.iterdir():
        if f.suffix.lower() not in VIDEO_EXT:
            continue
        try:
            st = f.stat()
        except OSError:
            continue
        key = (str(f), st.st_mtime, st.st_size)
        if key in _cam_cache:
            out.append(_cam_cache[key])
            continue
        m = re.search(r"(\d{4})-(\d{2})-(\d{2})[ _T](\d{2})[-_.](\d{2})[-_.](\d{2})", f.stem)
        start = (time.mktime(time.strptime("-".join(m.groups()), "%Y-%m-%d-%H-%M-%S")) if m
                 else getattr(st, "st_birthtime", st.st_ctime))
        w = h = dur = None
        try:
            w, h, dur, _ = probe(cfg, f)
        except Exception:
            pass
        rec = {"path": str(f), "start": start, "end": start + dur if dur else st.st_mtime, "w": w, "h": h}
        if dur:
            _cam_cache[key] = rec
        out.append(rec)
    return out


def find_cam(cfg, meta):
    """The cam recording covering this clip, and where in it the clip starts. Statlocker names a clip by the moment it
    was saved, which is the clip's end, so the clip starts that minus its length."""
    if meta.get("kind") == "long":
        return None
    src = Path(meta["source"])
    try:
        w, h, dur, _ = probe(cfg, src)
    except Exception:
        return None
    rect = cfg.get("cam_rect")
    if rect:
        x, y, rw, rh = [int(v * size) // 2 * 2 for v, size in zip(rect, (w,h,w,h))]
        if min(rw, rh) >= 2 and x >= 0 and y >= 0 and x + rw <= w and y + rh <= h:
            return {"path": str(src), "off": 0, "w": w, "h": h, "region": [x,y,rw,rh]}
    if meta.get("kind") == "comp":
        return None
    t0 = recorded_at(src) - dur + float(cfg.get("cam_offset") or 0) + float(meta.get("cam_offset") or 0)
    for c in cam_files(cfg):
        if c["w"] and c["start"] <= t0 and c["end"] >= t0 + 1:
            return {**c, "off": round(t0 - c["start"], 3)}
    return None


def cam_geometry(cfg, layout, w, h, cw, ch, region=None):
    """Where the facecam sits on the short, and the part of the camera picture it shows."""
    x0, y0, cw, ch = region or (0, 0, cw, ch)
    if layout == "stack" and cfg.get("cam_fit") == "below":
        stack = stack_geometry(cfg, w, h)
        y = stack["gy"] + stack["gh"]
        space = 1920 - y
        scale = min(1080 / cw, space / ch)
        ow, oh = max(2, int(cw * scale) // 2 * 2), max(2, int(ch * scale) // 2 * 2)
        return {"x": (1080-ow)//2, "y": y+(space-oh)//2, "w": ow, "h": oh,
                "src": [x0, y0, cw, ch], "panel_y": y}
    ar = cw / ch if region else CAM_SHAPES.get(cfg.get("cam_shape"), 16 / 9)
    ow = int(cfg.get("cam_width", 420)) // 2 * 2
    oh = int(ow / ar) // 2 * 2
    if cw / ch > ar:
        sh, sw = ch // 2 * 2, int(ch * ar) // 2 * 2
    else:
        sw, sh = cw // 2 * 2, int(cw / ar) // 2 * 2
    src = [x0 + (cw - sw) // 2, y0 + (ch - sh) // 2, sw, sh]
    if layout == "stack":
        x, y = 1080 - ow - 24, stack_geometry(cfg, w, h)["gy"] + 24
    else:
        x, y = 24, 880      # left side, level with the HP bar on the right: clear of the HUD, title and captions
    drag = placed(cfg, layout).get("cam")
    if drag:
        x, y = int(drag[0]), int(drag[1])
    return {"x": x, "y": y, "w": ow, "h": oh, "src": src}


def has_spikes_hud(cfg, wd, src):
    """Whether this clip was recorded with the stat-spikes HUD mod. Older clips only show spikes inside the shop,
    which isn't wanted, so they get no spikes panel. The spikes' look changes a lot with your build, so this goes by
    recording time (spikes_since) rather than by what's on screen; the editor can override it per clip."""
    if is_long(wd):
        return False          # full games are 16:9, no panels
    meta = load_meta(wd) if (Path(wd) / "clip.json").exists() else {}
    if meta.get("spikes") is not None:
        return bool(meta["spikes"])
    if meta.get("kind") == "comp":
        srcs = [load_meta(Path(cfg["work_dir"]) / m["clip"]).get("source", "") for m in meta.get("moments_src", [])]
        return bool(srcs) and all(recorded_at(x) >= cfg.get("spikes_since", 1796320000) for x in srcs)
    return recorded_at(src) >= cfg.get("spikes_since", 1796320000)


def ensure_shop(cfg, wd, src):
    found = read_shop(wd)
    if found is None:
        found = detect_shop(cfg, src)
        (Path(wd) / "shop2.json").write_text(json.dumps(found))
    return found if cfg.get("shop_detect", True) else []


# the "Respawn in" box (red label + dark timer) sits at the bottom middle while you're dead or spectating
DEAD_REGION = (0.42, 0.73, 0.16, 0.06)


def detect_dead(cfg, src, fps=None):
    """When you're dead (respawn timer showing). The HP bar overlay is hidden then: while spectating, the HP spot
    shows someone else's frame or nothing, which made an awkward empty box."""
    import numpy as np
    dur = probe(cfg, src)[2]
    fps = fps or (10 if dur < 150 else 2)
    x, y, w, h = DEAD_REGION
    W, H = 96, 24
    vf = f"fps={fps},crop=iw*{w}:ih*{h}:iw*{x}:ih*{y},scale={W}:{H}"
    r = subprocess.run([cfg["ffmpeg"], "-v", "error", "-i", str(src), "-an", "-sn", "-vf", vf, "-f", "rawvideo",
                        "-pix_fmt", "rgb24", "-"], capture_output=True, **NOWIN)
    n = len(r.stdout) // (W * H * 3)
    if not n:
        return []
    a = np.frombuffer(r.stdout[:n * W * H * 3], np.uint8).reshape(n, H, W, 3).astype(np.int16)
    R, G, B = a[..., 0], a[..., 1], a[..., 2]
    red = ((R > 190) & (G < 130) & (B < 135) & (R - G > 90))[:, 5:19, 10:60].mean(axis=(1, 2))
    dark = ((R < 70) & (G < 70) & (B < 70))[:, 5:19, 67:94].mean(axis=(1, 2))
    hit = (red > 0.45) & (dark > 0.35)
    runs, i = [], 0
    while i < n:
        if hit[i]:
            j = i
            while j + 1 < n and hit[j + 1]:
                j += 1
            runs.append([max(0.0, (i - 0.5) / fps), min(dur, (j + 1.5) / fps)])
            i = j + 1
        else:
            i += 1
    merged = []
    for a_, b_ in runs:
        if merged and a_ - merged[-1][1] < 1.0:   # an effect flashing over the box for a moment
            merged[-1][1] = b_
        else:
            merged.append([a_, b_])
    # a respawn timer lasts seconds; a short blip mid-clip is something red passing by (one cut off by the clip's
    # start or end still counts)
    return [[round(a_, 3), round(b_, 3)] for a_, b_ in merged if b_ - a_ >= 0.8 or a_ <= 0.2 or b_ >= dur - 0.2]


def read_dead(wd):
    p = Path(wd) / "dead.json"
    return json.loads(p.read_text()) if p.exists() else None


def ensure_dead(cfg, wd, src):
    found = read_dead(wd)
    if found is None:
        found = [] if is_long(wd) else detect_dead(cfg, src)
        (Path(wd) / "dead.json").write_text(json.dumps(found))
    return found


def remap_ranges(ranges, ks):
    """Source-time ranges -> output-time pieces, split wherever a cut falls inside them."""
    out = []
    for a, b in ranges:
        for g in ks:
            lo, hi = max(a, g["s"]), min(b, g["e"])
            if hi > lo:
                out.append((map_time(lo, ks), map_time(hi, ks)))
    return out


# ---------- captions ----------

def ts_srt(t):
    h, rem = divmod(int(round(max(0.0, t) * 1000)), 3600000)
    m, rem = divmod(rem, 60000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def parse_ts(s):
    h, m, rest = s.strip().replace(".", ",").split(":")
    sec, ms = rest.split(",")
    return int(h) * 3600 + int(m) * 60 + int(sec) + int(ms) / 1000


def read_srt(path):
    out = []
    for block in re.split(r"\n\s*\n", Path(path).read_text(encoding="utf-8-sig").strip()):
        lines = [l for l in block.splitlines() if l.strip()]
        tl = next((i for i, l in enumerate(lines) if "-->" in l), None)
        if tl is None:
            continue
        a, b = lines[tl].split("-->")
        text = " ".join(lines[tl + 1:]).strip()
        if text:
            out.append({"s": parse_ts(a), "e": parse_ts(b), "t": text, "spk": 0, "on": True})
    return out


def read_captions(wd):
    wd = Path(wd)
    if (wd / "captions.json").exists():
        return json.loads((wd / "captions.json").read_text(encoding="utf-8"))
    if (wd / "captions.srt").exists():
        return read_srt(wd / "captions.srt")
    return []


def write_captions(wd, caps):
    caps = sorted(({"s": round(float(c["s"]), 2), "e": round(float(c["e"]), 2), "t": str(c["t"]).strip(),
                    "spk": int(c.get("spk", 0)), "on": bool(c.get("on", True))} for c in caps), key=lambda c: c["s"])
    caps = [c for c in caps if c["t"] and c["e"] > c["s"]]
    Path(wd, "captions.json").write_text(json.dumps(caps, indent=0), encoding="utf-8")
    srt = "\n".join(f"{i}\n{ts_srt(c['s'])} --> {ts_srt(c['e'])}\n{c['t']}\n"
                     for i, c in enumerate((c for c in caps if c["on"]), 1))
    Path(wd, "captions.srt").write_text(srt, encoding="utf-8")   # handy copy for other editors


def audio_tracks(cfg, path):
    r = subprocess.run([cfg["ffprobe"], "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
                        "-of", "csv=p=0", str(path)], capture_output=True, text=True, **NOWIN)
    return len([x for x in r.stdout.split() if x.strip()])


# the GPU compiles its kernels the first time; let it keep them (the default cache is too small for Whisper)
os.environ.setdefault("CUDA_CACHE_MAXSIZE", str(4 * 1024 ** 3))
_GPU_OK = {}


def _gpu_answers(m, log=None, wait=120):
    """A 1-second test on the GPU in the background. If it doesn't come back, the GPU path is stuck (an older
    Whisper engine on a newer card can hang instead of erroring), and cliplock uses the CPU instead of waiting forever."""
    import numpy as np
    done = threading.Event()

    def go():
        try:
            list(m.transcribe(np.zeros(16000, dtype=np.float32), language="en", vad_filter=False)[0])
            done.set()
        except Exception:
            pass
    threading.Thread(target=go, daemon=True).start()
    return done.wait(wait)


def transcribe(cfg, clip, long=False, log=None):
    """Captions for a clip. With OBS multi-track audio (track 1 = everything, track 2 = your mic, track 3+ = game /
    voice chat), each voice track is transcribed on its own: your voice no longer drowns out teammates, and every
    line already knows who said it (track 2 = speaker 1, the rest = speaker 2)."""
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        sys.exit("faster-whisper is not installed: pip install -r requirements.txt")
    model = cfg["whisper_model"]
    opts = dict(language="en", word_timestamps=True, vad_filter=True, condition_on_previous_text=False)
    if long:   # quieter voices (teammates in game audio) were being thrown away as silence
        opts["vad_parameters"] = {"threshold": 0.3, "min_silence_duration_ms": 400}

    def run(device, path):
        key = (model, device)
        if key not in _MODEL:
            repo = {"large-v3-turbo": "mobiuslabsgmbh/faster-whisper-large-v3-turbo"}.get(model, model)  # works on any faster-whisper
            if log:
                hub = Path(os.environ.get("HF_HUB_CACHE") or Path(os.environ.get("HF_HOME") or Path.home() / ".cache" / "huggingface") / "hub")
                full = repo if "/" in repo else f"Systran/faster-whisper-{repo}"
                have = (hub / ("models--" + full.replace("/", "--"))).is_dir()
                log(f"{'loading' if have else 'downloading'} {model}" + ("" if have else " (one time only)"))
            _MODEL[key] = WhisperModel(repo, device=device, compute_type="float16" if device == "cuda" else "int8")
        if device == "cuda" and model not in _GPU_OK:
            if log:
                log("testing the GPU (first clip only)")
            _GPU_OK[model] = _gpu_answers(_MODEL[key])
            if not _GPU_OK[model]:
                raise RuntimeError("GPU didn't respond")
        if device == "cuda" and not _GPU_OK.get(model):
            raise RuntimeError("GPU didn't respond")
        if log:
            log(f"transcribing {Path(clip).name} on {'GPU' if device == 'cuda' else 'CPU'}")
        segs, _ = _MODEL[key].transcribe(str(path), **opts)
        return list(segs)

    def words_of(path):
        dev = cfg["whisper_device"]
        if dev == "auto":
            try:
                segs = run("cuda", path)
            except Exception as e:  # no NVIDIA GPU, CUDA libs missing, or the GPU hung: CPU is slower but fine
                if log and "respond" in str(e):
                    log("the GPU didn't respond, so this runs on the CPU (slower). Fix: see the note in Settings > Whisper")
                segs = run("cpu", path)
        else:
            segs = run(dev, path)
        return [(w.start, w.end, w.word.strip()) for s in segs for w in (s.words or []) if w.word.strip()]

    n = audio_tracks(cfg, clip)
    if n < 2:
        tracks = [(clip, 0)]
    else:
        tmp = Path(tempfile.mkdtemp(prefix="cliplock_"))
        tracks = []
        for k in range(1, n):
            wav = tmp / f"track{k + 1}.wav"
            subprocess.run([cfg["ffmpeg"], "-y", "-v", "error", "-i", str(clip), "-map", f"0:a:{k}", "-ac", "1",
                            "-ar", "16000", str(wav)], check=True, **NOWIN)
            tracks.append((wav, 0 if k == 1 else 1))
    caps = []
    for path, spk in tracks:
        words = words_of(path)
        if long:   # YouTube subtitles: sentence-sized lines instead of punchy 2-3 word shorts captions
            cs = chunk_words(words, int(cfg.get("long_max_words") or 10), gap=0.8, max_chars=80, split_on=r"[.!?]$")
        else:
            cs = chunk_words(words, cfg["max_words"])
        caps += [{**c, "spk": spk} for c in cs]
    if n >= 2:
        shutil.rmtree(tmp, ignore_errors=True)
    return sorted(caps, key=lambda c: c["s"])


def chunk_words(words, max_words, gap=0.4, max_chars=18, split_on=r"[.!?,]$"):
    chunks, cur = [], []
    for w in words:
        if cur and (len(cur) >= max_words or w[0] - cur[-1][1] > gap or re.search(split_on, cur[-1][2])
                    or sum(len(x[2]) for x in cur) + len(w[2]) > max_chars):
            chunks.append(cur)
            cur = []
        cur.append(w)
    if cur:
        chunks.append(cur)
    return [{"s": c[0][0], "e": c[-1][1], "t": " ".join(x[2] for x in c), "spk": 0, "on": True} for c in chunks]


# ---------- ASS (styled text burned in by ffmpeg/libass) ----------

def ass_color(hex6):
    hex6 = hex6.lstrip("#")
    return f"&H00{hex6[4:6]}{hex6[2:4]}{hex6[0:2]}".upper()


def ass_time(t):
    h, rem = divmod(int(round(max(0.0, t) * 100)), 360000)
    m, rem = divmod(rem, 6000)
    s, cs = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def ass_escape(s):
    return s.replace("\\", "\\\\").replace("{", "(").replace("}", ")")


def placed(cfg, layout):
    return ((cfg.get("positions") or {}).get(layout)) or {}


def title_anchor(cfg, layout):
    return placed(cfg, layout).get("title") or (540, cfg.get("title_y_crop", 470) if layout == "crop" else cfg["title_y"])


BRAND_SPOTS = {"crop": ["bottom_right", "bottom_left", "top_left", "top_right", "under_title"],
               "stack": ["under_title", "top_left", "top_right"]}


def brand_spot(cfg, layout):
    bp = cfg.get("brand_pos")
    pos = bp.get(layout) if isinstance(bp, dict) else bp
    return pos if pos in BRAND_SPOTS[layout] else BRAND_SPOTS[layout][0]


def build_ass(cfg, caps, title, duration, layout):
    cy_cfg = cfg["caption_y"]
    cy = int(1920 * (cy_cfg.get(layout, 0.68) if isinstance(cy_cfg, dict) else cy_cfg))
    pl = placed(cfg, layout)
    cx = int(pl.get("caption_x", 540))
    tx, ty = title_anchor(cfg, layout)
    hl = ass_color(cfg["caption_highlight"])
    spk_colors = cfg.get("speaker_colors") or [cfg.get("caption_color", "FFFFFF")]
    lines = [
        "[Script Info]", "ScriptType: v4.00+", "PlayResX: 1080", "PlayResY: 1920", "WrapStyle: 0",
        "ScaledBorderAndShadow: yes", "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
        "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, "
        "MarginR, MarginV, Encoding",
        f"Style: Cap,{cfg['caption_font']},{cfg['caption_size']},&H00FFFFFF,&H00FFFFFF,{ass_color(cfg['caption_outline'])},"
        f"&H96000000,-1,0,0,0,100,100,0,0,1,{cfg['caption_outline_w']},3,5,60,60,0,1",
        f"Style: Title,{cfg['title_font']},{cfg['title_size']},{ass_color(cfg['title_color'])},&H00FFFFFF,"
        f"{ass_color(cfg['title_outline'])},&HA0000000,-1,{-1 if cfg.get('title_italic', True) else 0},0,0,100,100,0,0,1,6,6,8,50,50,0,1",
        f"Style: Brand,{cfg['caption_font']},40,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,4,2,5,0,0,0,1",
        "", "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    bg = brand_geometry(cfg, layout, title)
    if bg and bg["text"]:
        pos = f"\\an5\\pos({bg['x0'] + bg['w'] // 2},{bg['y']})" if bg["centered"] else f"\\an4\\pos({bg['text_x']},{bg['y']})"
        lines.append(f"Dialogue: 2,{ass_time(0)},{ass_time(duration)},Brand,,0,0,0,,{{{pos}\\fs{bg['font_size']}}}"
                     + ass_escape(bg["text"]))
    if title.strip():
        fade = float(cfg.get("title_fade") or 0)
        end, fx = (min(duration, fade + 0.4), "\\fad(0,400)") if 0 < fade < duration else (duration, "")
        lines.append(f"Dialogue: 1,{ass_time(0)},{ass_time(end)},Title,,0,0,0,,"
                     f"{{\\pos({int(tx)},{int(ty)}){fx}}}{ass_escape(title.strip().upper())}")
    for c in caps:
        words = c["t"].upper().split() if cfg["caption_upper"] else c["t"].split()
        if not words:
            continue
        base = ass_color(spk_colors[int(c.get("spk", 0)) % len(spk_colors)])
        a, b = c["s"], c["e"]
        step = (b - a) / len(words)
        for i in range(len(words)):
            ws, we = a + i * step, (b if i == len(words) - 1 else a + (i + 1) * step)
            parts = [f"{{\\c{hl}\\fscx112\\fscy112}}{ass_escape(w)}{{\\c{base}\\fscx100\\fscy100}}" if j == i
                     else ass_escape(w) for j, w in enumerate(words)]
            lines.append(f"Dialogue: 0,{ass_time(ws)},{ass_time(we)},Cap,,0,0,0,,{{\\pos({cx},{cy})\\c{base}}}"
                         + " ".join(parts))
    return "\n".join(lines) + "\n"


def build_wide_ass(cfg, caps, w, h):
    """Optional burned-in captions for a 16:9 long-form video: plain subtitle look, bottom center."""
    lines = ["[Script Info]", "ScriptType: v4.00+", f"PlayResX: {w}", f"PlayResY: {h}", "WrapStyle: 0",
             "ScaledBorderAndShadow: yes", "", "[V4+ Styles]",
             "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
             "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, "
             "MarginR, MarginV, Encoding",
             f"Style: Sub,{cfg['caption_font']},{int(h * 0.055)},&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,"
             f"100,100,0,0,1,{max(2, h // 300)},1,2,{w // 10},{w // 10},{int(h * 0.07)},1",
             "", "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"]
    for c in caps:
        lines.append(f"Dialogue: 0,{ass_time(c['s'])},{ass_time(c['e'])},Sub,,0,0,0,,{ass_escape(c['t'].strip())}")
    return "\n".join(lines) + "\n"


# ---------- full games from stream recordings ----------
GAME_MIN = 300          # shorter in-match stretches are menus, hideout, or a remake


def hud_scores(frames):
    """How strongly each 192x108 frame shows the in-match hero bar: orange team boxes on one side, blue on the other."""
    import numpy as np
    a = frames[:, 0:16].astype(np.int16)
    r, g, b = a[..., 0], a[..., 1], a[..., 2]
    orange = (r > 170) & (g > 90) & (g < 200) & (b < 100) & (r - b > 100)
    blue = (b > 140) & (b - r > 50) & (g > 70)
    L, R = slice(32, 96), slice(104, 176)
    oL, oR = orange[:, :, L].mean((1, 2)), orange[:, :, R].mean((1, 2))
    bL, bR = blue[:, :, L].mean((1, 2)), blue[:, :, R].mean((1, 2))
    return np.maximum(np.minimum(oL, bR), np.minimum(bL, oR)) * 100


def _frames(cfg, src, vf_head, fn, chunk=400):
    """Decode 192x108 RGB frames (keyframes only, or a fixed rate like "fps=2") and run fn on each chunk as it
    arrives, so a 3-hour recording never sits in memory. Returns (list of fn results, frame timestamps)."""
    import tempfile
    import numpy as np
    cmd = [cfg["ffmpeg"], "-v", "info", "-nostats"] + (["-skip_frame", "nokey"] if vf_head == "keyframes" else [])
    vf = ("" if vf_head == "keyframes" else vf_head + ",") + "scale=192:108,showinfo"
    cmd += ["-i", str(src), "-an", "-sn", "-vf", vf, "-vsync", "0", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    size = 108 * 192 * 3
    out = []
    with tempfile.TemporaryFile() as err:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err, **NOWIN)
        while True:
            buf = p.stdout.read(size * chunk)
            if not buf:
                break
            n = len(buf) // size
            if n:
                out.append(fn(np.frombuffer(buf[:n * size], np.uint8).reshape(n, 108, 192, 3)))
        p.wait()
        err.seek(0)
        ts = [float(x) for x in re.findall(rb"pts_time:([\d.]+)", err.read())]
    return out, np.array(ts)


def scan_games(cfg, src, log=print):
    """Find the matches in a long recording from keyframes only (fast). Cached per file."""
    import numpy as np
    src = Path(src)
    st = src.stat()
    cache = Path(cfg["work_dir"]) / "_scans" / f"{slug(src)}.json"
    key = [st.st_size, int(st.st_mtime), 4]     # bump the last number when the detection changes
    if cache.exists():
        c = json.loads(cache.read_text())
        if c.get("key") == key:
            return with_tail(cfg, src, c["games"])
    log(f"looking for games in {src.name}")
    parts, ts = _frames(cfg, src, "keyframes", hud_scores)
    if not parts:
        return []
    s = np.concatenate(parts)
    n = min(len(s), len(ts))
    s, ts = s[:n], ts[:n]
    on = s > 1.0
    # smooth over ~15 s so a shop screen or a flash doesn't split a game
    win = max(1, int(round(15 / max(0.5, float(np.median(np.diff(ts))) if len(ts) > 1 else 2))))
    on = np.convolve(on.astype(float), np.ones(win) / win, "same") > 0.4
    runs, i = [], 0
    while i < len(on):
        if on[i]:
            j = i
            while j + 1 < len(on) and on[j + 1]:
                j += 1
            runs.append([float(ts[i]), float(ts[j])])
            i = j + 1
        else:
            i += 1
    merged = []
    for a, b in runs:
        if merged and a - merged[-1][1] < 75:   # back-to-back matches always have menus/queue/hero select between
            merged[-1][1] = b
        else:
            merged.append([a, b])
    dur = probe(cfg, src)[2]
    # Start: the spawn countdown right before the match clock starts (~30 s before 0:00).
    raw = s > 1.0
    games = []
    for a, b in merged:
        if b - a < GAME_MIN:
            continue
        idx = np.where((ts >= a) & (ts <= b) & raw)[0]
        start, runs = a, []
        for k in idx:   # group strong-HUD keyframes that are less than 6 s apart
            if runs and ts[k] - ts[runs[-1][-1]] < 6:
                runs[-1].append(k)
            else:
                runs.append([k])
        # the first long stretch is real play; the spawn countdown sits just before it (a short run within ~30 s,
        # ~25-40 s in all). Anything further back (a lobby or practice area while players load) isn't the match.
        g = next((k for k, run in enumerate(runs) if ts[run[-1]] - ts[run[0]] >= 60), None)
        if g is not None:
            play = float(ts[runs[g][0]])
            start = play
            for run in reversed(runs[:g]):
                if start - ts[run[-1]] > 30 or play - ts[run[0]] > 55:
                    break
                start = float(ts[run[0]])
        # End: the last keyframe with the hero bar at full strength. Afterwards the hideout shows a faint hero bar
        # (score under 2) that would otherwise keep the game running for minutes.
        strong = [k for k in idx if s[k] >= 2.5]
        end = float(ts[strong[-1]]) if strong else b
        games.append({"s": round(max(0.0, start - 5), 2), "e": round(min(dur, end + 1), 2)})
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"key": key, "games": games}))
    return with_tail(cfg, src, games)


def with_tail(cfg, src, games):
    """Keep a bit after each match (the post-game stats screen), never running into the next match."""
    tail = max(0.0, float(cfg.get("game_tail", 60) or 0))
    if not tail or not games:
        return games
    dur = probe(cfg, src)[2]
    out = []
    for i, g in enumerate(games):
        stop = games[i + 1]["s"] - 5 if i + 1 < len(games) else dur
        out.append({**g, "e": round(max(g["e"], min(g["e"] + tail, stop, dur)), 2)})
    return out


def find_sinners(cfg, src, log=print):
    """Suggested skips: time at a Sinner's Sacrifice. Its floor ritual has small spring-green candles
    (about RGB 65,230,135) that hardly anything else in the game matches; ability effects are big green blobs
    and get filtered out by size."""
    import numpy as np
    log("looking for Sinner's Sacrifice time")
    m = np.zeros((108, 192), bool)
    m[14:100, 20:150] = True     # skip the hero bar, ability bar and minimap

    def boxsum(x, k):
        c = np.zeros((x.shape[0], x.shape[1] + 1, x.shape[2] + 1), np.int32)
        c[:, 1:, 1:] = x.cumsum(1).cumsum(2)
        p, H, W = k // 2, x.shape[1], x.shape[2]
        y0, y1 = np.clip(np.arange(H) - p, 0, H), np.clip(np.arange(H) + p + 1, 0, H)
        x0, x1 = np.clip(np.arange(W) - p, 0, W), np.clip(np.arange(W) + p + 1, 0, W)
        return c[:, y1][:, :, x1] - c[:, y0][:, :, x1] - c[:, y1][:, :, x0] + c[:, y0][:, :, x0]

    def candles(frames):
        a = frames.astype(np.int16)
        r, g, b = a[..., 0], a[..., 1], a[..., 2]
        candle = ((g > 170) & (r < 120) & (b * 100 >= 40 * g) & (b * 100 <= 72 * g) & m).astype(np.int32)
        green = ((g - r > 50) & (g > 100)).astype(np.int32)
        teal = ((g > 150) & (b > 150) & (r < 120)).sum((1, 2))      # big ability effects / team fights
        return np.stack([((candle == 1) & (boxsum(green, 9) <= 20)).sum((1, 2)), teal], 1)

    score, ts = _frames(cfg, src, "fps=2", candles)
    if not score:
        return []
    both = np.concatenate(score)
    n = min(len(both), len(ts))
    sc, teal, ts = both[:n, 0], both[:n, 1], ts[:n]
    sm = np.convolve(sc.astype(float), np.ones(8) / 8, "same")
    hit = sm > 4
    runs, i = [], 0
    while i < len(hit):
        if hit[i]:
            j = i
            while j + 1 < len(hit) and hit[j + 1]:
                j += 1
            if teal[i:j + 1].mean() < 400:     # a fight lit up in green, not a farm stop
                runs.append([float(ts[i]), float(ts[j])])
            i = j + 1
        else:
            i += 1
    merged = []
    for a, b in runs:
        if merged and a - merged[-1][1] < 6:
            merged[-1][1] = b
        else:
            merged.append([a, b])
    out = []
    for a, b in merged:
        if b - a < 4:
            continue
        hit = sinner_hits(cfg, src, a, b)
        if hit:
            out.append(hit)
    return out


def sinner_hits(cfg, src, a, b):
    """Inside a stretch at the machine, find the first and last hit. Every punch lights the room up warm gold for
    ~0.3 s; the longest run of those flashes with the ritual candles on screen is the machine being hit. The suggested cut keeps the first punch landing (onset + 0.3 s) and jumps to just after the
    last punch lands (onset + 0.2 s, as the sign comes up), so one punch seems to finish it.
    None if there's no chain (walked past it, or a green fight that only looked like one)."""
    import numpy as np
    lo = max(0.0, a - 6)
    fps = 10
    p = subprocess.run([cfg["ffmpeg"], "-v", "error", "-ss", f"{lo:.2f}", "-t", f"{b - lo + 6:.2f}", "-i", str(src),
                        "-an", "-vf", f"fps={fps},scale=192:108", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                       capture_output=True, **NOWIN)
    fr = np.frombuffer(p.stdout, np.uint8)
    n = fr.size // (108 * 192 * 3)
    if n < 20:
        return None
    full = fr[:n * 108 * 192 * 3].reshape(n, 108, 192, 3)
    c = full[:, 14:100, 20:150].astype(np.int16)
    candles = ((c[..., 1] > 170) & (c[..., 0] < 120) & (c[..., 2] * 100 >= 40 * c[..., 1])
               & (c[..., 2] * 100 <= 72 * c[..., 1])).sum((1, 2))
    x = full[:, 10:70, 30:160].astype(np.int16)
    r, g, bl = x[..., 0], x[..., 1], x[..., 2]
    warm = ((r > 110) & (r - bl > 50) & (g > 60)).mean((1, 2)) * 100
    lum = x.mean((1, 2, 3))
    onsets = []
    for i in range(1, n):
        prev = np.median(warm[max(0, i - 10):i])
        # a punch flash comes out of the dim ritual room; a bright scene (the payout sign close-up, leaving) isn't one
        if warm[i] >= max(12, 1.9 * prev) and warm[i - 1] < max(12, 1.9 * prev) and lum[i - 1] < 48 \
                and (not onsets or i - onsets[-1] > 6):
            onsets.append(i)
    # Punches come every ~1 to 2.5 s depending on where you stand and what you swing with, so the spacing is only
    # loosely limited (0.6 to 2.7 s; the slowest seen is 2.3 s). What makes it a sinner and not a fight is the ritual candles being on screen
    # the whole time: in real ones 3 of every 4 frames show 20+ candle pixels; in fights nearby, under 2.
    best = []
    for k in range(len(onsets)):
        chain = [onsets[k]]
        for j in onsets[k + 1:]:
            gap = (j - chain[-1]) / fps
            if gap > 2.7:
                break
            chain.append(j)
        # most frames (not just some) must show candles: green ability effects can flash candle-colored for a moment
        if len(chain) >= 3 and np.percentile(candles[chain[0]:chain[-1] + 1], 25) >= 12 and len(chain) > len(best):
            best = chain
    if len(best) < 3:
        return None
    t = lambda i: lo + i / fps
    if os.environ.get("CLIPLOCK_DEBUG"):
        print("onsets", [round(t(i), 1) for i in onsets], "chain", [round(t(i), 1) for i in best])
    return [round(t(best[0]) + 0.3, 2), round(t(best[-1]) + 0.2, 2)]


def prep_game(cfg, src, s, e, n, log=print):
    """Cut one match out of a recording (stream copy, no re-encode). Games are raw sources for compilations:
    no transcription here, a moment gets its captions when its compilation is built."""
    src = Path(src)
    name = f"{slug(src)[:48]}_game{n}"
    out_dir = games_dir(cfg)
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{name}{src.suffix if src.suffix.lower() in ('.mp4', '.mkv', '.mov') else '.mp4'}"
    wd = Path(cfg["work_dir"]) / name
    wd.mkdir(parents=True, exist_ok=True)
    if not out.exists():
        log(f"cutting game {n} out of {src.name}")
        subprocess.run([cfg["ffmpeg"], "-y", "-v", "error", "-ss", f"{s:.3f}", "-i", str(src), "-t", f"{e - s:.3f}",
                        "-map", "0:v:0", "-map", "0:a?", "-c", "copy", "-avoid_negative_ts", "make_zero", str(out)],
                       check=True, **NOWIN)
    (wd / "shop2.json").write_text("[]")
    meta = load_meta(wd) if (wd / "clip.json").exists() else {}
    meta.update({"source": str(out.resolve()), "kind": "long", "layout": "wide", "from": str(src), "range": [s, e]})
    meta.setdefault("title", "")
    save_meta(wd, meta)
    if not (wd / "captions.json").exists():
        write_captions(wd, [])
    return name


# ---------- compilations ----------
COMP_W, COMP_H, COMP_FPS = 1920, 1080, 60


def comps_path(cfg):
    return Path(cfg["work_dir"]) / "_comps.json"


def load_comps(cfg):
    p = comps_path(cfg)
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def save_comps(cfg, comps):
    comps_path(cfg).write_text(json.dumps(comps, indent=1), encoding="utf-8")


def comp_clip_name(cid):
    return f"comp_{cid}"


def kept_range(cfg, name):
    """First kept moment to last kept moment of a clip (what 'add the whole clip' means)."""
    wd = Path(cfg["work_dir"]) / name
    meta = load_meta(wd)
    ks = kept(segments_of(meta, probe(cfg, meta["source"])[2]))
    return (ks[0]["s"], ks[-1]["e"]) if ks else (0.0, probe(cfg, meta["source"])[2])


def _split_caption(c, max_words):
    """Long-form captions are sentence length; shorts want a few words at a time. Split evenly by word."""
    words = c["t"].split()
    if len(words) <= max_words:
        return [c]
    n = -(-len(words) // max_words)
    per = (c["e"] - c["s"]) / len(words)
    out, i = [], 0
    for k in range(n):
        chunk = words[i:i + max_words]
        out.append({**c, "s": c["s"] + i * per, "e": c["s"] + (i + len(chunk)) * per, "t": " ".join(chunk)})
        i += len(chunk)
    return out


def build_comp(cfg, cid, log=print):
    """Stitch a compilation's moments into one source video (1080p60, hard cuts) with their captions, and make it
    a normal clip in cliplock so the regular editor, styles and render all work on it."""
    comp = load_comps(cfg)[cid]
    moments = comp.get("moments") or []
    if not moments:
        raise RuntimeError("This compilation has no moments yet.")
    out_dir = Path(cfg["work_dir"]) / "_comp_src"   # the joined source video; the finished short goes to compilations
    out_dir.mkdir(parents=True, exist_ok=True)
    name = comp_clip_name(cid)
    wd = Path(cfg["work_dir"]) / name
    wd.mkdir(parents=True, exist_ok=True)
    parts, caps, off, shops = [], [], 0.0, []
    vf = (f"scale={COMP_W}:{COMP_H}:force_original_aspect_ratio=decrease,pad={COMP_W}:{COMP_H}:(ow-iw)/2:(oh-ih)/2,"
          f"fps={COMP_FPS},setsar=1,format=yuv420p")
    for i, m in enumerate(moments, 1):
        mwd = Path(cfg["work_dir"]) / m["clip"]
        if not (mwd / "clip.json").exists():
            raise RuntimeError(f"Moment {i} comes from {m['clip']}, which was removed from cliplock.")
        mmeta = load_meta(mwd)
        src = mmeta["source"]
        s, e = float(m["s"]), float(m["e"])
        raw = mmeta.get("kind") in ("long", "source")   # games / clips used only for this: transcribed here, just this bit
        has_audio = probe(cfg, src)[3]
        log(f"cutting moment {i} of {len(moments)}")
        part = wd / f"part{i:02d}.mp4"
        cmd = [cfg["ffmpeg"], "-y", "-v", "error", "-ss", f"{s:.3f}", "-t", f"{e - s:.3f}", "-i", str(src)]
        if not has_audio:
            cmd += ["-f", "lavfi", "-t", f"{e - s:.3f}", "-i", "anullsrc=r=48000:cl=stereo"]
        cmd += ["-map", "0:v:0", "-map", "0:a:0" if has_audio else "1:a:0", "-vf", vf,
                "-af", "aresample=48000,aformat=channel_layouts=stereo", "-c:v", "libx264", "-preset", "veryfast",
                "-crf", "16", "-c:a", "aac", "-b:a", "192k", "-shortest", str(part)]
        subprocess.run(cmd, check=True, **NOWIN)
        parts.append(part)
        for a_, b_ in ensure_shop(cfg, mwd, src):   # carry each moment's shop times over, shifted into place
            lo_, hi_ = max(a_, s), min(b_, e)
            if hi_ > lo_:
                shops.append([round(lo_ - s + off, 2), round(hi_ - s + off, 2)])
        if raw:
            log(f"transcribing moment {i} of {len(moments)}")
            caps += [{**c, "s": c["s"] + off, "e": c["e"] + off} for c in transcribe(cfg, part)]
        for c in ([] if raw else read_captions(mwd)):
            if not c.get("on", True) or c["e"] <= s or c["s"] >= e:
                continue
            c2 = {**c, "s": max(c["s"], s) - s + off, "e": min(c["e"], e) - s + off}
            caps += _split_caption(c2, cfg["max_words"])
        off += probe(cfg, part)[2]
    log("joining moments")
    lst = wd / "parts.txt"
    lst.write_text("".join(f"file '{p.name}'\n" for p in parts), encoding="utf-8")
    out = out_dir / f"{name}.mp4"
    subprocess.run([cfg["ffmpeg"], "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy",
                    "-movflags", "+faststart", str(out)], check=True, cwd=wd, **NOWIN)
    for p in parts:
        p.unlink(missing_ok=True)
    lst.unlink(missing_ok=True)
    meta = load_meta(wd) if (wd / "clip.json").exists() else {}
    meta.pop("segments", None)
    meta.pop("rendered", None)
    meta.update({"source": str(out.resolve()), "kind": "comp", "comp": cid, "moments_src": [{"clip": m["clip"]} for m in moments]})
    meta.setdefault("title", comp.get("name", ""))
    meta.setdefault("layout", cfg["layout"])
    save_meta(wd, meta)
    write_captions(wd, caps)
    for f in ("shop2.json", "suggest.json"):
        (wd / f).unlink(missing_ok=True)
    (wd / "shop2.json").write_text(json.dumps(shops))
    lm = wd / "list.json"     # show the compilation's name in the clip list
    lj = json.loads(lm.read_text(encoding="utf-8")) if lm.exists() else {}
    if not lj.get("label"):
        lj["label"] = comp.get("name", "")
        lm.write_text(json.dumps(lj), encoding="utf-8")
    comps = load_comps(cfg)
    comps[cid]["built"] = stable_moments(moments)
    save_comps(cfg, comps)
    return name


def stable_moments(moments):
    return json.dumps([[m["clip"], round(float(m["s"]), 2), round(float(m["e"]), 2)] for m in moments])


# ---------- video ----------

def stack_geometry(cfg, w, h, spikes=True):
    """Pixel layout of the stack template, shared with the app's live preview."""
    gy, gh = cfg["game_panel_y"], cfg["game_panel_h"]
    rect = cfg.get("items_rect")
    if not rect:
        gh = min(1920 - gy - 120, gh + 250)
    geo = {"gy": gy, "gh": gh, "cw": min(w, int(h * 1080 / gh)) // 2 * 2, "items": None, "spikes_hud": bool(spikes),
           "shop_bands": cfg.get("shop_bands") if spikes else cfg.get("shop_bands_old")}
    if rect:
        rx, ry, rw, rh = rect
        iw_, ih_ = w * rw, h * rh
        src = [int(w * rx), int(h * ry), int(iw_), int(ih_)]
        if cfg.get("items_fit", "stretch") == "stretch":
            iy = gy + gh
            geo["items"] = {"x": 0, "y": iy, "w": 1080, "h": (1920 - iy) // 2 * 2, "src": src}
        else:
            sr = (cfg.get("spikes_rect") or []) if spikes else []
            sw_, sh_ = (w * sr[2], h * sr[3]) if len(sr) == 4 else (0, 0)
            gap = 24 if sw_ else 0
            # one shared scale so spikes and items keep their in-game size relative to each other
            s = min((cfg["items_max_w"] - gap) / (iw_ + sw_), cfg["items_max_h"] / ih_)
            ow, oh = int(iw_ * s) // 2 * 2, int(ih_ * s) // 2 * 2
            pw, phh = int(sw_ * s) // 2 * 2, int(sh_ * s) // 2 * 2
            x0 = (1080 - (pw + gap + ow)) // 2
            y = min(gy + gh + cfg["items_gap"], 1920 - oh - 10)
            geo["items"] = {"x": x0 + pw + gap, "y": y, "w": ow, "h": oh, "src": src}
            if pw:
                geo["spikes"] = {"x": x0, "y": y + (oh - phh) // 2, "w": pw, "h": phh,
                                 "src": [int(w * sr[0]), int(h * sr[1]), int(sw_), int(sh_)],
                                 "shop_dy": int(round(h * cfg.get("spikes_shop_dy", -0.0278)))}
    return geo


def image_size(cfg, path):
    r = subprocess.run([cfg["ffprobe"], "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
                        "-of", "json", str(path)], capture_output=True, text=True, **NOWIN)
    try:
        s = json.loads(r.stdout)["streams"][0]
        return int(s["width"]), int(s["height"])
    except Exception:
        return None


def brand_logo_path(cfg):
    p = Path(cfg.get("brand_logo") or "")
    p = p if p.is_absolute() else BASE / p
    return p if cfg.get("brand_logo") and p.exists() else None


def title_lines(cfg, title):
    if not title.strip():
        return 0
    k = installed_fonts().get(cfg.get("title_font")) or 1.25
    per_line = max(1, int(980 / (cfg["title_size"] / k * 0.62)))   # rough chars per line for a bold condensed font
    return -(-len(title.strip()) // per_line)


def brand_geometry(cfg, layout, title=""):
    """Logo + handle badge, centered. Text width is estimated (wide bold font), close enough to center the pair."""
    text = (cfg.get("brand_text") or "").strip()
    logo = brand_logo_path(cfg)
    if not cfg.get("brand_enabled") or not (text or logo):
        return None
    size = int(cfg.get("brand_size", 64))
    pos = brand_spot(cfg, layout)
    if layout == "stack":
        top_y, bottom_y = int(cfg["game_panel_y"] - size / 2 - 16), int(cfg["game_panel_y"] + cfg["game_panel_h"] - size / 2 - 24)
    else:
        top_y, bottom_y = int(1920 * 0.215), int(1920 * 0.875)
    if pos.startswith("top_"):
        y = top_y
    elif pos.startswith("bottom_"):
        y = bottom_y
    else:
        n = title_lines(cfg, title)
        ty = title_anchor(cfg, layout)[1]
        if n:
            y = int(ty + n * cfg["title_size"] * 1.05 + 24 + size / 2)
        elif layout == "stack":
            y = int(cfg["game_panel_y"] / 2)
        else:
            y = top_y
    fs = int(size * 0.8)
    em = fs / (installed_fonts().get(cfg.get("caption_font")) or 1.25)   # libass font size -> real em size
    tw = int(len(text) * em * 0.72) if text else 0
    lw = lh = 0
    if logo:
        dims = image_size(cfg, logo)
        if dims:
            lh = size // 2 * 2
            lw = int(dims[0] * lh / dims[1]) // 2 * 2
    gap = 14 if (lw and tw) else 0
    total = lw + gap + tw
    x0 = 36 if pos.endswith("_left") else 1080 - 36 - total if pos.endswith("_right") else 540 - total // 2
    drag = placed(cfg, layout).get("brand")
    if drag:
        x0, y = int(drag[0] - total / 2), int(drag[1])
    return {"y": y, "x0": x0, "w": total, "font_size": fs, "text": text, "text_x": x0 + lw + gap, "centered": not lw,
            "logo": {"x": x0, "y": y - lh // 2, "w": lw, "h": lh} if lw else None}


def hp_geometry(cfg, layout, w, h):
    """Where the HP bar goes in the 1080x1920 frame, or None if it's off for this layout."""
    rect = cfg.get("hp_rect")
    if not rect or layout != "crop":     # stack already shows the game's own HP bar at the gameplay's left edge
        return None
    rx, ry, rw, rh = rect
    src = [int(w * rx), int(h * ry), int(w * rw) // 2 * 2, int(h * rh) // 2 * 2]
    oh = int(cfg.get("hp_height", 360)) // 2 * 2
    ow = int(src[2] * oh / src[3]) // 2 * 2
    if layout == "stack":
        geo = stack_geometry(cfg, w, h)
        y = geo["gy"] + geo["gh"] - oh - 20
    else:
        y = int(1920 * 0.46)
    x = 1080 - ow - 20 if cfg.get("hp_side", "right") == "right" else 20
    drag = placed(cfg, layout).get("hp")
    if drag:
        x, y = int(drag[0]), int(drag[1])
    return {"x": x, "y": y, "w": ow, "h": oh, "src": src}


def layout_graph(cfg, layout, w, h, inp, shop=(), spikes=True, dead=()):
    """shop: output-time (start, end) pairs where the shop is open: HP bar hidden, items read from higher up.
    dead: output-time pairs where you're dead or spectating: HP bar hidden."""
    hp = hp_geometry(cfg, layout, w, h)
    in_shop = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in shop)
    no_hp = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in list(shop) + list(dead))
    hp_on = f":enable='not({no_hp})'" if no_hp else ""
    hp_chain = []
    if hp:
        sx, sy, sw, sh = hp["src"]
        hp_chain = [f"[lh]crop={sw}:{sh}:{sx}:{sy},scale={hp['w']}:{hp['h']},setsar=1[hpv]"]
    if layout == "crop":
        if not hp:
            return [f"[{inp}]crop=ih*9/16:ih,scale=1080:1920,setsar=1[pre]"]
        return [f"[{inp}]split=2[lb][lh]", "[lb]crop=ih*9/16:ih,scale=1080:1920,setsar=1[base]"] + hp_chain + \
               [f"[base][hpv]overlay={hp['x']}:{hp['y']}{hp_on}[o]", "[o]null[pre]"]
    geo = stack_geometry(cfg, w, h, spikes)
    shop_items = bool(in_shop and geo["items"])
    sp = geo.get("spikes")
    g = [f"[{inp}]split={3 + bool(hp) + shop_items + bool(sp)}[la][lb][lc]{'[lh]' if hp else ''}"
         f"{'[ls]' if shop_items else ''}{'[lsp]' if sp else ''}"]
    if cfg.get("stack_bg") == "blur":
        g.append("[la]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=30:3,"
                 "eq=brightness=-0.28,setsar=1[bg]")
    else:
        g.append("[la]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,"
                 "drawbox=x=0:y=0:w=iw:h=ih:color=black:t=fill,setsar=1[bg]")
    g.append(f"[lb]crop={geo['cw']}:{h}:(iw-{geo['cw']})/2:0,scale=1080:{geo['gh']},setsar=1[g]")
    g.append(f"[bg][g]overlay=0:{geo['gy']}[t1]")
    last = "t1"
    it = geo["items"]
    if it:
        sx, sy, sw, sh = it["src"]
        g.append(f"[lc]crop={sw}:{sh}:{sx}:{sy},scale={it['w']}:{it['h']},setsar=1[it]")
        g.append(f"[t1][it]overlay={it['x']}:{it['y']}[t2]")
        last = "t2"
        if shop_items:
            di = int(round(h * cfg.get("shop_items_dy", -0.037)))
            bands = []
            prev = di
            for band in geo["shop_bands"] or []:
                y0, y1, dy = band[:3]
                a_, b_ = max(sy, int(h * y0)), min(sy + sh, int(h * y1))
                d = None if dy is None else int(round(h * dy))
                bw = sw if len(band) < 4 else max(2, min(sw, int(w * band[3]) - sx)) // 2 * 2
                if b_ - a_ >= 2:
                    bands.append((a_, b_ - a_, d, prev, bw))
                if d is not None:
                    prev = d
            # base: the whole box at the item-row shift, then each band pasted on at its own shift (4:4:4 keeps odd sizes exact)
            g.append(f"[ls]format=yuv444p,split={len(bands) + 1}" + "".join(f"[lsb{k}]" for k in range(len(bands) + 1)))
            g.append(f"[lsb0]crop={sw}:{sh}:{sx}:{max(0, min(h - sh, sy + di))}[sb0]")
            last_s = "sb0"
            for k, (by, bh, dy, pdy, bw) in enumerate(bands, 1):
                if dy is None:      # stretch the row just above to fill the gap
                    g.append(f"[lsb{k}]crop={bw}:1:{sx}:{max(0, min(h - 1, by - 5 + pdy))},scale={bw}:{bh}[bd{k}]")
                else:
                    g.append(f"[lsb{k}]crop={bw}:{bh}:{sx}:{max(0, min(h - bh, by + dy))}[bd{k}]")
                g.append(f"[{last_s}][bd{k}]overlay=0:{by - sy}[sb{k}]")
                last_s = f"sb{k}"
            g.append(f"[{last_s}]scale={it['w']}:{it['h']},setsar=1[its]")
            g.append(f"[t2][its]overlay={it['x']}:{it['y']}:enable='{in_shop}'[t2s]")
            last = "t2s"
    else:
        g.append("[lc]nullsink")
    if sp:
        px, py, pw, ph_ = sp["src"]
        crop = f"crop={pw}:{ph_}:{px}:{py}"
        if in_shop:   # the spikes row jumps up while the shop is open: read it from there during those times
            shop_y = max(0, py + sp["shop_dy"])
            crop = f"crop={pw}:{ph_}:{px}:'if({in_shop},{shop_y},{py})'"
        g.append(f"[lsp]{crop},scale={sp['w']}:{sp['h']},setsar=1[spk]")
        g.append(f"[{last}][spk]overlay={sp['x']}:{sp['y']}[t2p]")
        last = "t2p"
    if hp:
        g += hp_chain
        g.append(f"[{last}][hpv]overlay={hp['x']}:{hp['y']}{hp_on}[t3]")
        last = "t3"
    g.append(f"[{last}]null[pre]")
    return g


def is_long(wd):
    try:
        return load_meta(wd).get("kind") == "long"
    except Exception:
        return False


def file_label(wd):
    """The name you gave a clip, made safe for a file name ("" if you haven't named it)."""
    try:
        lab = json.loads((Path(wd) / "list.json").read_text(encoding="utf-8")).get("label") or ""
    except (OSError, ValueError):
        lab = ""
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", lab).strip(" .")[:80]


def output_path(cfg, name, label=None):
    """Where the render goes. A clip you named renders as "<your name>.mp4", so it's ready to upload as is."""
    wd = Path(cfg["work_dir"]) / name
    long = is_long(wd)
    sub = UP_DIRS["long"] if long else UP_DIRS["comp"] if name.startswith("comp_") else UP_DIRS["short"]
    lab = file_label(wd) if label is None else label
    plain = Path(cfg["output_dir"]) / sub / f"{name}_{'youtube' if long else 'short'}.mp4"
    if not lab:
        return plain.resolve()
    out = Path(cfg["output_dir"]) / sub / f"{lab}.mp4"
    if label is None and not out.exists() and plain.exists():   # rendered before it was named: give it the name now
        try:
            plain.rename(out)
            if plain.with_suffix(".srt").exists():
                plain.with_suffix(".srt").rename(out.with_suffix(".srt"))
        except OSError:
            return plain.resolve()
    return out.resolve()


def srt_time(t):
    ms = int(round(max(0.0, t) * 1000))
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"


def named_lines(meta, caps):
    """With "names in subtitles" on, put "Name: " in front of a line whenever the speaker changes."""
    if not meta.get("srt_names"):
        return caps
    names, out, last = meta.get("speakers") or [], [], None
    for c in caps:
        k = int(c.get("spk", 0))
        nm = names[k] if k < len(names) and names[k] else f"Speaker {k + 1}"
        out.append({**c, "t": f"{nm}: {c['t'].strip()}"} if k != last else c)
        last = k
    return out


def write_srt(cfg, name):
    """YouTube subtitle file for the edited video: captions that are switched on, timed to the cut video."""
    wd = Path(cfg["work_dir"]) / name
    meta = load_meta(wd)
    dur = probe(cfg, meta["source"])[2]
    caps = remap_captions([c for c in read_captions(wd) if c.get("on", True) and c["t"].strip()],
                          kept(segments_of(meta, dur)))
    caps = named_lines(meta, caps)
    lines = []
    for i, c in enumerate(caps, 1):
        lines += [str(i), f"{srt_time(c['s'])} --> {srt_time(c['e'])}", c["t"].strip(), ""]
    out = output_path(cfg, name).with_suffix(".srt")
    out.write_text("\n".join(lines), encoding="utf-8")
    return out


def stamp(wd, cfg=None):
    meta = load_meta(wd)
    meta.pop("rendered", None)
    style = {k: (cfg or load_cfg()).get(k) for k in DEFAULTS if k.startswith(("caption", "title", "speaker", "stack",
                                                                               "items", "game", "hp", "brand", "shop", "positions", "spikes", "cam"))}
    camera = cfg or load_cfg()
    if camera.get("cam_rect"):
        style["cam_rect"] = camera["cam_rect"]
    if camera.get("cam_fit") == "below":
        style["cam_fit"] = "below"
    blob = json.dumps([read_captions(wd), meta, style, read_shop(wd)], sort_keys=True).encode()
    return hashlib.sha1(blob).hexdigest()


def render(cfg, name, log=print):
    wd = Path(cfg["work_dir"]) / name
    meta = load_meta(wd)
    src = Path(meta["source"])
    if not src.exists():
        raise FileNotFoundError(f"source video missing: {src}")
    w, h, dur, has_audio = probe(cfg, src)
    ks = kept(segments_of(meta, dur))
    if not ks:
        raise ValueError("every part of the clip is cut, nothing to render")
    length = sum(g["e"] - g["s"] for g in ks)
    on_caps = [c for c in read_captions(wd) if c.get("on", True)]
    caps = remap_captions(on_caps, ks)
    layout = meta.get("layout") or cfg["layout"]
    long = meta.get("kind") == "long"
    # hook: a later moment plays first (hard cut), then the clip from its start, so the short loops cleanly
    hk, hl = None, 0.0
    if meta.get("hook") and not long:
        hs = max(0.0, min(dur - 0.3, float(meta["hook"]["s"])))
        hk = {"s": hs, "e": min(dur, hs + float(meta["hook"].get("len", 1.5))), "keep": True, "vol": 1.0}
        hl = hk["e"] - hk["s"]
        caps = remap_captions(on_caps, [hk]) + [{**c, "s": c["s"] + hl, "e": c["e"] + hl} for c in caps]
        length += hl

    def out_ranges(rs):   # source-time ranges -> output time, counting the hook in front
        main = [(a + hl, b + hl) for a, b in remap_ranges(rs, ks)]
        return (remap_ranges(rs, [hk]) if hk else []) + main
    if long:
        layout = "wide"
        (wd / "subs.ass").write_text(build_wide_ass(cfg, [], w, h), encoding="utf-8")   # raw game: no captions
    else:
        (wd / "subs.ass").write_text(build_ass(cfg, caps, meta.get("title", ""), length, layout), encoding="utf-8")

    inputs = ["-i", str(src.resolve())]
    g = []
    if hk:   # its own input: reusing input 0 for an earlier-in-the-output, later-in-the-file part drops frames
        inputs += ["-ss", f"{hk['s']:.3f}", "-t", f"{hl:.3f}", "-i", str(src.resolve())]
        ks = [hk] + ks
    for i, k in enumerate(ks):
        if hk and i == 0:
            g.append("[1:v]setpts=PTS-STARTPTS[v0]")
            if has_audio:
                g.append("[1:a:0]asetpts=PTS-STARTPTS[a0]")
            continue
        g.append(f"[0:v]trim=start={k['s']:.3f}:end={k['e']:.3f},setpts=PTS-STARTPTS[v{i}]")
        if has_audio:
            g.append(f"[0:a:0]atrim=start={k['s']:.3f}:end={k['e']:.3f},asetpts=PTS-STARTPTS,"
                     f"volume={float(k.get('vol', 1.0)):.3f}[a{i}]")
    if has_audio:
        g.append("".join(f"[v{i}][a{i}]" for i in range(len(ks))) + f"concat=n={len(ks)}:v=1:a=1[vc][ac0]")
        g.append("[ac0]loudnorm=I=-14:TP=-1.5:LRA=11[ac]" if meta.get("normalize") else "[ac0]anull[ac]")
    else:
        g.append("".join(f"[v{i}]" for i in range(len(ks))) + f"concat=n={len(ks)}:v=1:a=0[vc]")
    pre = "pre"
    if long:
        g.append("[vc]null[pre]")
        bg = None
    else:
        shop = out_ranges(ensure_shop(cfg, wd, src))
        dead = out_ranges(ensure_dead(cfg, wd, src))
        cam = find_cam(cfg, meta) if meta.get("cam", True) else None
        video = "vc"
        if cam and cam.get("region"):
            g.append("[vc]split=2[gameplay][camcut]")
            video = "gameplay"
        g += layout_graph(cfg, layout, w, h, video, shop, spikes=has_spikes_hud(cfg, wd, src), dead=dead)
        bg = brand_geometry(cfg, layout, meta.get("title", ""))
        if cam:   # each kept part (hook included) cut from the cam recording at the same moment, own input = fast seek
            cg = cam_geometry(cfg, layout, w, h, cam["w"], cam["h"], cam.get("region"))
            if not cam.get("region"):
                parts = []
                for i, k in enumerate(ks):
                    ci = inputs.count("-i")
                    inputs += ["-ss", f"{max(0.0, k['s'] + cam['off']):.3f}", "-t", f"{k['e'] - k['s']:.3f}", "-i", cam["path"]]
                    g.append(f"[{ci}:v]setpts=PTS-STARTPTS[cm{i}]")
                    parts.append(f"[cm{i}]")
                g.append("".join(parts) + f"concat=n={len(parts)}:v=1:a=0[camcut]")
            sx, sy, sw, sh = cg["src"]
            g.append(f"[camcut]crop={sw}:{sh}:{sx}:{sy},scale={cg['w']}:{cg['h']},setsar=1[camv]")
            if "panel_y" in cg:
                g.append(f"[pre]drawbox=x=0:y={cg['panel_y']}:w=iw:h={1920-cg['panel_y']}:color=black:t=fill[panel]")
                pre = "panel"
            g.append(f"[{pre}][camv]overlay={cg['x']}:{cg['y']}:eof_action=pass[precam]")
            pre = "precam"
    if bg and bg["logo"]:
        lg = bg["logo"]
        li = inputs.count("-i")
        inputs += ["-loop", "1", "-i", str(brand_logo_path(cfg))]
        g.append(f"[{li}:v]scale={lg['w']}:{lg['h']},format=rgba[logo]")
        g.append(f"[{pre}][logo]overlay={lg['x']}:{lg['y']}:shortest=1[pre2]")
        g.append("[pre2]ass=subs.ass[v]")
    else:
        g.append(f"[{pre}]ass=subs.ass[v]")

    out = output_path(cfg, name)
    cmd = [cfg["ffmpeg"], "-y", "-v", "error"] + inputs + ["-filter_complex", ";".join(g), "-map", "[v]"]
    if has_audio:
        cmd += ["-map", "[ac]", "-c:a", "aac", "-b:a", "192k", "-ar", "48000"]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            str(out)]
    log(f"rendering {name} ({layout}, {length:.1f}s, {len(ks)} part(s))")
    subprocess.run(cmd, check=True, cwd=wd, **NOWIN)   # cwd so the ass filter gets a plain relative path on Windows
    if long:
        output_path(cfg, name).with_suffix(".srt").unlink(missing_ok=True)
    meta["rendered"] = stamp(wd, cfg)
    save_meta(wd, meta)
    return out


def grid_frame(cfg, src, out, at=None):
    w, h, dur, _ = probe(cfg, src)
    grid = ",".join(f"drawbox=x=iw*{i / 20}:y=0:w=1:h=ih:color=yellow@0.6" for i in range(1, 20))
    grid += "," + ",".join(f"drawbox=x=0:y=ih*{i / 20}:w=iw:h=1:color=yellow@0.6" for i in range(1, 20))
    rect = cfg.get("items_rect")
    if rect:
        grid += f",drawbox=x=iw*{rect[0]}:y=ih*{rect[1]}:w=iw*{rect[2]}:h=ih*{rect[3]}:color=red:t=4"
    sr = cfg.get("spikes_rect")
    if sr and len(sr) == 4:
        grid += f",drawbox=x=iw*{sr[0]}:y=ih*{sr[1]}:w=iw*{sr[2]}:h=ih*{sr[3]}:color=lime:t=4"
    hr = cfg.get("hp_rect")
    if hr:
        grid += f",drawbox=x=iw*{hr[0]}:y=ih*{hr[1]}:w=iw*{hr[2]}:h=ih*{hr[3]}:color=cyan:t=4"
    t = at if at is not None else min(dur / 2, 5)
    subprocess.run([cfg["ffmpeg"], "-y", "-v", "error", "-ss", f"{t:.2f}", "-i", str(src), "-frames:v", "1",
                    "-vf", grid, str(out)], check=True, **NOWIN)
    return out


# ---------- prep ----------

def clip_length(cfg, f):
    st = f.stat()
    key = (str(f), st.st_mtime, st.st_size)
    if key not in _len_cache:
        try:
            _len_cache[key] = probe(cfg, f)[2]
        except Exception:
            _len_cache[key] = None    # unreadable, e.g. a recording that's still being written
    return _len_cache[key]


def is_clip(cfg, f):
    """Folder scans: skip files still being written and anything long enough to be a full recording."""
    try:
        if time.time() - f.stat().st_mtime < 15:
            return False
    except OSError:
        return False
    n = clip_length(cfg, f)
    return n is not None and n <= MAX_CLIP_LEN


def find_clips(cfg, paths):
    if not paths:
        if not cfg["inbox"]:
            sys.exit("Set your clip folder in the app's Settings, or pass files: python shorts.py prep <clip.mp4>")
        paths = [cfg["inbox"]]
    files = []
    for p in paths:
        p = Path(os.path.expandvars(os.path.expanduser(str(p))))
        if p.is_dir():
            files += [f for f in sorted(p.rglob("*")) if f.suffix.lower() in VIDEO_EXT and is_clip(cfg, f)]
        elif p.exists():
            files.append(p)
        else:
            files += [Path(f) for f in glob.glob(str(p))]
    return files


def prep_one(cfg, clip, redo=False, log=print):
    clip = Path(clip)
    name = slug(clip)
    wd = Path(cfg["work_dir"]) / name
    if (wd / "clip.json").exists() and read_captions(wd) and not redo:
        return name, False
    wd.mkdir(parents=True, exist_ok=True)
    log(f"transcribing {clip.name}")
    long = is_long(wd)
    write_captions(wd, transcribe(cfg, clip, long=long, log=log))
    meta = load_meta(wd) if (wd / "clip.json").exists() else {}
    if meta.get("kind") == "source":   # was only a compilation source, now it's a short too
        meta.pop("kind")
    if long:
        return name, True
    meta["source"] = str(clip.resolve())
    meta.setdefault("title", "")
    meta.setdefault("layout", cfg["layout"])
    save_meta(wd, meta)
    log(f"checking {clip.name} for shop screens")
    (wd / "shop2.json").write_text(json.dumps(detect_shop(cfg, clip)))
    (wd / "dead.json").write_text(json.dumps(detect_dead(cfg, clip)))
    return name, True


# ---------- CLI ----------

def main():
    p = argparse.ArgumentParser(description="cliplock")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("prep")
    s.add_argument("paths", nargs="*")
    s.add_argument("--redo", action="store_true")
    r = sub.add_parser("render")
    r.add_argument("names", nargs="*")
    r.add_argument("--force", action="store_true")
    f = sub.add_parser("frame")
    f.add_argument("clip")
    a = p.parse_args()
    cfg = load_cfg()
    if a.cmd == "prep":
        n = sum(prep_one(cfg, c, a.redo)[1] for c in find_clips(cfg, a.paths))
        print(f"{n} clip(s) prepped.")
    elif a.cmd == "render":
        names = a.names or sorted(p.name for p in Path(cfg["work_dir"]).iterdir() if (p / "clip.json").exists())
        for n in names:
            wd = Path(cfg["work_dir"]) / n
            if a.names or a.force or load_meta(wd).get("rendered") != stamp(wd, cfg):
                print(f"  -> {render(cfg, n)}")
    else:
        out = grid_frame(cfg, a.clip, Path(cfg["work_dir"]) / f"grid_{slug(a.clip)}.png")
        print(f"Saved {out}")


if __name__ == "__main__":
    main()
