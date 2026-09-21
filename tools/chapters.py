#!/usr/bin/env python3
"""
Смысловая разбивка расшифровки на части — второй шаг конвейера.

На входе <имя>.transcript.json от transcribe.py, на выходе части с
заголовками, таймкодами и заготовкой хука под каждую.

ГЛАВНОЕ РЕШЕНИЕ: модель НЕ называет секунды. Она получает пронумерованные
блоки и возвращает только НОМЕРА — «часть с блока 3 по блок 7». Таймкоды
подставляем сами из своей же нарезки, которая построена по измеренной тишине.
Так галлюцинация во времени невозможна в принципе: модель может ошибиться в
том, где кончается мысль, но не может выдумать секунду, которой нет.

Модель облачная и дешёвая — neuraldeep (российский OpenAI-совместимый API,
без гео-блока, в отличие от Groq, который из РФ отдаёт 403). Ключ берётся
из переменной окружения NEURALDEEP_KEY, иначе из файла .env в корне репозитория.
Любой другой OpenAI-совместимый API подключается через CHAPTERS_API_BASE.

    python chapters.py запись.transcript.json
    python chapters.py запись.transcript.json --model gemma-4-31b-noreason
    python chapters.py запись.transcript.json --max-parts 8
"""

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request

for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8", errors="replace")

HERE = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.path.join(os.path.dirname(HERE), ".env")


def _env(name, default=""):
    """Переменная окружения, иначе строка NAME=... из .env в корне репо."""
    value = os.environ.get(name, "").strip()
    if value:
        return value
    try:
        with open(ENV_FILE, encoding="utf-8") as f:
            for line in f:
                k, sep, v = line.strip().partition("=")
                if sep and k.strip() == name:
                    return v.strip().strip('"').strip("'")
    except OSError:
        pass
    return default


BASE = _env("CHAPTERS_API_BASE", "https://api.neuraldeep.ru/v1").rstrip("/")
DEFAULT_MODEL = _env("CHAPTERS_MODEL", "qwen3.6-35b-a3b-noreason")

PROMPT = """Ты монтажёр. Тебе дан разбор записи экрана по пронумерованным блокам: что
говорил автор и/или какой текст был виден на экране. Собери СМЫСЛОВЫЕ ЧАСТИ.

Правила:
- часть — это непрерывный диапазон блоков, части идут подряд и не пересекаются;
- вместе части покрывают все блоки от первого до последнего;
- частей должно быть от 3 до {max_parts};
- заголовок: 3-6 слов, по делу, без "введение" и "заключение";
- суть: одно предложение, что именно произошло в этой части;
- хук: первая строка поста для человека, который НЕ программист и пока не
  верит, что от ИИ есть толк. Про РЕЗУЛЬТАТ, а не про устройство: что
  получилось, сколько времени или денег сэкономило, что чуть не сломалось,
  что вышло неловко. Годится узнаваемая ситуация, число из жизни (минуты,
  разы, рубли) или честное признание в провале — провалы убеждают скептика
  сильнее успехов. ЗАПРЕЩЕНО: названия библиотек и кодеков, миллисекунды,
  слова "алгоритм", "индекс", "порог", "функция", "скрипт падает". Без
  "а вы знали" и без многоточий.

Ответь ТОЛЬКО массивом JSON, без пояснений и без markdown-обёртки:
[{{"from": 0, "to": 4, "title": "...", "gist": "...", "hook": "..."}}]

Блоки:
{blocks}"""


def die(msg):
    print(f"ошибка: {msg}", file=sys.stderr)
    sys.exit(1)


def api_key():
    key = _env("NEURALDEEP_KEY")
    if key:
        return key
    die("нет ключа: задай NEURALDEEP_KEY в окружении или в .env (см. .env.example)")


def ask(model, prompt, key, temperature=0.3):
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": temperature,
    }).encode("utf-8")
    req = urllib.request.Request(
        BASE + "/chat/completions", data=body,
        headers={"Authorization": "Bearer " + key,
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            data = json.load(r)
    except urllib.error.HTTPError as e:
        die(f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:300]}")
    except urllib.error.URLError as e:
        die(f"сеть: {e}")
    return data["choices"][0]["message"]["content"]


def parse_parts(text):
    """
    Достаём массив из ответа.

    Модели любят обернуть JSON в ```json или дописать вежливое предложение
    сверху, поэтому берём первый же массив по скобкам, а не парсим целиком.
    """
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-z]*\s*|\s*```$", "", text)
    i, j = text.find("["), text.rfind("]")
    if i < 0 or j < 0:
        return None
    try:
        parts = json.loads(text[i:j + 1])
    except json.JSONDecodeError:
        return None
    return parts if isinstance(parts, list) else None


def sanitize(parts, n):
    """
    Приводим ответ модели к непрерывному покрытию без дыр и наложений.

    Модель ошибается предсказуемо: пропускает блок между частями, залезает
    концом одной части в начало следующей, изредка выдумывает номер за
    границей. Чиним молча — содержательного смысла в этих ошибках нет.
    """
    out = []
    for p in parts:
        try:
            a, b = int(p["from"]), int(p["to"])
        except (KeyError, TypeError, ValueError):
            continue
        a, b = max(0, min(a, n - 1)), max(0, min(b, n - 1))
        if b < a:
            a, b = b, a
        out.append({"from": a, "to": b,
                    "title": str(p.get("title", "")).strip() or "без названия",
                    "gist": str(p.get("gist", "")).strip(),
                    "hook": str(p.get("hook", "")).strip()})
    if not out:
        return []
    out.sort(key=lambda p: p["from"])

    fixed, cursor = [], 0
    for p in out:
        p["from"] = cursor          # закрываем дыру перед частью
        if p["to"] < p["from"]:
            continue
        cursor = p["to"] + 1
        fixed.append(p)
    if fixed and fixed[-1]["to"] < n - 1:
        fixed[-1]["to"] = n - 1     # хвост дотягиваем до конца
    return fixed


def short(t):
    m, s = divmod(int(t), 60)
    return f"{m:02d}:{s:02d}"


def main():
    p = argparse.ArgumentParser(
        description="смысловая разбивка расшифровки на части")
    p.add_argument("src", help=".transcript.json от transcribe.py или .timeline.json от timeline.py")
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--max-parts", type=int, default=8)
    p.add_argument("--out-dir", default="")
    args = p.parse_args()

    if not os.path.isfile(args.src):
        die(f"нет файла: {args.src}")
    with open(args.src, encoding="utf-8") as f:
        data = json.load(f)
    # На вход годится и расшифровка речи, и сводная лента. Для скринкаста это
    # принципиально: речи может не быть вовсе — на нашей записи вышло ноль
    # слов, — а весь смысл лежит в тексте на экране.
    if data.get("rows") is not None:
        blocks, kind = [], "лента"
        for r in data["rows"]:
            parts = []
            if r.get("said"):
                parts.append("Говорит: " + r["said"])
            if r.get("shown"):
                parts.append("На экране: " + " ; ".join(r["shown"]))
            blocks.append({"start": r["start"], "end": r["end"],
                           "text": " / ".join(parts)})
    else:
        blocks, kind = data.get("blocks") or [], "расшифровка"
    blocks = [b for b in blocks if b.get("text", "").strip()]
    if len(blocks) < 2:
        die("меньше двух непустых блоков — разбивать нечего")

    listing = "\n".join(
        f"[{i}] {short(b['start'])} {b['text']}" for i, b in enumerate(blocks))
    prompt = PROMPT.format(max_parts=args.max_parts, blocks=listing)
    print(f"источник: {kind}, блоков {len(blocks)}, символов в запросе "
          f"{len(prompt)}, модель {args.model}")

    key = api_key()
    answer = ask(args.model, prompt, key)
    parts = parse_parts(answer)
    if parts is None:
        # одна повторная попытка с нулевой температурой и напоминанием
        print("  ответ не разобрался как JSON, повторяю строже")
        answer = ask(args.model, prompt + "\n\nТОЛЬКО JSON-массив.", key, 0.0)
        parts = parse_parts(answer)
    if parts is None:
        die("модель дважды ответила не JSON:\n" + answer[:400])

    parts = sanitize(parts, len(blocks))
    if not parts:
        die("после проверки не осталось ни одной части")

    for p_ in parts:
        p_["start"] = blocks[p_["from"]]["start"]
        p_["end"] = blocks[p_["to"]]["end"]

    stem = re.sub(r"\.(transcript|timeline)\.json$", "",
                  os.path.basename(args.src))
    out_dir = args.out_dir or os.path.dirname(os.path.abspath(args.src))
    base = os.path.join(out_dir, stem)

    with open(base + ".chapters.json", "w", encoding="utf-8") as f:
        json.dump({"source": data.get("source"), "model": args.model,
                   "parts": parts}, f, ensure_ascii=False, indent=1)

    with open(base + ".chapters.md", "w", encoding="utf-8") as f:
        f.write(f"# Части — {data.get('source', stem)}\n\n")
        for i, p_ in enumerate(parts, 1):
            f.write(f"## {i}. {p_['title']}  ·  {short(p_['start'])}"
                    f"–{short(p_['end'])}\n\n")
            if p_["gist"]:
                f.write(p_["gist"] + "\n\n")
            if p_["hook"]:
                f.write(f"> Хук: {p_['hook']}\n\n")

    print(f"\nчастей {len(parts)}:")
    for i, p_ in enumerate(parts, 1):
        print(f"  {i}. {short(p_['start'])}–{short(p_['end'])}  {p_['title']}")
    print(f"\nфайлы: {stem}.chapters.json / .chapters.md")


if __name__ == "__main__":
    main()
