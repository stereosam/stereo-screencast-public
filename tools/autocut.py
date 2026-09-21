#!/usr/bin/env python3
"""
Автомонтаж скринкаста.

Что делает:
  1) ищет участки, где автор молчит, и ускоряет их — сильно там, где на
     экране покой (ждём ответ модели), помягче там, где идёт тихая возня
     вроде набора промпта. Речь не трогает вообще;
  2) ловит уведомления, всплывающие в верхней полосе экрана, и замазывает
     эту полосу ТОЛЬКО на время их появления;
  3) отрезает голову и хвост — панель управления, из которой включили и
     выключили запись экрана.

Как устроено (важно для понимания ключей):
  - анализ идёт по сетке 4 кадра/с: движение в кадре + RMS звука;
  - верхняя полоса из анализа движения ИСКЛЮЧЕНА, иначе всплывшее
    уведомление ломает детект простоя;
  - уведомление детектится не по «кадр отличается от предыдущего», а по
    «полоса отличается от своего медианного (чистого) состояния» — поэтому
    ловится вся длительность всплытия, а не два кадра на его краях;
  - ускорение делается ВЫБРОСОМ КАДРОВ (select), а не concat из сотни
    кусков: один проход ffmpeg, память не растёт от длины видео;
  - звук собирается numpy по той же кадровой сетке, что и видео, поэтому
    рассинхрон невозможен по построению.

Зависимости: ffmpeg + ffprobe в PATH, numpy.
    pip install numpy

Примеры:
    python autocut.py in.mp4 out.mp4
    python autocut.py in.mp4 out.mp4 --dry-run
    python autocut.py in.mp4 out.mp4 --speed 6 --min-idle 1.5
    python autocut.py in.mp4 out.mp4 --mask always --mask-top 0.08
    python autocut.py in.mp4 out.mp4 --mode audio   # резать только по тишине
"""

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import wave

import numpy as np

# консоль Windows по умолчанию cp1251 — без этого падает на стрелках и кириллице
for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8", errors="replace")

# сетка анализа: сколько раз в секунду смотрим на кадр и на звук
SAMPLE_FPS = 4
# размер уменьшенного кадра для оценки движения (нужна динамика, не детали)
MW, MH_PX = 160, 90
# размер уменьшенной верхней полосы для детекта уведомлений
SW, SH = 320, 40
# частота звука для анализа
A_SR = 8000
# целевая частота звука на выходе
OUT_SR = 48000
# запас вокруг вырезаемой накладки (она растворяется, а не исчезает), сек
CUT_PAD = 0.6


# ---------------------------------------------------------------- утилиты

def sh(cmd, capture=True):
    return subprocess.run(cmd, capture_output=capture, check=True)


def die(msg):
    print(f"ошибка: {msg}", file=sys.stderr)
    sys.exit(1)


def need_tools():
    for tool in ("ffmpeg", "ffprobe"):
        if shutil.which(tool) is None:
            die(f"{tool} не найден в PATH")


def graph_opt():
    """
    Ключ «взять фильтрграф из файла» переехал: до ffmpeg 7 это было
    -filter_complex_script, начиная с 7 — общий синтаксис -/filter_complex,
    а в 9.0 старое имя уже удалено ('Unrecognized option'). Спрашиваем сам
    бинарник, а не гадаем по номеру версии — сборки бывают всякие.
    """
    if graph_opt.cached is None:
        r = subprocess.run(
            ["ffmpeg", "-hide_banner", "-filter_complex_script", "?no?",
             "-f", "null", "-"],
            capture_output=True, text=True, errors="ignore")
        graph_opt.cached = ("-/filter_complex"
                            if "Unrecognized option" in (r.stderr or "")
                            else "-filter_complex_script")
    return graph_opt.cached


graph_opt.cached = None


def probe(path):
    out = sh([
        "ffprobe", "-v", "error", "-show_streams", "-show_format",
        "-of", "json", path,
    ]).stdout
    info = json.loads(out)
    vs = [s for s in info["streams"] if s.get("codec_type") == "video"]
    aud = [s for s in info["streams"] if s.get("codec_type") == "audio"]
    if not vs:
        die("во входном файле нет видеодорожки")
    v = vs[0]

    fps = 0.0
    for key in ("avg_frame_rate", "r_frame_rate"):
        raw = v.get(key) or "0/0"
        num, _, den = raw.partition("/")
        try:
            num, den = float(num), float(den or 1)
        except ValueError:
            continue
        if den and num:
            fps = num / den
            break
    if not fps:
        die("не удалось определить частоту кадров входа")

    return {
        "dur": float(info["format"]["duration"]),
        "fps": fps,
        "w": int(v["width"]),
        "h": int(v["height"]),
        "has_audio": bool(aud),
    }


# ------------------------------------------------------------ измерения

def hw_flags(name):
    """
    Ключи аппаратного декода.

    Для QSV мало сказать -hwaccel: кадры выйдут в формате 'qsv' (в видеопамяти),
    и любой обычный фильтр (crop/scale) с ними не стыкуется — граф падает на
    'Impossible to convert between the formats'. -hwaccel_output_format nv12
    возвращает кадры в системную память, где фильтры их и ждут.
    """
    if name == "none":
        return []
    if name == "qsv":
        return ["-hwaccel", "qsv", "-hwaccel_output_format", "nv12"]
    return ["-hwaccel", name]


def ff(args_list, hw, capture=True):
    """
    Запустить ffmpeg, при желании с аппаратным декодером.

    Софтверный HEVC — самое дорогое место всей затеи: на вертикальной записи
    экрана айфона это единственное, обо что упирается время. Видеоядро
    распаковывает такое втрое быстрее. Если ускорителя нет или сборка его не
    умеет — молча откатываемся на процессор, а не падаем.

    ВАЖНО: во всех вызовах обязателен -y. Без него ffmpeg на существующем
    выходном файле спрашивает «Overwrite?», не получает ответа, пишет
    'Not overwriting - exiting' и завершается с кодом 0 — то есть проверка
    возвращаемого кода такую осечку НЕ ловит, и наверх приезжает пустой файл.
    """
    if "-y" not in args_list:
        args_list = ["-y", *args_list]
    if hw:
        try:
            return subprocess.run(["ffmpeg", *hw, *args_list],
                                  capture_output=capture, check=True)
        except subprocess.CalledProcessError:
            print("  (аппаратный декод не пошёл — считаю на процессоре)")
    return subprocess.run(["ffmpeg", *args_list],
                          capture_output=capture, check=True)


def cache_path(src):
    return src + ".autocut.npz"


def cache_key(src, strip_px):
    """Кэш действителен, пока не изменился файл или геометрия анализа."""
    st = os.stat(src)
    return "|".join(str(x) for x in (
        6, st.st_size, int(st.st_mtime), strip_px,
        SAMPLE_FPS, MW, MH_PX, SW, SH, A_SR))


def analyze(src, info, strip_px, hw, use_cache=True):
    """
    Все три ряда наблюдений за ОДИН проход по файлу.

    Раньше было четыре запуска ffmpeg — движение, верхняя полоса, полоса под
    ней, звук — и каждый декодировал видео целиком. На 227-секундной записи это
    13 607 распакованных кадров на проход при том, что сетка анализа берёт 908.
    Теперь один вход, три выхода: кадры для движения, ДВОЙНАЯ верхняя полоса
    (её половинки — сама полоса и то, что под ней) и звук. Ряды кладутся в
    .npz рядом с исходником: подбор порогов повторными --dry-run становится
    мгновенным, а он занимает большую часть работы.

    Возвращает словарь: vid (средняя разница кадров), frac (доля заметно
    изменившихся пикселей, %), aud (RMS звука), strip (отличие верхней полосы
    от чистой), below (то же для полосы под ней).
    """
    key = cache_key(src, strip_px)
    cpath = cache_path(src)
    if use_cache and os.path.exists(cpath):
        try:
            z = np.load(cpath, allow_pickle=False)
            if str(z["key"]) == key:
                print("разведка: взята из кэша " + os.path.basename(cpath))
                return {k: z[k] for k in
                        ("vid", "frac", "dev", "aud", "strip", "below")}
        except Exception:                              # noqa: BLE001
            pass

    band = min(2 * strip_px, info["h"]) if strip_px else 0
    tmp = tempfile.mkdtemp(prefix="autocut_scan_")
    try:
        lines = [f"[0:v]fps={SAMPLE_FPS}" + (",split=2[m][s]" if band else "[m]")]
        crop = f"crop=iw:ih-{strip_px}:0:{strip_px}," if strip_px else ""
        lines.append(f"[m]{crop}scale={MW}:{MH_PX},format=gray[mo]")
        if band:
            lines.append(f"[s]crop=iw:{band}:0:0,scale={SW}:{2 * SH},format=gray[so]")
        gpath = os.path.join(tmp, "scan.txt")
        with open(gpath, "w", encoding="utf-8") as fh:
            fh.write(";\n".join(lines))

        mo = os.path.join(tmp, "motion.raw")
        so = os.path.join(tmp, "strip.raw")
        ao = os.path.join(tmp, "audio.raw")
        cmd = ["-v", "error", "-i", src, graph_opt(), gpath,
               "-map", "[mo]", "-f", "rawvideo", "-pix_fmt", "gray", mo]
        if band:
            cmd += ["-map", "[so]", "-f", "rawvideo", "-pix_fmt", "gray", so]
        if info["has_audio"]:
            cmd += ["-map", "0:a:0", "-ac", "1", "-ar", str(A_SR),
                    "-f", "s16le", ao]

        # ffmpeg умеет завершиться с кодом 0, ничего не записав, поэтому
        # успех проверяем по факту наличия кадров, а не по коду возврата
        ff(cmd, hw)
        if hw and os.path.getsize(mo) == 0:
            print("  (аппаратный декод отдал пусто — считаю на процессоре)")
            ff(cmd, [])

        frames = np.fromfile(mo, dtype=np.uint8)
        n = frames.size // (MW * MH_PX)
        if n == 0:
            die("ffmpeg не отдал ни одного кадра — проверь входной файл")
        frames = frames[: n * MW * MH_PX].reshape(n, MH_PX, MW).astype(np.int16)
        # разницу между кадрами i и i+1 приписываем слоту i — интервалу, в
        # котором движение реально произошло (иначе сдвиг 250 мс против звука)
        if n > 1:
            d = np.abs(np.diff(frames, axis=0))
            vid = np.concatenate([d.mean(axis=(1, 2)), [0.0]])
            # Доля ЗАМЕТНО изменившихся пикселей. Средняя разница плоха тем,
            # что мелкое мерцание (счётчик секунд «37s», курсор, спиннер) даёт
            # значение, болтающееся ровно вокруг порога: один и тот же по сути
            # простой то ускоряется, то нет. Доля пикселей такое отсекает
            # честно: тикающий счётчик — десятые доли процента кадра, реальная
            # работа на экране — единицы и десятки процентов.
            frac = np.concatenate([(d > 8).mean(axis=(1, 2)) * 100.0, [0.0]])
            del d
        else:
            vid = np.zeros(n)
            frac = np.zeros(n)

        # Насколько кадр не похож на МЕДИАННЫЙ кадр всего ролика — доля
        # заметно отличающихся пикселей. Ловит полноэкранные накладки: панель
        # управления записью и уход в другое приложение перед остановкой. Они
        # статичны и молчаливы, поэтому по движению и звуку неотличимы от
        # простоя, а вырезать их надо целиком.
        #
        # Именно ДОЛЯ, а не средняя разница. Средняя проваливается на тёмных
        # накладках: заставка Gmail поверх тёмного терминала дала 9-16 при
        # норме 8-12 — неотличимо. По доле пикселей та же заставка даёт 45-56%
        # при норме 28% и p97 42%, то есть отделяется с запасом.
        dm = np.abs(frames - np.median(frames, axis=0).astype(np.int16))
        dev = (dm > 8).mean(axis=(1, 2)) * 100.0
        del frames, dm

        strip = np.zeros(n)
        below = np.zeros(n)
        if band:
            b = np.fromfile(so, dtype=np.uint8)
            m = b.size // (SW * 2 * SH)
            b = b[: m * SW * 2 * SH].reshape(m, 2 * SH, SW).astype(np.int16)
            # чистое состояние полосы = попиксельная медиана по всему ролику:
            # уведомления занимают малую долю времени, медиана их не видит
            top, low = b[:, :SH], b[:, SH:]
            st = np.abs(top - np.median(top, axis=0).astype(np.int16)).mean(axis=(1, 2))
            lo = np.abs(low - np.median(low, axis=0).astype(np.int16)).mean(axis=(1, 2))
            k = min(n, m)
            strip[:k], below[:k] = st[:k], lo[:k]
            del b, top, low

        aud = np.zeros(n)
        if info["has_audio"] and os.path.exists(ao):
            pcm = np.fromfile(ao, dtype=np.int16).astype(np.float32)
            per = A_SR // SAMPLE_FPS      # ровно 2000 сэмплов на слот, всегда
            need = per * n
            if pcm.size < need:
                pcm = np.pad(pcm, (0, need - pcm.size))
            aud = np.sqrt((pcm[:need].reshape(n, per) ** 2).mean(axis=1))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    out = {"vid": vid, "frac": frac, "dev": dev,
           "aud": aud, "strip": strip, "below": below}
    if use_cache:
        try:
            np.savez_compressed(cpath, key=np.array(key), **out)
        except OSError:
            pass
    return out


# ------------------------------------------------------------- сегменты

def auto_thr(series, share, floor_pct=10, top_pct=90):
    """Порог от статистики самого ролика, а не абсолютное число."""
    lo = float(np.percentile(series, floor_pct))
    hi = float(np.percentile(series, top_pct))
    return lo + share * max(hi - lo, 1e-6)


def mask_to_segments(mask, close_slots, min_slots):
    """Булева маска слотов -> список (start, end) с закрытием мелких дырок."""
    m = mask.copy()
    # закрываем дырки: одиночный шумный слот не должен рвать простой на три
    i = 0
    while i < len(m):
        if m[i]:
            i += 1
            continue
        j = i
        while j < len(m) and not m[j]:
            j += 1
        if 0 < i and j < len(m) and (j - i) <= close_slots:
            m[i:j] = True
        i = j

    segs, start = [], None
    for i, flag in enumerate(m):
        if flag and start is None:
            start = i
        elif not flag and start is not None:
            if i - start >= min_slots:
                segs.append((start, i))
            start = None
    if start is not None and len(m) - start >= min_slots:
        segs.append((start, len(m)))
    return segs


def shrink(segs, pad_slots, min_slots):
    """Отступ от краёв: не срезать вдох перед репликой и хвост слова."""
    out = []
    for s, e in segs:
        s2, e2 = s + pad_slots, e - pad_slots
        if e2 - s2 >= min_slots:
            out.append((s2, e2))
    return out


def grow(segs, pad_slots, limit):
    """Расширить сегменты (для замазки — лучше с запасом)."""
    out = []
    for s, e in segs:
        out.append((max(0, s - pad_slots), min(limit, e + pad_slots)))
    # склеиваем пересёкшиеся
    merged = []
    for s, e in out:
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    return merged


def slots_to_frames(segs, fps, total_frames, min_frames, speed=1):
    """Слоты анализа -> куски кадров (f0, f1, скорость), без наложений."""
    out = []
    for s, e in segs:
        f0 = max(0, int(round(s / SAMPLE_FPS * fps)))
        f1 = min(total_frames, int(round(e / SAMPLE_FPS * fps)))
        if f1 - f0 < min_frames:
            continue
        if out and f0 <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], f1), speed)
        else:
            out.append((f0, f1, speed))
    return out


def merge_fast(*groups):
    """
    Слить куски с разной скоростью в одну непересекающуюся ленту.

    Пересечься они не должны (условия взаимоисключающие), но после отступов
    и округления до кадров края могут наехать — тогда побеждает тот, что
    начался раньше, а второй подрезается.
    """
    out = []
    for f0, f1, spd in sorted([x for g in groups for x in g]):
        if out and f0 < out[-1][1]:
            f0 = out[-1][1]
        if f1 - f0 >= spd:
            out.append((f0, f1, spd))
    return out


# ------------------------------------------------------------- рендер

def build_filter(regions, mask_times, strip_px, blur_r, fps, width, hold=0.0):
    """
    Один фильтрграф, один проход, без concat и без split-буферизации.

    regions — список (f0, f1, скорость), где скорость 0 означает «выбросить
    совсем», а всё, что не попало ни в один кусок, идёт как есть.

    Ускорение = выброс кадров: внутри куска оставляем каждый N-й кадр, затем
    setpts перенумеровывает уцелевшие в ровную сетку. Вырезание — тот же
    механизм с нулём оставленных кадров, поэтому обрезка головы, хвоста и
    любой накладки в середине не требует отдельной логики.
    """
    lines = [f"[0:v]fps={fps}[cfr]"]
    src = "[cfr]"

    if mask_times:
        enable = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in mask_times)
        # Замазка сжатием, а не boxblur: у боксблюра радиус обязан быть меньше
        # половины стороны плоскости (а у цветовой в yuv420 она ещё вдвое ниже),
        # то есть на тонкой полосе он упирается в потолок и текст остаётся
        # читаемым. Сжать полосу в blur_r раз и растянуть обратно — сила замазки
        # не зависит от высоты полосы, буквы гарантированно не восстановить.
        sw = max(2, (width // blur_r) // 2 * 2)
        sh = max(2, (strip_px // blur_r) // 2 * 2)
        lines.append("[cfr]split[main][top]")
        lines.append(
            f"[top]crop=iw:{strip_px}:0:0,"
            f"scale={sw}:{sh}:flags=area,"
            f"scale={width}:{strip_px}:flags=bicubic[topblur]"
        )
        lines.append(f"[main][topblur]overlay=0:0:enable='{enable}'[msk]")
        src = "[msk]"

    if regions:
        inside, keep = [], []
        for f0, f1, spd in regions:
            inside.append(f"between(n,{f0},{f1 - 1})")
            if spd >= 2:
                keep.append(f"between(n,{f0},{f1 - 1})*not(mod(n-{f0},{spd}))")
        core = "(1-(" + "+".join(inside) + "))"
        if keep:
            core += "+(" + "+".join(keep) + ")"
    else:
        core = "1"
    tail = (f",tpad=stop_mode=clone:stop_duration={hold:.3f}" if hold > 0 else "")
    # Последний кадр придерживаем: без этого ролик обрывается на полуслове —
    # особенно заметно, когда перед концом идёт сильно ускоренный кусок и
    # финал прилетает на восьмикратной скорости.
    lines.append(f"{src}select='{core}',setpts=N/FRAME_RATE/TB{tail}[vout]")

    return ";\n".join(lines)


def build_audio(src, pieces, fps, sr, spf, out_wav, hold=0.0, fade_ms=8):
    """
    Звук собирается по ТОЙ ЖЕ кадровой сетке, что и видео.

    Простой — это по определению тишина, поэтому вместо ускорения (atempo
    на тишине бессмысленен, а нарезка комнатного тона по кадрам даёт гул на
    частоте кадров) вставляем ровно столько тишины, сколько кадров осталось
    после выброса. Края реплик подрезаются коротким фейдом — чтобы стык не
    щёлкал.
    """
    proc = sh([
        "ffmpeg", "-v", "error", "-i", src,
        "-vn", "-ac", "2", "-ar", str(sr), "-f", "s16le", "-",
    ])
    pcm = np.frombuffer(proc.stdout, dtype=np.int16).reshape(-1, 2)

    need = max(f1 for _, _, f1, _ in pieces) * spf
    if pcm.shape[0] < need:
        pcm = np.pad(pcm, ((0, need - pcm.shape[0]), (0, 0)))

    fade = max(1, int(sr * fade_ms / 1000))
    ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)[:, None]

    chunks = []
    for kind, f0, f1, spd in pieces:
        if kind == "cut":
            continue
        if kind == "fast":
            kept = math.ceil((f1 - f0) / spd)
            chunks.append(np.zeros((kept * spf, 2), dtype=np.int16))
            continue
        block = pcm[f0 * spf: f1 * spf].astype(np.float32)
        if block.shape[0] > 2 * fade:
            block[:fade] *= ramp
            block[-fade:] *= ramp[::-1]
        chunks.append(block.astype(np.int16))

    if hold > 0:                      # тишина под удержанный кадр
        chunks.append(np.zeros((int(hold * sr), 2), dtype=np.int16))
    data = np.concatenate(chunks) if chunks else np.zeros((0, 2), np.int16)
    with wave.open(out_wav, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(data.tobytes())
    return data.shape[0] / sr


# ---------------------------------------------------------------- main

def main():
    p = argparse.ArgumentParser(
        description="автомонтаж скринкаста: ускорить простои, замазать уведомления")
    p.add_argument("src")
    p.add_argument("dst")
    p.add_argument("--speed", type=int, default=8,
                   help="во сколько раз ускорять простой (целое, по умолч. 8)")
    p.add_argument("--min-idle", type=float, default=1.2,
                   help="короче этого простой не трогаем, сек")
    p.add_argument("--pad", type=float, default=0.25,
                   help="отступ от краёв простоя, сек — чтобы не глотать речь")
    p.add_argument("--mode", choices=["both", "audio"], default="both",
                   help="both = тихо И статично; audio = резать по одной тишине")
    p.add_argument("--v-thr", default="auto",
                   help="порог движения: auto или число 0-255")
    p.add_argument("--a-thr", default="auto",
                   help="порог громкости: auto или число (RMS int16)")
    p.add_argument("--mask", choices=["auto", "always", "off"], default="auto",
                   help="верхняя полоса: auto = только когда всплыло уведомление")
    p.add_argument("--mask-top", type=float, default=0.10,
                   help="высота полосы: доля кадра (<1) или пиксели (>=1)")
    p.add_argument("--mask-thr", default="auto",
                   help="порог детекта уведомления: auto или число")
    p.add_argument("--mask-min", type=float, default=0.5,
                   help="короче этого всплытие игнорируем, сек")
    p.add_argument("--mask-pad", type=float, default=0.5,
                   help="запас по краям замазки, сек")
    p.add_argument("--blur", type=int, default=20,
                   help="сила замазки: во сколько раз сжимается полоса")
    p.add_argument("--fps", type=int, default=0,
                   help="частота кадров выхода (0 = округлить исходную)")
    p.add_argument("--crf", type=int, default=20)
    p.add_argument("--preset", default="veryfast")
    p.add_argument("--vcodec", default="libx264",
                   help="кодировщик: libx264 (везде) или h264_qsv (видеоядро "
                        "Intel — в разы быстрее на слабом ноуте)")
    p.add_argument("--hwaccel", default="none",
                   help="аппаратный декод. По умолчанию none — и это не лень. "
                        "Замер на записи экрана 1180x2556 HEVC 227 с: чистый "
                        "декод в никуда софтом 54 с, qsv 18 с — но как только "
                        "кадры нужны фильтрам, их приходится тащить из "
                        "видеопамяти обратно, и выигрыш уходит в минус "
                        "(d3d11va 194 с, qsv с выгрузкой не уложился и в 5 мин). "
                        "Ускоритель тут выигрывает только на КОДИРОВАНИИ: "
                        "--vcodec h264_qsv")
    p.add_argument("--speed-typing", type=int, default=3,
                   help="во сколько раз ускорять НАБОР ТЕКСТА и прочую тихую "
                        "возню на экране (1 = не трогать, по умолч. 3)")
    p.add_argument("--trim", default="auto",
                   help="вырезать полноэкранные накладки (панель управления "
                        "записью): auto, off или порог отличия от типичного "
                        "кадра числом")
    p.add_argument("--mask-max", type=float, default=8.0,
                   help="замазку длиннее этого помечаем в отчёте как "
                        "подозрительную (но всё равно замазываем), сек")
    p.add_argument("--hold-end", type=float, default=1.5,
                   help="придержать последний кадр в конце, сек (0 = не держать)")
    p.add_argument("--no-audio", action="store_true",
                   help="выход без звуковой дорожки (под переозвучку); "
                        "на разметку это не влияет — она по звуку исходника")
    p.add_argument("--no-cache", action="store_true",
                   help="не брать и не писать .autocut.npz с рядами разведки")
    p.add_argument("--dry-run", action="store_true",
                   help="только показать, что будет вырезано и замазано")
    p.add_argument("--keep-temp", action="store_true")
    args = p.parse_args()

    need_tools()
    if not os.path.isfile(args.src):
        die(f"нет файла: {args.src}")
    if args.speed < 2:
        die("--speed должен быть целым >= 2 (ускорение = выброс кадров)")

    info = probe(args.src)
    fps = args.fps or max(1, int(round(info["fps"])))
    total_frames = max(1, int(round(info["dur"] * fps)))
    strip_px = (int(round(args.mask_top * info["h"]))
                if args.mask_top < 1 else int(args.mask_top))
    strip_px = max(0, min(strip_px, info["h"] // 2))
    if strip_px % 2:
        strip_px += 1

    print(f"вход: {info['w']}x{info['h']}, {info['fps']:.3f} fps, "
          f"{info['dur']:.1f} с, звук: {'есть' if info['has_audio'] else 'НЕТ'}")
    print(f"выход: {fps} fps, ~{total_frames} кадров; "
          f"верхняя полоса: {strip_px} px")

    # ---- измеряем
    hw = hw_flags(args.hwaccel)
    data = analyze(args.src, info, strip_px if args.mask != "off" else 0,
                   hw, use_cache=not args.no_cache)
    vid, aud, frac = data["vid"], data["aud"], data["frac"]

    # порог «на экране тихо» считаем по доле изменившихся пикселей: она не
    # реагирует на тиканье счётчика секунд, в отличие от средней разницы
    v_thr = (max(0.4, auto_thr(frac, 0.20, floor_pct=20, top_pct=90))
             if args.v_thr == "auto" else float(args.v_thr))
    a_thr = (auto_thr(aud, 0.15) if args.a_thr == "auto" else float(args.a_thr))

    print(f"движение: медиана {np.median(frac):.2f}%, p90 {np.percentile(frac, 90):.2f}%"
          f"  -> порог {v_thr:.2f}% изменившихся пикселей")
    print(f"звук:     медиана {np.median(aud):.0f}, p90 {np.percentile(aud, 90):.0f}"
          f"  -> порог {a_thr:.0f}")

    # ---- что ускоряем
    #
    # Три состояния, а не два. Молчит и на экране покой — ждём модель, гнать
    # можно сильно. Молчит, но на экране что-то происходит — печатает промпт
    # или листает: смотреть это в реальном времени скучно, но и в мясорубку
    # отправлять нельзя, поэтому скорость помягче. Говорит — не трогаем вообще,
    # это и есть ролик.
    if not info["has_audio"] and args.mode == "audio":
        die("--mode audio, но звуковой дорожки нет")
    quiet = aud < a_thr
    still = frac < v_thr
    if args.mode == "audio":
        still = np.ones(len(frac), bool)     # режем по одной тишине

    min_slots = max(1, int(round(args.min_idle * SAMPLE_FPS)))
    pad_slots = max(0, int(round(args.pad * SAMPLE_FPS)))

    def segs_of(mask, speed):
        s = mask_to_segments(mask, close_slots=2, min_slots=min_slots)
        s = shrink(s, pad_slots, min_slots)
        return slots_to_frames(s, fps, total_frames,
                               min_frames=max(2, speed), speed=speed)

    idle = segs_of(quiet & still, args.speed)
    typing = (segs_of(quiet & ~still, args.speed_typing)
              if args.speed_typing > 1 else [])
    fast = merge_fast(idle, typing)

    cut_slots = []
    cut_mask = np.zeros(len(frac), bool)
    # ---- полноэкранные накладки (панель управления записью) — вырезать
    #
    # Панель, из которой включают и выключают запись экрана, статична и
    # беззвучна, поэтому по движению и звуку она выглядит как обычный простой.
    # Отличает её то, что кадр РАЗИТЕЛЬНО не похож на типичный кадр ролика.
    # Всплыть она может и в середине (открыл, передумал, закрыл), так что
    # обрезкой краёв тут не обойтись.
    cut = []
    if args.trim != "off":
        dev = data["dev"]
        base = float(np.median(dev))
        spread = float(np.percentile(dev, 90)) - base
        # Порог кладём в разрыв распределения: обычная работа упирается в
        # p97, накладки начинаются заметно выше. Обе оценки на реальной
        # записи сходятся в одну точку (43.7 и 44.6), поэтому берём большую.
        d_thr = (max(base + 1.5 * max(spread, 0.5),
                     float(np.percentile(dev, 97)) * 1.05)
                 if args.trim == "auto" else float(args.trim))
        cut_slots = mask_to_segments(dev > d_thr, close_slots=2, min_slots=1)
        # Накладка не исчезает мгновенно: панель РАСТВОРЯЕТСЯ примерно за
        # полсекунды, и на полупрозрачном кадре отличие от типичного уже
        # читается как норма — без запаса по краям в кадр попадает призрак
        # панели поверх терминала.
        cut_slots = grow(cut_slots, int(round(CUT_PAD * SAMPLE_FPS)), len(dev))
        for c0, c1 in cut_slots:
            cut_mask[c0:c1] = True
        cut = slots_to_frames(cut_slots, fps, total_frames,
                              min_frames=1, speed=0)
        print(f"накладки: непохожесть на типичный кадр {base:.1f}% (p90 "
              f"{base + spread:.1f}%, p97 {np.percentile(dev, 97):.1f}%) "
              f"-> порог {d_thr:.1f}%")


    # ---- уведомления
    mask_times = []
    if args.mask == "always" and strip_px:
        mask_times = [(0.0, info["dur"] + 1.0)]
    elif args.mask == "auto" and strip_px:
        strip = data["strip"]
        m_thr = (max(2.0, auto_thr(strip, 0.35, floor_pct=40, top_pct=98))
                 if args.mask_thr == "auto" else float(args.mask_thr))
        raw = mask_to_segments((strip > m_thr) & ~cut_mask, close_slots=2,
                               min_slots=max(1, int(round(args.mask_min * SAMPLE_FPS))))
        # Длинное окно замазки НЕ выбрасываем. Соблазн был: баннер живёт
        # секунды, а окно на полминуты выглядит как обычный интерфейс, и
        # мутная полоса на пол-ролика некрасива. Но проверка на живой записи
        # показала обратное — в таком окне сидело уведомление почты с адресом
        # владельца в открытую: баннер висит, пока его не смахнут. Красота
        # дешевле утечки, поэтому замазываем всё, а длинные только помечаем.
        cap = int(round(args.mask_max * SAMPLE_FPS))
        segs = grow(raw, int(round(args.mask_pad * SAMPLE_FPS)), len(strip))
        mask_times = [(s / SAMPLE_FPS, e / SAMPLE_FPS) for s, e in segs]
        for s, e in raw:
            if e - s > cap:
                print(f"  замазка {s / SAMPLE_FPS:.2f}-{e / SAMPLE_FPS:.2f} длинная "
                      f"({(e - s) / SAMPLE_FPS:.1f} с) — проверь, что там баннер, "
                      f"а не живой интерфейс")
        covered = sum(e - s for s, e in mask_times)
        print(f"полоса сверху: медиана {np.median(strip):.2f}, "
              f"p98 {np.percentile(strip, 98):.2f} -> порог {m_thr:.2f}")

        # Уведомление может быть ВЫШЕ полосы: тогда его низ останется в кадре
        # незамазанным. Смотрим полосу сразу под маской — если в те же секунды
        # шевелится и она, полосу надо поднимать.
        if raw and strip_px * 2 <= info["h"]:
            below = data["below"]
            hot = np.zeros(len(below), bool)
            for s, e in raw:
                hot[s:min(e, len(below))] = True
            # сравнивать надо с СОБСТВЕННЫМ фоном полосы под замазкой, а не с
            # порогом верхней: во время уведомления приложение обычно ещё и
            # работает, экран под баннером меняется сам по себе — от этого
            # проверка «шевелится ли внизу» срабатывала вхолостую почти всегда
            calm = below[~hot].mean() if (~hot).any() else 0.0
            if hot.any() and below[hot].mean() > 2 * calm + 1.0:
                print(f"  ВНИМАНИЕ: под замазкой ({strip_px} px) в те же секунды тоже\n"
                      f"  что-то меняется — уведомление выше полосы, его низ\n"
                      f"  останется виден. Подними --mask-top (сейчас {args.mask_top}).")

        if covered > 0.4 * info["dur"]:
            print("  ВНИМАНИЕ: замазка накрывает больше 40% ролика — скорее всего\n"
                  "  полоса захватывает живой контент. Уменьши --mask-top или\n"
                  "  подними --mask-thr (либо --mask off).")

    # вырезание главнее ускорения: ускоренные куски под ним подрезаем
    fast_kept = []
    for f0, f1, spd in fast:
        seg = [(f0, f1)]
        for c0, c1, _ in cut:
            seg = [(a, b) for s0, s1 in seg
                   for a, b in ((s0, min(s1, c0)), (max(s0, c1), s1))
                   if b - a >= spd]
        fast_kept += [(a, b, spd) for a, b in seg]
    regions = sorted(cut + fast_kept)

    # ---- раскладка
    pieces, cursor = [], 0
    for f0, f1, spd in regions:
        if f0 > cursor:
            pieces.append(("keep", cursor, f0, 1))
        pieces.append(("cut" if spd == 0 else "fast", f0, f1, spd))
        cursor = f1
    if cursor < total_frames:
        pieces.append(("keep", cursor, total_frames, 1))
    if not pieces:
        die("пустая раскладка — нечего рендерить")

    out_frames = sum(0 if k == "cut" else
                     (f1 - f0) if k == "keep" else math.ceil((f1 - f0) / spd)
                     for k, f0, f1, spd in pieces)
    out_frames += int(round(args.hold_end * fps))
    saved = (total_frames - out_frames) / fps

    if cut:
        print(f"\nвырезано накладок: {len(cut)}")
        # Вырезая кадры, мы вырезаем и звук. Если в этот момент автор говорил,
        # фраза оборвётся — молча так делать нельзя, пусть решает человек.
        loud = 2 * float(np.median(aud))
        for f0, f1, _ in cut:
            s0 = int(f0 / fps * SAMPLE_FPS)
            s1 = max(int(f1 / fps * SAMPLE_FPS), s0 + 1)
            talk = float((aud[s0:s1] > loud).sum()) / SAMPLE_FPS
            note = (f"   ← там {talk:.1f} с звука выше фона, речь оборвётся"
                    if talk >= 0.5 else "")
            print(f"  {f0 / fps:8.2f} → {f1 / fps:8.2f}   "
                  f"({(f1 - f0) / fps:6.2f} с){note}")
    print(f"\nускоряем кусков: {len(fast_kept)} "
          f"(простоев {len(idle)}, набора текста {len(typing)})")
    for f0, f1, spd in fast_kept:
        print(f"  {f0 / fps:8.2f} → {f1 / fps:8.2f}   "
              f"({(f1 - f0) / fps:6.2f} с, x{spd})")
    print(f"уведомлений замазать: {len(mask_times)}")
    for a, b in mask_times:
        print(f"  {a:8.2f} → {b:8.2f}   ({b - a:6.2f} с)")
    print(f"\n{info['dur']:.1f} с -> {out_frames / fps:.1f} с "
          f"(экономия {saved:.1f} с, {saved / max(info['dur'], 1e-6) * 100:.0f}%)")

    if args.dry_run:
        print("\n--dry-run: ничего не рендерил")
        return
    if not regions and not mask_times:
        die("ни простоев, ни уведомлений — рендерить нечего, крути пороги")

    # ---- рендер
    tmp = tempfile.mkdtemp(prefix="autocut_")
    try:
        graph = build_filter(regions, mask_times, strip_px,
                             args.blur, fps, info["w"], args.hold_end)
        gpath = os.path.join(tmp, "graph.txt")
        with open(gpath, "w", encoding="utf-8") as f:
            f.write(graph)

        vpath = os.path.join(tmp, "video.mp4")
        print("\n[1/3] видео...")
        # у аппаратных кодировщиков «качество» называется по-своему:
        # у x264 это -crf, у Intel QSV -global_quality, у NVENC -cq
        if "qsv" in args.vcodec:
            quality = ["-global_quality", str(args.crf)]
        elif "nvenc" in args.vcodec:
            quality = ["-cq", str(args.crf)]
        else:
            quality = ["-crf", str(args.crf)]
        ff([
            "-v", "warning", "-stats", "-y", "-i", args.src,
            graph_opt(), gpath, "-map", "[vout]", "-an",
            "-c:v", args.vcodec, "-preset", args.preset, *quality,
            "-pix_fmt", "yuv420p", "-r", str(fps), "-fps_mode", "cfr",
            vpath,
        ], hw, capture=False)

        if args.no_audio or not info["has_audio"]:
            # Звук ИСХОДНИКА всё равно был нужен: по нему определяется, где
            # автор говорит, а такие места не ускоряются. Выбрасываем его
            # только на выходе — под переозвучку.
            #
            # Контейнер пересобираем даже без звука — ради faststart (иначе
            # плеер ждёт хвост файла, чтобы начать показ).
            #
            # NB: -aspect тут НЕ ставить. Соблазн был: у немого файла ffprobe
            # показывает SAR/DAR = N/A, а у озвученного 1:1 и 295:639, и это
            # выглядит как потерянный тег. На деле N/A означает «пиксель
            # квадратный», то есть ровно то, что нужно, а принудительный
            # -aspect 1180:2556 ffmpeg округляет до SAR 3834:3835 — было
            # правильно, стало кривовато.
            sh([
                "ffmpeg", "-v", "warning", "-y", "-i", vpath,
                "-an", "-c:v", "copy", "-movflags", "+faststart", args.dst,
            ], capture=False)
            print(f"\nготово (без звука): {args.dst}")
            return

        sr = fps * round(OUT_SR / fps)      # чтобы сэмплов на кадр было целое
        spf = sr // fps
        apath = os.path.join(tmp, "audio.wav")
        print("[2/3] звук...")
        alen = build_audio(args.src, pieces, fps, sr, spf, apath, args.hold_end)
        print(f"      {alen:.1f} с, {sr} Гц, {spf} сэмплов на кадр")

        print("[3/3] сборка...")
        sh([
            "ffmpeg", "-v", "warning", "-stats", "-y",
            "-i", vpath, "-i", apath,
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
            "-shortest", "-movflags", "+faststart", args.dst,
        ], capture=False)
        print(f"\nготово: {args.dst}")
    finally:
        if args.keep_temp:
            print(f"временные файлы: {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
