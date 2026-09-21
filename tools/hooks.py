#!/usr/bin/env python3
"""
Хуки к частям записи — отдельным проходом, с проверкой фактов.

Почему отдельно от chapters.py: там хук выпрашивался побочным полем в задаче
про разбивку, и наследовал описательный тон — модель пересказывала устройство
вместо того, чтобы продавать результат. Здесь у прохода одна задача, свой
промпт и своя проверка.

Две вещи, которые тут делаются руками, а не доверяются модели:

1. ЦИФРЫ ПРОВЕРЯЮТСЯ. Модель охотно берёт число из соседнего контекста и
   ставит не туда: на нашей записи она написала «ускорил урок в восемь раз»,
   хотя восьмикратно ускорялись только куски простоя. Поэтому каждое число из
   хука ищется в исходном тексте этой части — и цифрой, и словом. Не нашлось —
   хук помечается как непроверенный и в чистовик не идёт.

2. ПЛОЩАДКИ РАЗВЕДЕНЫ. У Reels задача удержать взгляд в первую секунду, у
   Threads — спровоцировать ответ в первой строке до обрезки. Это разные
   тексты, и просить «универсальный хук» значит не получить ни одного.

    python hooks.py запись.chapters.json
    python hooks.py запись.chapters.json --model gemma-4-31b-noreason
"""

import argparse
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from chapters import DEFAULT_MODEL, api_key, ask, short   # noqa: E402

for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8", errors="replace")

WORD_NUM = {
    "ноль": 0, "один": 1, "одну": 1, "одна": 1, "два": 2, "две": 2, "три": 3,
    "четыре": 4, "пять": 5, "шесть": 6, "семь": 7, "восемь": 8, "девять": 9,
    "десять": 10, "одиннадцать": 11, "двенадцать": 12, "пятнадцать": 15,
    "двадцать": 20, "тридцать": 30, "сорок": 40, "пятьдесят": 50, "сто": 100,
    "двое": 2, "трое": 3, "вдвое": 2, "втрое": 3, "вчетверо": 4,
    "первый": 1, "второй": 2, "третий": 3, "половина": 0.5, "пол": 0.5,
}

PROMPT = """Ты пишешь хуки — первые строки, ради которых человек не листает дальше.

Аудитория: предприниматели, НЕ программисты, пока не верящие, что от ИИ есть
толк. Их волнует что это даёт, сколько стоило и не развалится ли.

Материал одной части записи:
---
{body}
---

Сделай три хука.

reels — первая секунда ролика. До 10 слов. Узнаваемая ситуация или неловкая
правда. Не вопрос.

threads_a — первая строка поста. Утверждение, с которым хочется спорить или
согласиться вслух. Оставь мысль незакрытой, чтобы захотелось развернуть.

threads_b — то же, но другой заход: не мнение, а конкретный случай.

Жёсткие правила:
- пиши про РЕЗУЛЬТАТ и цену, а не про устройство;
- провал убеждает скептика сильнее успеха — если в материале есть промах, бери его;
- ЛЮБОЕ ЧИСЛО бери только из материала выше. Нет числа в материале — пиши без чисел;
- запрещено: названия библиотек и кодеков, миллисекунды, слова "алгоритм",
  "индекс", "порог", "функция", "скрипт", "а вы знали", многоточия.

К КАЖДОМУ хуку приложи quote — дословный кусок из материала выше (5-15 слов),
на котором хук держится. Копируй буква в букву, не пересказывай. Если опереться
не на что — верни для этого хука пустую строку вместо выдумки.

Ответь ТОЛЬКО объектом JSON без обёртки:
{{"reels": {{"text": "...", "quote": "..."}},
 "threads_a": {{"text": "...", "quote": "..."}},
 "threads_b": {{"text": "...", "quote": "..."}}}}"""


def die(msg):
    print(f"ошибка: {msg}", file=sys.stderr)
    sys.exit(1)


def numbers_in(text):
    """Числа, встречающиеся в тексте: и цифрами, и словами."""
    found = set()
    for m in re.findall(r"\d+(?:[.,]\d+)?", text):
        try:
            found.add(float(m.replace(",", ".")))
        except ValueError:
            pass
    low = text.lower()
    for word, val in WORD_NUM.items():
        if re.search(r"\b" + word, low):
            found.add(float(val))
    return found


def unverified(hook, source):
    """Числа из хука, которых нет в исходном тексте части."""
    src = numbers_in(source)
    bad = []
    for num in numbers_in(hook):
        # округление вида «227 секунд» -> «почти четыре минуты» не ловим,
        # поэтому допускаем совпадение с точностью до 10 %
        if not any(abs(num - s) <= max(0.5, 0.1 * max(num, s)) for s in src):
            bad.append(num)
    return bad


def grounded(quote, source):
    """
    Цитата действительно есть в материале?

    Проверять числа оказалось мало: модель врёт в основном СЛОВАМИ, и
    формально «все цифры подтверждены» стояло под хуком про закрытый
    магазин, которого в записи не было вовсе. Поэтому теперь модель обязана
    предъявить дословный кусок исходника, а мы ищем его подстрокой по
    нормализованному тексту. Не нашлось — хук не опирается ни на что.
    """
    if not quote:
        return False
    norm = lambda s: re.sub(r"[^\w]+", " ", s.lower()).strip()
    q, src = norm(quote), norm(source)
    if len(q) < 12:
        return False
    if q in src:
        return True
    # допускаем мелкие расхождения OCR: считаем долю слов цитаты в материале
    words = [w for w in q.split() if len(w) > 2]
    if not words:
        return False
    hits = sum(1 for w in words if w in src)
    return hits / len(words) >= 0.8


def parse_obj(text):
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-z]*\s*|\s*```$", "", text)
    i, j = text.find("{"), text.rfind("}")
    if i < 0 or j < 0:
        return None
    try:
        obj = json.loads(text[i:j + 1])
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


def main():
    p = argparse.ArgumentParser(description="хуки к частям, с проверкой цифр")
    p.add_argument("src", help="файл .chapters.json")
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--out-dir", default="")
    args = p.parse_args()

    if not os.path.isfile(args.src):
        die(f"нет файла: {args.src}")
    with open(args.src, encoding="utf-8") as f:
        chapters = json.load(f)
    parts = chapters.get("parts") or []
    if not parts:
        die("в файле нет частей")

    stem = re.sub(r"\.chapters\.json$", "", os.path.basename(args.src))
    tl_path = os.path.join(os.path.dirname(os.path.abspath(args.src)),
                           stem + ".timeline.json")
    if not os.path.isfile(tl_path):
        die(f"рядом нет ленты {stem}.timeline.json — она нужна как источник фактов")
    with open(tl_path, encoding="utf-8") as f:
        rows = json.load(f)["rows"]

    key = api_key()
    out = []
    for i, part in enumerate(parts, 1):
        body_rows = [r for r in rows
                     if r["start"] >= part["start"] - 0.01
                     and r["start"] < part["end"] + 0.01]
        body = "\n".join(
            " ".join(filter(None, [r.get("said", ""), " ".join(r.get("shown", []))]))
            for r in body_rows).strip()
        if not body:
            continue

        obj = parse_obj(ask(args.model, PROMPT.format(body=body[:6000]), key, 0.2))
        if obj is None:
            obj = parse_obj(ask(args.model,
                                PROMPT.format(body=body[:6000]) +
                                "\n\nТОЛЬКО JSON-объект.", key, 0.0))
        if obj is None:
            print(f"  часть {i}: модель дважды ответила не JSON, пропускаю")
            continue

        item = {"part": i, "title": part["title"],
                "start": part["start"], "end": part["end"], "hooks": {}}
        for slot in ("reels", "threads_a", "threads_b"):
            raw = obj.get(slot)
            if isinstance(raw, str):
                text, quote = raw.strip(), ""
            else:
                text = str((raw or {}).get("text", "")).strip()
                quote = str((raw or {}).get("quote", "")).strip()
            if not text:
                continue
            item["hooks"][slot] = {"text": text, "quote": quote,
                                   "unverified": unverified(text, body),
                                   "grounded": grounded(quote, body)}
        out.append(item)
        ok = sum(1 for h in item["hooks"].values()
                 if h["grounded"] and not h["unverified"])
        print(f"  часть {i}: {ok} из {len(item['hooks'])} с опорой на материал")

    out_dir = args.out_dir or os.path.dirname(os.path.abspath(args.src))
    base = os.path.join(out_dir, stem)
    with open(base + ".hooks.json", "w", encoding="utf-8") as f:
        json.dump({"source": chapters.get("source"), "model": args.model,
                   "parts": out}, f, ensure_ascii=False, indent=1)

    names = {"reels": "Reels", "threads_a": "Threads, мнение",
             "threads_b": "Threads, случай"}
    with open(base + ".hooks.md", "w", encoding="utf-8") as f:
        f.write(f"# Хуки — {chapters.get('source', stem)}\n\n")
        for it in out:
            f.write(f"## {it['part']}. {it['title']}  ·  "
                    f"{short(it['start'])}–{short(it['end'])}\n\n")
            for slot, h in it["hooks"].items():
                flags = []
                if not h["grounded"]:
                    flags.append("не опирается на материал")
                if h["unverified"]:
                    flags.append("выдуманы числа: "
                                 + ", ".join(f"{n:g}" for n in h["unverified"]))
                mark = ("  ⚠️ " + "; ".join(flags)) if flags else ""
                f.write(f"- **{names[slot]}:** {h['text']}{mark}\n")
                if h["quote"] and h["grounded"]:
                    f.write(f"  <sub>опора: «{h['quote']}»</sub>\n")
            f.write("\n")

    total = sum(len(i["hooks"]) for i in out)
    clean = sum(1 for i in out for h in i["hooks"].values()
                if h["grounded"] and not h["unverified"])
    print(f"\nвсего хуков {total}, с проверенными фактами {clean}")
    print(f"файлы: {stem}.hooks.json / .hooks.md")


if __name__ == "__main__":
    main()
