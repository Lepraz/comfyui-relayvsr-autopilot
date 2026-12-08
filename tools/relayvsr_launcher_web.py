#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
relayvsr_launcher_web.py - browser launcher for the RelayVSR Autopilot.

Build 4: silent Recycle Bin (no shell dialog, cannot freeze) + cleanup method
         selector + OS Browse dialog + built-in file explorer + live pipeline.
Stdlib only. Takes over the port from an older running instance of itself.

Run:  START_WEB.bat   (or: python relayvsr_launcher_web.py)
Stop: Ctrl+C in the console, or close the console window.
"""

import base64
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

RELAYVSR_BUILD = 4          # START_WEB.bat checks this marker

BASE = Path(__file__).resolve().parent
SCRIPT = BASE / "relayvsr_auto.py"
SETTINGS_PATH = BASE / "launcher_settings.json"
RUNLOG_PATH = BASE / "web_run.log"

IS_WIN = os.name == "nt"
NO_WINDOW = 0x08000000 if IS_WIN else 0
PORT = int(os.environ.get("RELAYVSR_WEB_PORT", "8765"))

VIDEO_EXT = (".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v",
             ".mpg", ".mpeg", ".ts", ".m2ts", ".wmv", ".flv")

DEFAULTS = {
    "mode_src": "file", "last_file": "", "last_dir": "",
    "target": "4k", "custom_w": 3840, "custom_h": 2160,
    "chunk_sec": 5.0, "detail": 0.5, "fit_mode": "fit",
    "upscale_method": "lanczos", "crf": 17, "seed": "42", "retries": 1,
    "fast_split": False, "keep_chunks": False,
    "cleanup": True, "cleanup_mode": "trash",
    "comfy_server": "http://127.0.0.1:8188",
    "comfy_input_dir": "", "comfy_output_dir": "", "out_dir": "",
    "recent_paths": [],
}

STATE = {
    "lock": threading.Lock(), "log": deque(maxlen=8000), "seq": 0,
    "running": False, "status": "Idle", "phase": "idle",
    "done": 0, "total": 0, "file_index": 0, "file_name": "",
    "chunk_i": 0, "chunk_n": 0, "chunk_done": 0, "eta": "", "scale": 0,
    "started": 0.0, "finished": 0.0, "error": "", "output": "",
    "proc": None, "stopping": False,
}

PICK_LOCK = threading.Lock()
_TK_OK = None
_OUT_CACHE = None


# ------------------------------------------------------------------ settings
def load_settings():
    s = dict(DEFAULTS)
    try:
        if SETTINGS_PATH.exists():
            data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for k in DEFAULTS:
                    if k in data:
                        s[k] = data[k]
    except Exception:
        pass
    if s.get("mode_src") not in ("file", "dir"):
        s["mode_src"] = "file"
    if s.get("fit_mode") not in ("fit", "stretch", "crop"):
        s["fit_mode"] = "fit"
    if str(s.get("cleanup_mode")) not in ("trash", "delete", "keep"):
        s["cleanup_mode"] = "trash"
    if not isinstance(s.get("recent_paths"), list):
        s["recent_paths"] = []
    return s


def save_settings(s):
    try:
        SETTINGS_PATH.write_text(json.dumps(s, ensure_ascii=False, indent=2),
                                 encoding="utf-8")
    except Exception:
        pass


def push_recent(path):
    if not path:
        return
    s = load_settings()
    rec = [p for p in s.get("recent_paths", []) if p != path]
    rec.insert(0, path)
    s["recent_paths"] = rec[:8]
    save_settings(s)


def detect_comfy_root():
    p = BASE
    for _ in range(8):
        if (p / "main.py").exists() and (p / "input").is_dir() and (p / "output").is_dir():
            return p
        if p.parent == p:
            break
        p = p.parent
    return None


def reset_out_cache():
    global _OUT_CACHE
    _OUT_CACHE = None


def get_out_dir(s=None):
    global _OUT_CACHE
    if _OUT_CACHE is not None:
        return _OUT_CACHE
    s = s or load_settings()
    p = (s.get("out_dir") or "").strip()
    if not p:
        cod = (s.get("comfy_output_dir") or "").strip()
        if cod:
            p = os.path.join(cod, "relayvsr_result")
        else:
            root = detect_comfy_root()
            p = str(root / "output" / "relayvsr_result") if root else str(BASE / "jobs")
    path = Path(p)
    try:
        path.mkdir(parents=True, exist_ok=True)
    except Exception:
        path = BASE / "jobs"
        path.mkdir(parents=True, exist_ok=True)
    _OUT_CACHE = path
    return path


def quick_places():
    s = load_settings()
    root = detect_comfy_root()
    home = Path.home()
    out = []

    def add(label, p, kind):
        if p and os.path.isdir(p):
            out.append({"label": label, "p": str(p), "kind": kind})

    add("Results", str(get_out_dir(s)), "result")
    add("ComfyUI input", s.get("comfy_input_dir") or (str(root / "input") if root else ""), "comfy")
    add("ComfyUI output", s.get("comfy_output_dir") or (str(root / "output") if root else ""), "comfy")
    add("Videos", str(home / "Videos"), "home")
    add("Downloads", str(home / "Downloads"), "home")
    add("Desktop", str(home / "Desktop"), "home")
    add("Documents", str(home / "Documents"), "home")
    add("tools", str(BASE), "home")
    return out


# ------------------------------------------------------------------ process
def console_python():
    exe = sys.executable or "python"
    if exe.lower().endswith("pythonw.exe"):
        cand = exe[:-len("pythonw.exe")] + "python.exe"
        if os.path.exists(cand):
            return cand
    return exe


def child_env():
    env = dict(os.environ)
    for k in ("PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP"):
        env.pop(k, None)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    root = os.path.dirname(os.path.abspath(console_python()))
    for var, rel in (("TCL_LIBRARY", os.path.join("tcl", "tcl8.6")),
                     ("TK_LIBRARY", os.path.join("tcl", "tk8.6"))):
        p = os.path.join(root, rel)
        if os.path.isdir(p):
            env.setdefault(var, p)
    return env


def log(line):
    with STATE["lock"]:
        STATE["seq"] += 1
        STATE["log"].append((STATE["seq"], line))


def set_status(text):
    with STATE["lock"]:
        STATE["status"] = text


RX_FILE = re.compile(r"=====\s*\[(\d+)/(\d+)\]\s*(.+?)\s*=====")
RX_CHUNK = re.compile(r"\[(\d+)/(\d+)\]\s*(chunk_\S+)")
RX_ETA = re.compile(r"(?:осталось|left)\s*~?\s*([0-9:]+)")
RX_SCALE = re.compile(r"x([24])\b")
RX_OUT = re.compile(r"ГОТОВО:\s*(.+)$")


def parse_line(line):
    with STATE["lock"]:
        m = RX_FILE.search(line)
        if m:
            STATE["file_index"] = int(m.group(1))
            STATE["total"] = max(STATE["total"], int(m.group(2)))
            STATE["file_name"] = m.group(3)
            STATE["chunk_i"] = STATE["chunk_n"] = STATE["chunk_done"] = 0
            STATE["phase"] = "split"
            STATE["eta"] = ""
        if "Кусков к обработке" in line or "chunks to process" in line.lower():
            digits = re.findall(r"(\d+)", line)
            if digits:
                STATE["chunk_n"] = int(digits[-1])
        m = RX_CHUNK.search(line)
        if m:
            STATE["chunk_i"] = int(m.group(1))
            STATE["chunk_n"] = max(STATE["chunk_n"], int(m.group(2)))
            STATE["phase"] = "upscale"
            if "пропускаю" in line or "already" in line:
                STATE["chunk_done"] = max(STATE["chunk_done"], STATE["chunk_i"])
        if "готово за" in line or ("done in" in line and "left" in line):
            STATE["chunk_done"] = max(STATE["chunk_done"], STATE["chunk_i"])
            e = RX_ETA.search(line)
            if e:
                STATE["eta"] = e.group(1)
        if "Нарезка" in line or "Splitting" in line:
            STATE["phase"] = "split"
        if "Склейка" in line or "Concat" in line:
            STATE["phase"] = "concat"
        if "Модель" in line:
            sc = RX_SCALE.search(line)
            if sc:
                STATE["scale"] = int(sc.group(1))
        m = RX_OUT.search(line)
        if m:
            STATE["output"] = m.group(1).strip()
            STATE["phase"] = "done"
        if "❌" in line or "[X]" in line:
            STATE["error"] = line.strip()[:300]


# ------------------------------------------------------------------ cleanup
def _recycle_powershell(path):
    """Silent Recycle Bin via VisualBasic FileIO in a separate process.
    That process owns its message pump, so it can never freeze the launcher."""
    p = path.replace("'", "''")
    method = "DeleteDirectory" if os.path.isdir(path) else "DeleteFile"
    ps = ("$ErrorActionPreference='Stop'\n"
          "Add-Type -AssemblyName Microsoft.VisualBasic | Out-Null\n"
          "[Microsoft.VisualBasic.FileIO.FileSystem]::%s('%s','OnlyErrorDialogs','SendToRecycleBin')\n"
          "Write-Output 'RECYCLED'\n" % (method, p))
    enc = base64.b64encode(ps.encode("utf-16-le")).decode("ascii")
    exe = shutil.which("powershell") or shutil.which("pwsh")
    if not exe:
        raise RuntimeError("PowerShell not found")
    r = subprocess.run([exe, "-NoProfile", "-STA", "-EncodedCommand", enc],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=300, stdin=subprocess.DEVNULL,
                       creationflags=NO_WINDOW)
    if "RECYCLED" not in (r.stdout or ""):
        raise RuntimeError((r.stderr or r.stdout or "recycle failed").strip()[-300:])
    return not os.path.exists(path)


def send_to_trash(path, mode="trash"):
    """Returns 'trash' | 'deleted' | 'missing' | 'kept' | 'timeout' | 'failed'.
    Never shows a shell dialog and never deletes permanently by accident."""
    path = os.path.abspath(path)
    if not os.path.exists(path):
        return "missing"
    if mode == "keep":
        return "kept"
    if mode == "trash":
        try:
            from send2trash import send2trash
            send2trash(path)
            if not os.path.exists(path):
                return "trash"
        except ImportError:
            pass
        except Exception:
            pass
        if IS_WIN:
            try:
                if _recycle_powershell(path):
                    return "trash"
            except subprocess.TimeoutExpired:
                return "timeout"
            except Exception:
                pass
        return "failed"
    try:
        if os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
        else:
            os.remove(path)
    except Exception:
        return "failed"
    return "deleted" if not os.path.exists(path) else "failed"


def cleanup(video_path, s):
    mode = str(s.get("cleanup_mode", "trash")).lower()
    if mode not in ("trash", "delete", "keep"):
        mode = "trash"
    if mode == "keep":
        log("[cleanup] kept everything (cleanup method = keep)\n")
        return
    stem = Path(video_path).stem
    state = send_to_trash(str(get_out_dir(s) / (stem + "_relayvsr")), mode)
    text = {
        "trash": "moved to Recycle Bin",
        "deleted": "deleted permanently",
        "missing": "already gone",
        "timeout": "Recycle Bin timed out - folder left in place",
        "failed": "could not be removed (files in use?) - folder left in place",
    }.get(state, state)
    log("[cleanup] workdir: %s\n" % text)
    if state in ("failed", "timeout"):
        log("[cleanup] tip: switch Cleanup method to 'Delete permanently'\n")
    removed = 0
    cin = s.get("comfy_input_dir") or ""
    cod = s.get("comfy_output_dir") or ""
    targets = [cin, os.path.join(cod, "relayvsr_auto") if cod else ""]
    for d in targets:
        if d and os.path.isdir(d):
            for fn in os.listdir(d):
                if fn.startswith("chunk_") and fn.lower().endswith(".mp4"):
                    try:
                        os.remove(os.path.join(d, fn))
                        removed += 1
                    except Exception:
                        pass
    rd = targets[1]
    if rd and os.path.isdir(rd):
        try:
            if not os.listdir(rd):
                os.rmdir(rd)
        except OSError:
            pass
    log("[cleanup] %d temporary chunk file(s) removed\n" % removed)


def collect(opts):
    p = (opts.get("path") or "").strip().strip('"')
    if not p or not os.path.exists(p):
        return None
    if opts.get("mode_src") == "file":
        return [p] if os.path.isfile(p) else None
    try:
        names = sorted(os.listdir(p))
    except OSError:
        return None
    files = [os.path.join(p, fn) for fn in names
             if fn.lower().endswith(VIDEO_EXT) and not fn.startswith((".", "~"))]
    return files or None


def build_cmd(f, s):
    target = str(s.get("target", "4k"))
    if target == "custom":
        target = "%dx%d" % (int(s.get("custom_w", 3840)), int(s.get("custom_h", 2160)))
    cmd = [console_python(), "-u", str(SCRIPT), f,
           "--target", target,
           "--chunk-sec", str(float(s.get("chunk_sec", 5))),
           "--detail", str(round(float(s.get("detail", 0.5)), 3)),
           "--mode", str(s.get("fit_mode", "fit")),
           "--upscale-method", str(s.get("upscale_method", "lanczos")),
           "--crf", str(int(s.get("crf", 17))),
           "--seed", str(s.get("seed", "42")),
           "--retries", str(int(s.get("retries", 1))),
           "--server", str(s.get("comfy_server", "http://127.0.0.1:8188"))]
    if s.get("fast_split"):
        cmd.append("--fast-split")
    if s.get("keep_chunks"):
        cmd.append("--keep-chunks")
    if s.get("comfy_input_dir"):
        cmd += ["--comfy-input-dir", s["comfy_input_dir"]]
    if s.get("comfy_output_dir"):
        cmd += ["--comfy-output-dir", s["comfy_output_dir"]]
    return cmd


def worker(files, s):
    total = len(files)
    ok = 0
    logf = None
    try:
        logf = open(RUNLOG_PATH, "a", encoding="utf-8", errors="replace")
        logf.write("\n===== run %s =====\n" % time.strftime("%Y-%m-%d %H:%M:%S"))
        logf.flush()
    except Exception:
        logf = None
    try:
        for idx, f in enumerate(files, 1):
            if STATE["stopping"]:
                break
            with STATE["lock"]:
                STATE["file_index"] = idx
                STATE["file_name"] = os.path.basename(f)
                STATE["chunk_i"] = STATE["chunk_n"] = STATE["chunk_done"] = 0
            log("\n===== [%d/%d] %s =====\n" % (idx, total, os.path.basename(f)))
            set_status("File %d/%d - processing" % (idx, total))
            cmd = build_cmd(f, s)
            log("[cmd] " + " ".join('"%s"' % a if " " in a else a for a in cmd) + "\n")
            try:
                proc = subprocess.Popen(cmd, cwd=str(get_out_dir(s)),
                                        stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT,
                                        text=True, encoding="utf-8",
                                        errors="replace", bufsize=1,
                                        env=child_env(), creationflags=NO_WINDOW)
            except Exception as exc:
                log("[X] cannot start the engine: %s\n" % exc)
                set_status("Cannot start the engine: %s" % exc)
                return
            with STATE["lock"]:
                STATE["proc"] = proc
            try:
                for line in proc.stdout:
                    if logf:
                        logf.write(line)
                        logf.flush()
                    log(line)
                    parse_line(line)
            except Exception as exc:
                log("[!] log read error: %s\n" % exc)
            finally:
                try:
                    proc.stdout.close()
                except Exception:
                    pass
            rc = proc.wait()
            with STATE["lock"]:
                STATE["proc"] = None
            if STATE["stopping"]:
                log("[!] stopped by user - progress is saved\n")
                set_status("Stopped. Finished %d of %d. Progress saved." % (ok, total))
                return
            if rc != 0:
                set_status("Error on file %d/%d (code %s). Press START to resume."
                           % (idx, total, rc))
                return
            ok += 1
            with STATE["lock"]:
                STATE["done"] = ok
            if s.get("cleanup", True):
                set_status("File %d/%d - cleanup" % (idx, total))
                cleanup(f, s)
        with STATE["lock"]:
            STATE["phase"] = "done"
        set_status("Done. Files processed: %d" % ok)
        log("\n[OK] all done -> %s\n" % get_out_dir(s))
    except Exception as exc:
        set_status("Error: %s" % exc)
        log("[X] %s\n" % exc)
    finally:
        if logf:
            try:
                logf.close()
            except Exception:
                pass
        with STATE["lock"]:
            STATE["running"] = False
            STATE["stopping"] = False
            STATE["proc"] = None
            STATE["finished"] = time.time()


def stop_run():
    with STATE["lock"]:
        proc = STATE["proc"]
        STATE["stopping"] = True
    if proc is None or proc.poll() is not None:
        return {"ok": True, "running": False}
    try:
        if IS_WIN:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           capture_output=True, creationflags=NO_WINDOW)
        else:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "running": False}


# ------------------------------------------------------------------ native pick
DIALOG_SRC = r"""
import os, sys
mode = sys.argv[1]
initial = sys.argv[2] if len(sys.argv) > 2 else ""
import tkinter as tk
from tkinter import filedialog
root = tk.Tk()
root.withdraw()
root.attributes("-topmost", True)
root.update()
if mode == "dir":
    p = filedialog.askdirectory(title="Select a folder with videos",
                                initialdir=initial or os.path.expanduser("~"),
                                parent=root)
else:
    p = filedialog.askopenfilename(
        title="Select a video file",
        initialdir=initial or os.path.expanduser("~"),
        filetypes=[("Video files", "*.mp4 *.mkv *.webm *.mov *.avi *.m4v *.mpg *.mpeg *.ts *.m2ts *.wmv *.flv"),
                   ("All files", "*.*")],
        parent=root)
root.destroy()
sys.stdout.write(p or "")
"""


def _initial_dir(initial):
    p = (initial or "").strip().strip('"')
    if p and os.path.isfile(p):
        p = os.path.dirname(p)
    if p and os.path.isdir(p):
        return os.path.abspath(p)
    return ""


def _tk_available():
    global _TK_OK
    if _TK_OK is None:
        try:
            r = subprocess.run([console_python(), "-c", "import tkinter"],
                               capture_output=True, timeout=20,
                               creationflags=NO_WINDOW, env=child_env())
            _TK_OK = (r.returncode == 0)
        except Exception:
            _TK_OK = False
    return _TK_OK


def _pick_tk(mode, initial):
    r = subprocess.run([console_python(), "-c", DIALOG_SRC, mode, initial],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=3600, cwd=str(BASE),
                       creationflags=NO_WINDOW, env=child_env())
    if r.returncode != 0:
        raise RuntimeError((r.stderr or "tkinter dialog failed").strip()[-300:])
    return (r.stdout or "").strip()


def _pick_powershell(mode, initial):
    init = initial.replace("'", "''")
    if mode == "dir":
        body = """
$d = New-Object System.Windows.Forms.FolderBrowserDialog
$d.Description = 'Select a folder with videos'
$d.ShowNewFolderButton = $true
if ($init -ne '') { $d.SelectedPath = $init }
if ($d.ShowDialog($f) -eq [System.Windows.Forms.DialogResult]::OK) {
  Write-Output ('PICK:' + $d.SelectedPath) } else { Write-Output 'CANCEL' }
"""
    else:
        body = """
$d = New-Object System.Windows.Forms.OpenFileDialog
$d.Title = 'Select a video file'
$d.Filter = 'Video files|*.mp4;*.mkv;*.webm;*.mov;*.avi;*.m4v;*.mpg;*.mpeg;*.ts;*.wmv|All files|*.*'
$d.CheckFileExists = $true
if ($init -ne '') { $d.InitialDirectory = $init }
if ($d.ShowDialog($f) -eq [System.Windows.Forms.DialogResult]::OK) {
  Write-Output ('PICK:' + $d.FileName) } else { Write-Output 'CANCEL' }
"""
    ps = ("$ErrorActionPreference='Stop'\n"
          "Add-Type -AssemblyName System.Windows.Forms | Out-Null\n"
          "$init = '%s'\n"
          "$f = New-Object System.Windows.Forms.Form\n"
          "$f.TopMost = $true\n" % init) + body + "\n$f.Dispose()\n"
    enc = base64.b64encode(ps.encode("utf-16-le")).decode("ascii")
    exe = shutil.which("powershell") or shutil.which("pwsh")
    if not exe:
        raise RuntimeError("PowerShell not found")
    r = subprocess.run([exe, "-NoProfile", "-STA", "-EncodedCommand", enc],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=3600, stdin=subprocess.DEVNULL,
                       creationflags=NO_WINDOW, env=child_env())
    out = (r.stdout or "")
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("PICK:"):
            return line[5:].strip()
        if line == "CANCEL":
            return ""
    raise RuntimeError((r.stderr or out or "dialog failed").strip()[-300:])


def native_pick(mode, initial):
    if not PICK_LOCK.acquire(blocking=False):
        return {"ok": False, "error": "A file dialog is already open. Close it first."}
    try:
        initial = _initial_dir(initial)
        errors = []
        if _tk_available():
            try:
                p = _pick_tk(mode, initial)
                push_recent(p)
                return {"ok": True, "path": p, "cancelled": not p, "via": "tkinter"}
            except Exception as exc:
                errors.append("tkinter: %s" % exc)
        else:
            errors.append("tkinter: not installed in this Python")
        if IS_WIN:
            try:
                p = _pick_powershell(mode, initial)
                push_recent(p)
                return {"ok": True, "path": p, "cancelled": not p, "via": "powershell"}
            except Exception as exc:
                errors.append("powershell: %s" % exc)
        return {"ok": False, "native": False, "error": " | ".join(errors)}
    finally:
        PICK_LOCK.release()


# ------------------------------------------------------------------ fs browsing
def natural_key(s):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


def list_drives():
    drives = []
    if IS_WIN:
        try:
            import ctypes
            mask = ctypes.windll.kernel32.GetLogicalDrives()
            letters = [chr(65 + i) + ":\\" for i in range(26) if mask & (1 << i)]
        except Exception:
            letters = []
        for d in letters:
            item = {"p": d, "label": d.rstrip("\\"), "total": 0, "free": 0}
            try:
                u = shutil.disk_usage(d)
                item["total"], item["free"] = u.total, u.free
            except Exception:
                pass
            drives.append(item)
    else:
        for d in ("/", str(Path.home())):
            if os.path.isdir(d):
                item = {"p": d, "label": d, "total": 0, "free": 0}
                try:
                    u = shutil.disk_usage(d)
                    item["total"], item["free"] = u.total, u.free
                except Exception:
                    pass
                drives.append(item)
    return drives


def browse(path, videos_only=False, limit=4000):
    p = (path or "").strip().strip('"')
    if p:
        p = os.path.abspath(os.path.expanduser(p))
        if os.path.isfile(p):
            p = os.path.dirname(p)
    entries, truncated, err = [], False, ""
    if not p:
        for d in list_drives():
            entries.append({"n": d["label"], "p": d["p"], "d": True,
                            "s": 0, "t": 0, "v": False, "h": False})
        parent = ""
    else:
        if not os.path.isdir(p):
            return browse("", videos_only, limit)
        drive, tail = os.path.splitdrive(p)
        if not tail.strip("\\/"):
            parent = ""
        else:
            parent = os.path.dirname(p.rstrip("\\/"))
            if drive and parent == drive:
                parent = drive + "\\"
            if parent == p:
                parent = ""
        try:
            with os.scandir(p) as it:
                for e in it:
                    try:
                        isdir = e.is_dir()
                    except OSError:
                        continue
                    name = e.name
                    if name in ("System Volume Information", "$RECYCLE.BIN"):
                        continue
                    ext = os.path.splitext(name)[1].lower()
                    isvid = ext in VIDEO_EXT
                    if not isdir and videos_only and not isvid:
                        continue
                    size, mtime = 0, 0
                    try:
                        st = e.stat()
                        size, mtime = st.st_size, st.st_mtime
                    except OSError:
                        pass
                    entries.append({"n": name, "p": os.path.join(p, name),
                                    "d": isdir, "s": size, "t": mtime,
                                    "v": isvid, "h": name.startswith(".")})
                    if len(entries) >= limit:
                        truncated = True
                        break
        except PermissionError:
            err = "Access denied for this folder"
        except OSError as exc:
            err = str(exc)
        entries.sort(key=lambda x: (not x["d"], natural_key(x["n"])))
    return {"ok": not err, "error": err, "path": p, "parent": parent,
            "sep": "\\" if IS_WIN else "/", "entries": entries,
            "truncated": truncated, "drives": list_drives(),
            "quick": quick_places(), "recent": load_settings().get("recent_paths", [])}


def open_in_explorer(path):
    p = (path or "").strip().strip('"')
    if not p or not os.path.exists(p):
        return {"ok": False, "error": "Path does not exist: %s" % p}
    try:
        if IS_WIN:
            if os.path.isfile(p):
                subprocess.Popen(["explorer", "/select,", os.path.normpath(p)])
            else:
                os.startfile(p)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", p])
        else:
            subprocess.Popen(["xdg-open", p])
        return {"ok": True}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


_HEALTH = {"t": 0, "data": {}}


def health():
    now = time.time()
    if now - _HEALTH["t"] < 12:
        return _HEALTH["data"]
    s = load_settings()
    data = {"engine": SCRIPT.exists(), "ffmpeg": bool(shutil.which("ffmpeg")),
            "ffprobe": bool(shutil.which("ffprobe")), "tk": bool(_TK_OK),
            "comfy": False, "out_dir": str(get_out_dir(s)), "free": 0}
    try:
        import urllib.request
        url = str(s.get("comfy_server", "http://127.0.0.1:8188")).rstrip("/") + "/system_stats"
        with urllib.request.urlopen(url, timeout=1.2) as r:
            data["comfy"] = (r.status == 200)
    except Exception:
        pass
    try:
        data["free"] = shutil.disk_usage(str(get_out_dir(s))).free
    except Exception:
        pass
    _HEALTH.update(t=now, data=data)
    return data


# ------------------------------------------------------------------ port takeover
def port_busy(port):
    import socket
    with socket.socket() as s:
        s.settimeout(0.4)
        return s.connect_ex(("127.0.0.1", port)) == 0


def http_probe(url, timeout=2.0):
    import urllib.request
    import urllib.error
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status, r.read(200000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception:
        return None, ""


def port_owner(port):
    try:
        if IS_WIN:
            out = subprocess.run(["netstat", "-ano"], capture_output=True, text=True,
                                 timeout=15, creationflags=NO_WINDOW).stdout
            for line in out.splitlines():
                f = line.split()
                if len(f) >= 5 and f[0].upper() == "TCP" and f[3].upper() == "LISTENING":
                    if f[1].rsplit(":", 1)[-1] == str(port):
                        return int(f[-1])
        else:
            out = subprocess.run(["lsof", "-ti", "tcp:%d" % port],
                                 capture_output=True, text=True, timeout=15).stdout
            for line in out.split():
                return int(line)
    except Exception:
        pass
    return None


def kill_pid(pid):
    if not pid or pid == os.getpid():
        return False
    try:
        if IS_WIN:
            subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                           capture_output=True, timeout=15, creationflags=NO_WINDOW)
        else:
            os.kill(pid, signal.SIGTERM)
        return True
    except Exception:
        return False


def claim_port(preferred):
    """Replace an older RelayVSR server; never kill an unrelated application."""
    port = preferred
    for _ in range(12):
        if not port_busy(port):
            return port
        st, body = http_probe("http://127.0.0.1:%d/api/build" % port)
        if st == 200:
            try:
                if json.loads(body).get("build") == RELAYVSR_BUILD:
                    return ("already", port)
            except Exception:
                pass
        st2, page = http_probe("http://127.0.0.1:%d/" % port)
        if st2 == 200 and "relayvsr" in page.lower():
            pid = port_owner(port)
            print("  older RelayVSR server on port %d (pid %s) - replacing it" % (port, pid))
            if kill_pid(pid):
                for _ in range(30):
                    time.sleep(0.2)
                    if not port_busy(port):
                        return port
        print("  port %d is busy by another application - trying %d" % (port, port + 1))
        port += 1
    return port


# ------------------------------------------------------------------ page
PAGE = r"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Cache-Control" content="no-store, must-revalidate">
<title>RelayVSR Autopilot</title>
<style>
:root{
  --ink:#04060e; --bg:#080b16; --surface:#0f1424; --surface2:#141a2e;
  --overlay:#1a2138; --line:#242e4d; --soft:#1a2138;
  --text:#e9edff; --muted:#93a0cc; --dim:#63719e;
  --azure:#3d7bff; --cyan:#22d3ee; --magenta:#ff3d8b; --amber:#ffb020;
  --green:#3ddc84; --red:#ff5470; --violet:#8b5cf6;
  --r:14px; --mono:"Cascadia Mono",Consolas,"SF Mono",Menlo,monospace;
  --sans:"Segoe UI",Inter,system-ui,-apple-system,Arial,sans-serif;
}
*{box-sizing:border-box}
html,body{margin:0;padding:0}
body{background:var(--bg);color:var(--text);font:14px/1.5 var(--sans);min-height:100vh;overflow-x:hidden}
.aurora{position:fixed;inset:-25vh -15vw;z-index:-3;filter:blur(90px);opacity:.5;
  background:
   radial-gradient(46vw 40vh at 12% 8%, rgba(61,123,255,.55), transparent 62%),
   radial-gradient(40vw 38vh at 88% 4%, rgba(255,61,139,.34), transparent 60%),
   radial-gradient(52vw 46vh at 68% 96%, rgba(34,211,238,.30), transparent 62%),
   radial-gradient(38vw 34vh at 26% 88%, rgba(139,92,246,.32), transparent 60%);
  animation:drift 34s ease-in-out infinite alternate}
@keyframes drift{0%{transform:translate3d(0,0,0) scale(1)}
 50%{transform:translate3d(2.5%,-2%,0) scale(1.07)}
 100%{transform:translate3d(-2%,2.5%,0) scale(1.03)}}
.grain{position:fixed;inset:0;z-index:-2;pointer-events:none;opacity:.05;mix-blend-mode:overlay;
 background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='160' height='160'%3E%3Cfilter id='n'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='0.9' numOctaves='3'/%3E%3C/filter%3E%3Crect width='160' height='160' filter='url(%23n)'/%3E%3C/svg%3E")}
::-webkit-scrollbar{width:11px;height:11px}
::-webkit-scrollbar-track{background:#0a0e1b;border-radius:9px}
::-webkit-scrollbar-thumb{background:linear-gradient(180deg,var(--azure),var(--violet));border:2px solid #0a0e1b;border-radius:9px}
::-webkit-scrollbar-thumb:hover{background:linear-gradient(180deg,var(--cyan),var(--magenta))}
*{scrollbar-color:#3d7bff #0a0e1b;scrollbar-width:thin}
button,input,select{font-family:inherit;font-size:13px;color:var(--text)}
button{cursor:pointer;border:1px solid var(--line);background:var(--surface2);border-radius:10px;
  padding:8px 13px;transition:.16s transform,.16s background,.16s border-color,.16s box-shadow}
button:hover:not(:disabled){background:var(--overlay);border-color:#3a477a;transform:translateY(-1px)}
button:active:not(:disabled){transform:translateY(0)}
button:disabled{opacity:.42;cursor:not-allowed}
:focus-visible{outline:2px solid var(--cyan);outline-offset:2px}
input[type=text],input[type=number],select{background:#0a0e1c;border:1px solid var(--line);
  border-radius:10px;padding:8px 11px;width:100%;transition:.16s border-color,.16s box-shadow}
input[type=text]:focus,input[type=number]:focus,select:focus{border-color:var(--azure);
  box-shadow:0 0 0 3px rgba(61,123,255,.18);outline:none}
select:disabled{opacity:.45}
select{appearance:none;background-image:linear-gradient(45deg,transparent 50%,var(--muted) 50%),linear-gradient(135deg,var(--muted) 50%,transparent 50%);
  background-position:calc(100% - 16px) 50%,calc(100% - 11px) 50%;background-size:5px 5px,5px 5px;
  background-repeat:no-repeat;padding-right:30px}
.mono{font-family:var(--mono)}
.top{position:sticky;top:0;z-index:40;display:flex;align-items:center;gap:16px;padding:12px 22px;
  background:rgba(8,11,22,.82);backdrop-filter:blur(16px);border-bottom:1px solid var(--soft)}
.brand{display:flex;align-items:center;gap:12px;min-width:0}
.mark{width:38px;height:38px;border-radius:11px;flex:none;display:grid;place-items:center;
  background:linear-gradient(140deg,var(--azure),var(--violet) 52%,var(--magenta));box-shadow:0 6px 22px rgba(61,123,255,.4)}
.brand h1{margin:0;font-size:16px;letter-spacing:.2px;white-space:nowrap}
.brand p{margin:1px 0 0;font-size:11px;color:var(--dim);white-space:nowrap}
.chips{display:flex;gap:7px;flex-wrap:wrap;margin-left:auto}
.chip{display:inline-flex;align-items:center;gap:6px;font-size:11px;padding:5px 10px;border-radius:999px;
  border:1px solid var(--line);background:#0c1120;color:var(--muted);white-space:nowrap}
.dot{width:7px;height:7px;border-radius:50%;background:var(--dim);flex:none}
.chip.on{color:#cdf7e2;border-color:rgba(61,220,132,.4);background:rgba(61,220,132,.09)}
.chip.on .dot{background:var(--green);box-shadow:0 0 9px var(--green)}
.chip.off{color:#ffd3dc;border-color:rgba(255,84,112,.4);background:rgba(255,84,112,.09)}
.chip.off .dot{background:var(--red)}
.chip.build{color:#ffe6b0;border-color:rgba(255,176,32,.45);background:rgba(255,176,32,.1);font-family:var(--mono)}
.chip.build .dot{background:var(--amber);box-shadow:0 0 9px var(--amber)}
.iconbtn{width:36px;height:36px;padding:0;display:grid;place-items:center;border-radius:10px}
.wrap{max-width:1560px;margin:0 auto;padding:20px 22px 44px;display:grid;
  grid-template-columns:minmax(390px,1fr) minmax(520px,1.32fr);gap:18px;align-items:start}
.card{background:linear-gradient(180deg,rgba(20,26,46,.92),rgba(15,20,36,.92));border:1px solid var(--line);
  border-radius:var(--r);padding:16px 17px;margin-bottom:16px;box-shadow:0 16px 40px rgba(0,0,0,.34);
  position:relative;overflow:hidden}
.card::before{content:"";position:absolute;inset:0 0 auto;height:1px;
  background:linear-gradient(90deg,transparent,rgba(61,123,255,.75),rgba(255,61,139,.55),transparent)}
.card h2{margin:0 0 13px;font-size:12px;letter-spacing:1.4px;text-transform:uppercase;color:var(--muted);
  display:flex;align-items:center;gap:9px}
.card h2 .num{width:20px;height:20px;border-radius:6px;display:grid;place-items:center;font-size:10px;
  color:#fff;background:linear-gradient(140deg,var(--azure),var(--violet))}
.row{display:flex;align-items:center;gap:10px;margin:9px 0}
.row label{color:var(--muted);font-size:12.5px;min-width:132px}
.grow{flex:1;min-width:0}
.seg{display:inline-flex;background:#0a0e1c;border:1px solid var(--line);border-radius:11px;padding:3px;gap:3px}
.seg button{border:0;background:transparent;padding:6px 14px;border-radius:8px;color:var(--muted);font-size:12.5px}
.seg button.on{background:linear-gradient(140deg,var(--azure),var(--violet));color:#fff;box-shadow:0 4px 14px rgba(61,123,255,.36)}
.seg button:hover:not(.on){background:var(--overlay);transform:none;color:var(--text)}
.pathrow{display:flex;gap:8px;margin-top:10px}
.btn-primary{background:linear-gradient(135deg,var(--azure),var(--violet) 60%,var(--magenta));border:0;color:#fff;
  font-weight:600;box-shadow:0 8px 24px rgba(61,123,255,.34)}
.btn-primary:hover:not(:disabled){box-shadow:0 12px 30px rgba(255,61,139,.36)}
.browsebtn{display:inline-flex;align-items:center;gap:8px;padding:9px 16px;white-space:nowrap}
.hint{font-size:11.5px;color:var(--dim);margin-top:7px}
.ok{color:var(--green)} .bad{color:var(--red)} .warnc{color:var(--amber)}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:10px 16px}
.field{display:flex;flex-direction:column;gap:6px}
.field span{font-size:11.5px;color:var(--muted);display:flex;justify-content:space-between;gap:8px}
.field span b{color:var(--cyan);font-family:var(--mono);font-weight:600}
input[type=range]{-webkit-appearance:none;appearance:none;width:100%;height:6px;border-radius:6px;
  background:linear-gradient(90deg,var(--azure),var(--cyan));outline:none;padding:0;border:0}
input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;width:17px;height:17px;border-radius:50%;
  background:#fff;border:3px solid var(--azure);cursor:pointer;box-shadow:0 0 12px rgba(34,211,238,.7);transition:.15s}
input[type=range]::-webkit-slider-thumb:hover{transform:scale(1.16);border-color:var(--magenta)}
input[type=range]::-moz-range-thumb{width:15px;height:15px;border-radius:50%;background:#fff;border:3px solid var(--azure);cursor:pointer}
.switch{display:flex;align-items:center;gap:10px;cursor:pointer;padding:7px 0;font-size:12.5px;color:var(--muted)}
.switch input{display:none}
.track{width:38px;height:21px;border-radius:999px;background:#1c2340;border:1px solid var(--line);position:relative;flex:none;transition:.2s}
.track::after{content:"";position:absolute;top:2px;left:2px;width:15px;height:15px;border-radius:50%;background:var(--dim);transition:.2s}
.switch input:checked+.track{background:linear-gradient(90deg,var(--azure),var(--cyan));border-color:transparent}
.switch input:checked+.track::after{left:19px;background:#fff;box-shadow:0 0 10px rgba(255,255,255,.6)}
.switch:hover .track{border-color:#3a477a}
.cmd{font-family:var(--mono);font-size:11px;color:#9fd8ff;background:#070b16;border:1px solid var(--soft);
  border-radius:10px;padding:10px 11px;max-height:88px;overflow:auto;word-break:break-all;line-height:1.55}
.pipe{display:flex;align-items:stretch;margin:2px 0 14px}
.stage{flex:1;text-align:center;padding:12px 6px;border-radius:12px;border:1px solid var(--soft);background:#0b1020;position:relative;transition:.3s}
.stage .ic{font-size:19px;line-height:1}
.stage .nm{font-size:11px;color:var(--muted);margin-top:5px;letter-spacing:.5px}
.stage .sub{font-size:10px;color:var(--dim);margin-top:2px;font-family:var(--mono)}
.stage.live{border-color:rgba(34,211,238,.55);background:linear-gradient(180deg,rgba(34,211,238,.14),rgba(61,123,255,.06));
  box-shadow:0 0 26px rgba(34,211,238,.22) inset}
.stage.live .nm{color:var(--cyan)}
.stage.live .ic{animation:pulse 1.5s ease-in-out infinite}
.stage.done{border-color:rgba(61,220,132,.4)}
.stage.done .nm{color:var(--green)}
@keyframes pulse{0%,100%{transform:scale(1);opacity:1}50%{transform:scale(1.16);opacity:.75}}
.link{width:34px;display:grid;place-items:center;flex:none}
.link i{display:block;width:100%;height:2px;border-radius:2px;background:#1e2745;position:relative;overflow:hidden}
.link i::after{content:"";position:absolute;inset:0;width:40%;
  background:linear-gradient(90deg,transparent,var(--cyan),transparent);transform:translateX(-120%)}
.link.flow i::after{animation:flow 1.15s linear infinite}
@keyframes flow{to{transform:translateX(320%)}}
.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:9px;margin-bottom:12px}
.stat{background:#0b1020;border:1px solid var(--soft);border-radius:11px;padding:9px 11px}
.stat u{display:block;font-size:10px;letter-spacing:.9px;text-transform:uppercase;color:var(--dim);text-decoration:none}
.stat b{display:block;font-size:17px;font-family:var(--mono);margin-top:3px}
.bar{height:9px;border-radius:9px;background:#0a0e1c;border:1px solid var(--soft);overflow:hidden;position:relative}
.bar>i{display:block;height:100%;width:0;border-radius:9px;transition:width .5s cubic-bezier(.4,0,.2,1);
  background:linear-gradient(90deg,var(--azure),var(--cyan) 60%,var(--green))}
.bar.run>i::after{content:"";position:absolute;inset:0;background:linear-gradient(90deg,transparent,rgba(255,255,255,.32),transparent);
  animation:sheen 1.5s linear infinite}
@keyframes sheen{to{transform:translateX(100%)}}
.chunks{display:flex;flex-wrap:wrap;gap:3px;margin:11px 0 4px;max-height:96px;overflow:auto;padding:2px}
.ck{width:11px;height:11px;border-radius:3px;background:#182038;border:1px solid #202a4a;transition:.3s}
.ck.done{background:linear-gradient(140deg,var(--green),var(--cyan));border-color:transparent;box-shadow:0 0 7px rgba(61,220,132,.45)}
.ck.act{background:linear-gradient(140deg,var(--amber),var(--magenta));border-color:transparent;animation:blink .9s ease-in-out infinite}
@keyframes blink{0%,100%{opacity:1;transform:scale(1)}50%{opacity:.55;transform:scale(.82)}}
.runbar{display:flex;gap:10px;margin-top:13px}
.runbar .btn-primary{flex:1;padding:13px;font-size:14.5px;letter-spacing:.6px}
.btn-stop{background:linear-gradient(135deg,#ff5470,#ff3d8b);border:0;color:#fff;font-weight:600;padding:13px 20px}
.status{margin-top:11px;font-size:12.5px;color:var(--muted);display:flex;gap:8px;align-items:flex-start}
.status .dot{margin-top:5px;background:var(--cyan);box-shadow:0 0 9px var(--cyan)}
.ctools{display:flex;gap:7px;align-items:center;margin-bottom:9px;flex-wrap:wrap}
.ctools .sp{flex:1}
.tiny{font-size:11px;padding:5px 9px;border-radius:8px}
.log{background:#06090f;border:1px solid var(--soft);border-radius:11px;padding:11px 12px;height:340px;overflow:auto;
  font:11.5px/1.6 var(--mono);white-space:pre-wrap;word-break:break-word}
.log div{padding:1px 0 1px 8px;border-left:2px solid transparent;margin-left:-8px}
.log .err{color:#ff8fa3;border-left-color:var(--red);background:rgba(255,84,112,.07)}
.log .okl{color:#8ff0bd;border-left-color:var(--green)}
.log .warn{color:#ffd489;border-left-color:var(--amber)}
.log .hdr{color:#ff9ecb;border-left-color:var(--magenta);font-weight:600;margin-top:5px}
.log .step{color:#9fd8ff;border-left-color:var(--azure)}
.log .act{color:#c4b5fd}
.log .cmdl{color:var(--dim)}
.jump{position:absolute;right:24px;bottom:24px;z-index:5;font-size:11px;padding:6px 11px;
  background:linear-gradient(135deg,var(--azure),var(--violet));border:0;color:#fff;display:none}
.scrim{position:fixed;inset:0;z-index:80;background:rgba(4,6,14,.76);backdrop-filter:blur(7px);
  display:none;align-items:center;justify-content:center;padding:26px}
.scrim.open{display:flex;animation:fade .18s ease}
@keyframes fade{from{opacity:0}to{opacity:1}}
.picker{width:min(1080px,96vw);height:min(700px,90vh);display:flex;flex-direction:column;
  background:linear-gradient(180deg,#131a30,#0d1223);border:1px solid #2b3660;border-radius:18px;
  box-shadow:0 40px 100px rgba(0,0,0,.7);overflow:hidden;animation:rise .22s cubic-bezier(.2,.8,.3,1)}
@keyframes rise{from{transform:translateY(18px) scale(.985);opacity:0}to{transform:none;opacity:1}}
.phead{display:flex;align-items:center;gap:12px;padding:14px 17px;border-bottom:1px solid var(--soft);
  background:linear-gradient(90deg,rgba(61,123,255,.16),rgba(255,61,139,.1))}
.phead h3{margin:0;font-size:14.5px}
.phead .mode{font-size:10.5px;padding:4px 9px;border-radius:999px;background:rgba(34,211,238,.16);
  color:var(--cyan);border:1px solid rgba(34,211,238,.35);letter-spacing:.6px}
.ptools{display:flex;gap:7px;align-items:center;padding:10px 14px;border-bottom:1px solid var(--soft);flex-wrap:wrap}
.crumbs{display:flex;align-items:center;gap:3px;flex:1;min-width:180px;overflow:auto;background:#0a0e1c;
  border:1px solid var(--line);border-radius:10px;padding:6px 9px;font-size:12px}
.crumbs button{border:0;background:transparent;padding:3px 7px;border-radius:6px;color:var(--muted);font-size:12px;white-space:nowrap}
.crumbs button:hover{background:var(--overlay);color:var(--cyan);transform:none}
.crumbs .sep{color:#39426b}
.pbody{flex:1;display:flex;min-height:0}
.rail{width:224px;flex:none;border-right:1px solid var(--soft);overflow:auto;padding:12px 10px;background:#0a0e1c}
.rail h4{margin:6px 6px 7px;font-size:10px;letter-spacing:1.1px;text-transform:uppercase;color:var(--dim)}
.qbtn{display:flex;align-items:center;gap:9px;width:100%;text-align:left;border:0;background:transparent;
  padding:7px 9px;border-radius:9px;color:var(--muted);font-size:12.5px;margin-bottom:2px}
.qbtn:hover{background:var(--overlay);color:var(--text);transform:none}
.qbtn.on{background:linear-gradient(90deg,rgba(61,123,255,.24),transparent);color:var(--cyan)}
.drv{padding:8px 9px;border-radius:9px;margin-bottom:4px;cursor:pointer;border:1px solid transparent}
.drv:hover{background:var(--overlay);border-color:var(--line)}
.drv .t{display:flex;justify-content:space-between;font-size:12px}
.drv .u{height:4px;border-radius:4px;background:#1b2340;margin-top:5px;overflow:hidden}
.drv .u i{display:block;height:100%;background:linear-gradient(90deg,var(--azure),var(--magenta))}
.drv .f{font-size:10px;color:var(--dim);margin-top:3px;font-family:var(--mono)}
.list{flex:1;overflow:auto;padding:8px 10px;position:relative}
.ent{display:flex;align-items:center;gap:11px;padding:7px 10px;border-radius:9px;cursor:pointer;border:1px solid transparent;user-select:none}
.ent:hover{background:#151d36}
.ent.sel{background:linear-gradient(90deg,rgba(61,123,255,.28),rgba(139,92,246,.14));border-color:rgba(61,123,255,.55)}
.ent.dim{opacity:.42}
.ent .ei{width:26px;height:26px;border-radius:7px;display:grid;place-items:center;flex:none;font-size:13px;background:#182038;border:1px solid #232d4f}
.ent.dir .ei{background:linear-gradient(140deg,rgba(61,123,255,.3),rgba(139,92,246,.2));border-color:rgba(61,123,255,.4)}
.ent.vid .ei{background:linear-gradient(140deg,rgba(255,61,139,.28),rgba(255,176,32,.18));border-color:rgba(255,61,139,.4)}
.ent .nm{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:13px}
.ent .mt{font-size:11px;color:var(--dim);font-family:var(--mono);flex:none}
.badge{font-size:9.5px;padding:2px 6px;border-radius:5px;background:rgba(255,61,139,.18);color:#ff9ecb;border:1px solid rgba(255,61,139,.3);flex:none}
.empty{padding:44px 20px;text-align:center;color:var(--dim)}
.skel{height:34px;border-radius:9px;margin-bottom:5px;background:linear-gradient(90deg,#121a30,#1a2340,#121a30);
  background-size:220% 100%;animation:sk 1.1s linear infinite}
@keyframes sk{to{background-position:-220% 0}}
.pfoot{display:flex;align-items:center;gap:11px;padding:12px 16px;border-top:1px solid var(--soft);background:#0b1020}
.pfoot .sel{flex:1;min-width:0;font-family:var(--mono);font-size:11.5px;color:var(--cyan);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.toasts{position:fixed;right:20px;bottom:20px;z-index:120;display:flex;flex-direction:column;gap:9px;max-width:380px}
.toast{background:linear-gradient(135deg,#161e38,#101627);border:1px solid var(--line);border-left:3px solid var(--azure);
  border-radius:11px;padding:11px 14px;font-size:12.5px;box-shadow:0 16px 40px rgba(0,0,0,.5);animation:tin .24s cubic-bezier(.2,.8,.3,1)}
.toast.ok{border-left-color:var(--green)} .toast.err{border-left-color:var(--red)} .toast.warn{border-left-color:var(--amber)}
.toast b{display:block;margin-bottom:2px;font-size:12px}
@keyframes tin{from{transform:translateX(28px);opacity:0}to{transform:none;opacity:1}}
@media(max-width:1180px){.wrap{grid-template-columns:1fr}.chips{width:100%;margin-left:0;order:3}.top{flex-wrap:wrap}}
@media(max-width:760px){.wrap{padding:14px}.grid2{grid-template-columns:1fr}.stats{grid-template-columns:1fr 1fr}
  .rail{display:none}.picker{height:94vh;width:98vw}.scrim{padding:8px}.row{flex-wrap:wrap}
  .row label{min-width:100%}.brand p{display:none}.log{height:260px}}
@media(prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}
</style></head><body>
<div class="aurora"></div><div class="grain"></div>

<header class="top">
  <div class="brand">
    <div class="mark"><svg width="21" height="21" viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="2" stroke-linecap="round"><path d="M3 6h18v12H3z"/><path d="M3 10h18M8 6v12M16 6v12"/></svg></div>
    <div><h1>RelayVSR Autopilot</h1><p>split &rarr; upscale &rarr; concat &middot; web launcher</p></div>
  </div>
  <div class="chips" id="health"></div>
  <button class="iconbtn" id="sound" title="Sound on/off"></button>
  <button id="openRes" title="Open the results folder">Results</button>
</header>

<main class="wrap">
  <section>
    <div class="card">
      <h2><span class="num">1</span> Source</h2>
      <div class="seg" id="modeSeg">
        <button data-mode="file" class="on">Single file</button>
        <button data-mode="dir">Folder of videos</button>
      </div>
      <div class="pathrow">
        <input type="text" id="path" class="grow mono" placeholder="D:\videos\clip.mp4" spellcheck="false">
        <button class="btn-primary browsebtn" id="browse">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M3 7h6l2 2h10v10H3z"/></svg>
          Browse&hellip;</button>
        <button class="iconbtn" id="browseIn" title="Built-in file browser">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M4 6h16M4 12h16M4 18h10"/></svg>
        </button>
      </div>
      <div class="row" style="margin-top:9px">
        <button class="tiny" id="check">Check path</button>
        <span class="hint grow" id="checkRes">Pick a file or a folder to begin.</span>
      </div>
    </div>

    <div class="card">
      <h2><span class="num">2</span> Upscale</h2>
      <div class="grid2">
        <div class="field"><span>Target resolution</span>
          <select id="target"><option value="hd">HD &middot; 1920x1080</option><option value="2k">2K &middot; 2560x1440</option>
          <option value="4k">4K &middot; 3840x2160</option><option value="custom">Custom WxH</option></select></div>
        <div class="field"><span>Frame mode</span>
          <select id="fit"><option value="fit">fit &middot; keep aspect</option><option value="stretch">stretch &middot; exact</option><option value="crop">crop &middot; center</option></select></div>
      </div>
      <div class="grid2" id="customBox" style="display:none;margin-top:10px">
        <div class="field"><span>Width</span><input type="number" id="cw" min="16" max="15360" step="2"></div>
        <div class="field"><span>Height</span><input type="number" id="ch" min="16" max="15360" step="2"></div>
      </div>
      <div class="field" style="margin-top:13px"><span>Detail <b id="detailV">0.50</b></span>
        <input type="range" id="detail" min="0" max="1" step="0.01"></div>
      <div class="grid2" style="margin-top:12px">
        <div class="field"><span>Final resize filter</span>
          <select id="method"><option>lanczos</option><option>bicubic</option><option>bilinear</option><option>area</option><option>nearest</option></select></div>
        <div class="field"><span>Re-encode CRF <b id="crfV">17</b></span>
          <input type="range" id="crf" min="10" max="30" step="1"></div>
      </div>
    </div>

    <div class="card">
      <h2><span class="num">3</span> Chunking &amp; safety</h2>
      <div class="field"><span>Chunk length <b id="chunkV">5 s</b></span>
        <input type="range" id="chunk" min="2" max="30" step="1"></div>
      <div class="hint">Shorter chunks = lower VRAM peak. For 4K stay at 4&ndash;8 s.</div>
      <div class="grid2" style="margin-top:12px">
        <div class="field"><span>Seed</span>
          <div style="display:flex;gap:7px"><input type="text" id="seed" class="mono" spellcheck="false">
          <button class="iconbtn" id="dice" title="Random seed">&#127922;</button></div></div>
        <div class="field"><span>Retries per chunk</span><input type="number" id="retries" min="0" max="8" step="1"></div>
      </div>
      <label class="switch"><input type="checkbox" id="fast"><span class="track"></span>Fast split (&#8209;c copy, no re&#8209;encode)</label>
      <label class="switch"><input type="checkbox" id="keep"><span class="track"></span>Keep source chunks after finish</label>
      <label class="switch"><input type="checkbox" id="clean"><span class="track"></span>Clean temp files after a successful concat</label>
      <div class="field" style="margin-top:9px"><span>Cleanup method</span>
        <select id="cleanMode">
          <option value="trash">Recycle Bin &middot; silent, disk space stays used</option>
          <option value="delete">Delete permanently &middot; frees disk space</option>
          <option value="keep">Keep everything</option>
        </select></div>
      <div class="hint">Chunks are huge: the Recycle Bin keeps them on disk. For long queues use Delete permanently.</div>
    </div>

    <div class="card">
      <h2><span class="num">4</span> Paths &amp; server</h2>
      <div class="field"><span>ComfyUI API server</span><input type="text" id="server" class="mono" spellcheck="false"></div>
      <div class="field" style="margin-top:11px"><span>ComfyUI input dir</span>
        <div style="display:flex;gap:7px"><input type="text" id="cin" class="mono grow" spellcheck="false">
        <button class="iconbtn" data-pick="cin" title="Browse folder">&#8230;</button></div></div>
      <div class="field" style="margin-top:11px"><span>ComfyUI output dir</span>
        <div style="display:flex;gap:7px"><input type="text" id="cout" class="mono grow" spellcheck="false">
        <button class="iconbtn" data-pick="cout" title="Browse folder">&#8230;</button></div></div>
      <div class="field" style="margin-top:11px"><span>Results dir</span>
        <div style="display:flex;gap:7px"><input type="text" id="odir" class="mono grow" spellcheck="false">
        <button class="iconbtn" data-pick="odir" title="Browse folder">&#8230;</button></div></div>
      <div class="hint" id="resolved"></div>
    </div>

    <div class="card">
      <h2><span class="num">5</span> Command preview</h2>
      <div class="cmd" id="cmd"></div>
      <div class="row" style="margin-top:9px"><button class="tiny" id="copyCmd">Copy command</button>
        <span class="hint">Exactly what the launcher will run.</span></div>
    </div>
  </section>

  <section>
    <div class="card">
      <h2><span class="num">&#9654;</span> Pipeline</h2>
      <div class="pipe">
        <div class="stage" id="stSplit"><div class="ic">&#9986;</div><div class="nm">SPLIT</div><div class="sub" id="subSplit">ffmpeg</div></div>
        <div class="link" id="lk1"><i></i></div>
        <div class="stage" id="stUp"><div class="ic">&#10024;</div><div class="nm">UPSCALE</div><div class="sub" id="subUp">RelayVSR</div></div>
        <div class="link" id="lk2"><i></i></div>
        <div class="stage" id="stCat"><div class="ic">&#127916;</div><div class="nm">CONCAT</div><div class="sub" id="subCat">ffmpeg</div></div>
      </div>
      <div class="stats">
        <div class="stat"><u>Files</u><b id="sFiles">0 / 0</b></div>
        <div class="stat"><u>Chunks</u><b id="sChunks">0 / 0</b></div>
        <div class="stat"><u>Elapsed</u><b id="sTime">0:00</b></div>
        <div class="stat"><u>ETA</u><b id="sEta">--:--</b></div>
      </div>
      <div class="bar" id="bar"><i id="barFill"></i></div>
      <div class="chunks" id="chunks"></div>
      <div class="runbar">
        <button class="btn-primary" id="start">START PROCESSING</button>
        <button class="btn-stop" id="stop" disabled>STOP</button>
      </div>
      <div class="status"><span class="dot"></span><span id="status">Idle</span></div>
      <div class="hint" id="outFile"></div>
    </div>

    <div class="card" style="position:relative">
      <h2><span class="num">&#9636;</span> Live console</h2>
      <div class="ctools">
        <label class="switch" style="padding:0"><input type="checkbox" id="follow" checked><span class="track"></span>Follow</label>
        <span class="sp"></span>
        <button class="tiny" id="copyLog">Copy</button>
        <button class="tiny" id="dlLog">Download</button>
        <button class="tiny" id="clrLog">Clear view</button>
      </div>
      <div class="log" id="log"></div>
      <button class="jump" id="jump">Jump to latest &darr;</button>
    </div>
  </section>
</main>

<div class="scrim" id="scrim">
  <div class="picker" role="dialog" aria-modal="true">
    <div class="phead">
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#22d3ee" stroke-width="2"><path d="M3 7h6l2 2h10v10H3z"/></svg>
      <h3 id="pTitle">Select a video file</h3>
      <span class="mode" id="pMode">FILE</span>
      <span class="grow"></span>
      <button class="iconbtn" id="pClose">&#10005;</button>
    </div>
    <div class="ptools">
      <button class="iconbtn" id="pBack" title="Back">&#8592;</button>
      <button class="iconbtn" id="pUp" title="Up one level">&#8593;</button>
      <button class="iconbtn" id="pRefresh" title="Refresh">&#8635;</button>
      <div class="crumbs" id="crumbs"></div>
      <input type="text" id="pSearch" placeholder="Filter by name&hellip;" style="width:190px" spellcheck="false">
      <select id="pSort" style="width:130px"><option value="name">Name</option><option value="size">Size</option><option value="date">Modified</option></select>
      <label class="switch" style="padding:0;white-space:nowrap"><input type="checkbox" id="pVid" checked><span class="track"></span>Videos only</label>
    </div>
    <div class="pbody">
      <div class="rail" id="rail"></div>
      <div class="list" id="list"></div>
    </div>
    <div class="pfoot">
      <span class="sel" id="pSel">Nothing selected</span>
      <button id="pCancel">Cancel</button>
      <button class="btn-primary" id="pOk" disabled>Choose</button>
    </div>
  </div>
</div>

<div class="toasts" id="toasts"></div>

<script>
const $=s=>document.querySelector(s), $$=s=>[...document.querySelectorAll(s)];
let S={}, logSeq=0, logLines=[], running=false, lastPhase='idle', soundOn=localStorage.getItem('rv_sound')!=='0';
let pickTarget='path', pk={mode:'file',path:'',parent:'',entries:[],sel:null,drives:[],quick:[],recent:[],sep:'\\',history:[],loading:false};

async function api(p,o){const r=await fetch(p,o);let j=null;try{j=await r.json()}catch(e){}
  if(!j)throw new Error('HTTP '+r.status);return j;}
function post(p,body){return api(p,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})});}
function toast(msg,kind,title){const t=document.createElement('div');t.className='toast '+(kind||'');
  t.innerHTML=(title?'<b>'+esc(title)+'</b>':'')+esc(msg);$('#toasts').appendChild(t);
  setTimeout(()=>{t.style.transition='.3s';t.style.opacity='0';t.style.transform='translateX(24px)';
    setTimeout(()=>t.remove(),320)},kind==='err'?7000:4200);}
function esc(s){return String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));}
function fmtSize(b){if(!b)return'';const u=['B','KB','MB','GB','TB'];let i=0;while(b>=1024&&i<4){b/=1024;i++}
  return (b>=10||i<2?Math.round(b):b.toFixed(1))+' '+u[i];}
function fmtDate(t){if(!t)return'';const d=new Date(t*1000);
  return d.toLocaleDateString(undefined,{year:'2-digit',month:'2-digit',day:'2-digit'})+' '+
         d.toLocaleTimeString(undefined,{hour:'2-digit',minute:'2-digit'});}
function clock(sec){sec=Math.max(0,Math.floor(sec));const h=Math.floor(sec/3600),m=Math.floor(sec%3600/60),s=sec%60;
  return h?h+':'+String(m).padStart(2,'0')+':'+String(s).padStart(2,'0'):m+':'+String(s).padStart(2,'0');}
function debounce(fn,ms){let t;return(...a)=>{clearTimeout(t);t=setTimeout(()=>fn(...a),ms)}}

let AC=null;
function beep(kind){if(!soundOn)return;try{AC=AC||new (window.AudioContext||window.webkitAudioContext)();
  if(AC.state==='suspended')AC.resume();const now=AC.currentTime;
  const notes=kind==='ok'?[660,988]:kind==='err'?[220,165]:[880];
  notes.forEach((f,i)=>{const o=AC.createOscillator(),g=AC.createGain();o.type=kind==='err'?'sawtooth':'sine';
    o.frequency.value=f;g.gain.setValueAtTime(0,now+i*.13);g.gain.linearRampToValueAtTime(.07,now+i*.13+.02);
    g.gain.exponentialRampToValueAtTime(.0001,now+i*.13+.42);o.connect(g);g.connect(AC.destination);
    o.start(now+i*.13);o.stop(now+i*.13+.45)});}catch(e){}}
function soundIcon(){$('#sound').innerHTML=soundOn
  ?'<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="#3ddc84" stroke-width="2"><path d="M4 9v6h4l5 4V5L8 9H4z"/><path d="M17 8a5 5 0 0 1 0 8"/></svg>'
  :'<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="#63719e" stroke-width="2"><path d="M4 9v6h4l5 4V5L8 9H4z"/><path d="M17 9l4 6M21 9l-4 6"/></svg>';
  $('#sound').title=soundOn?'Sound on - click to mute':'Muted - click to unmute';}
$('#sound').onclick=()=>{soundOn=!soundOn;localStorage.setItem('rv_sound',soundOn?'1':'0');soundIcon();if(soundOn)beep('tick')};

const MAP={target:'#target',fit_mode:'#fit',custom_w:'#cw',custom_h:'#ch',detail:'#detail',
  upscale_method:'#method',crf:'#crf',chunk_sec:'#chunk',seed:'#seed',retries:'#retries',
  fast_split:'#fast',keep_chunks:'#keep',cleanup:'#clean',cleanup_mode:'#cleanMode',
  comfy_server:'#server',comfy_input_dir:'#cin',comfy_output_dir:'#cout',out_dir:'#odir'};
function readUI(){
  S.mode_src=$('#modeSeg .on').dataset.mode;
  if(S.mode_src==='file')S.last_file=$('#path').value.trim();else S.last_dir=$('#path').value.trim();
  S.target=$('#target').value;S.fit_mode=$('#fit').value;
  S.custom_w=+$('#cw').value||3840;S.custom_h=+$('#ch').value||2160;
  S.detail=+$('#detail').value;S.upscale_method=$('#method').value;S.crf=+$('#crf').value;
  S.chunk_sec=+$('#chunk').value;S.seed=$('#seed').value.trim()||'42';
  S.retries=Math.max(0,Math.min(8,+$('#retries').value||0));
  S.fast_split=$('#fast').checked;S.keep_chunks=$('#keep').checked;S.cleanup=$('#clean').checked;
  S.cleanup_mode=$('#cleanMode').value;
  S.comfy_server=$('#server').value.trim();S.comfy_input_dir=$('#cin').value.trim();
  S.comfy_output_dir=$('#cout').value.trim();S.out_dir=$('#odir').value.trim();
  $('#cleanMode').disabled=!S.cleanup;
  $('#detailV').textContent=S.detail.toFixed(2);$('#crfV').textContent=S.crf;
  $('#chunkV').textContent=S.chunk_sec+' s';
  $('#customBox').style.display=S.target==='custom'?'grid':'none';
  renderCmd();
}
function applyUI(){
  $('#target').value=S.target;$('#fit').value=S.fit_mode;$('#cw').value=S.custom_w;$('#ch').value=S.custom_h;
  $('#detail').value=S.detail;$('#method').value=S.upscale_method;$('#crf').value=S.crf;
  $('#chunk').value=S.chunk_sec;$('#seed').value=S.seed;$('#retries').value=S.retries;
  $('#fast').checked=!!S.fast_split;$('#keep').checked=!!S.keep_chunks;$('#clean').checked=!!S.cleanup;
  $('#cleanMode').value=S.cleanup_mode||'trash';
  $('#server').value=S.comfy_server;$('#cin').value=S.comfy_input_dir||'';
  $('#cout').value=S.comfy_output_dir||'';$('#odir').value=S.out_dir||'';
  $$('#modeSeg button').forEach(b=>b.classList.toggle('on',b.dataset.mode===S.mode_src));
  $('#path').value=S.mode_src==='file'?(S.last_file||''):(S.last_dir||'');
  $('#path').placeholder=S.mode_src==='file'?'D:\\videos\\clip.mp4':'D:\\videos\\folder';
  readUI();
}
const persist=debounce(async()=>{try{const j=await post('/api/settings',S);
  $('#resolved').textContent='Resolved results dir: '+(j.out_dir_resolved||'')}catch(e){}},450);
function renderCmd(){
  const t=S.target==='custom'?(S.custom_w+'x'+S.custom_h):S.target;
  const q=v=>/\s/.test(v)?'"'+v+'"':v;
  const parts=['python','-u','relayvsr_auto.py',q(S.mode_src==='file'?(S.last_file||'<file>'):(S.last_dir||'<folder>')),
    '--target',t,'--chunk-sec',S.chunk_sec,'--detail',S.detail.toFixed(2),'--mode',S.fit_mode,
    '--upscale-method',S.upscale_method,'--crf',S.crf,'--seed',S.seed,'--retries',S.retries,'--server',S.comfy_server];
  if(S.fast_split)parts.push('--fast-split');
  if(S.keep_chunks)parts.push('--keep-chunks');
  if(S.comfy_input_dir)parts.push('--comfy-input-dir',q(S.comfy_input_dir));
  if(S.comfy_output_dir)parts.push('--comfy-output-dir',q(S.comfy_output_dir));
  $('#cmd').textContent=parts.join(' ');
}
Object.values(MAP).forEach(sel=>{const el=$(sel);if(!el)return;
  el.addEventListener('input',()=>{readUI();persist()});el.addEventListener('change',()=>{readUI();persist()});});
$('#path').addEventListener('input',()=>{readUI();persist()});
$('#path').addEventListener('keydown',e=>{if(e.key==='Enter')$('#check').click()});
$$('#modeSeg button').forEach(b=>b.onclick=()=>{
  $$('#modeSeg button').forEach(x=>x.classList.remove('on'));b.classList.add('on');
  S.mode_src=b.dataset.mode;$('#path').value=S.mode_src==='file'?(S.last_file||''):(S.last_dir||'');
  $('#path').placeholder=S.mode_src==='file'?'D:\\videos\\clip.mp4':'D:\\videos\\folder';
  readUI();persist();});
$('#dice').onclick=()=>{$('#seed').value=String(Math.floor(Math.random()*2147483647));readUI();persist()};
$('#copyCmd').onclick=async()=>{try{await navigator.clipboard.writeText($('#cmd').textContent);
  toast('Command copied to clipboard.','ok')}catch(e){toast('Clipboard blocked by the browser.','warn')}};

$('#check').onclick=async()=>{
  const p=$('#path').value.trim();const el=$('#checkRes');
  if(!p){el.textContent='Enter a path or press Browse.';el.className='hint grow warnc';return}
  el.textContent='Checking...';el.className='hint grow';
  try{const j=await api('/api/ls?dir='+encodeURIComponent(p));
    if(j.error){el.textContent=j.error;el.className='hint grow bad';return}
    if(S.mode_src==='file'){
      if(j.is_file){el.textContent='File OK - '+fmtSize(j.size);el.className='hint grow ok'}
      else{el.textContent=j.is_dir?'This is a folder - switch to "Folder of videos".':'Not found.';el.className='hint grow bad'}
    }else{
      if(j.videos===null){el.textContent='This is a file - switch to "Single file".';el.className='hint grow bad'}
      else{el.textContent=j.videos.length+' video(s) found - '+fmtSize(j.total_size);
        el.className='hint grow '+(j.videos.length?'ok':'warnc')}
    }}catch(e){el.textContent=e.message;el.className='hint grow bad'}};

function startHint(){return $('#path').value.trim()||S.last_dir||S.last_file||S.out_dir||''}
async function nativeBrowse(mode,initial,target){
  pickTarget=target;
  const btn=target==='path'?$('#browse'):null;const html=btn?btn.innerHTML:'';
  if(btn){btn.disabled=true;btn.textContent='Opening...'}
  toast('Opening the system file dialog - check the taskbar if it is behind the window.','','Browse');
  try{
    const j=await api('/api/pick?mode='+mode+'&initial='+encodeURIComponent(initial||''));
    if(j.ok){
      if(j.path){setPicked(target,j.path);toast(j.path,'ok','Selected')}
      else toast('Selection cancelled.');
    }else{
      openPicker(mode,target,initial);
      toast('System dialog unavailable - using the built-in browser.','warn');
    }
  }catch(e){openPicker(mode,target,initial);toast(e.message,'warn')}
  finally{if(btn){btn.disabled=false;btn.innerHTML=html}}
}
function setPicked(target,p){
  if(target==='path'){$('#path').value=p;readUI();persist();$('#check').click()}
  else{$('#'+target).value=p;readUI();persist()}
}
$('#browse').onclick=()=>nativeBrowse(S.mode_src==='file'?'file':'dir',startHint(),'path');
$('#browseIn').onclick=()=>openPicker(S.mode_src==='file'?'file':'dir','path',startHint());
$$('[data-pick]').forEach(b=>b.onclick=()=>nativeBrowse('dir',$('#'+b.dataset.pick).value,b.dataset.pick));

function openPicker(mode,target,initial){
  pk.mode=mode;pickTarget=target;pk.sel=null;pk.history=[];
  $('#pTitle').textContent=mode==='dir'?'Select a folder':'Select a video file';
  $('#pMode').textContent=mode==='dir'?'FOLDER':'FILE';
  $('#pOk').textContent=mode==='dir'?'Select this folder':'Choose file';
  $('#pSel').textContent='Nothing selected';$('#pOk').disabled=true;
  $('#pSearch').value='';$('#scrim').classList.add('open');
  let start=initial||'';
  if(mode==='dir'&&start&&/\.[a-z0-9]{2,4}$/i.test(start))start=start.replace(/[\\/][^\\/]+$/,'');
  nav(start,true);setTimeout(()=>$('#pSearch').focus(),120);
}
function closePicker(){$('#scrim').classList.remove('open')}
$('#pClose').onclick=closePicker;$('#pCancel').onclick=closePicker;
$('#scrim').addEventListener('mousedown',e=>{if(e.target===$('#scrim'))closePicker()});
async function nav(path,push){
  if(pk.loading)return;pk.loading=true;
  if(push&&pk.path!==path)pk.history.push(pk.path);
  $('#list').innerHTML='<div class="skel"></div>'.repeat(9);
  try{
    const j=await api('/api/browse?path='+encodeURIComponent(path||'')+'&videos='+($('#pVid').checked?1:0));
    pk.path=j.path;pk.parent=j.parent;pk.entries=j.entries;pk.drives=j.drives;
    pk.quick=j.quick;pk.recent=j.recent;pk.sep=j.sep;pk.sel=null;
    if(j.error)toast(j.error,'warn');
    renderPicker();
  }catch(e){$('#list').innerHTML='<div class="empty">'+esc(e.message)+'</div>'}
  finally{pk.loading=false;updateOk()}
}
function renderPicker(){
  const c=$('#crumbs');c.innerHTML='';
  const root=document.createElement('button');root.textContent='This PC';root.onclick=()=>nav('',true);c.appendChild(root);
  if(pk.path){
    const parts=pk.path.split(/[\\/]/).filter(Boolean);let acc='';
    parts.forEach(p=>{
      const idx=pk.path.indexOf(p,acc.length);if(idx<0)return;
      let end=idx+p.length;
      while(end<pk.path.length&&(pk.path[end]==='\\'||pk.path[end]==='/'))end++;
      acc=pk.path.slice(0,end);
      const s=document.createElement('span');s.className='sep';s.textContent='/';c.appendChild(s);
      const b=document.createElement('button');b.textContent=p;const t=acc;
      b.onclick=()=>nav(t,true);c.appendChild(b);
    });
    setTimeout(()=>{c.scrollLeft=c.scrollWidth},0);
  }
  const rail=$('#rail');rail.innerHTML='<h4>Quick access</h4>';
  pk.quick.forEach(q=>{const b=document.createElement('button');b.className='qbtn'+(q.p===pk.path?' on':'');
    b.innerHTML='<span>'+({result:'&#9733;',comfy:'&#9881;',home:'&#128193;'}[q.kind]||'&#128193;')+'</span><span>'+esc(q.label)+'</span>';
    b.onclick=()=>nav(q.p,true);rail.appendChild(b)});
  if(pk.recent&&pk.recent.length){
    const h=document.createElement('h4');h.textContent='Recent';rail.appendChild(h);
    pk.recent.slice(0,5).forEach(p=>{const b=document.createElement('button');b.className='qbtn';
      b.title=p;b.innerHTML='<span>&#8630;</span><span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">'+
        esc(p.split(/[\\/]/).pop()||p)+'</span>';b.onclick=()=>nav(p,true);rail.appendChild(b)});
  }
  const h2=document.createElement('h4');h2.textContent='Drives';rail.appendChild(h2);
  pk.drives.forEach(d=>{const el=document.createElement('div');el.className='drv';
    const used=d.total?Math.round((d.total-d.free)/d.total*100):0;
    el.innerHTML='<div class="t"><b>'+esc(d.label)+'</b><span>'+(d.total?used+'%':'')+'</span></div>'+
      (d.total?'<div class="u"><i style="width:'+used+'%"></i></div><div class="f">'+fmtSize(d.free)+' free</div>':'');
    el.onclick=()=>nav(d.p,true);rail.appendChild(el)});
  renderList();
}
function renderList(){
  const q=$('#pSearch').value.trim().toLowerCase();
  let items=pk.entries.filter(e=>!q||e.n.toLowerCase().includes(q));
  const sort=$('#pSort').value;
  items.sort((a,b)=>{if(a.d!==b.d)return a.d?-1:1;
    if(sort==='size')return b.s-a.s;
    if(sort==='date')return b.t-a.t;
    return a.n.localeCompare(b.n,undefined,{numeric:true,sensitivity:'base'})});
  const L=$('#list');
  if(!items.length){L.innerHTML='<div class="empty">'+(q?'Nothing matches the filter.':'This folder is empty.')+'</div>';return}
  L.innerHTML=items.map((e,i)=>{
    const ext=e.n.includes('.')?e.n.split('.').pop().toLowerCase():'';
    const dis=pk.mode==='dir'&&!e.d;
    return '<div class="ent '+(e.d?'dir':(e.v?'vid':''))+(dis||e.h?' dim':'')+
      '" data-i="'+i+'" data-p="'+esc(e.p)+'" data-d="'+(e.d?1:0)+'">'+
      '<span class="ei">'+(e.d?'&#128193;':(e.v?'&#127916;':'&#128196;'))+'</span>'+
      '<span class="nm">'+esc(e.n)+'</span>'+
      (e.v?'<span class="badge">'+esc(ext)+'</span>':'')+
      '<span class="mt">'+(e.d?'':fmtSize(e.s))+'</span>'+
      '<span class="mt" style="width:112px;text-align:right">'+fmtDate(e.t)+'</span></div>';
  }).join('');
}
$('#list').addEventListener('click',e=>{
  const row=e.target.closest('.ent');if(!row)return;
  $$('#list .ent').forEach(x=>x.classList.remove('sel'));row.classList.add('sel');
  pk.sel={p:row.dataset.p,d:row.dataset.d==='1'};updateOk();
});
$('#list').addEventListener('dblclick',e=>{
  const row=e.target.closest('.ent');if(!row)return;
  if(row.dataset.d==='1')nav(row.dataset.p,true);
  else if(pk.mode==='file')choose(row.dataset.p);
});
function updateOk(){
  const ok=pk.mode==='dir'?!!pk.path:(pk.sel&&!pk.sel.d);
  $('#pOk').disabled=!ok;
  $('#pSel').textContent=pk.mode==='dir'?(pk.path||'This PC - open a drive first'):(pk.sel?pk.sel.p:'Nothing selected');
}
function choose(p){setPicked(pickTarget,p);closePicker();toast(p,'ok','Selected')}
$('#pOk').onclick=()=>{if(pk.mode==='dir'){if(pk.path)choose(pk.path)}else if(pk.sel&&!pk.sel.d)choose(pk.sel.p)};
$('#pBack').onclick=()=>{const p=pk.history.pop();if(p!==undefined)nav(p,false)};
$('#pUp').onclick=()=>nav(pk.parent,true);
$('#pRefresh').onclick=()=>nav(pk.path,false);
$('#pSearch').addEventListener('input',renderList);
$('#pSort').addEventListener('change',renderList);
$('#pVid').addEventListener('change',()=>nav(pk.path,false));
document.addEventListener('keydown',e=>{
  if(!$('#scrim').classList.contains('open'))return;
  if(e.key==='Escape'){closePicker();e.preventDefault();return}
  if(e.key==='Backspace'&&document.activeElement!==$('#pSearch')){nav(pk.parent,true);e.preventDefault();return}
  if(e.key==='Enter'){
    if(document.activeElement===$('#pSearch'))return;
    if(pk.sel&&pk.sel.d&&pk.mode==='file')nav(pk.sel.p,true);
    else if(pk.sel&&pk.mode==='file')choose(pk.sel.p);
    else if(pk.mode==='dir'&&pk.path)choose(pk.path);
    e.preventDefault();return}
  if(e.key==='ArrowDown'||e.key==='ArrowUp'){
    const rows=$$('#list .ent');if(!rows.length)return;
    let i=rows.findIndex(r=>r.classList.contains('sel'));
    i=e.key==='ArrowDown'?Math.min(rows.length-1,i+1):Math.max(0,i-1);
    rows.forEach(r=>r.classList.remove('sel'));rows[i].classList.add('sel');
    rows[i].scrollIntoView({block:'nearest'});
    pk.sel={p:rows[i].dataset.p,d:rows[i].dataset.d==='1'};updateOk();e.preventDefault();}
});

$('#start').onclick=async()=>{
  readUI();
  if(!$('#path').value.trim()){toast('Pick a file or a folder first.','warn');return}
  try{const j=await post('/api/start',{...S,path:$('#path').value.trim()});
    if(!j.ok){toast(j.error||'Cannot start','err');return}
    logSeq=0;logLines=[];$('#log').innerHTML='';running=true;beep('tick');
    toast(j.total+' file(s) queued.','ok','Started');poll();
  }catch(e){toast(e.message,'err')}};
$('#stop').onclick=async()=>{
  if(!confirm('Stop the current run? Progress is saved, you can resume later.'))return;
  try{await post('/api/stop',{});toast('Stopping the engine...','warn')}catch(e){toast(e.message,'err')}};
$('#openRes').onclick=async()=>{
  try{const j=await post('/api/open',{path:$('#odir').value.trim()||''});
    if(!j.ok)toast(j.error||'Cannot open','err')}catch(e){toast(e.message,'err')}};

function lineClass(t){
  if(/❌|\[X\]|Traceback|error:|Error:|failed/.test(t))return'err';
  if(/✅|ГОТОВО|\[OK\]|готово за/.test(t))return'okl';
  if(/⚠️|warning|Warning/.test(t))return'warn';
  if(/^={3,}/.test(t.trim()))return'hdr';
  if(/^\s*\[\d+\/\d+\]/.test(t))return'step';
  if(/✂|🔗|🎬|📦|═/.test(t))return'act';
  if(/^\[cmd\]/.test(t))return'cmdl';
  return'';
}
function appendLog(lines){
  const box=$('#log');const near=box.scrollHeight-box.scrollTop-box.clientHeight<70;
  const frag=document.createDocumentFragment();
  lines.forEach(([seq,text])=>{
    logLines.push(text);
    text.replace(/\n$/,'').split('\n').forEach(t=>{
      const d=document.createElement('div');d.className=lineClass(t);d.textContent=t;frag.appendChild(d)});
    logSeq=Math.max(logSeq,seq);
  });
  box.appendChild(frag);
  while(box.childElementCount>3000)box.removeChild(box.firstChild);
  if(logLines.length>6000)logLines=logLines.slice(-6000);
  if($('#follow').checked&&near)box.scrollTop=box.scrollHeight;
  $('#jump').style.display=($('#follow').checked&&!near)?'block':'none';
}
$('#jump').onclick=()=>{$('#log').scrollTop=$('#log').scrollHeight;$('#jump').style.display='none'};
$('#log').addEventListener('scroll',()=>{const b=$('#log');
  $('#jump').style.display=(b.scrollHeight-b.scrollTop-b.clientHeight>90)?'block':'none'});
$('#clrLog').onclick=()=>{$('#log').innerHTML='';logLines=[]};
$('#copyLog').onclick=async()=>{try{await navigator.clipboard.writeText(logLines.join(''));
  toast('Log copied.','ok')}catch(e){toast('Clipboard blocked.','warn')}};
$('#dlLog').onclick=()=>{const b=new Blob([logLines.join('')],{type:'text/plain'});
  const a=document.createElement('a');a.href=URL.createObjectURL(b);
  a.download='relayvsr_log_'+Date.now()+'.txt';a.click();URL.revokeObjectURL(a.href)};

let ckCount=-1;
function renderChunks(n,done,act){
  const box=$('#chunks');const cells=n>240?120:n;const scale=n>240?n/120:1;
  if(ckCount!==cells){box.innerHTML='';for(let i=0;i<cells;i++){const d=document.createElement('div');
    d.className='ck';box.appendChild(d)}ckCount=cells}
  const kids=box.children;
  for(let i=0;i<cells;i++){
    const idx=Math.floor(i*scale);
    const cls=idx<done?'ck done':(idx===act-1&&running?'ck act':'ck');
    if(kids[i].className!==cls)kids[i].className=cls;
  }
}
function setStage(el,state){el.classList.toggle('live',state==='live');el.classList.toggle('done',state==='done')}
async function poll(){
  try{
    const j=await api('/api/status?since='+logSeq);
    if(j.lines&&j.lines.length)appendLog(j.lines);
    running=j.running;
    $('#start').disabled=running;$('#stop').disabled=!running;
    $('#status').textContent=j.status;
    $('#sFiles').textContent=(j.done||0)+' / '+(j.total||0);
    $('#sChunks').textContent=(j.chunk_done||0)+' / '+(j.chunk_n||0);
    $('#sEta').textContent=j.eta||'--:--';
    const el=j.started?(j.running?Date.now()/1000-j.started:(j.finished||Date.now()/1000)-j.started):0;
    $('#sTime').textContent=clock(el);
    const pct=j.chunk_n?Math.round(j.chunk_done/j.chunk_n*100):(j.total?Math.round(j.done/j.total*100):0);
    $('#barFill').style.width=pct+'%';$('#bar').classList.toggle('run',running);
    renderChunks(j.chunk_n||0,j.chunk_done||0,j.chunk_i||0);
    $('#subUp').textContent=j.scale?('RelayVSR x'+j.scale):'RelayVSR';
    $('#subSplit').textContent=j.chunk_n?(j.chunk_n+' chunks'):'ffmpeg';
    const ph=j.phase;
    setStage($('#stSplit'),ph==='split'?'live':(ph==='upscale'||ph==='concat'||ph==='done')?'done':'');
    setStage($('#stUp'),ph==='upscale'?'live':(ph==='concat'||ph==='done')?'done':'');
    setStage($('#stCat'),ph==='concat'?'live':ph==='done'?'done':'');
    $('#lk1').classList.toggle('flow',running&&(ph==='split'||ph==='upscale'));
    $('#lk2').classList.toggle('flow',running&&ph==='concat');
    $('#outFile').innerHTML=j.output?('Output: <span class="mono ok">'+esc(j.output)+'</span>'):'';
    if(lastPhase!=='done'&&ph==='done'&&!j.running){beep('ok');toast('All files processed.','ok','Finished')}
    if(j.error&&j.error!==window._lastErr){window._lastErr=j.error;beep('err');toast(j.error,'err','Engine error')}
    lastPhase=ph;
  }catch(e){}
  setTimeout(poll,running?900:2600);
}
let buildChip='';
async function loadHealth(){
  try{const j=await api('/api/health');
    const items=[['Engine',j.engine],['ffmpeg',j.ffmpeg],['ffprobe',j.ffprobe],['ComfyUI',j.comfy],['Native dialog',j.tk]];
    $('#health').innerHTML=buildChip+items.map(([n,v])=>'<span class="chip '+(v?'on':'off')+'"><span class="dot"></span>'+n+'</span>').join('')
      +'<span class="chip"><span class="dot" style="background:#22d3ee"></span>'+fmtSize(j.free)+' free</span>';
  }catch(e){}
  setTimeout(loadHealth,15000);
}
(async function init(){
  soundIcon();
  try{const b=await api('/api/build');
    buildChip='<span class="chip build" title="'+esc(b.file)+'  pid '+b.pid+'"><span class="dot"></span>BUILD '+b.build+'</span>';
  }catch(e){buildChip='<span class="chip off"><span class="dot"></span>OLD SERVER - restart it</span>'}
  try{const j=await api('/api/settings');S={...S,...j};applyUI();
    $('#resolved').textContent='Resolved results dir: '+(j.out_dir_resolved||'');}catch(e){toast(e.message,'err')}
  loadHealth();poll();
})();
</script></body></html>"""


# ------------------------------------------------------------------ server
class Handler(BaseHTTPRequestHandler):
    server_version = "RelayVSR/4"

    def _send(self, code, body, ctype="text/html; charset=utf-8"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False), "application/json")

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/":
            if q.get("v", [""])[0] != str(RELAYVSR_BUILD):
                self.send_response(302)
                self.send_header("Location", "/?v=%d" % RELAYVSR_BUILD)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._send(200, PAGE)
        elif u.path == "/favicon.ico":
            self.send_response(204)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
        elif u.path == "/api/build":
            self._json({"build": RELAYVSR_BUILD, "pid": os.getpid(),
                        "file": str(Path(__file__).resolve()),
                        "port": self.server.server_address[1]})
        elif u.path == "/api/health":
            self._json(health())
        elif u.path == "/api/settings":
            s = load_settings()
            root = detect_comfy_root()
            if root:
                if not s.get("comfy_input_dir"):
                    s["comfy_input_dir"] = str(root / "input")
                if not s.get("comfy_output_dir"):
                    s["comfy_output_dir"] = str(root / "output")
            s["out_dir_resolved"] = str(get_out_dir(s))
            self._json(s)
        elif u.path == "/api/status":
            since = int(q.get("since", ["0"])[0] or 0)
            with STATE["lock"]:
                payload = {
                    "running": STATE["running"], "status": STATE["status"],
                    "phase": STATE["phase"], "done": STATE["done"], "total": STATE["total"],
                    "file_index": STATE["file_index"], "file_name": STATE["file_name"],
                    "chunk_i": STATE["chunk_i"], "chunk_n": STATE["chunk_n"],
                    "chunk_done": STATE["chunk_done"], "eta": STATE["eta"],
                    "scale": STATE["scale"], "started": STATE["started"],
                    "finished": STATE["finished"], "error": STATE["error"],
                    "output": STATE["output"], "seq": STATE["seq"],
                    "lines": [[i, t] for i, t in STATE["log"] if i > since][-1200:],
                }
            self._json(payload)
        elif u.path == "/api/ls":
            d = (q.get("dir", [""])[0] or "").strip().strip('"')
            if not d:
                return self._json({"error": "empty path"})
            resp = {"is_file": False, "is_dir": False, "videos": None,
                    "size": 0, "total_size": 0}
            try:
                if os.path.isfile(d):
                    resp["is_file"] = True
                    resp["size"] = os.path.getsize(d)
                elif os.path.isdir(d):
                    resp["is_dir"] = True
                    vids, tot = [], 0
                    for fn in sorted(os.listdir(d)):
                        if fn.lower().endswith(VIDEO_EXT) and not fn.startswith((".", "~")):
                            vids.append(fn)
                            try:
                                tot += os.path.getsize(os.path.join(d, fn))
                            except OSError:
                                pass
                    resp["videos"], resp["total_size"] = vids, tot
                else:
                    return self._json({"error": "path not found"})
            except OSError as exc:
                return self._json({"error": str(exc)})
            self._json(resp)
        elif u.path == "/api/browse":
            self._json(browse(q.get("path", [""])[0], q.get("videos", ["0"])[0] == "1"))
        elif u.path == "/api/pick":
            mode = "dir" if q.get("mode", ["file"])[0] == "dir" else "file"
            self._json(native_pick(mode, q.get("initial", [""])[0]))
        else:
            self._send(404, "not found", "text/plain; charset=utf-8")

    def do_POST(self):
        u = urlparse(self.path)
        try:
            n = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            payload = {}
        if u.path == "/api/settings":
            s = load_settings()
            for k in DEFAULTS:
                if k in payload:
                    s[k] = payload[k]
            save_settings(s)
            reset_out_cache()
            self._json({"ok": True, "out_dir_resolved": str(get_out_dir(s))})
        elif u.path == "/api/start":
            with STATE["lock"]:
                if STATE["running"]:
                    return self._json({"ok": False, "error": "Already running"})
            if not SCRIPT.exists():
                return self._json({"ok": False, "error": "relayvsr_auto.py not found: %s" % SCRIPT})
            s = load_settings()
            for k in DEFAULTS:
                if k in payload:
                    s[k] = payload[k]
            opts = dict(s)
            opts["path"] = payload.get("path") or (
                s["last_file"] if s["mode_src"] == "file" else s["last_dir"])
            files = collect(opts)
            if not files:
                return self._json({"ok": False, "error": "No videos found at the given path"})
            if s["mode_src"] == "file":
                s["last_file"] = opts["path"]
            else:
                s["last_dir"] = opts["path"]
            save_settings(s)
            push_recent(opts["path"])
            reset_out_cache()
            get_out_dir(s)
            with STATE["lock"]:
                STATE.update(running=True, status="Starting...", phase="split",
                             done=0, total=len(files), file_index=0, file_name="",
                             chunk_i=0, chunk_n=0, chunk_done=0, eta="", scale=0,
                             started=time.time(), finished=0.0, error="", output="",
                             stopping=False, proc=None)
                STATE["log"].clear()
                STATE["seq"] = 0
            threading.Thread(target=worker, args=(files, s), daemon=True).start()
            self._json({"ok": True, "total": len(files)})
        elif u.path == "/api/stop":
            self._json(stop_run())
        elif u.path == "/api/open":
            self._json(open_in_explorer(payload.get("path") or str(get_out_dir())))
        else:
            self._send(404, "not found", "text/plain; charset=utf-8")

    def log_message(self, *a):
        pass


def main():
    print("=" * 62)
    print(" RelayVSR web launcher - BUILD %d (silent cleanup)" % RELAYVSR_BUILD)
    print(" file   : %s" % Path(__file__).resolve())
    print(" engine : %s%s" % (SCRIPT, "" if SCRIPT.exists() else "   [MISSING]"))
    print("=" * 62)
    threading.Thread(target=_tk_available, daemon=True).start()

    claimed = claim_port(PORT)
    if isinstance(claimed, tuple):
        url = "http://127.0.0.1:%d/?v=%d" % (claimed[1], RELAYVSR_BUILD)
        print("Build %d already running - opening %s" % (RELAYVSR_BUILD, url))
        webbrowser.open(url)
        return
    port = claimed
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    srv.daemon_threads = True
    url = "http://127.0.0.1:%d/?v=%d" % (port, RELAYVSR_BUILD)
    print(" URL     : %s" % url)
    print(" results : %s" % get_out_dir())
    print(" Stop with Ctrl+C or by closing this window.")
    threading.Timer(0.7, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping...")
        stop_run()
        srv.shutdown()
        print("Stopped.")


if __name__ == "__main__":
    main()