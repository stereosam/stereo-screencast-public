#!/usr/bin/env python3
"""
Одна лента: что происходило на записи в каждый момент.

Сводит два потока в общую шкалу — что СКАЗАНО (transcribe.py) и что было НА
ЭКРАНЕ (screentext.py). Это и есть ответ на вопрос «что тут вообще
происходит», и именно эту ленту дальше читает chapters.py.

Зачем сводить, а не смотреть два файла: у скринкаста источники асимметричны.
На нашей записи звук дал ноль слов, а экран — шесть тысяч знаков; на записи
выступления будет ровно наоборот. Разбивать на части надо по тому, что есть,
а не по тому, что мы ожидали.

    python timeline.py запись.mp4                # найдёт оба файла рядом
    python timeline.py запись.mp4 --window 10    # шаг ленты, сек
"""

import argparse
import json
import os
import sys

for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8", errors="replace")


def die(msg):
    print(f"ошибка: {msg}", file=sys.stderr)
    sys.exit(1)


def load(path):
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def short(t):
    m, s = divmod(int(t), 60)
    return f"{m:02d}:{s:02d}"


def main():
    p = argparse.ArgumentParser(description="свести речь и экран в одну ленту")
    p.add_argument("src", help="исходное видео (рядом лежат .transcript.json / .screen.json)")
    p.add_argument("--window", type=float, default=10.0,
                   help="шаг ленты, сек")
    p.add_argument("--out-dir", default="")
    args = p.parse_args()

    stem = os.path.splitext(os.path.abspath(args.src))[0]
    speech = load(stem + ".transcript.json")
    screen = load(stem + ".screen.json")
    if not speech and not screen:
        die("рядом нет ни .transcript.json, ни .screen.json — "
            "сначала transcribe.py и/или screentext.py")

    dur = 0.0
    for d in (speech, screen):
        if d:
            dur = max(dur, float(d.get("duration") or 0))

    # раскладываем оба потока по общим окнам
    n = max(1, int(dur / args.window) + 1)
    said = [[] for _ in range(n)]
    shown = [[] for _ in range(n)]

    for b in (speech or {}).get("blocks", []):
        i = min(n - 1, int(b["start"] / args.window))
        said[i].append(b["text"])
    for s in (screen or {}).get("shots", []):
        i = min(n - 1, int(s["time"] / args.window))
        shown[i].extend(s["lines"])

    rows = []
    for i in range(n):
        if not said[i] and not shown[i]:
            continue
        rows.append({"start": round(i * args.window, 2),
                     "end": round(min((i + 1) * args.window, dur), 2),
                     "said": " ".join(said[i]).strip(),
                     "shown": shown[i]})

    out_dir = args.out_dir or os.path.dirname(stem)
    base = os.path.join(out_dir, os.path.basename(stem))

    with open(base + ".timeline.json", "w", encoding="utf-8") as f:
        json.dump({"source": os.path.basename(args.src),
                   "duration": round(dur, 2), "window": args.window,
                   "rows": rows}, f, ensure_ascii=False, indent=1)

    with open(base + ".timeline.md", "w", encoding="utf-8") as f:
        f.write(f"# Что происходит — {os.path.basename(args.src)}\n\n")
        n_said = sum(1 for r in rows if r["said"])
        n_shown = sum(1 for r in rows if r["shown"])
        f.write(f"Длительность {short(dur)}, окон {len(rows)} по "
                f"{args.window:g} с. Со звуком {n_said}, с текстом на "
                f"экране {n_shown}.\n\n")
        for r in rows:
            f.write(f"## {short(r['start'])}–{short(r['end'])}\n\n")
            if r["said"]:
                f.write(f"**Говорит:** {r['said']}\n\n")
            if r["shown"]:
                f.write("**На экране:**\n\n")
                for line in r["shown"]:
                    f.write(f"- {line}\n")
                f.write("\n")

    print(f"окон {len(rows)}: со звуком {sum(1 for r in rows if r['said'])}, "
          f"с экраном {sum(1 for r in rows if r['shown'])}")
    print(f"файлы: {os.path.basename(base)}.timeline.json / .timeline.md")


if __name__ == "__main__":
    main()
