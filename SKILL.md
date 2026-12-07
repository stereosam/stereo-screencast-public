---
name: screencast
description: Auto-edit a screen recording (phone or desktop) into something watchable. Read what is on the recording — speech AND the text on screen — split it into meaningful parts, propose hooks for Reels and Threads, speed up the dead waiting, blur pop-up notifications, cut the recording controls, and send the result to Telegram. Use when asked to edit, shorten or make a post out of a screencast or screen recording. For podcasts and talking heads use the reels skill instead.
---

# Screencast → something worth watching

Eight scripts in `tools/`. They do the mechanical work — reading the screen, measuring
motion and silence, rendering. **You and the human do the judgement**: what on this
recording is worth showing, and with which first line.

```bash
T=tools                      # run from the repo root
export PYTHONIOENCODING=utf-8   # Windows console is cp1251 and chokes on Cyrillic
```

Every script writes its output **next to the source file** (`rec.transcript.json`,
`rec.screen.json`, …), so any step can be re-run on its own.

## The rules

1. **Find out what is on the recording before editing it.** On a screencast the content
   usually lives in the frame, not the voice: a real 227-second recording gave **zero
   words** of speech and **5418 characters** of text on screen. Read both.
2. **Speeding up is not editing.** If the screen is still 60 % of the time, speeding up the
   idle stretches turns 227 s into 38 s of nothing. Such material is edited from the text,
   part by part.
3. **Propose hooks as text, then stop.** Cutting before the human picks wastes their time.
4. **Nothing private leaves the machine.** Blurring notifications in the video does NOT
   clean the text branch — OCR reads the original frames. `screentext.py` crops the top
   14 % of the frame BEFORE recognition for this reason. Do not lower `--skip-top`
   without a reason, and grep the finished `.md` files for names, addresses and phone
   numbers of the author.
5. **`--dry-run` before rendering.**

## Sequence

### 0. Look at the file

```bash
ffprobe -v error -show_entries format=duration:stream=codec_type,width,height,r_frame_rate -of compact rec.mp4
```
Duration, whether there is audio, portrait or landscape. An iPhone screen recording is
1180×2556 HEVC and often variable frame rate.

### 1. Speech → text (if there is audio)

```bash
python $T/transcribe.py rec.mp4
```
Local GigaAM v3 (the engine of the STEREO Dictator desktop app), no cloud, no key.
Blocks are cut on **measured silence** and timecodes come from that cut, not from the
model. Output: `.transcript.json/.md/.srt`. Empty is normal for a screencast.

### 2. Screen → text

```bash
python $T/screentext.py rec.mp4             # --step 2, --skip-top 0.14
```
Windows' built-in OCR (`Windows.Media.Ocr`, through Windows PowerShell 5.1 — PowerShell 7
cannot load the WinRT types). Frames are taken when the screen has **settled** after a
change, not on a timer, so text is read finished rather than mid-scroll. Output:
`.screen.json/.md`.

### 3. One timeline

```bash
python $T/timeline.py rec.mp4               # 10-second windows
```
Speech and screen on one scale → `.timeline.json/.md`. **Read `.timeline.md` yourself** —
that is the answer to "what happens on this recording".

### 4. Meaningful parts

```bash
python $T/chapters.py rec.timeline.json     # --max-parts 8
```
Any OpenAI-compatible chat API (default: neuraldeep, key `NEURALDEEP_KEY`). The model
returns block **numbers**, never seconds; timecodes are filled in from our own cut, so it
cannot invent a moment that does not exist. Output: `.chapters.json/.md`.

### 5. Hooks — then stop

```bash
python $T/hooks.py rec.chapters.json
```
Separately for Reels (hold the first second) and Threads (provoke a reply before the
fold). Every hook must quote the material it stands on, and every number is checked
against the text of its part — anything unsupported is flagged. Read
`docs/hooks_instagram.md` and `docs/hooks_threads.md` before proposing.

Show the human the parts and hooks **as text**:
```
1. 00:42–01:30  "Part title"  — Reels hook: "…" · why it works: …
```
**Wait for their choice.** The model sometimes drifts into plausible noise — filter it,
do not forward everything.

### 6. Auto-edit — plan first

```bash
python $T/autocut.py rec.mp4 out.mp4 --dry-run
```
Shows what will be sped up (idle ×8, typing ×3), where notifications get blurred, what is
cut at the ends (the recording controls). Check that no speech falls into a sped-up
stretch. Then render:

```bash
python $T/autocut.py rec.mp4 out.mp4                        # libx264, works everywhere
python $T/autocut.py rec.mp4 out.mp4 --vcodec h264_qsv      # Intel iGPU encode, much faster on a laptop
```
Useful flags: `--speed`, `--speed-typing`, `--min-idle`, `--mode audio` (cut on silence
only), `--mask always|off`, `--mask-top`, `--hold-end` (hold the last frame, 1.5 s by
default), `--no-audio` (for a voice-over). The analysis is cached in `.autocut.npz`, so
re-running with other thresholds takes seconds.

To edit **one part** rather than the whole recording, cut that part out of the source
first (`ffmpeg -i rec.mp4 -ss A -to B …` — `-ss` after `-i`, re-encoded, exact) and run
`autocut.py` on the piece.

### 7. Check the result

- Output length matches autocut's report; the last frame holds (no cut mid-word).
- **Readability:** if a piece shows more characters than `duration × 15`, nobody can read
  it at any speed — hold it longer or drop it.
- Spot-check frames: `ffmpeg -ss <t> -i out.mp4 -frames:v 1 -y check.png`.
- Privacy: grep `.screen.md` and `.hooks.md` for names, addresses, phone numbers.

### 8. Send it to yourself

```bash
python $T/send_tg.py out.mp4 --caption "draft: part 2"
```
Your own bot (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`). Width, height, duration and a
thumbnail are always passed — without them Telegram shows a portrait video as a square.

## After every video: lessons

The human's corrections are the most valuable output of a run, and they vanish if they stay
in the chat. When the result is accepted, sort every correction:

- **This recording only** (drop part 3, keep that pause) — done, nowhere.
- **This author or account** (which hooks they reject, how fast typing may be sped up, what
  must never be on screen, caption wording) — append to `lessons.md` next to the project
  files and read it before the next recording of the same author.
- **The method** (a threshold that was wrong, a notification the mask missed, a hook the
  checker let through) — propose a change to this skill: the rule, the number, the case.

Write the reason with the rule, not just the instruction. Do not make the human repeat a
correction twice.

## What this skill deliberately does not do

Choose what to show, or publish. For podcasts, streams and talking heads use `reels`.
