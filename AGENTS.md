# AGENTS.md

Things that are not visible from the code.

- **Read the screen, not just the audio.** A screencast can have zero spoken words and
  thousands of characters on screen. `chapters.py` takes the combined timeline for that
  reason — feed it `.timeline.json`, not `.transcript.json`, unless there is no screen text.
- **Stop after proposing hooks.** Do not render until a human picks what to show.
- **Privacy is two branches.** `autocut.py` blurs notifications in the VIDEO; `screentext.py`
  crops the top of the frame before OCR so the same notifications never reach the TEXT.
  Blurring alone leaked a private message and an e-mail address into a hook once.
- **The model never names seconds.** `chapters.py` asks for block numbers and maps them to
  our own timecodes. Keep it that way — a model that writes timecodes will invent them.
- **Numbers and quotes in hooks are checked, not trusted.** `hooks.py` flags a hook whose
  quote is not in the material or whose numbers do not appear in it. Do not drop the flag
  when showing hooks to a human.
- **Hardware decode loses here.** Pulling frames out of video memory for analysis costs
  more than decoding on the CPU. Leave `--hwaccel none`; use the iGPU only to encode
  (`--vcodec h264_qsv`).
- **ffmpeg can exit 0 without writing anything** (it refuses to overwrite and says so on
  stderr). Every call passes `-y`, and success is checked by file size, not exit code.
- **`ocr_frames.ps1` must stay ASCII.** Windows PowerShell 5.1 reads scripts as ANSI; a
  Cyrillic comment breaks the parser before the first line runs.
- **`transcribe.py` checks the engine ABI** before calling it. The engine updates with the
  STEREO Dictator app; a silently changed struct would read someone else's memory.
- Dependencies: Python 3.10+, `numpy`, `ffmpeg`/`ffprobe` in PATH. OCR is Windows-only.
