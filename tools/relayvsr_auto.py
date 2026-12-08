#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
relayvsr_auto.py — автопилот для RelayVSR в ComfyUI (финальная сборка).

1. Анализирует входное видео (ffprobe)
2. САМ выбирает модель x2 или x4 под целевую резолюцию
3. Режет видео на куски (ffmpeg) — защита от OOM
4. Последовательно отправляет куски в ComfyUI через API
5. Склеивает результат в единый файл (ffmpeg)
6. RESUME: после сбоя продолжает с места остановки
7. Самопроверка разрешения каждого полученного файла

Модели (положить в папки ComfyUI/models/...):
  diffusion_models/relayvsr_x2_lightx2v_int8_convrot.safetensors
  diffusion_models/relayvsr_x4_int8_convrot.safetensors
  vae/relayvsr_flash_vae_x2_fp32.safetensors
  vae/relayvsr_flash_vae_x4_fp32.safetensors

Примеры:
  python relayvsr_auto.py movie.mp4 --target 4k
  python relayvsr_auto.py movie.mp4 --target 4k --chunk-sec 5 --detail 0.5
  python relayvsr_auto.py movie.mp4 --target 2k --chunk-sec 10
"""

import argparse
import glob
import json
import math
import os
import random
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
# Вывод Unicode даже когда stdout/stderr — pipe (ланчер): иначе cp1251 падает на эмодзи
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# ---------------------------------------------------------------- настройки

PRESETS = {
    "hd": (1920, 1080),
    "2k": (2560, 1440),
    "4k": (3840, 2160),
}

MODELS = {
    2: ("relayvsr_x2_lightx2v_int8_convrot.safetensors",
        "relayvsr_flash_vae_x2_fp32.safetensors"),
    4: ("relayvsr_x4_int8_convrot.safetensors",
        "relayvsr_flash_vae_x4_fp32.safetensors"),
}

OBJ_INFO = {}   # кэш /object_info сервера
CLIENT_ID = uuid.uuid4().hex

# ---------------------------------------------------------------- утилиты

def die(msg):
    print(f"\n❌ {msg}")
    sys.exit(1)


def run(cmd, check=True, quiet=False):
    if quiet:
        r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        r = subprocess.run(cmd)
    if check and r.returncode != 0:
        raise RuntimeError(f"Команда завершилась с ошибкой: {' '.join(cmd)}")
    return r.returncode


def fmt_time(sec):
    m, s = divmod(int(sec), 60)
    h, m = divmod(m, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:d}:{s:02d}"


def probe(path):
    """Возвращает (width, height, fps, duration_sec) через ffprobe."""
    cmd = ["ffprobe", "-v", "error", "-select_streams", "v:0",
           "-show_entries", "stream=width,height,avg_frame_rate,r_frame_rate",
           "-show_entries", "format=duration", "-of", "json", path]
    out = subprocess.run(cmd, capture_output=True, text=True, check=True).stdout
    j = json.loads(out)
    st = j["streams"][0]
    w, h = int(st["width"]), int(st["height"])
    fps = 30.0
    for key in ("avg_frame_rate", "r_frame_rate"):
        v = st.get(key, "0/1")
        if "/" in v:
            num, den = v.split("/")
            if float(den or 0) > 0:
                fps = float(num) / float(den)
                break
    dur = float(j.get("format", {}).get("duration") or 0)
    return w, h, fps, dur


def probe_dims(path):
    """(width, height) видеофайла через ffprobe."""
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                          "-show_entries", "stream=width,height", "-of", "json", path],
                         capture_output=True, text=True, check=True).stdout
    st = json.loads(out)["streams"][0]
    return int(st["width"]), int(st["height"])

# ---------------------------------------------------------------- HTTP ComfyUI

def http_json(method, url, payload=None, timeout=60):
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            body = json.dumps(json.loads(body), ensure_ascii=False, indent=2)
        except Exception:
            pass
        raise RuntimeError(f"HTTP {e.code} {url}:\n{body[:2500]}")
    except urllib.error.URLError as e:
        raise RuntimeError(f"Нет соединения с ComfyUI ({url}): {e.reason}. Сервер запущен?")


def upload_to_comfy(server, path):
    """Загружает файл в input/ ComfyUI через /upload/image (multipart)."""
    boundary = uuid.uuid4().hex
    name = os.path.basename(path)
    parts = []

    def field(k, v):
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode())

    field("subfolder", "")
    field("type", "input")
    field("overwrite", "true")
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"image\"; "
        f"filename=\"{name}\"\r\nContent-Type: video/mp4\r\n\r\n".encode())
    with open(path, "rb") as f:
        parts.append(f.read())
    parts.append(f"\r\n--{boundary}--\r\n".encode())

    req = urllib.request.Request(
        f"{server}/upload/image", data=b"".join(parts), method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=600) as resp:
        return json.loads(resp.read().decode("utf-8"))


def queue_prompt(server, prompt):
    r = http_json("POST", f"{server}/prompt", {"prompt": prompt, "client_id": CLIENT_ID})
    return r["prompt_id"]


def wait_for(server, prompt_id):
    """Ждёт завершения задачи. Бросает исключение при ошибке/потере задачи."""
    while True:
        hist = http_json("GET", f"{server}/history/{prompt_id}")
        if prompt_id in hist:
            entry = hist[prompt_id]
            st = entry.get("status", {})
            if st.get("status_str") == "error":
                raise RuntimeError(f"ComfyUI выполнил кусок с ошибкой: "
                                   f"{json.dumps(st.get('messages', ''), ensure_ascii=False)[:1500]}")
            if (st.get("completed") or st.get("status_str") == "success") and entry.get("outputs"):
                return entry
        else:
            q = http_json("GET", f"{server}/queue")
            if prompt_id not in json.dumps(q):
                raise RuntimeError("Задача потеряна (возможно, ComfyUI перезапускался). "
                                   "Перезапустите скрипт — он продолжит с места остановки.")
        time.sleep(3)


def find_video_in_outputs(entry):
    """Предпочитает СОХРАНЁННЫЙ файл (type=output):
    новый ComfyUI возвращает в history ещё и исходные файлы."""
    fallback = None
    for out in entry.get("outputs", {}).values():
        if not isinstance(out, dict):
            continue
        for val in out.values():
            if not isinstance(val, list):
                continue
            for item in val:
                if isinstance(item, dict) and "filename" in item:
                    if item.get("type", "output") == "output":
                        return item
                    if fallback is None:
                        fallback = item
    return fallback


def pick_from_output_dir(output_dir, chunk_name, dest, expect=None):
    """Запасной способ: найти файл куска в output/ ComfyUI.
    expect=(w,h) — брать только файл с ожидаемым разрешением."""
    stem = os.path.splitext(chunk_name)[0]
    candidates = []
    for root, _dirs, files in os.walk(output_dir):
        for fn in files:
            if fn.lower().endswith((".mp4", ".mkv", ".webm")) and stem in fn:
                candidates.append(os.path.join(root, fn))
    if not candidates:
        return False
    for c in sorted(candidates, key=os.path.getmtime, reverse=True):
        try:
            if expect is None or probe_dims(c) == expect:
                shutil.copy2(c, dest)
                return True
        except Exception:
            continue
    return False


def download_output(server, entry, dest):
    v = find_video_in_outputs(entry)
    if v:
        url = (f"{server}/view?filename={urllib.parse.quote(v['filename'])}"
               f"&subfolder={urllib.parse.quote(v.get('subfolder', ''))}"
               f"&type={v.get('type', 'output')}")
        with urllib.request.urlopen(url, timeout=600) as r, open(dest, "wb") as f:
            shutil.copyfileobj(r, f)
        return dest
    raise RuntimeError("в history нет пути к файлу; raw outputs: "
                       + json.dumps(entry.get("outputs", {}), ensure_ascii=False)[:600])

# ---------------------------------------------------------------- граф (API)

def default_for(spec):
    if not spec:
        return None
    v = spec[0]
    if isinstance(v, list):          # COMBO: список вариантов
        return v[0] if v else None
    return v


def sanitize_prompt(prompt):
    """Подгоняет граф под реальные виджеты установленной версии ComfyUI."""
    for nid, node in prompt.items():
        ct = node["class_type"]
        if ct not in OBJ_INFO:
            raise RuntimeError(
                f"Нода '{ct}' не найдена. Нужен свежий ComfyUI (nightly) с поддержкой RelayVSR.")
        spec = OBJ_INFO[ct].get("input", {})
        valid = {}
        valid.update(spec.get("required", {}))
        valid.update(spec.get("optional", {}))
        inputs = node["inputs"]
        for key in list(inputs.keys()):
            if isinstance(inputs[key], list):
                continue                       # это ссылка на другую ноду
            if key not in valid:
                del inputs[key]                # неизвестный виджет — убираем
        for key, s in valid.items():           # добавляем недостающие обязательные
            if key in inputs:
                continue
            if s and isinstance(s[0], str):
                continue                       # это вход-ссылка, а не виджет
            d = default_for(s)
            if d is not None:
                inputs[key] = d
    return prompt


def build_prompt(file_value, unet, vae, out_w, out_h, mode, seed, upscale_method, prefix, detail=1.0):
    crop = "center" if mode == "crop" else "disabled"
    return {
        "1": {"class_type": "LoadVideo",
              "inputs": {"file": file_value, "upload": "image"}},
        "2": {"class_type": "GetVideoComponents",
              "inputs": {"video": ["1", 0]}},
        "3": {"class_type": "UNETLoader",
              "inputs": {"unet_name": unet, "weight_dtype": "default"}},
        "4": {"class_type": "VAELoader",
              "inputs": {"vae_name": vae}},
        "5": {"class_type": "RelayVSRConditioning",
              "inputs": {"model": ["3", 0], "images": ["2", 0]}},
        "6": {"class_type": "KSampler",
              "inputs": {"model": ["3", 0], "positive": ["5", 0], "negative": ["5", 0],
                         "latent_image": ["5", 1], "seed": seed, "steps": 1, "cfg": 1.0,
                         "sampler_name": "euler", "scheduler": "simple", "denoise": 1.0}},
        "7": {"class_type": "VSRDecode",
              "inputs": {"vae": ["4", 0], "samples": ["6", 0], "images": ["2", 0], "detail": detail}},
        "8": {"class_type": "ImageScale",
              "inputs": {"image": ["7", 0], "upscale_method": upscale_method,
                         "width": int(out_w), "height": int(out_h), "crop": crop}},
        "9": {"class_type": "CreateVideo",
              "inputs": {"images": ["8", 0], "audio": ["2", 1], "fps": ["2", 2],
                         "bit_depth": "auto", "color_space": "sRGB",
                         "chroma_subsampling": "auto", "codec": "none"}},
        "10": {"class_type": "SaveVideo",
               "inputs": {"video": ["9", 0], "filename_prefix": prefix,
                          "format": "auto", "codec": "auto"}},
    }

# ---------------------------------------------------------------- логика пайплайна

def parse_target(s):
    s = s.strip().lower()
    if s in PRESETS:
        return PRESETS[s], s.upper()
    if "x" in s:
        try:
            w, h = s.split("x")
            return int(w), int(h), f"{w}x{h}"
        except ValueError:
            pass
    die(f"--target: ожидается hd / 2k / 4k или WxH (например 2560x1440), получено '{s}'")


def choose_scale(sw, sh, tw, th):
    """Авто-выбор модели: минимальный коэффициент, покрывающий цель."""
    if sw * 2 >= tw and sh * 2 >= th:
        return 2, f"x2 достаточно: {sw}×2={sw*2} ≥ {tw}"
    return 4, f"x2 не хватает ({sw}×2={sw*2} < {tw}), берём x4"


def compute_out_dims(sw, sh, tw, th, mode):
    if mode in ("stretch", "crop"):
        return tw, th
    scale = min(tw / sw, th / sh)
    w = max(2, int(round(sw * scale)))
    h = max(2, int(round(sh * scale)))
    return w - w % 2, h - h % 2


def split_video(input_path, chunks_dir, chunk_sec, fast):
    os.makedirs(chunks_dir, exist_ok=True)
    pattern = os.path.join(chunks_dir, "chunk_%04d.mp4")
    if fast:
        cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-stats",
               "-i", input_path, "-c", "copy", "-map", "0",
               "-f", "segment", "-segment_time", f"{chunk_sec:g}",
               "-reset_timestamps", "1", pattern]
    else:
        cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-stats",
               "-i", input_path, "-c:v", "libx264", "-crf", "16", "-preset", "veryfast",
               "-force_key_frames", f"expr:gte(t,n_forced*{chunk_sec:g})",
               "-c:a", "aac", "-b:a", "192k",
               "-f", "segment", "-segment_time", f"{chunk_sec:g}",
               "-reset_timestamps", "1", pattern]
    print(f"✂️  Нарезка на куски по ~{chunk_sec:g} сек "
          f"({'быстрый режим -c copy' if fast else 'точная нарезка с перекодированием'})...")
    run(cmd)
    chunks = sorted(glob.glob(os.path.join(chunks_dir, "chunk_*.mp4")))
    if not chunks:
        raise RuntimeError("ffmpeg не создал ни одного куска")
    return chunks


def concat_videos(parts, output, crf):
    listfile = output + ".concat.txt"
    with open(listfile, "w", encoding="utf-8") as f:
        for p in parts:
            f.write("file '" + os.path.abspath(p).replace("\\", "/") + "'\n")
    print("🔗 Склейка кусков (без перекодирования)...")
    ok = run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
              "-f", "concat", "-safe", "0", "-i", listfile, "-c", "copy", output],
             check=False, quiet=True)
    if ok != 0:
        print("   склейка без перекодирования не удалась — перекодирую при склейке...")
        run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-stats",
             "-f", "concat", "-safe", "0", "-i", listfile,
             "-c:v", "libx264", "-crf", str(crf), "-preset", "medium",
             "-c:a", "aac", "-b:a", "192k", output])
    os.remove(listfile)


def load_state(path):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_state(path, state):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)

# ---------------------------------------------------------------- main

def main():
    global OBJ_INFO

    ap = argparse.ArgumentParser(description="Автопилот RelayVSR для ComfyUI")
    ap.add_argument("input", help="входное видео")
    ap.add_argument("--target", default="4k", help="hd / 2k / 4k или WxH (по умолчанию 4k)")
    ap.add_argument("--server", default="http://127.0.0.1:8188", help="адрес ComfyUI")
    ap.add_argument("--chunk-sec", type=float, default=15, help="длина куска в секундах")
    ap.add_argument("--mode", choices=["fit", "stretch", "crop"], default="fit",
                    help="fit=сохранять пропорции (по умолч.), stretch=растянуть точно, crop=обрезать по центру")
    ap.add_argument("--output", default=None, help="итоговый файл")
    ap.add_argument("--workdir", default=None, help="рабочая папка (по умолч. <имя>_relayvsr)")
    ap.add_argument("--seed", default="42", help="число или 'random'")
    ap.add_argument("--upscale-method", default="lanczos",
                    help="метод финальной подгонки размера (lanczos/bicubic/area)")
    ap.add_argument("--detail", type=float, default=1.0,
                    help="детализация VSRDecode: 1.0=максимум (может перешарпить), 0.0=мягкий апскейл")
    ap.add_argument("--fast-split", action="store_true",
                    help="нарезка без перекодирования (-c copy)")
    ap.add_argument("--comfy-input-dir", default=None,
                    help="путь к папке input/ ComfyUI на этом диске (копировать файлы вместо HTTP-загрузки)")
    ap.add_argument("--comfy-output-dir", default=None,
                    help="папка output/ ComfyUI на этом диске (запасной способ забрать готовый файл)")
    ap.add_argument("--retries", type=int, default=1, help="повторов на кусок при ошибке")
    ap.add_argument("--keep-chunks", action="store_true", help="не удалять куски после финиша")
    ap.add_argument("--crf", type=int, default=17, help="CRF при перекодировании склейки")
    args = ap.parse_args()

    server = args.server.rstrip("/")
    input_path = os.path.abspath(args.input)
    if not os.path.exists(input_path):
        die(f"Файл не найден: {input_path}")
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            die(f"'{tool}' не найден в PATH. Установите ffmpeg.")

    # ---- 1. анализ входа
    sw, sh, fps, dur = probe(input_path)
    (tw, th), target_label = parse_target(args.target)
    scale, why = choose_scale(sw, sh, tw, th)
    if scale == 4 and (sw * 4 < tw or sh * 4 < th):
        print(f"⚠️  Даже x4 ({sw}×4={sw*4}) меньше цели {tw}x{th} — финальный размер будет дотянут через {args.upscale_method}.")
    if tw <= sw and th <= sh:
        print(f"⚠️  Цель {tw}x{th} не больше исходника {sw}x{sh} — апскейл избыточен (будет даунскейл).")
    ow, oh = compute_out_dims(sw, sh, tw, th, args.mode)
    unet, vae = MODELS[scale]
    base_seed = random.randint(0, 2**31 - 1) if args.seed == "random" else int(args.seed)

    stem = os.path.splitext(os.path.basename(input_path))[0]
    workdir = os.path.abspath(args.workdir or f"{stem}_relayvsr")
    chunks_dir = os.path.join(workdir, "chunks")
    results_dir = os.path.join(workdir, "results")
    os.makedirs(results_dir, exist_ok=True)
    output = os.path.abspath(args.output or f"{stem}_{target_label}_relayvsr.mp4")

    print("═" * 58)
    print(" RelayVSR AUTO PIPELINE")
    print("═" * 58)
    print(f" Вход        : {os.path.basename(input_path)} ({sw}x{sh}, {fps:.2f} fps, {fmt_time(dur)})")
    print(f" Цель        : {target_label} → {tw}x{th}, режим '{args.mode}'")
    print(f" Финальный   : {ow}x{oh} (ImageScale: {args.upscale_method})")
    print(f" Модель      : x{scale} — {why}")
    print(f"             : {os.path.basename(unet)}")
    print(f" Detail      : {args.detail}")
    print(f" Куски       : по ~{args.chunk_sec:g} сек ≈ {max(1, math.ceil(dur / args.chunk_sec))} шт.")
    print(f" Сервер      : {server}")
    print("═" * 58)
    if args.chunk_sec > 15 and th >= 2160:
        print("💡 Для 4K рекомендую куски покороче (--chunk-sec 8..10), если будет OOM.")

    plan = {"input": input_path, "target": [tw, th], "mode": args.mode,
            "chunk_sec": args.chunk_sec, "scale": scale, "out": [ow, oh],
            "detail": args.detail}

    # ---- 2. состояние (resume)
    state_path = os.path.join(workdir, "state.json")
    state = load_state(state_path)
    if state.get("plan") and state["plan"] != plan:
        die("Параметры изменились относительно прошлой попытки. Удалите папку "
            f"{workdir} и запустите заново.")
    state["plan"] = plan
    state.setdefault("done", {})
    save_state(state_path, state)

    # ---- 3. нарезка
    existing = sorted(glob.glob(os.path.join(chunks_dir, "chunk_*.mp4")))
    chunks = existing if existing else split_video(input_path, chunks_dir, args.chunk_sec, args.fast_split)
    print(f"📦 Кусков к обработке: {len(chunks)}")

    # ---- 4. подключение к ComfyUI
    try:
        OBJ_INFO = http_json("GET", f"{server}/object_info", timeout=120)
    except RuntimeError as e:
        die(str(e))
    try:
        sanitize_prompt(build_prompt("dummy.mp4", unet, vae, ow, oh,
                                     args.mode, 1, args.upscale_method, "probe", args.detail))
    except RuntimeError as e:
        die(str(e))

    # ---- 5. цикл обработки кусков
    times = []
    try:
        for i, chunk in enumerate(chunks):
            name = os.path.basename(chunk)
            result_path = os.path.join(results_dir, f"{os.path.splitext(name)[0]}_out.mp4")
            if name in state["done"] and os.path.exists(state["done"][name]):
                print(f"[{i+1}/{len(chunks)}] {name} — уже готов, пропускаю")
                continue

            print(f"[{i+1}/{len(chunks)}] {name} — загрузка в ComfyUI...")
            attempt = 0
            while True:
                attempt += 1
                try:
                    if args.comfy_input_dir:
                        remote = os.path.join(args.comfy_input_dir, name)
                        shutil.copy2(chunk, remote)
                        file_value = name
                    else:
                        up = upload_to_comfy(server, chunk)
                        sub = up.get("subfolder") or ""
                        file_value = f"{sub}/{up['name']}" if sub else up["name"]

                    prompt = sanitize_prompt(build_prompt(
                        file_value, unet, vae, ow, oh, args.mode,
                        (base_seed + i) % (2**31), args.upscale_method,
                        f"relayvsr_auto/{os.path.splitext(name)[0]}", args.detail))
                    t0 = time.time()
                    pid = queue_prompt(server, prompt)
                    entry = wait_for(server, pid)
                    try:
                        download_output(server, entry, result_path)
                    except RuntimeError:
                        if not (args.comfy_output_dir and
                                pick_from_output_dir(args.comfy_output_dir, name, result_path,
                                                     expect=(ow, oh))):
                            raise
                    gw, gh = probe_dims(result_path)
                    if (gw, gh) != (ow, oh):
                        print(f"    ⚠️  получен файл {gw}x{gh} вместо {ow}x{oh} — подменяю корректным...")
                        if not (args.comfy_output_dir and
                                pick_from_output_dir(args.comfy_output_dir, name, result_path,
                                                     expect=(ow, oh))):
                            raise RuntimeError(f"Нигде не найден файл {ow}x{oh} для куска {name}")

                    if args.comfy_input_dir and os.path.exists(remote):
                        os.remove(remote)

                    dt = time.time() - t0
                    times.append(dt)
                    state["done"][name] = result_path
                    save_state(state_path, state)

                    avg = sum(times) / len(times)
                    eta = avg * (len(chunks) - i - 1)
                    print(f"    ✅ готово за {fmt_time(dt)}; осталось ~{fmt_time(eta)}")
                    break
                except Exception as e:
                    print(f"    ⚠️  ошибка: {e}")
                    if attempt > args.retries:
                        die(f"Кусок {name} не обработался после {attempt} попыток.\n"
                            f"Исправьте причину и перезапустите скрипт — он продолжит с этого куска.")
                    print(f"    повтор {attempt}/{args.retries}...")
                    time.sleep(2)
    except KeyboardInterrupt:
        print("\n⏸ Остановлено пользователем. Прогресс сохранён — перезапустите скрипт, чтобы продолжить.")
        sys.exit(0)

    # ---- 6. склейка
    parts = []
    for chunk in chunks:
        name = os.path.basename(chunk)
        p = state["done"].get(name)
        if not p or not os.path.exists(p):
            die(f"Не найден результат куска {name}")
        parts.append(p)

    print(f"🎬 Итоговая склейка → {output}")
    concat_videos(parts, output, args.crf)

    if not args.keep_chunks:
        shutil.rmtree(chunks_dir, ignore_errors=True)
    # дочистить промежуточные сохранения кусков в output/relayvsr_auto (файлы + пустую папку)
    if args.comfy_output_dir:
        rd = os.path.join(args.comfy_output_dir, "relayvsr_auto")
        if os.path.isdir(rd):
            for fn in os.listdir(rd):
                if fn.startswith("chunk_") and fn.endswith(".mp4"):
                    try:
                        os.remove(os.path.join(rd, fn))
                    except OSError:
                        pass
            try:
                if not os.listdir(rd):
                    os.rmdir(rd)
            except OSError:
                pass
    print("═" * 58)
    print(f"✅ ГОТОВО: {output}")
    print(f"   Промежуточные результаты кусков: {results_dir}")
    if not args.comfy_input_dir:
        print("   ℹ️  Куски, загруженные по HTTP, остались в папке input/ ComfyUI — их можно удалить вручную.")
    print("═" * 58)


if __name__ == "__main__":
    main()