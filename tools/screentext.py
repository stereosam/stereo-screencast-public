#!/usr/bin/env python3
"""
Чтение ЭКРАНА скринкаста в текст с таймкодами.

Для записи экрана содержание лежит не в голосе, а в кадре. На нашем скринкасте
это выяснилось грубо: расшифровка звука дала ноль слов, а на экране за те же
227 секунд прошли тысячи символов.

Как устроено:
  1) кадры снимаются не по таймеру, а в моменты, когда экран УСПОКОИЛСЯ после
     изменения — тогда текст уже дорисован, а не в процессе прокрутки;
  2) каждый кадр читает OCR, встроенный в Windows (движок есть в системе,
     русский язык на месте, тёмную тему берёт без инверсии — проверено:
     разница с инвертированной картинкой в пределах 3%);
  3) строки склеиваются с накоплением: в вывод идут только НОВЫЕ строки, и у
     каждой стоит время первого появления. Иначе одна и та же реплика чата
     повторилась бы в каждом кадре по десять раз.

Зависимости: ffmpeg, numpy, Windows PowerShell 5.1 (для WinRT-OCR; в
PowerShell 7 типы WinRT не грузятся, а пакет winsdk не собирается под
свежий Python).

    python screentext.py запись.mp4
    python screentext.py запись.mp4 --step 1.5 --out-dir .
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

import numpy as np

for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8", errors="replace")

SAMPLE_FPS = 4
MW, MH = 160, 90
HERE = os.path.dirname(os.path.abspath(__file__))
PS1 = os.path.join(HERE, "ocr_frames.ps1")
PS = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"


def die(msg):
    print(f"ошибка: {msg}", file=sys.stderr)
    sys.exit(1)


def probe(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "json", path], capture_output=True, check=True).stdout
    return float(json.loads(out)["format"]["duration"])


def settle_points(path, step, quiet_thr_pct=2.0):
    """
    Моменты, когда экран замер после изменения.

    Снимать по таймеру плохо: попадёшь в середину прокрутки и прочитаешь
    смазанную кашу. Берём сетку 4 кадра/с, считаем долю изменившихся
    пикселей и выбираем первый спокойный слот после каждого всплеска.
    Плюс страховка: если тишина тянется дольше step, всё равно снимаем.
    """
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", path, "-vf",
         f"fps={SAMPLE_FPS},scale={MW}:{MH},format=gray",
         "-f", "rawvideo", "-pix_fmt", "gray", "-"],
        capture_output=True, check=True)
    buf = np.frombuffer(proc.stdout, dtype=np.uint8)
    n = buf.size // (MW * MH)
    if n < 2:
        die("ffmpeg не отдал кадров")
    fr = buf[: n * MW * MH].reshape(n, MH, MW).astype(np.int16)
    frac = np.concatenate([
        (np.abs(np.diff(fr, axis=0)) > 8).mean(axis=(1, 2)) * 100.0, [0.0]])

    # Полноэкранные накладки читать нельзя и не нужно: панель управления
    # записью и уход в другое приложение дают OCR «Beeline», «Фокусирование»,
    # «Нет аудио» — мусор, который потом уезжает в смысловую разбивку.
    # Признак тот же, что и в autocut: кадр непохож на типичный кадр ролика.
    # Порог кладём в разрыв распределения — обычная работа упирается в p97,
    # накладки начинаются заметно выше.
    dev = (np.abs(fr - np.median(fr, axis=0).astype(np.int16)) > 8
           ).mean(axis=(1, 2)) * 100.0
    base = float(np.median(dev))
    spread = float(np.percentile(dev, 90)) - base
    thr = max(base + 1.5 * max(spread, 0.5), float(np.percentile(dev, 97)) * 1.05)
    overlay = dev > thr
    # накладка растворяется, а не исчезает — прихватываем края
    pad = max(1, int(0.6 * SAMPLE_FPS))
    grown = overlay.copy()
    for i in np.flatnonzero(overlay):
        grown[max(0, i - pad):i + pad + 1] = True

    points, last = [], -1e9
    was_busy = True                     # первый пригодный кадр снимаем всегда
    for i, f in enumerate(frac):
        if grown[i]:
            was_busy = True             # после накладки снимем сразу, как утихнет
            continue
        t = i / SAMPLE_FPS
        calm = f < quiet_thr_pct
        if calm and (was_busy or t - last >= step):
            points.append(t)
            last = t
        was_busy = not calm
    skipped = int(grown.sum())
    if skipped:
        print(f"накладок пропущено: {skipped / SAMPLE_FPS:.1f} с "
              f"(порог непохожести {thr:.1f}%)")
    return points


def grab(path, times, out_dir, skip_top=0.14):
    """
    Кадры в PNG полного разрешения: OCR нужны настоящие буквы.

    Верхняя полоса срезается ДО распознавания. Это не косметика, а защита:
    в видео уведомления замазываются, а сюда приезжали исходные кадры — и
    личная переписка уходила в markdown, оттуда в хуки, оттуда в пост. На
    реальной записи так утекли чужое сообщение из мессенджера и письмо с
    адресом автора. Содержания в этой полосе нет всё равно: часы, значки
    и заголовок вкладки.
    """
    crop = f"crop=iw:ih-ih*{skip_top}:0:ih*{skip_top}," if skip_top > 0 else ""
    for t in times:
        name = os.path.join(out_dir, f"f{int(round(t * 1000)):08d}.png")
        cmd = ["ffmpeg", "-v", "error", "-y", "-ss", f"{t:.3f}", "-i", path,
               "-frames:v", "1"]
        if crop:
            cmd += ["-vf", crop.rstrip(",")]
        cmd.append(name)
        subprocess.run(cmd, capture_output=True, check=True)


def run_ocr(frames_dir, out_json, lang="ru"):
    if not os.path.isfile(PS1):
        die(f"нет скрипта OCR: {PS1}")
    r = subprocess.run(
        [PS, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", PS1,
         "-Dir", frames_dir, "-Out", out_json, "-Lang", lang],
        capture_output=True, text=True, errors="ignore")
    if not os.path.isfile(out_json):
        die("OCR не отработал: " + (r.stderr or r.stdout)[:400])
    with open(out_json, encoding="utf-8-sig") as f:
        return json.load(f)


JUNK = re.compile(r"^[\W\d_]*$")


ODD = re.compile(r"[^\w\s.,:;!?()\[\]{}<>/\\'\"«»—–\-+=*&%#@$№°|~^`]")


def useful(line):
    """
    Отсев мусора.

    Два источника шума. Первый — иконки и значки статус-бара: OCR честно
    пытается их прочитать и выдаёт обрывки вида 'О Ш д' или 'В гЉ'. Второй
    и более коварный — кадры на переходе, когда панель уже растворяется, но
    текст ещё полупрозрачный: получается 'Автсмо«та• с•' и 'Зависвмоста',
    то есть похоже на слова, но читать нельзя. Такие строки узнаются по
    доле символов вне обычного набора: у настоящей строки их почти нет.
    """
    s = line.strip()
    if len(s) < 4 or JUNK.match(s):
        return False
    if not re.search(r"[A-Za-zА-Яа-яЁё]{3}", s):
        return False
    return len(ODD.findall(s)) / len(s) <= 0.06


def norm(line):
    return re.sub(r"\s+", " ", line.strip()).lower()


def short(t):
    m, s = divmod(int(t), 60)
    return f"{m:02d}:{s:02d}"


def main():
    p = argparse.ArgumentParser(
        description="прочитать текст с экрана записи и сложить в md с таймкодами")
    p.add_argument("src")
    p.add_argument("--step", type=float, default=2.0,
                   help="минимальный шаг между снимками, сек")
    p.add_argument("--lang", default="ru")
    p.add_argument("--skip-top", type=float, default=0.14,
                   help="какую долю кадра сверху НЕ читать: там уведомления "
                        "с личной перепиской (0 = читать всё)")
    p.add_argument("--out-dir", default="")
    p.add_argument("--keep-frames", action="store_true")
    args = p.parse_args()

    if not os.path.isfile(args.src):
        die(f"нет файла: {args.src}")
    if not shutil.which("ffmpeg"):
        die("ffmpeg не найден в PATH")
    if not os.path.isfile(PS):
        die("не найден Windows PowerShell 5.1 — WinRT-OCR доступен только там")

    dur = probe(args.src)
    times = settle_points(args.src, args.step)
    print(f"запись {dur:.1f} с, снимков {len(times)}")

    tmp = tempfile.mkdtemp(prefix="screentext_")
    try:
        grab(args.src, times, tmp, args.skip_top)
        print("кадры сняты, читаю OCR…")
        raw = run_ocr(tmp, os.path.join(tmp, "ocr.json"), args.lang)
    finally:
        if args.keep_frames:
            print(f"кадры оставлены: {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)

    seen, items = set(), []
    for rec in raw:
        m = re.search(r"f(\d+)\.png", rec.get("file", ""))
        if not m:
            continue
        t = int(m.group(1)) / 1000.0
        fresh = []
        for line in rec.get("lines") or []:
            if not useful(line):
                continue
            k = norm(line)
            if k in seen:
                continue
            seen.add(k)
            fresh.append(line.strip())
        if fresh:
            items.append({"time": round(t, 2), "lines": fresh})

    stem = os.path.splitext(os.path.basename(args.src))[0]
    out_dir = args.out_dir or os.path.dirname(os.path.abspath(args.src))
    base = os.path.join(out_dir, stem)

    with open(base + ".screen.json", "w", encoding="utf-8") as f:
        json.dump({"source": os.path.basename(args.src),
                   "duration": round(dur, 2), "shots": items},
                  f, ensure_ascii=False, indent=1)

    with open(base + ".screen.md", "w", encoding="utf-8") as f:
        f.write(f"# Текст с экрана — {os.path.basename(args.src)}\n\n")
        f.write(f"Длительность {short(dur)}, снимков {len(times)}, "
                f"с новым текстом {len(items)}.\n\n")
        for it in items:
            f.write(f"**{short(it['time'])}**\n\n")
            for line in it["lines"]:
                f.write(f"{line}\n")
            f.write("\n")

    total = sum(len(" ".join(it["lines"])) for it in items)
    print(f"новых строк {sum(len(i['lines']) for i in items)}, "
          f"символов {total}; файлы: {stem}.screen.json / .screen.md")


if __name__ == "__main__":
    main()
