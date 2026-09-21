#!/usr/bin/env python3
"""
Отправить готовый файл себе в Telegram через своего бота.

Зачем отдельный скрипт: Telegram показывает видео КРИВЫМ (растягивает в
квадрат), если в sendVideo не передать width/height/duration — сам он их из
вертикального файла берёт не всегда, хотя в файле аспект прописан верно.
Плюс без обложки в ленте пустой чёрный прямоугольник. Здесь оба параметра
считаются из файла и подставляются всегда.

Токен бота и chat_id — из окружения или из .env в корне репозитория:
    TELEGRAM_BOT_TOKEN=123456:ABC...   (выдаёт @BotFather)
    TELEGRAM_CHAT_ID=123456789         (свой id можно узнать у @userinfobot)

    python send_tg.py out.mp4
    python send_tg.py out.mp4 --caption "что это"
    python send_tg.py отчёт.md --as-file

Только стандартная библиотека и ffmpeg/ffprobe. Файл отправляется потоком,
целиком в память не читается. Bot API принимает до 50 МБ.
"""

import argparse
import json
import mimetypes
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import uuid

for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8", errors="replace")

HERE = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.path.join(os.path.dirname(HERE), ".env")
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".webm"}
LIMIT = 50 * 1024 * 1024


def env(name):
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
    return ""


def probe(path):
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-show_entries",
         "format=duration", "-of", "json", path],
        capture_output=True, text=True, errors="ignore")
    if r.returncode != 0:
        return None
    d = json.loads(r.stdout)
    st = (d.get("streams") or [{}])[0]
    if not st.get("width"):
        return None
    return (int(st["width"]), int(st["height"]),
            int(float(d["format"]["duration"])))


def multipart(fields, files, body_path):
    """
    Собрать тело multipart во временный файл, а не в память.

    Видео бывает на десятки мегабайт; склеивать его в bytes значит держать в
    памяти две копии. Файл на диске потом уходит в urlopen как поток.
    """
    boundary = "----screencast" + uuid.uuid4().hex
    with open(body_path, "wb") as out:
        for name, value in fields.items():
            out.write(f"--{boundary}\r\n".encode())
            out.write(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
            out.write(str(value).encode("utf-8") + b"\r\n")
        for name, path in files.items():
            ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
            fname = os.path.basename(path).replace('"', "")
            out.write(f"--{boundary}\r\n".encode())
            out.write((f'Content-Disposition: form-data; name="{name}"; '
                       f'filename="{fname}"\r\n').encode("utf-8"))
            out.write(f"Content-Type: {ctype}\r\n\r\n".encode())
            with open(path, "rb") as src:
                shutil.copyfileobj(src, out, 1024 * 1024)
            out.write(b"\r\n")
        out.write(f"--{boundary}--\r\n".encode())
    return boundary


def main():
    p = argparse.ArgumentParser(description="отправить файл себе в Telegram")
    p.add_argument("path")
    p.add_argument("--caption", default="")
    p.add_argument("--as-file", action="store_true",
                   help="слать документом, без сжатия и превью")
    args = p.parse_args()

    token, chat = env("TELEGRAM_BOT_TOKEN"), env("TELEGRAM_CHAT_ID")
    if not token or not chat:
        sys.exit("нужны TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID — в окружении или в .env "
                 "(см. .env.example)")
    if not os.path.isfile(args.path):
        sys.exit(f"нет файла: {args.path}")
    size = os.path.getsize(args.path)
    if size > LIMIT:
        sys.exit(f"{size / 1048576:.0f} МБ — Bot API не берёт больше 50 МБ. "
                 f"Пережми (autocut.py --crf 26) или отправь ссылкой.")

    ext = os.path.splitext(args.path)[1].lower()
    meta = None if args.as_file else (probe(args.path) if ext in VIDEO_EXT else None)

    tmp = tempfile.mkdtemp(prefix="send_tg_")
    try:
        fields = {"chat_id": chat}
        if args.caption:
            fields["caption"] = args.caption
        files = {}
        if meta:
            w, h, dur = meta
            method, files["video"] = "sendVideo", args.path
            fields.update(width=w, height=h, duration=dur, supports_streaming="true")
            # обложка: Telegram хочет jpeg не шире 320 и не тяжелее 200 КБ
            thumb = os.path.join(tmp, "thumb.jpg")
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", str(min(3, dur // 4)),
                            "-i", args.path, "-frames:v", "1", "-vf", "scale=320:-2",
                            "-q:v", "4", thumb], capture_output=True)
            if os.path.exists(thumb):
                files["thumbnail"] = thumb
        else:
            method, files["document"] = "sendDocument", args.path

        body = os.path.join(tmp, "body.bin")
        boundary = multipart(fields, files, body)
        print(f"отправляю {size / 1048576:.1f} МБ…")
        with open(body, "rb") as fh:
            req = urllib.request.Request(
                f"https://api.telegram.org/bot{token}/{method}", data=fh,
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                         "Content-Length": str(os.path.getsize(body))})
            try:
                with urllib.request.urlopen(req, timeout=600) as r:
                    res = json.load(r)
            except urllib.error.HTTPError as e:
                res = json.loads(e.read().decode("utf-8", "replace") or "{}")
            except urllib.error.URLError as e:
                # Таймаут на отправке не доказывает, что файл не дошёл: большой
                # файл мог доехать, а ответ — потеряться. Проверь чат, прежде
                # чем слать повторно.
                sys.exit(f"сеть: {e.reason}. Файл мог дойти — проверь чат перед повтором.")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    if res.get("ok"):
        v = res.get("result", {}).get("video") or {}
        extra = f" ({v['width']}x{v['height']})" if v.get("width") else ""
        print("отправлено" + extra)
    else:
        sys.exit(f"НЕ отправлено: {res.get('description') or res}")


if __name__ == "__main__":
    main()
