"""cliplock: local app for turning clips into captioned shorts.  Run: python app.py  (or double-click cliplock.bat)"""
import json
import math
import uuid
import re
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path

from flask import Flask, abort, jsonify, request, send_file
from werkzeug.utils import secure_filename

import shorts

app = Flask(__name__)
UI = Path(__file__).with_name("ui.html")
VERSION = "v" + ((Path(__file__).with_name("VERSION").read_text().strip()) if Path(__file__).with_name("VERSION").exists() else "?")

jobs = []                 # newest last: {id, kind, name, status, msg, t}
job_q = queue.Queue()
quick_q = queue.Queue()   # quick checks (shop / death screens) don't wait behind a line of transcriptions
QUICK = {"shop check"}
_lock = threading.Lock()


def cfg():
    return shorts.load_cfg()


def add_job(kind, name, fn):
    with _lock:
        j = {"id": len(jobs) + 1, "kind": kind, "name": name, "status": "queued", "msg": "", "t": time.time()}
        jobs.append(j)
    (quick_q if kind in QUICK else job_q).put((j, fn))
    return j


def run_jobs(q):
    while True:
        j, fn = q.get()
        if j["status"] == "cancelled":   # its clip was removed while it waited
            continue
        j["status"] = "running"
        try:
            fn(j)
            j["status"] = "done"
        except subprocess.CalledProcessError as e:
            j["status"], j["msg"] = "error", f"ffmpeg failed: {e}"
        except Exception as e:  # surface every failure in the UI instead of killing the worker
            j["status"], j["msg"] = "error", str(e)


def posted_from_done_names(c):
    """Clips you'd named "done", "done2"... were marked as posted by name: make them Posted and drop the name."""
    for p in Path(c["work_dir"]).iterdir():
        lm = list_meta(p) if p.is_dir() else {}
        if not re.fullmatch(r"done\s*\d*", (lm.get("label") or "").strip(), re.I):
            continue
        named = shorts.output_path(c, p.name)
        lm["label"], lm["posted"] = "", True
        (p / "list.json").write_text(json.dumps(lm), encoding="utf-8")
        plain = shorts.output_path(c, p.name, label="")
        try:
            if named.exists() and not plain.exists():
                named.rename(plain)
        except OSError:
            pass


def worker():
    try:
        shorts.migrate_library(cfg())
        posted_from_done_names(cfg())
    except Exception:
        pass
    try:
        resume_queue()
    except Exception:
        pass
    run_jobs(job_q)


def start_workers():
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=run_jobs, args=(quick_q,), daemon=True).start()


def wd(name):
    p = Path(cfg()["work_dir"]) / name
    if not (p / "clip.json").exists():
        abort(404)
    return p


def list_meta(p):
    """Favorite / display name live apart from clip.json so they never mark a short as edited."""
    f = Path(p) / "list.json"
    try:
        return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
    except ValueError:
        return {}


def clip_info(c, name):
    p = Path(c["work_dir"]) / name
    meta = shorts.load_meta(p)
    lm = list_meta(p)
    out = shorts.output_path(c, name)
    rendered = out.exists() and meta.get("rendered") == shorts.stamp(p, c)
    return {"name": name, "source": meta["source"], "title": meta.get("title", ""), "layout": meta.get("layout"),
            "normalize": bool(meta.get("normalize")), "has_output": out.exists(),
            "up_to_date": rendered, "output": str(out), "mtime": (p / "clip.json").stat().st_mtime,
            "fav": bool(lm.get("fav")), "posted": bool(lm.get("posted")), "label": lm.get("label") or "", "long": meta.get("kind") == "long",
            "comp": meta.get("kind") == "comp", "thumb_t": thumb_time(c, meta), "recorded": recorded(meta)}


def recorded(meta):
    try:
        return shorts.recorded_at(Path(meta["source"]))
    except Exception:
        return None


def cam_geo(c, meta, w, h):
    cam = shorts.find_cam(c, meta)
    return {lay: shorts.cam_geometry(c, lay, w, h, cam["w"], cam["h"], cam.get("region")) for lay in ("crop", "stack")} if cam else None


def cam_info(c, meta):
    cam = shorts.find_cam(c, meta)
    return {"off": cam["off"], "w": cam["w"], "h": cam["h"], "embedded": bool(cam.get("region")), "file": Path(cam["path"]).name} if cam else None


def thumb_time(c, meta):
    """A frame from the middle of the part you kept, for the library card."""
    try:
        dur = shorts.probe(c, Path(meta["source"]))[2]
        ks = shorts.kept(shorts.segments_of(meta, dur))
        if meta.get("kind") == "long":
            return round(min(dur / 2, 300.0), 1)
        g = ks[0] if ks else {"s": 0.0, "e": dur}
        return round((g["s"] + g["e"]) / 2, 1)
    except Exception:
        return 1.0


def busy_names():
    return {j["name"] for j in jobs if j["status"] in ("queued", "running")}


# ---------- pages & state ----------

@app.get("/")
def index():
    r = send_file(UI, max_age=0)
    r.headers["Cache-Control"] = "no-store"
    return r


@app.post("/api/shutdown")
def shutdown():
    # lets a freshly launched cliplock.bat replace an older copy that's still running
    threading.Timer(0.3, lambda: os._exit(0)).start()
    return jsonify({"ok": True})


@app.get("/api/state")
def state():
    c = cfg()
    names = [p.name for p in Path(c["work_dir"]).iterdir() if (p / "clip.json").exists() and not is_source(p)]
    clips = sorted((clip_info(c, n) for n in names), key=lambda x: x["mtime"], reverse=True)
    pending = 0
    if c["inbox"] and Path(c["inbox"]).exists():
        pending = len(inbox_new(c))
    # clips that were added but are still waiting for / going through transcription, so they don't seem to vanish
    have = set(names)
    working = [{"name": j["name"], "kind": j["kind"], "status": j["status"], "msg": j.get("msg", "")}
               for j in jobs if j["status"] in ("queued", "running") and j["name"] not in have
               and j["kind"] in ("transcribe", "game", "compile")]
    return jsonify({"config": c, "clips": clips, "jobs": jobs[-12:], "busy": sorted(busy_names()),
                    "working": working, "inbox_pending": pending, "base": str(shorts.BASE), "version": VERSION})


# ---------- adding clips ----------

def _qfile():
    return Path(cfg()["work_dir"]) / "_queue.json"


def _queue_edit(fn):
    with _lock:
        f = _qfile()
        try:
            q = json.loads(f.read_text(encoding="utf-8")) if f.exists() else []
        except ValueError:
            q = []
        q = fn(q)
        f.write_text(json.dumps(q), encoding="utf-8")


def queue_prep(c, path, redo=False):
    """Transcription jobs are also written to _queue.json, so closing the app mid-batch doesn't lose them:
    whatever wasn't finished is picked back up the next time cliplock starts."""
    name, path = shorts.slug(path), str(path)
    _queue_edit(lambda q: q + [{"path": path, "redo": redo}] if all(x["path"] != path for x in q) else q)

    def run(j):
        shorts.prep_one(cfg(), path, redo, log=lambda m: j.update(msg=m))
        _queue_edit(lambda q: [x for x in q if x["path"] != path])
    return add_job("transcribe", name, run)


def resume_queue():
    f = _qfile()
    try:
        q = json.loads(f.read_text(encoding="utf-8")) if f.exists() else []
    except ValueError:
        q = []
    for x in q:
        if Path(x["path"]).exists():
            queue_prep(cfg(), x["path"], x.get("redo", False))
        else:
            _queue_edit(lambda q2: [y for y in q2 if y["path"] != x["path"]])


def is_source(p):
    """A clip folder made only so a compilation can use a moment from it (Clip this in Pick clips): not a short."""
    try:
        return json.loads((Path(p) / "clip.json").read_text(encoding="utf-8")).get("kind") == "source"
    except (OSError, ValueError):
        return False


def inbox_new(c, have=None):
    """Clips in the clip folder that haven't been added yet and weren't hidden, newest first."""
    if have is None:     # only finished clips: a folder left half-made by a closed app doesn't count as added
        have = {p.name for p in Path(c["work_dir"]).iterdir() if (p / "clip.json").exists() and not is_source(p)}
    have = set(have) | busy_names()     # queued/transcribing ones count as added
    hidden = set(c.get("inbox_hidden") or [])
    files = [f for f in shorts.find_clips(c, [c["inbox"]]) if shorts.slug(f) not in have and f.name not in hidden]
    return sorted(files, key=lambda f: f.stat().st_mtime, reverse=True)


def in_inbox(c, raw):
    """A file inside the clip folder or the recordings folder (the only places the picker may serve from)."""
    try:
        f = Path(raw).resolve()
    except OSError:
        return None
    for root in (c.get("inbox"), c.get("recordings")):
        if not root:
            continue
        try:
            f.relative_to(Path(root).resolve())
            return f if f.is_file() else None
        except (ValueError, OSError):
            continue
    return None


def rec_root(c):
    return c.get("recordings") or c.get("inbox")


@app.get("/api/inbox")
def inbox_list():
    c = cfg()
    if not c["inbox"] or not Path(c["inbox"]).exists():
        return jsonify({"error": "Set your Statlocker clip folder in Settings first."}), 400
    out = []
    for f in inbox_new(c):
        st = f.stat()
        out.append({"path": str(f), "name": f.stem, "mtime": st.st_mtime, "size": st.st_size, "recorded": shorts.recorded_at(f),
                    "duration": shorts.clip_length(c, f)})
    return jsonify(out)


@app.get("/api/recordings")
def recordings():
    c = cfg()
    root = rec_root(c)
    if not root or not Path(root).exists():
        return jsonify({"error": "Set your recordings folder in Settings first."}), 400
    games_dir = shorts.games_dir(c).resolve()
    out = []
    for f in Path(root).rglob("*"):
        if f.suffix.lower() not in shorts.VIDEO_EXT or games_dir in f.resolve().parents:
            continue
        try:
            st = f.stat()
            if time.time() - st.st_mtime < 15:
                continue   # still being written
        except OSError:
            continue
        n = shorts.clip_length(c, f)
        if n and n >= shorts.GAME_MIN:
            out.append({"path": str(f), "name": f.stem, "mtime": st.st_mtime, "duration": n})
    return jsonify(sorted(out, key=lambda x: x["mtime"], reverse=True))


@app.post("/api/recordings/scan")
def recordings_scan():
    c = cfg()
    f = in_inbox(c, (request.get_json(force=True) or {}).get("path", ""))
    if not f:
        return jsonify({"error": "That recording isn't in your recordings folder."}), 400
    games = shorts.scan_games(c, f)
    have = {p.name for p in Path(c["work_dir"]).iterdir()}
    base = shorts.slug(f)[:48]
    for i, g in enumerate(games, 1):
        g["n"] = i
        g["added"] = f"{base}_game{i}" in have
    return jsonify(games)


@app.post("/api/games/add")
def games_add():
    c = cfg()
    b = request.get_json(force=True) or {}
    f = in_inbox(c, b.get("path", ""))
    if not f:
        return jsonify({"error": "That recording isn't in your recordings folder."}), 400
    n = 0
    for g in b.get("games") or []:
        name = f"{shorts.slug(f)[:48]}_game{int(g['n'])}"
        add_job("game", name, lambda j, g=g: shorts.prep_game(cfg(), f, float(g["s"]), float(g["e"]), int(g["n"]),
                                                            log=lambda m: j.update(msg=m)))
        n += 1
    return jsonify({"queued": n})


@app.post("/api/clip/<name>/srt")
def export_srt(name):
    wd(name)
    out = shorts.write_srt(cfg(), name)
    return jsonify({"path": str(out)})


@app.get("/media/inbox")
def media_inbox():
    f = in_inbox(cfg(), request.args.get("path", ""))
    if not f:
        abort(404)
    return send_file(f, conditional=True, max_age=0)


@app.get("/media/inbox-thumb")
def media_inbox_thumb():
    c = cfg()
    f = in_inbox(c, request.args.get("path", ""))
    if not f:
        abort(404)
    d = Path(c["work_dir"]) / "_thumbs"     # inside the work folder: gitignored and kept by updates
    d.mkdir(exist_ok=True)
    st = f.stat()
    at = request.args.get("t", type=float)
    out = d / f"{shorts.slug(f)}_{int(st.st_mtime)}{'' if at is None else '_' + str(int(at))}.jpg"
    if not out.exists():
        n = shorts.clip_length(c, f) or 4
        t = n * 0.4 if at is None else max(0.0, min(n - 1, at))
        subprocess.run([c["ffmpeg"], "-v", "error", "-y", "-ss", f"{t:.2f}", "-i", str(f), "-frames:v", "1",
                        "-vf", "scale=320:-2", "-q:v", "5", str(out)], **shorts.NOWIN)
    if not out.exists():
        abort(404)
    return send_file(out, max_age=86400)


@app.post("/api/scan")
def scan():
    """Add the picked clips (or every new one if none are given); optionally hide some so they stop showing up."""
    c = cfg()
    if not c["inbox"]:
        return jsonify({"error": "Set your Statlocker clip folder in Settings first."}), 400
    b = request.get_json(silent=True) or {}
    if b.get("hide"):
        shorts.save_cfg({"inbox_hidden": sorted(set(c.get("inbox_hidden") or []) | {Path(p).name for p in b["hide"]})})
    if "paths" in b:
        new = [f for f in (in_inbox(c, p) for p in b["paths"]) if f]
    else:
        new = inbox_new(c)
    for f in new:
        queue_prep(c, f)
    return jsonify({"queued": len(new)})


@app.post("/api/inbox/source")
def inbox_source():
    """Clip this / + Compilation straight from Pick clips: register the file as a compilation source without making
    it a short (no transcription now; its moments get captions when the compilation is built)."""
    c = cfg()
    f = in_inbox(c, (request.get_json(silent=True) or {}).get("path", ""))
    if not f:
        return jsonify({"error": "Not in your clip folder"}), 400
    name = shorts.slug(f)
    p = Path(c["work_dir"]) / name
    if not (p / "clip.json").exists():
        p.mkdir(parents=True, exist_ok=True)
        shorts.save_meta(p, {"source": str(f.resolve()), "kind": "source", "title": "", "layout": c["layout"]})
        shorts.write_captions(p, [])
    return jsonify({"name": name})


@app.post("/api/import")
def import_path():
    c = cfg()
    raw = (request.get_json(force=True).get("path") or "").strip().strip('"')
    files = shorts.find_clips(c, [raw]) if raw else []
    if not files:
        return jsonify({"error": f"No video found at {raw}"}), 400
    for f in files:
        queue_prep(c, f)
    return jsonify({"queued": len(files)})


@app.post("/api/upload")
def upload():
    c = cfg()
    n = 0
    for f in request.files.getlist("files"):
        name = secure_filename(f.filename or "")
        if Path(name).suffix.lower() not in shorts.VIDEO_EXT:
            continue
        dst = Path(c["upload_dir"]) / name
        f.save(dst)
        queue_prep(c, dst)
        n += 1
    return jsonify({"queued": n})


# ---------- one clip ----------

@app.get("/api/clip/<name>")
def get_clip(name):
    p = wd(name)
    c = cfg()
    info = clip_info(c, name)
    meta = shorts.load_meta(p)
    try:
        w, h, dur, has_audio = shorts.probe(c, meta["source"])
    except Exception:
        return jsonify({**info, "error": "source video missing or unreadable"}), 200
    info.update(captions=shorts.read_captions(p), segments=shorts.segments_of(meta, dur), duration=dur,
                width=w, height=h, has_audio=has_audio, stack=shorts.stack_geometry(c, w, h, shorts.has_spikes_hud(c, p, meta["source"])),
                hp={lay: shorts.hp_geometry(c, lay, w, h) for lay in ("crop", "stack")},
                camgeo=cam_geo(c, meta, w, h),
                brand={lay: shorts.brand_geometry(c, lay, meta.get("title", "")) for lay in ("crop", "stack")},
                shop=shorts.read_shop(p), dead=shorts.read_dead(p), spikes=shorts.has_spikes_hud(c, p, meta["source"]), kind=meta.get("kind", "short"), comp=meta.get("comp"), burn=bool(meta.get("burn")), hook=meta.get("hook"), cam=cam_info(c, meta),
                cam_on=meta.get("cam", True), cam_offset=float(meta.get("cam_offset") or 0), speakers=meta.get("speakers") or [], srt_names=bool(meta.get("srt_names")),
                suggest=json.loads((p / "suggest.json").read_text()) if (p / "suggest.json").exists() else [],
                srt=str(shorts.output_path(c, name).with_suffix(".srt")), output_path=str(shorts.output_path(c, name)))
    if meta.get("kind") == "long" and (info["shop"] is None or info["dead"] is None):
        # full games have no short layout: nothing to check (scanning a 40 minute game for the shop took ages)
        (p / "shop2.json").write_text("[]"); (p / "dead.json").write_text("[]")
        info["shop"], info["dead"] = [], []
    if (info["shop"] is None or info["dead"] is None) and name not in busy_names():
        src = meta["source"]
        add_job("shop check", name, lambda j: (shorts.ensure_dead(c, p, src), shorts.ensure_shop(c, p, src)))
    return jsonify(info)


@app.post("/api/clip/<name>")
def save_clip(name):
    p = wd(name)
    b = request.get_json(force=True)
    meta = shorts.load_meta(p)
    for k in ("title", "layout"):
        if k in b:
            meta[k] = b[k]
    if "normalize" in b:
        meta["normalize"] = bool(b["normalize"])
    if "spikes" in b:     # per-clip override of the spikes panel (None = decide by recording date)
        meta["spikes"] = None if b["spikes"] is None else bool(b["spikes"])
    if "burn" in b:
        meta["burn"] = bool(b["burn"])
    if "srt_names" in b:
        meta["srt_names"] = bool(b["srt_names"])
    if "speakers" in b:   # names for speaker 1, 2, 3... on this clip
        meta["speakers"] = [str(x).strip()[:40] for x in b["speakers"]][:30]
    if "suggest" in b:   # suggestions the user dismissed or applied are dropped from the list
        (p / "suggest.json").write_text(json.dumps([[float(x), float(y)] for x, y in b["suggest"]]))
    if "cam" in b:
        meta["cam"] = bool(b["cam"])
    if "cam_offset" in b:
        meta["cam_offset"] = round(max(-30.0, min(30.0, float(b["cam_offset"] or 0))), 2)
    if "hook" in b:   # a later moment played first so the short loops: {"s": source time, "len": seconds}
        hk = b["hook"]
        if hk:
            meta["hook"] = {"s": round(max(0.0, float(hk["s"])), 3), "len": round(max(0.3, min(6.0, float(hk.get("len", 1.5)))), 2)}
        else:
            meta.pop("hook", None)
    if "segments" in b:
        segs = sorted(({"s": round(float(g["s"]), 3), "e": round(float(g["e"]), 3), "keep": bool(g.get("keep", True)),
                        "vol": round(max(0.0, min(4.0, float(g.get("vol", 1)))), 2)} for g in b["segments"]),
                      key=lambda g: g["s"])
        meta["segments"] = [g for g in segs if g["e"] - g["s"] > 0.01]
        meta.pop("start", None)
        meta.pop("end", None)
    shorts.save_meta(p, meta)
    if "captions" in b:
        shorts.write_captions(p, b["captions"])
    return jsonify(clip_info(cfg(), name))


@app.get("/api/clip/<name>/geometry")
def clip_geometry(name):
    """Layout boxes for the live preview, recomputed after a style change or a title edit."""
    c = cfg()
    p = wd(name)
    meta = shorts.load_meta(p)
    w, h, _, _ = shorts.probe(c, meta["source"])
    title = request.args.get("title", meta.get("title", ""))
    return jsonify({"cam": cam_info(c, meta), "camgeo": cam_geo(c, meta, w, h),
                    "stack": shorts.stack_geometry(c, w, h, shorts.has_spikes_hud(c, p, meta["source"])),
                    "hp": {lay: shorts.hp_geometry(c, lay, w, h) for lay in ("crop", "stack")},
                    "brand": {lay: shorts.brand_geometry(c, lay, title) for lay in ("crop", "stack")}})


@app.post("/api/clip/<name>/render")
def render_clip(name):
    wd(name)
    add_job("render", name, lambda j: shorts.render(cfg(), name, log=lambda m: j.update(msg=m)))
    return jsonify({"ok": True})


@app.post("/api/clip/<name>/moment")
def create_moment(name):
    c = cfg()
    meta = shorts.load_meta(wd(name))
    src = meta["source"]
    duration = shorts.probe(c, src)[2]
    body = request.get_json() or {}
    try:
        start, end = float(body["s"]), float(body["e"])
    except (KeyError, TypeError, ValueError):
        return jsonify(error="Enter a start and end time in seconds."), 400
    if not (math.isfinite(start) and math.isfinite(end) and 0 <= start < end <= duration + 0.01):
        return jsonify(error="Choose a section inside the video with the end after the start."), 400
    end = min(end, duration)
    if end - start < 0.05:
        return jsonify(error="Choose at least 0.05 seconds of video."), 400
    folder = Path(c["work_dir"]) / "_moments"
    folder.mkdir(exist_ok=True)
    clip = folder / f"moment_{name[:28]}_{int(start)}s_{uuid.uuid4().hex[:8]}.mp4"
    try:
        subprocess.run([c["ffmpeg"], "-nostdin", "-v", "error", "-ss", str(start), "-i", src,
                        "-t", str(end - start), "-map", "0:v:0", "-map", "0:a?", "-c:v", "libx264",
                        "-preset", "veryfast", "-crf", "17", "-c:a", "aac", "-b:a", "192k",
                        str(clip)], check=True, **shorts.NOWIN)
        recorded_end = shorts.recorded_at(src) - duration + end
        os.utime(clip, (time.time(), recorded_end))
    except Exception:
        clip.unlink(missing_ok=True)
        raise
    queue_prep(c, clip)
    return jsonify(name=clip.stem)


@app.post("/api/clip/<name>/retranscribe")
def retranscribe(name):
    p = wd(name)
    src = shorts.load_meta(p)["source"]
    queue_prep(cfg(), Path(src), redo=True)
    return jsonify({"ok": True})


def trash_dir():
    d = Path(cfg()["work_dir"]) / "_trash"
    d.mkdir(exist_ok=True)
    return d


def soft_remove(c, name):
    """Move the clip's work folder to _trash (so Undo can bring it back). The source video and rendered short stay."""
    p = Path(c["work_dir"]) / name
    src = Path(shorts.load_meta(p).get("source", ""))
    dest = trash_dir() / name
    if dest.exists():
        shutil.rmtree(dest)
    shutil.move(str(p), str(dest))
    if c.get("inbox") and in_inbox(c, src):   # don't offer it again in Pick clips
        shorts.save_cfg({"inbox_hidden": sorted(set(cfg().get("inbox_hidden") or []) | {src.name})})


def empty_trash(keep=()):
    for d in trash_dir().iterdir():
        if d.name not in keep:
            shutil.rmtree(d, ignore_errors=True)


@app.delete("/api/clip/<name>")
def remove_clip(name):
    wd(name)
    if name in busy_names():
        return jsonify({"error": "busy"}), 409
    empty_trash()
    soft_remove(cfg(), name)
    return jsonify({"ok": True, "done": [name]})


@app.post("/api/clips/restore")
def restore_clips():
    c = cfg()
    back = []
    for n in (request.get_json(force=True) or {}).get("names") or []:
        t, p = trash_dir() / n, Path(c["work_dir"]) / n
        if t.is_dir() and not p.exists():
            shutil.move(str(t), str(p))
            src = Path(shorts.load_meta(p).get("source", ""))
            hidden = set(cfg().get("inbox_hidden") or [])
            if src.name in hidden:
                shorts.save_cfg({"inbox_hidden": sorted(hidden - {src.name})})
            back.append(n)
    return jsonify({"restored": back})


@app.post("/api/clips/bulk")
def bulk():
    """Act on several clips at once: fav, unfav, render, remove, rename (one clip, with label)."""
    c = cfg()
    b = request.get_json(force=True)
    act, names = b.get("action"), [n for n in b.get("names") or [] if (Path(c["work_dir"]) / n / "clip.json").exists()]
    busy, done, skipped = busy_names(), [], []
    for n in names:
        p = Path(c["work_dir"]) / n
        if act in ("post", "unpost"):
            lm = list_meta(p)
            lm["posted"] = act == "post"
            (p / "list.json").write_text(json.dumps(lm), encoding="utf-8")
            continue
        if act in ("fav", "unfav", "rename"):
            lm = list_meta(p)
            if act == "rename":
                new = (b.get("label") or "").strip()[:80]
                safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", new).strip(" .")[:80]
                # the render is named after the clip, so two clips can't share a name
                if safe and any(shorts.file_label(q).lower() == safe.lower() for q in Path(c["work_dir"]).iterdir()
                                if q.is_dir() and q.name != n):
                    return jsonify({"error": f'Another clip is already called "{new}"'}), 400
                old = shorts.output_path(c, n)
                lm["label"] = new
                nxt = shorts.output_path(c, n, label=safe)
                if old != nxt and old.exists() and not nxt.exists():   # rename the rendered file too
                    try:
                        old.rename(nxt)
                        if old.with_suffix(".srt").exists():
                            old.with_suffix(".srt").rename(nxt.with_suffix(".srt"))
                    except OSError:
                        pass
            else:
                lm["fav"] = act == "fav"
            (p / "list.json").write_text(json.dumps(lm), encoding="utf-8")
        elif act == "render":
            add_job("render", n, lambda j, n=n: shorts.render(cfg(), n, log=lambda m: j.update(msg=m)))
        elif act == "remove":
            if n in busy:
                # waiting in line: just drop the job. Quick checks can go mid-run. A render or transcription that's
                # running has to finish first.
                mine = [j for j in jobs if j["name"] == n and j["status"] in ("queued", "running")]
                if any(j["status"] == "running" and j["kind"] not in QUICK for j in mine):
                    skipped.append(n)
                    continue
                for j in mine:
                    j["status"] = "cancelled"
                _queue_edit(lambda q, n=n: [x for x in q if shorts.slug(x.get("path", "")) != n])
            if not done:
                empty_trash()     # only the latest removal can be undone
            soft_remove(c, n)
        done.append(n)
    return jsonify({"done": done, "skipped": skipped})


# ---------- compilations ----------
def comp_view(c, comps):
    names = {p.name for p in Path(c["work_dir"]).iterdir() if (p / "clip.json").exists()}
    labels = {}
    out = []
    for cid, comp in comps.items():
        ms = []
        for m in comp.get("moments") or []:
            if m["clip"] not in labels:
                labels[m["clip"]] = (list_meta(Path(c["work_dir"]) / m["clip"]).get("label") or m["clip"]) if m["clip"] in names else m["clip"]
            also = [o.get("name") for oid, o in comps.items() if oid != cid and any(
                x["clip"] == m["clip"] and x["s"] < m["e"] and x["e"] > m["s"] for x in o.get("moments") or [])]
            ms.append({**m, "label": labels[m["clip"]], "missing": m["clip"] not in names, "also": also})
        clip = shorts.comp_clip_name(cid)
        out.append({"id": cid, "name": comp.get("name", ""), "moments": ms, "created": comp.get("created", 0),
                    "clip": clip if clip in names else None,
                    "stale": clip in names and comp.get("built") != shorts.stable_moments(comp.get("moments") or [])})
    return sorted(out, key=lambda x: -x["created"])


@app.get("/api/comps")
def comps_list():
    c = cfg()
    return jsonify(comp_view(c, shorts.load_comps(c)))


@app.post("/api/comps")
def comps_new():
    c = cfg()
    comps = shorts.load_comps(c)
    cid = f"{int(time.time() * 1000) % 10 ** 10:x}"
    name = ((request.get_json(silent=True) or {}).get("name") or "").strip() or f"Compilation {len(comps) + 1}"
    comps[cid] = {"name": name[:80], "moments": [], "created": time.time()}
    shorts.save_comps(c, comps)
    return jsonify({"id": cid})


@app.post("/api/comps/<cid>")
def comps_update(cid):
    c = cfg()
    comps = shorts.load_comps(c)
    if cid not in comps:
        abort(404)
    b = request.get_json(force=True) or {}
    if "name" in b:
        comps[cid]["name"] = str(b["name"]).strip()[:80] or comps[cid]["name"]
    if "moments" in b:
        comps[cid]["moments"] = [{"id": m.get("id") or f"m{int(time.time() * 1e6) % 10 ** 9:x}{i}", "clip": m["clip"],
                                  "s": round(float(m["s"]), 3), "e": round(float(m["e"]), 3)}
                                 for i, m in enumerate(b["moments"]) if float(m["e"]) - float(m["s"]) > 0.2]
    shorts.save_comps(c, comps)
    return jsonify({"ok": True})


@app.delete("/api/comps/<cid>")
def comps_delete(cid):
    c = cfg()
    comps = shorts.load_comps(c)
    comps.pop(cid, None)
    shorts.save_comps(c, comps)
    return jsonify({"ok": True})


@app.post("/api/comps/<cid>/add")
def comps_add(cid):
    """Add moments: [{clip, s, e}] from Clip this, or [{clip}] for whole clips (their kept part)."""
    c = cfg()
    comps = shorts.load_comps(c)
    if cid not in comps:
        abort(404)
    added = 0
    for m in (request.get_json(force=True) or {}).get("moments") or []:
        wd(m["clip"])
        s, e = (float(m["s"]), float(m["e"])) if "s" in m else shorts.kept_range(c, m["clip"])
        if e - s > 0.2:
            comps[cid]["moments"].append({"id": f"m{int(time.time() * 1e6) % 10 ** 9:x}{added}", "clip": m["clip"],
                                          "s": round(s, 3), "e": round(e, 3)})
            added += 1
    shorts.save_comps(c, comps)
    return jsonify({"added": added, "name": comps[cid]["name"]})


@app.post("/api/comps/<cid>/build")
def comps_build(cid):
    c = cfg()
    if cid not in shorts.load_comps(c):
        abort(404)
    name = shorts.comp_clip_name(cid)
    if name in busy_names():
        return jsonify({"error": "Already building"}), 409
    add_job("compile", name, lambda j: shorts.build_comp(cfg(), cid, log=lambda m: j.update(msg=m)))
    return jsonify({"clip": name})


@app.get("/media/thumb/<name>")
def media_thumb(name):
    """A small still of a clip's source at time t (cached), for compilation moments."""
    c = cfg()
    src = Path(shorts.load_meta(wd(name))["source"])
    t = max(0.0, request.args.get("t", 1.0, type=float))
    d = Path(c["work_dir"]) / "_thumbs"
    d.mkdir(exist_ok=True)
    out = d / f"{name}_{int(src.stat().st_mtime)}_{t:.1f}.jpg"
    if not out.exists():
        subprocess.run([c["ffmpeg"], "-v", "error", "-y", "-ss", f"{t:.2f}", "-i", str(src), "-frames:v", "1",
                        "-vf", "scale=320:-2", "-q:v", "5", str(out)], **shorts.NOWIN)
    if not out.exists():
        abort(404)
    return send_file(out, max_age=86400)


@app.get("/media/source/<name>")
def media_source(name):
    return send_file(shorts.load_meta(wd(name))["source"], conditional=True, max_age=0)


@app.get("/media/cam/<name>")
def media_cam(name):
    cam = shorts.find_cam(cfg(), shorts.load_meta(wd(name)))
    if not cam:
        abort(404)
    return send_file(cam["path"], conditional=True, max_age=0)


@app.get("/media/output/<name>")
def media_output(name):
    out = shorts.output_path(cfg(), name)
    if not out.exists():
        abort(404)
    return send_file(out, mimetype="video/mp4", conditional=True, max_age=0)


# ---------- settings ----------

@app.get("/media/brand-logo")
def brand_logo():
    p = shorts.brand_logo_path(cfg())
    if not p:
        abort(404)
    return send_file(p, max_age=0)


@app.post("/api/brand-logo")
def upload_brand_logo():
    f = request.files.get("file")
    if not f or Path(f.filename or "").suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp"):
        return jsonify({"error": "Pick a PNG (transparent background looks best)"}), 400
    dst = shorts.BASE / ("brand_logo" + Path(f.filename).suffix.lower())
    f.save(dst)
    shorts.save_cfg({"brand_logo": dst.name})
    return jsonify(cfg())

@app.post("/api/config")
def set_config():
    b = request.get_json(force=True)
    allowed = {"inbox", "layout", "whisper_model", "max_words", "caption_upper", "caption_font", "caption_size",
               "speaker_colors", "caption_highlight", "caption_outline", "caption_outline_w", "caption_y",
               "title_font", "title_size", "title_color", "title_outline", "stack_bg", "items_rect", "items_fit", "hp_rect", "hp_height", "hp_layouts",
               "brand_enabled", "brand_text", "brand_size", "brand_pos", "hp_side", "shop_detect", "positions", "title_italic", "shop_items_dy", "shop_bands", "shop_bands_old", "spikes_rect", "spikes_shop_dy", "title_y_crop", "title_fade", "looks", "look", "saved", "recordings", "clip_len", "players", "game_tail", "library", "cam_dir", "cam_width", "cam_shape", "cam_offset"}
    allowed.update(("cam_rect", "cam_fit"))
    region = b.get("cam_rect", [])
    if region != []:
        if not (isinstance(region, list) and len(region) == 4 and
                all(isinstance(n, (float, int)) and 0 <= n <= 1 for n in region) and
                region[2] > 0 and region[3] > 0 and region[0]+region[2] <= 1.000001 and region[1]+region[3] <= 1.000001):
            return jsonify(error="Draw the facecam inside the source frame."), 400
    shorts.save_cfg({k: v for k, v in b.items() if k in allowed})
    return jsonify(cfg())


@app.get("/api/fonts")
def fonts():
    return jsonify(shorts.installed_fonts())


@app.get("/api/defaults")
def look_defaults():
    return jsonify({k: shorts.DEFAULTS[k] for k in shorts.LOOK_KEYS if k in shorts.DEFAULTS})


@app.get("/api/frame/<name>")
def frame(name):
    c = cfg()
    if "rect" in request.args:
        c["items_rect"] = json.loads(request.args["rect"])
    if "hp" in request.args:
        c["hp_rect"] = json.loads(request.args["hp"])
    meta = shorts.load_meta(wd(name))
    out = Path(c["work_dir"]) / name / "grid.png"
    shorts.grid_frame(c, meta["source"], out, float(request.args.get("t", 3)))
    return send_file(out, mimetype="image/png", max_age=0)


@app.post("/api/open")
def open_folder():
    what = request.get_json(force=True).get("what", "output")
    c = cfg()
    folder = {"output": c["output_dir"], "library": c["library"], "work": c["work_dir"], "inbox": c["inbox"] or c["upload_dir"]}[what]
    if sys.platform.startswith("win"):
        os.startfile(folder)  # noqa
    else:
        subprocess.Popen(["xdg-open" if sys.platform.startswith("linux") else "open", folder])
    return jsonify({"ok": True})


@app.post("/api/reveal/<name>")
def reveal(name):
    """Open the folder with the rendered video selected, ready to drag into YouTube or wherever."""
    out = shorts.output_path(cfg(), name)
    if not out.exists():
        return jsonify({"error": "Not rendered yet"}), 404
    if sys.platform.startswith("win"):
        subprocess.Popen(["explorer", "/select,", str(out)])
    else:
        subprocess.Popen(["xdg-open" if sys.platform.startswith("linux") else "open", str(out.parent)])
    return jsonify({"ok": True, "path": str(out)})


def stop_old_instance(port):
    import socket
    import urllib.request
    with socket.socket() as s:
        if s.connect_ex(("127.0.0.1", port)) != 0:
            return
    print("Closing the cliplock that was already running...")
    try:
        urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/api/shutdown", data=b"{}",
                                                      headers={"Content-Type": "application/json"}), timeout=3)
    except Exception:
        pass
    for _ in range(30):
        time.sleep(0.2)
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return
    sys.exit(f"Port {port} is still in use. Close the other cliplock window and try again.")


if __name__ == "__main__":
    port = int(os.environ.get("CLIPLOCK_PORT", 8770))
    stop_old_instance(port)
    start_workers()
    url = f"http://127.0.0.1:{port}/"
    print(f"cliplock running at {url}  (close this window to stop)")
    if "--no-browser" not in sys.argv:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    app.run(host="127.0.0.1", port=port, debug=False, threaded=True)
