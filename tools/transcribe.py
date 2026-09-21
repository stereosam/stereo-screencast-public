#!/usr/bin/env python3
"""
Расшифровка записи в текст с таймкодами — первый шаг конвейера.

Движок ЛОКАЛЬНЫЙ: GigaAM v3 (Сбер) в GGUF через transcribe.dll — тот же, что
внутри аппа STEREO Dictator. Ни облака, ни ключей, ни гео-блока: Groq из РФ
отдаёт 403 и работает только через VPN, а тут всё считается на процессоре.
Скорость на ноутбуке с i7-8565U — примерно 5.4× реального времени, на
десктопном i3-8100 — около 8×.

ГЛАВНОЕ РЕШЕНИЕ. Куски нарезаются по ИЗМЕРЕННОЙ ТИШИНЕ, а таймкоды берутся
из этой нарезки, а не из ответа модели. Причина записана кровью: детектор речи
склеивает паузу со следующей фразой, и сегмент честно заявляет 38 секунд на три
слова — в транскрипте это выглядит нормально, а нарезка по таким таймкодам даёт
35 секунд тишины с фразой в конце. Здесь граница куска — это место, где реально
тихо, поэтому начало и конец каждого блока верны по построению.

Заодно это обходит окно модели: GigaAM обучен на ~25 с, и длинный файл всё
равно пришлось бы резать — так пусть режется по смыслу, а не по линейке.

    python transcribe.py запись.mp4
    python transcribe.py запись.mp4 --out-dir C:\\...\\тексты
    python transcribe.py запись.m4a --max-block 15 --min-gap 0.5

Кладёт рядом три файла:
    <имя>.transcript.json  — блоки {start, end, text} для следующих шагов
    <имя>.transcript.md    — читаемый текст с таймкодами
    <имя>.srt              — субтитры
"""

import argparse
import ctypes as C
import json
import os
import shutil
import subprocess
import sys
import time

import numpy as np

for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8", errors="replace")

SR = 16000
HOP = 0.025                  # шаг огибающей громкости, сек
BACKEND_CPU = 1
DEFAULT_ENGINE = os.path.join(os.environ.get("APPDATA", ""),
                              "ai.stereo.transcribe", "engine")
DEFAULT_MODEL = "gigaam-v3-e2e-rnnt-Q8_0.gguf"


def die(msg):
    print(f"ошибка: {msg}", file=sys.stderr)
    sys.exit(1)


# ------------------------------------------------------------------ ABI

class ModelLoadParams(C.Structure):
    _fields_ = [("struct_size", C.c_uint64), ("backend", C.c_int),
                ("gpu_device", C.c_int)]


class SessionParams(C.Structure):
    _fields_ = [("struct_size", C.c_uint64), ("n_threads", C.c_int),
                ("kv_type", C.c_int), ("n_ctx", C.c_int32)]


class RunParams(C.Structure):
    _fields_ = [("struct_size", C.c_uint64), ("task", C.c_int),
                ("timestamps", C.c_int), ("pnc", C.c_int), ("itn", C.c_int),
                ("language", C.c_char_p), ("target_language", C.c_char_p),
                ("keep_special_tags", C.c_bool), ("family", C.c_void_p),
                ("spec_k_drafts", C.c_int32)]


class Engine:
    """Обёртка над transcribe.dll: загрузка модели один раз, дальше блоки."""

    def __init__(self, engine_dir, model_file, threads=0):
        dll = os.path.join(engine_dir, "transcribe.dll")
        model = os.path.join(engine_dir, model_file)
        for p in (dll, model):
            if not os.path.isfile(p):
                die(f"нет файла движка: {p}")

        os.add_dll_directory(engine_dir)   # чтобы DLL нашла свои ggml-*.dll
        self.lib = lib = C.CDLL(dll)
        lib.transcribe_abi_struct_size.restype = C.c_size_t
        lib.transcribe_status_string.restype = C.c_char_p
        lib.transcribe_full_text.restype = C.c_char_p
        lib.transcribe_model_load_file.argtypes = [
            C.c_char_p, C.POINTER(ModelLoadParams), C.POINTER(C.c_void_p)]
        lib.transcribe_session_init.argtypes = [
            C.c_void_p, C.POINTER(SessionParams), C.POINTER(C.c_void_p)]
        lib.transcribe_run.argtypes = [
            C.c_void_p, C.POINTER(C.c_float), C.c_int, C.POINTER(RunParams)]

        # Сверка ABI обязательна: движок обновляется вместе с аппом, и молча
        # разъехавшаяся структура — это чтение чужой памяти, а не ошибка.
        for sid, ours, name in ((0, C.sizeof(ModelLoadParams), "model_load"),
                                (1, C.sizeof(SessionParams), "session"),
                                (2, C.sizeof(RunParams), "run")):
            theirs = lib.transcribe_abi_struct_size(sid)
            if ours != theirs:
                die(f"ABI разъехался: {name} у нас {ours}, в библиотеке {theirs} "
                    f"— движок обновился, структуры надо пересверить")

        if lib.transcribe_init_backends(engine_dir.encode("utf-8")) != 0:
            die("transcribe_init_backends не поднялся")

        mp = ModelLoadParams()
        lib.transcribe_model_load_params_init(C.byref(mp))
        mp.backend = BACKEND_CPU
        self.model = C.c_void_p()
        if lib.transcribe_model_load_file(model.encode("utf-8"), C.byref(mp),
                                          C.byref(self.model)) != 0:
            die("модель не загрузилась")

        sp = SessionParams()
        lib.transcribe_session_params_init(C.byref(sp))
        if threads:
            sp.n_threads = threads
        self.sess = C.c_void_p()
        if lib.transcribe_session_init(self.model, C.byref(sp),
                                       C.byref(self.sess)) != 0:
            die("сессия не создалась")
        self.threads = sp.n_threads

        self.rp = RunParams()
        lib.transcribe_run_params_init(C.byref(self.rp))
        self.run(np.zeros(SR, dtype=np.float32))     # прогрев, как в аппе

    def run(self, pcm):
        arr = (C.c_float * len(pcm)).from_buffer_copy(pcm.astype(np.float32).tobytes())
        if self.lib.transcribe_run(self.sess, arr, len(pcm), C.byref(self.rp)) != 0:
            return ""
        p = self.lib.transcribe_full_text(self.sess)
        return p.decode("utf-8", "replace").strip() if p else ""


# ---------------------------------------------------------------- звук

def load_audio(path):
    """Дорожка → float32 моно 16 кГц одним куском."""
    ffmpeg = shutil.which("ffmpeg") or os.path.join(
        os.path.dirname(DEFAULT_ENGINE), "ffmpeg.exe")
    if not os.path.isfile(ffmpeg) and not shutil.which("ffmpeg"):
        die("ffmpeg не найден ни в PATH, ни рядом с движком")
    out = subprocess.run([ffmpeg, "-v", "error", "-i", path, "-vn",
                          "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"],
                         capture_output=True, check=True).stdout
    pcm = np.frombuffer(out, dtype=np.float32)
    if pcm.size == 0:
        die("в файле нет звуковой дорожки")
    return pcm


def speech_blocks(pcm, min_gap, min_speech, max_block):
    """
    Границы блоков по реальной тишине.

    Порог берём от самой записи: у скринкаста с телефона шумовой пол высокий,
    а речь тихая — абсолютное число тут не работает.
    """
    hop = int(SR * HOP)
    n = len(pcm) // hop
    if n == 0:
        return []
    env = np.sqrt((pcm[:n * hop].reshape(n, hop) ** 2).mean(axis=1))
    floor = float(np.percentile(env, 20))
    peak = float(np.percentile(env, 95))
    thr = floor + 0.15 * max(peak - floor, 1e-6)

    loud = env > thr
    gap_h = max(1, int(min_gap / HOP))
    # дырка короче min_gap — это пауза ВНУТРИ фразы, не граница
    i = 0
    while i < n:
        if loud[i]:
            i += 1
            continue
        j = i
        while j < n and not loud[j]:
            j += 1
        if 0 < i and j < n and (j - i) <= gap_h:
            loud[i:j] = True
        i = j

    runs, start = [], None
    for i, f in enumerate(loud):
        if f and start is None:
            start = i
        elif not f and start is not None:
            runs.append((start, i))
            start = None
    if start is not None:
        runs.append((start, n))
    runs = [(a, b) for a, b in runs if (b - a) * HOP >= min_speech]

    # склеиваем соседние реплики, пока блок влезает в окно модели
    blocks = []
    for a, b in runs:
        if blocks and (b - blocks[-1][0]) * HOP <= max_block:
            blocks[-1] = (blocks[-1][0], b)
        else:
            blocks.append((a, b))

    # Речь без единой паузы длиннее окна склейка не спасёт — такой кусок
    # приходит одним куском и вылезает за 25 с, на которых обучена модель
    # (она честно предупреждает в лог, что расшифровка деградирует). Режем
    # принудительно, но не по линейке, а по самому тихому месту во второй
    # половине допустимого окна — там вероятнее межсловный промежуток.
    cap = int(max_block / HOP)
    out = []
    for a, b in blocks:
        while b - a > cap:
            lo, hi = a + cap * 6 // 10, a + cap
            cut = lo + int(np.argmin(env[lo:hi]))
            out.append((a, cut))
            a = cut
        out.append((a, b))
    return [(a * HOP, b * HOP) for a, b in out]


# --------------------------------------------------------------- вывод

def stamp(t, comma=False):
    h, rem = divmod(int(t), 3600)
    m, s = divmod(rem, 60)
    ms = int((t - int(t)) * 1000)
    sep = "," if comma else "."
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"


def short(t):
    m, s = divmod(int(t), 60)
    return f"{m:02d}:{s:02d}"


def main():
    p = argparse.ArgumentParser(
        description="расшифровка записи в текст с таймкодами (локальный GigaAM)")
    p.add_argument("src")
    p.add_argument("--out-dir", default="")
    p.add_argument("--max-block", type=float, default=18.0,
                   help="потолок длины куска, сек (окно модели ~25)")
    p.add_argument("--min-gap", type=float, default=0.4,
                   help="тишина короче этого — пауза внутри фразы, не граница")
    p.add_argument("--min-speech", type=float, default=0.3,
                   help="реплики короче этого пропускаем")
    p.add_argument("--engine-dir", default=DEFAULT_ENGINE)
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--threads", type=int, default=0,
                   help="0 = на усмотрение движка (дальше ~4 он не масштабируется)")
    args = p.parse_args()

    if not os.path.isfile(args.src):
        die(f"нет файла: {args.src}")
    out_dir = args.out_dir or os.path.dirname(os.path.abspath(args.src))
    os.makedirs(out_dir, exist_ok=True)
    stem = os.path.splitext(os.path.basename(args.src))[0]

    pcm = load_audio(args.src)
    dur = len(pcm) / SR
    blocks = speech_blocks(pcm, args.min_gap, args.min_speech, args.max_block)
    speech = sum(b - a for a, b in blocks)
    print(f"запись {dur:.1f} с, речи {speech:.1f} с в {len(blocks)} блоках")
    if not blocks:
        die("речи не нашлось — проверь дорожку или опусти --min-speech")

    t0 = time.time()
    eng = Engine(args.engine_dir, args.model, args.threads)
    print(f"движок поднят за {time.time() - t0:.1f} с, потоков {eng.threads}")

    t0 = time.time()
    items = []
    for i, (a, b) in enumerate(blocks, 1):
        text = eng.run(pcm[int(a * SR): int(b * SR)])
        if text:
            items.append({"start": round(a, 2), "end": round(b, 2), "text": text})
        done = b / max(dur, 1e-6)
        print(f"\r  {i}/{len(blocks)}  {done * 100:3.0f}%  {short(b)}", end="")
    calc = time.time() - t0
    print(f"\rрасшифровано за {calc:.1f} с "
          f"({speech / max(calc, 1e-6):.1f}x к длине речи)          ")

    base = os.path.join(out_dir, stem)
    with open(base + ".transcript.json", "w", encoding="utf-8") as f:
        json.dump({"source": os.path.basename(args.src), "duration": round(dur, 2),
                   "blocks": items}, f, ensure_ascii=False, indent=1)

    with open(base + ".transcript.md", "w", encoding="utf-8") as f:
        f.write(f"# Расшифровка — {os.path.basename(args.src)}\n\n")
        f.write(f"Длительность {short(dur)}, речи {short(speech)}, "
                f"блоков {len(items)}.\n\n")
        for it in items:
            f.write(f"**{short(it['start'])}** {it['text']}\n\n")

    with open(base + ".srt", "w", encoding="utf-8") as f:
        for i, it in enumerate(items, 1):
            f.write(f"{i}\n{stamp(it['start'], True)} --> {stamp(it['end'], True)}\n"
                    f"{it['text']}\n\n")

    words = sum(len(it["text"].split()) for it in items)
    print(f"слов {words}; файлы: {stem}.transcript.json / .transcript.md / .srt")


if __name__ == "__main__":
    main()
