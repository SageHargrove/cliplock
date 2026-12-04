# cliplock

Desktop app that turns Deadlock clips (Statlocker, OBS, Twitch VODs) into 1080x1920 shorts for TikTok, Reels and YouTube Shorts: word-by-word captions, cuts, per-part volume, speaker colors, and a stack layout with your items. Transcription runs locally with Whisper: free, no watermark, no limits.

## Install (Windows)

Needs Python 3.10+ and ffmpeg (`winget install Gyan.FFmpeg`).

1. Download this repo (Code > Download ZIP, or `git clone`) into a folder, e.g. `C:\Users\you\cliplock`.
2. Double-click `cliplock.pyw` (or `cliplock.bat`).

The first launch installs what it needs and adds **cliplock** shortcuts to your desktop and Start menu. After that, open it like any other app. Closing the window quits it.

## Updates

Every launch checks this repo. If `VERSION` here is newer than yours, it downloads the new code, installs any new requirements, and starts the new version. Your settings (`shorts_config.json`), clips, work folder and rendered shorts are never touched. If you're offline it just starts what you have. Problems are written to `cliplock.log`.

## Adding clips

Hit **Pick clips** (choose which new Statlocker clips to add, with a preview), paste a path and hit **Add**, or drag videos onto the window. Each clip is transcribed in the background, and the top bar shows progress.

## Editing a clip

The preview on the left is the 9:16 short as it'll come out: layout, title, captions and speaker colors. Click it to play or pause.

**Timeline** (bottom), laid out like CapCut:
- **Select tool** (`A`): click a part to select it, Shift-click to select several. **Split tool** (`B`): click anywhere on the timeline to cut there.
- **Split at playhead** (`Ctrl+B`), **Delete left** (`Q`) / **Delete right** (`W`) of the playhead.
- **Remove part** (`Delete`) removes the selected part(s) from the short, and pressing it again restores them. **Merge** (`M`) joins neighboring parts back into one.
- Drag the white handles to fine-tune a cut. **Snap** pulls cuts to the playhead and caption edges.
- **Zoom** with the buttons, `Ctrl +/-` or `Ctrl + mouse wheel`. **Fit** (`Shift+Z`) shows the whole clip.
- **Undo / Redo**: `Ctrl+Z` / `Ctrl+Shift+Z` (or `Ctrl+Y`). Covers cuts, volume, captions and title.
- **Volume** applies to the selected part(s), up to 300%. **Even out loudness** (Clip card) levels the whole short.
- `Space` play, `←` `→` 1s (Shift 0.1s), `↑` `↓` jump between cuts.

**Captions**: edit text directly. The checkbox decides whether a caption goes on the video. Click a caption's text to jump there. The colored number is who's talking: click or right-click to switch speaker, and each speaker gets their own color. Captions inside removed parts are greyed out.

**Clip card**: title (big top text), layout (Full screen or Stack), **Save + render**. `Ctrl+S` saves.

Your videos live in `Videos/cliplock` (**Open video folder**): `1 recordings` (OBS recordings and VODs), `2 games` (matches cut out of them), and `3 ready to upload` with `youtube`, `shorts` and `compilations`. Each rendered clip has **Show file** and **Copy path** buttons.

## Settings

- **Captions**: font (pick from the list or type any installed font), size, words per caption, ALL CAPS, a color per speaker, highlight color, outline color and thickness, and height per layout.
- **Title**: font, size, fill and outline color.
- **Stack layout**: black bars or blurred gameplay behind it, items stretched to fill or kept in shape, and the items box. Pause a clip on a frame with items, hit **Check on current clip**, and adjust x/y/w/h until the red box hugs your item bar.
- **Whisper model**: `base.en` is faster, `medium.en` more accurate.

## Command line

`python shorts.py prep|render|frame` still works for scripting. `python app.py` runs it in a browser at http://127.0.0.1:8770 instead of the app window.
