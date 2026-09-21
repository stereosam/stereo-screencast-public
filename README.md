# STEREO Screencast

An agent skill that turns a raw screen recording into something worth watching. It reads
the recording twice — what was **said** and what was **on screen** — lays both on one
timeline, splits it into meaningful parts, proposes hooks for Reels and Threads with
every fact checked against the material, and then edits: speeds up the dead waiting,
blurs pop-up notifications, cuts the recording controls. Eight small scripts, `ffmpeg`,
`numpy`.

**Status:** working, built and tuned on real phone screen recordings.

---

## The problem it solves

Tools for cutting clips assume the content is in the voice. On a screencast it usually
is not. The first real recording this was built on — 227 seconds of an iPhone screen,
1180×2556 HEVC — transcribed to **zero words**. The screen over the same 227 seconds
showed **5418 characters** in 239 lines. A pipeline that listens would have found nothing
to work with.

The second trap is speeding up. "Remove the pauses" sounds like editing; on a recording
where the screen is still 60 % of the time it turns 227 seconds into 38 seconds of
nothing in particular. Speed-up is the last step, applied to a part somebody chose.

The third is privacy. Notifications pop up during any real recording. Blurring them in
the video is the obvious fix, and it is not enough: OCR reads the original frames, so a
private message and an e-mail address went from a notification straight into the text,
from the text into a hook, and nearly into a post.

## How it works

```
recording
   ├─ transcribe ──► .transcript    speech, blocks cut on measured silence
   └─ screentext ──► .screen        OCR of frames taken when the screen settles
                                    (top strip cropped BEFORE OCR — notifications live there)
          ▼
timeline ────────► .timeline        both on one scale, 10-second windows
          ▼
chapters ────────► .chapters        meaningful parts; the model returns block NUMBERS,
          │                         never seconds, so it cannot invent a timecode
          ▼
hooks ───────────► .hooks           Reels / Threads, each grounded in a quote,
          │                         every number checked against the part's text
          │
          │   the AGENT proposes parts and hooks as text
          │   the HUMAN picks — nothing is rendered before that
          ▼
autocut ─────────► out.mp4          idle ×8, typing ×3, notifications blurred,
          │                         recording controls cut — one ffmpeg pass
          ▼
send_tg ─────────► Telegram         correct width/height/duration + thumbnail
```

## Measured

On the 227-second iPhone recording, laptop i7-8565U (15 W), no discrete GPU:

| | |
|---|---|
| Speech found | 0 words |
| Screen text found | 5418 characters, 239 lines |
| OCR, Windows built-in | 0.4 s per 1180×2556 frame, dark theme read without inverting |
| Analysis pass (motion, top strip, audio) | one decode instead of four; re-run from cache **3.8 s instead of 2 min 06 s** |
| Decode to nowhere, CPU vs Intel QSV | 54 s vs 18 s — but QSV loses as soon as frames go through filters |
| Full render, 60 fps portrait, `--vcodec h264_qsv` | 2 min 48 s including analysis |
| Speech recognition, local GigaAM v3 | ×3.3–5.4 realtime on the laptop, ×8.4 on a desktop i3-8100 |

## Tools

| Tool | Does |
|---|---|
| `tools/transcribe.py` | speech → text; blocks cut on measured silence, not a fixed grid |
| `tools/screentext.py` | screen → text; frames when the screen settles, overlays skipped, top strip cropped |
| `tools/ocr_frames.ps1` | the Windows OCR call (Windows PowerShell 5.1, ASCII-only on purpose) |
| `tools/timeline.py` | speech and screen on one scale |
| `tools/chapters.py` | meaningful parts from any OpenAI-compatible chat API |
| `tools/hooks.py` | hooks per platform, with quote and number checks |
| `tools/autocut.py` | the edit itself — speed-up, blur, cut, hold the last frame |
| `tools/send_tg.py` | send the result to your own Telegram |
| `SKILL.md` | the sequence an agent follows, including where it must stop and ask |
| `docs/` | how to find hooks for Instagram Reels and Threads (Russian) |

## Details worth stealing

**Speed-up by dropping frames, not by concatenating pieces.** A hundred `trim`+`concat`
segments make ffmpeg insert a `split` and buffer frames of future segments — memory grows
with the length of the video. Here it is one `select` expression ("outside idle, or every
Nth frame inside it") plus `setpts`: one pass, constant memory. The audio is rebuilt with
numpy on the same frame grid, so the durations match to the microsecond and desync is
impossible by construction.

**Notifications are found against the median, not the previous frame.** Comparing the
top strip with the previous frame catches only the two edges of a pop-up. Comparing it
with the per-pixel median of the whole recording — which is the clean state, since
notifications are rare — catches the entire time it is on screen. The strip is excluded
from motion analysis, or a notification reads as "work is happening" and breaks idle
detection.

**Blur by shrinking, not by `boxblur`.** `boxblur`'s radius must be below half the plane
size, and chroma planes in yuv420 are half height — on a 22-pixel strip it hits the
ceiling and the text stays readable. Scaling the strip down 20× and back up destroys the
letters at any height.

**The model returns block numbers.** Asked for timecodes, a model will produce plausible
ones. Asked "part from block 3 to block 7", it can misjudge where a thought ends but
cannot name a second that does not exist.

**Hooks must quote their source.** Checking numbers alone was not enough: a hook about a
shop being closed passed every number check, and nothing like it was in the recording.
Now each hook carries a verbatim quote, and a hook whose quote is not found in the
material is flagged.

## Setup

```bash
# 1. ffmpeg and ffprobe in PATH, Python 3.10+, numpy
ffmpeg -version
pip install numpy

# 2. keys
cp .env.example .env      # NEURALDEEP_KEY for chapters/hooks; bot token + chat id for send_tg
```

- **Screen OCR** needs Windows (built-in `Windows.Media.Ocr`, Russian and English are there
  by default). Nothing to install.
- **Speech** uses the local GigaAM v3 engine of the
  [STEREO Dictator](https://github.com/stereosam/stereo-dictator-public) desktop app:
  install it and enable the local engine; `transcribe.py` finds it in
  `%APPDATA%\ai.stereo.transcribe\engine` (or pass `--engine-dir`). No cloud, no key.
  Skip this step entirely for silent recordings.
- **chapters/hooks** work with any OpenAI-compatible API — set `CHAPTERS_API_BASE` and
  `CHAPTERS_MODEL` to use something other than the default.

## Quick run

```bash
python tools/transcribe.py rec.mp4           # optional, if there is speech
python tools/screentext.py rec.mp4
python tools/timeline.py   rec.mp4
python tools/chapters.py   rec.timeline.json
python tools/hooks.py      rec.chapters.json
# read .chapters.md and .hooks.md, pick a part, then:
python tools/autocut.py    rec.mp4 out.mp4 --dry-run
python tools/autocut.py    rec.mp4 out.mp4
python tools/send_tg.py    out.mp4 --caption "draft"
```

## Known limitations

- **Windows-only OCR.** The text branch uses the OCR built into Windows. On macOS or
  Linux run the speech branch only, or swap `ocr_frames.ps1` for another engine.
- **Whole-recording edit.** `autocut.py` edits the file it is given; to edit one part,
  cut it out of the source first. Cutting by `chapters.json` directly is the next step.
- **Hook quality depends on the model.** The checks catch invented numbers and quotes;
  they do not make a dull hook sharp. The human still chooses.
- **Russian-first.** Prompts, OCR language and the hooks guides are Russian; the code
  works on other languages but was tuned on Russian recordings.

## License

MIT © 2026 Sergey Drozdov
