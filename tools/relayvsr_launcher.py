#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
relayvsr_launcher.py - GUI launcher for the RelayVSR Autopilot.

Build 2: silent Recycle Bin (separate process, cannot freeze) + cleanup method
         selector + STOP + live log + shared settings with the web launcher.

Launch via START.bat (pythonw.exe => no console window).
Keep this file UTF-8 without BOM; "\n" inside strings must stay an escape.
"""

import base64
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

BASE = Path(__file__).resolve().parent
SCRIPT = BASE / "relayvsr_auto.py"
SETTINGS_PATH = BASE / "launcher_settings.json"
ERROR_LOG = BASE / "launcher_error.log"

IS_WIN = os.name == "nt"
CREATE_NO_WINDOW = 0x08000000 if IS_WIN else 0
MAX_LOG_LINES = 6000

VIDEO_EXT = (".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v",
             ".mpg", ".mpeg", ".ts", ".m2ts", ".wmv", ".flv")

DEFAULTS = {
    "mode_src": "file",
    "last_file": "",
    "last_dir": "",
    "target": "4k",
    "chunk_sec": 5.0,
    "detail": 0.5,
    "fit_mode": "fit",
    "cleanup": True,
    "cleanup_mode": "trash",
    "comfy_input_dir": "",
    "comfy_output_dir": "",
    "out_dir": "",
    "geometry": "940x800",
}

CLEAN_TO_LABEL = {
    "trash": "Recycle Bin - silent, disk space stays used",
    "delete": "Delete permanently - frees disk space",
    "keep": "Keep everything",
}
LABEL_TO_CLEAN = {v: k for k, v in CLEAN_TO_LABEL.items()}


# ---------------------------------------------------------------- diagnostics
def _msgbox(text, title, flags=0x10):
    if not IS_WIN:
        return 0
    try:
        import ctypes
        u = ctypes.windll.user32
        u.MessageBoxW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p,
                                 ctypes.c_wchar_p, ctypes.c_uint]
        u.MessageBoxW.restype = ctypes.c_int
        return u.MessageBoxW(None, text, title, flags)
    except Exception:
        return 0


def report_fatal(title, text):
    try:
        with open(ERROR_LOG, "a", encoding="utf-8", errors="replace") as fh:
            fh.write(time.strftime("%Y-%m-%d %H:%M:%S") + "  " + title + "\n")
            fh.write(text + "\n\n")
    except Exception:
        pass
    try:
        sys.stderr.write(title + "\n" + text + "\n")
    except Exception:
        pass
    _msgbox(text, title, 0x10)


def find_installer():
    for p in (BASE / "install_tkinter_embedded.bat",
              BASE / "tools" / "install_tkinter_embedded.bat"):
        if p.exists():
            return p
    return None


def bootstrap_tcl():
    """Help _tkinter find tcl/tk inside a patched python_embeded (any version)."""
    root = Path(sys.executable).resolve().parent
    bases = (root / "tcl", root / "lib", root / "DLLs" / "tcl", root.parent / "tcl")
    for env_name, prefix, marker in (("TCL_LIBRARY", "tcl", "init.tcl"),
                                     ("TK_LIBRARY", "tk", "tk.tcl")):
        if os.environ.get(env_name):
            continue
        for base in bases:
            if not base.is_dir():
                continue
            cands = [d for d in sorted(base.glob(prefix + "*"))
                     if d.is_dir() and (d / marker).is_file()]
            if cands:
                os.environ[env_name] = str(cands[-1])
                break


bootstrap_tcl()

try:
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox
except Exception as _exc:
    _info = (
        "This Python has no working tkinter (GUI library).\n\n"
        "Python : %s\n"
        "Version: %s\n"
        "Error  : %s\n\n"
        "How to fix:\n"
        "  1) run tools\\install_tkinter_embedded.bat\n"
        "  2) or install the same Python version ComfyUI uses, then run that bat\n"
        "  3) or use the web launcher - it works without tkinter\n\n"
        "Details were written to launcher_error.log"
        % (sys.executable, sys.version.split()[0], _exc)
    )
    report_fatal("RelayVSR launcher: tkinter is missing", _info)
    _inst = find_installer()
    if _inst and _msgbox("tkinter is missing.\n\nRun the installer now?\n\n" + str(_inst),
                         "RelayVSR launcher", 0x24) == 6:
        try:
            subprocess.Popen(["cmd", "/c", str(_inst)], creationflags=0x00000010)
        except Exception as _e:
            report_fatal("Cannot start the installer", str(_e))
    raise SystemExit(1)


# ---------------------------------------------------------------- settings
def load_settings():
    """Keys owned by the web launcher are preserved, not wiped."""
    s = dict(DEFAULTS)
    try:
        if SETTINGS_PATH.exists():
            data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                s.update(data)
    except Exception:
        pass
    if s.get("mode_src") not in ("file", "dir"):
        s["mode_src"] = "file"
    if s.get("fit_mode") not in ("fit", "stretch", "crop"):
        s["fit_mode"] = "fit"
    if str(s.get("cleanup_mode")) not in CLEAN_TO_LABEL:
        s["cleanup_mode"] = "trash"
    try:
        s["chunk_sec"] = float(s["chunk_sec"])
    except Exception:
        s["chunk_sec"] = 5.0
    try:
        s["detail"] = min(1.0, max(0.0, float(s["detail"])))
    except Exception:
        s["detail"] = 0.5
    s["cleanup"] = bool(s.get("cleanup", True))
    for k in ("last_file", "last_dir", "target", "comfy_input_dir",
              "comfy_output_dir", "out_dir", "geometry"):
        s[k] = str(s.get(k) or "")
    if not s["target"]:
        s["target"] = "4k"
    if not s["geometry"]:
        s["geometry"] = DEFAULTS["geometry"]
    return s


def save_settings(s):
    try:
        SETTINGS_PATH.write_text(json.dumps(s, ensure_ascii=False, indent=2),
                                 encoding="utf-8")
    except Exception:
        pass


def detect_comfy_root():
    p = BASE
    for _ in range(8):
        if (p / "main.py").exists() and (p / "input").is_dir() and (p / "output").is_dir():
            return p
        if p.parent == p:
            break
        p = p.parent
    return None


def resolve_out_dir(settings):
    p = (settings.get("out_dir") or "").strip()
    if not p:
        cod = (settings.get("comfy_output_dir") or "").strip()
        if cod:
            p = os.path.join(cod, "relayvsr_result")
        else:
            root = detect_comfy_root()
            p = str(root / "output" / "relayvsr_result") if root else str(BASE / "jobs")
    path = Path(p)
    try:
        path.mkdir(parents=True, exist_ok=True)
        return path
    except Exception:
        fallback = BASE / "jobs"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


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
    return env


# ---------------------------------------------------------------- cleanup
def _recycle_powershell(path):
    """Silent Recycle Bin via VisualBasic FileIO in a separate process.
    That process owns its message pump, so it can never freeze this GUI."""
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
                       creationflags=CREATE_NO_WINDOW)
    if "RECYCLED" not in (r.stdout or ""):
        raise RuntimeError((r.stderr or r.stdout or "recycle failed").strip()[-300:])
    return not os.path.exists(path)


def send_to_trash(path, mode="trash"):
    """'trash' | 'deleted' | 'missing' | 'kept' | 'timeout' | 'failed'.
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


# ---------------------------------------------------------------- GUI
class Launcher:
    def __init__(self, root):
        self.root = root
        self.s = load_settings()
        root.title("RelayVSR Autopilot")
        try:
            root.geometry(self.s["geometry"])
        except Exception:
            root.geometry(DEFAULTS["geometry"])
        root.minsize(860, 660)

        self.msg_queue = queue.Queue()
        self.proc = None
        self.stopping = threading.Event()
        self.running = False

        comfy = detect_comfy_root()
        if comfy:
            if not self.s.get("comfy_input_dir"):
                self.s["comfy_input_dir"] = str(comfy / "input")
            if not self.s.get("comfy_output_dir"):
                self.s["comfy_output_dir"] = str(comfy / "output")

        self._build()
        self._hello(comfy)
        self.root.after(100, self._drain)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ------------------------------------------------------------ UI
    def _build(self):
        pad = {"padx": 10, "pady": 4}

        head = ttk.Frame(self.root)
        head.pack(fill="x", pady=(8, 0))
        ttk.Label(head, text="RelayVSR Automatic Upscaler",
                  font=("Segoe UI", 15, "bold")).pack()
        ttk.Label(head, font=("Segoe UI", 9),
                  text="split -> upscale -> concat   |   live log   |   settings remembered"
                  ).pack()

        src = ttk.LabelFrame(self.root, text=" Source ", padding=8)
        src.pack(fill="x", **pad)
        self.mode_var = tk.StringVar(value=self.s["mode_src"])
        ttk.Radiobutton(src, text="Single file", variable=self.mode_var,
                        value="file", command=self._switch).grid(row=0, column=0, sticky="w")
        ttk.Radiobutton(src, text="Folder of videos (processed in queue)",
                        variable=self.mode_var, value="dir",
                        command=self._switch).grid(row=0, column=1, sticky="w", padx=14)
        init = self.s["last_file"] if self.s["mode_src"] == "file" else self.s["last_dir"]
        self.path_var = tk.StringVar(value=init)
        ttk.Entry(src, textvariable=self.path_var).grid(row=1, column=0, columnspan=2,
                                                        sticky="we", pady=4)
        ttk.Button(src, text="Browse...", width=12,
                   command=self._browse).grid(row=1, column=2, padx=6)
        src.columnconfigure(0, weight=1)
        src.columnconfigure(1, weight=1)

        st = ttk.LabelFrame(self.root, text=" Settings ", padding=8)
        st.pack(fill="x", **pad)

        ttk.Label(st, text="Target resolution:").grid(row=0, column=0, sticky="w")
        self.target_var = tk.StringVar(value=self.s["target"])
        ttk.Combobox(st, textvariable=self.target_var, width=14,
                     values=["hd", "2k", "4k", "1920x1080", "2560x1440",
                             "3840x2160"]).grid(row=0, column=1, sticky="w")

        ttk.Label(st, text="Chunk length (sec):").grid(row=1, column=0, sticky="w")
        self.chunk_var = tk.DoubleVar(value=self.s["chunk_sec"])
        ttk.Spinbox(st, from_=1, to=60, increment=1, width=10,
                    textvariable=self.chunk_var).grid(row=1, column=1, sticky="w")

        ttk.Label(st, text="Detail (0 = soft, 1 = max):").grid(row=2, column=0, sticky="w")
        self.detail_var = tk.DoubleVar(value=self.s["detail"])
        ttk.Scale(st, from_=0.0, to=1.0, variable=self.detail_var, length=240,
                  command=self._on_detail).grid(row=2, column=1, sticky="w")
        self.detail_lbl = ttk.Label(st, text="%.2f" % self.s["detail"], width=6)
        self.detail_lbl.grid(row=2, column=2, sticky="w")

        ttk.Label(st, text="Frame mode:").grid(row=3, column=0, sticky="w")
        self.fit_var = tk.StringVar(value=self.s["fit_mode"])
        ttk.Combobox(st, textvariable=self.fit_var, width=12, state="readonly",
                     values=["fit", "stretch", "crop"]).grid(row=3, column=1, sticky="w")

        self.cleanup_var = tk.BooleanVar(value=self.s["cleanup"])
        ttk.Checkbutton(st, variable=self.cleanup_var, command=self._sync_clean,
                        text="Clean temp files after a successful concat"
                        ).grid(row=4, column=0, columnspan=3, sticky="w", pady=(4, 0))

        ttk.Label(st, text="Cleanup method:").grid(row=5, column=0, sticky="w")
        self.clean_mode_var = tk.StringVar(
            value=CLEAN_TO_LABEL.get(self.s["cleanup_mode"], CLEAN_TO_LABEL["trash"]))
        self.clean_cb = ttk.Combobox(st, textvariable=self.clean_mode_var, width=42,
                                     state="readonly", values=list(CLEAN_TO_LABEL.values()))
        self.clean_cb.grid(row=5, column=1, columnspan=2, sticky="w")
        ttk.Label(st, font=("Segoe UI", 8),
                  text="Chunks are huge: the Recycle Bin keeps them on disk."
                  ).grid(row=6, column=1, columnspan=2, sticky="w")
        self._sync_clean()

        pf = ttk.LabelFrame(self.root, text=" Folders (auto-detected, editable) ", padding=8)
        pf.pack(fill="x", **pad)
        self.out_var = tk.StringVar(value=self.s["out_dir"])
        self.cout_var = tk.StringVar(value=self.s["comfy_output_dir"])
        self.cin_var = tk.StringVar(value=self.s["comfy_input_dir"])
        rows = (("Results / work dir:", self.out_var),
                ("ComfyUI output dir:", self.cout_var),
                ("ComfyUI input dir:", self.cin_var))
        for i, (label, var) in enumerate(rows):
            ttk.Label(pf, text=label).grid(row=i, column=0, sticky="w")
            ttk.Entry(pf, textvariable=var).grid(row=i, column=1, sticky="we", pady=2)
            ttk.Button(pf, text="...", width=3,
                       command=lambda v=var: self._browse_dir(v)).grid(row=i, column=2, padx=6)
        ttk.Label(pf, font=("Segoe UI", 8),
                  text="Empty results dir = <ComfyUI output>/relayvsr_result (or tools/jobs)"
                  ).grid(row=3, column=1, sticky="w")
        pf.columnconfigure(1, weight=1)

        bar = ttk.Frame(self.root)
        bar.pack(fill="x", **pad)
        self.start_btn = ttk.Button(bar, text="START PROCESSING", command=self._start)
        self.start_btn.pack(side="left", fill="x", expand=True)
        self.stop_btn = ttk.Button(bar, text="STOP", width=10, state="disabled",
                                   command=self._stop)
        self.stop_btn.pack(side="left", padx=6)
        ttk.Button(bar, text="Open results", width=14,
                   command=self._open_results).pack(side="left")
        ttk.Button(bar, text="Clear log", width=10,
                   command=self._clear_log).pack(side="left", padx=(6, 0))

        self.status_var = tk.StringVar(value="Ready")
        ttk.Label(self.root, textvariable=self.status_var,
                  foreground="#0a7d00").pack(fill="x", padx=10)
        self.progress = ttk.Progressbar(self.root, mode="indeterminate")
        self.progress.pack(fill="x", padx=10, pady=(2, 0))

        logf = ttk.LabelFrame(self.root, text=" Processing log ", padding=4)
        logf.pack(fill="both", expand=True, **pad)
        self.log = tk.Text(logf, height=12, font=("Consolas", 9), state="disabled",
                           bg="#111111", fg="#dddddd", wrap="none")
        sb = ttk.Scrollbar(logf, orient="vertical", command=self.log.yview)
        self.log.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.log.pack(side="left", fill="both", expand=True)

    def _hello(self, comfy):
        self._append_log("RelayVSR GUI launcher (build 2, silent cleanup)\n")
        self._append_log("  python : %s (%s)\n" % (sys.executable, sys.version.split()[0]))
        self._append_log("  engine : %s%s\n" % (SCRIPT, "" if SCRIPT.exists() else "   [NOT FOUND]"))
        self._append_log("  comfy  : %s\n" % (comfy or "not detected"))
        self._append_log("  results: %s\n" % resolve_out_dir(self.s))
        if not SCRIPT.exists():
            self.status_var.set("relayvsr_auto.py is missing - put it next to this launcher")
            self.start_btn.config(state="disabled")
        else:
            self._append_log("Ready. Pick a file or a folder and press START.\n")

    # ------------------------------------------------------------ UI helpers
    def _sync_clean(self):
        self.clean_cb.config(state="readonly" if self.cleanup_var.get() else "disabled")

    def _switch(self):
        self.path_var.set(self.s["last_file"] if self.mode_var.get() == "file"
                          else self.s["last_dir"])

    def _browse(self):
        if self.mode_var.get() == "file":
            p = filedialog.askopenfilename(
                title="Video file",
                filetypes=[("Video", "*.mp4 *.mkv *.webm *.mov *.avi *.m4v *.mpg *.ts"),
                           ("All files", "*.*")])
        else:
            p = filedialog.askdirectory(title="Folder with videos")
        if p:
            self.path_var.set(p)

    def _browse_dir(self, var):
        p = filedialog.askdirectory(title="Select folder", initialdir=var.get() or str(BASE))
        if p:
            var.set(p)

    def _on_detail(self, *_):
        self.detail_lbl.config(text="%.2f" % self.detail_var.get())

    def _clear_log(self):
        self.log.config(state="normal")
        self.log.delete("1.0", "end")
        self.log.config(state="disabled")

    def _open_results(self):
        d = resolve_out_dir(self._snapshot_paths())
        try:
            if IS_WIN:
                os.startfile(str(d))
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(d)])
            else:
                subprocess.Popen(["xdg-open", str(d)])
        except Exception as exc:
            messagebox.showerror("Open folder", str(exc))

    def _append_log(self, text):
        self.log.config(state="normal")
        self.log.insert("end", text)
        n = int(self.log.index("end-1c").split(".")[0])
        if n > MAX_LOG_LINES:
            self.log.delete("1.0", "%d.0" % (n - MAX_LOG_LINES + 500))
        self.log.see("end")
        self.log.config(state="disabled")

    def _log(self, text):
        self.msg_queue.put(("log", text))

    def _status(self, text):
        self.msg_queue.put(("status", text))

    def _drain(self):
        chunks, status, finished = [], None, None
        try:
            while True:
                kind, payload = self.msg_queue.get_nowait()
                if kind == "log":
                    chunks.append(payload)
                elif kind == "status":
                    status = payload
                elif kind == "done":
                    finished = payload
        except queue.Empty:
            pass
        if chunks:
            self._append_log("".join(chunks))
        if status is not None:
            self.status_var.set(status)
        if finished is not None:
            self._run_finished(finished)
        self.root.after(120, self._drain)

    # ------------------------------------------------------------ settings snapshot
    def _snapshot_paths(self):
        s = dict(self.s)
        s["out_dir"] = self.out_var.get().strip()
        s["comfy_output_dir"] = self.cout_var.get().strip()
        s["comfy_input_dir"] = self.cin_var.get().strip()
        return s

    def _snapshot(self):
        target = self.target_var.get().strip().lower()
        if target not in ("hd", "2k", "4k") and not re.fullmatch(r"\d{2,5}x\d{2,5}", target):
            raise ValueError("Target must be hd / 2k / 4k or WIDTHxHEIGHT, e.g. 3840x2160")
        chunk = float(self.chunk_var.get())
        if not 1.0 <= chunk <= 120.0:
            raise ValueError("Chunk length must be between 1 and 120 seconds")
        detail = round(min(1.0, max(0.0, float(self.detail_var.get()))), 3)
        fit = self.fit_var.get().strip().lower()
        if fit not in ("fit", "stretch", "crop"):
            raise ValueError("Frame mode must be fit, stretch or crop")

        s = self._snapshot_paths()
        s.update({"mode_src": self.mode_var.get(),
                  "target": target,
                  "chunk_sec": chunk,
                  "detail": detail,
                  "fit_mode": fit,
                  "cleanup": bool(self.cleanup_var.get()),
                  "cleanup_mode": LABEL_TO_CLEAN.get(self.clean_mode_var.get(), "trash")})
        if s["mode_src"] == "file":
            s["last_file"] = self.path_var.get().strip()
        else:
            s["last_dir"] = self.path_var.get().strip()
        self.s = s
        return dict(s)

    # ------------------------------------------------------------ queue
    def _collect(self):
        p = self.path_var.get().strip().strip('"')
        if not p or not os.path.exists(p):
            return []
        if self.mode_var.get() == "file":
            return [p] if os.path.isfile(p) else []
        try:
            names = sorted(os.listdir(p))
        except Exception:
            return []
        return [os.path.join(p, fn) for fn in names
                if fn.lower().endswith(VIDEO_EXT) and not fn.startswith((".", "~"))]

    # ------------------------------------------------------------ run
    def _start(self):
        if self.running:
            return
        if not SCRIPT.exists():
            messagebox.showerror("Engine missing", "relayvsr_auto.py not found:\n%s" % SCRIPT)
            return
        files = self._collect()
        if not files:
            self.status_var.set("Select an existing file or a folder with videos")
            messagebox.showwarning("Nothing to do",
                                   "The path does not exist or the folder has no videos.")
            return
        try:
            cfg = self._snapshot()
        except Exception as exc:
            messagebox.showerror("Invalid settings", str(exc))
            return

        out_dir = resolve_out_dir(cfg)
        cfg["out_dir"] = str(out_dir)
        save_settings(self.s)

        self.stopping.clear()
        self.running = True
        self.start_btn.config(state="disabled")
        self.stop_btn.config(state="normal")
        self.progress.start(12)
        self._append_log("\nQueue: %d file(s). Results: %s\n" % (len(files), out_dir))
        threading.Thread(target=self._worker, args=(files, cfg), daemon=True).start()

    def _stop(self):
        if not self.running:
            return
        self.stopping.set()
        self._status("Stopping...")
        self._log("\n[!] Stop requested - terminating the engine (progress is saved).\n")
        threading.Thread(target=self._kill_proc, daemon=True).start()

    def _kill_proc(self):
        proc = self.proc
        if proc is None or proc.poll() is not None:
            return
        try:
            if IS_WIN:
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                               capture_output=True, creationflags=CREATE_NO_WINDOW)
            else:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except Exception:
                    proc.kill()
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    @staticmethod
    def _is_progress(line):
        low = line.lower()
        return any(k in low for k in ("left", "eta", "elapsed", "%", "chunk",
                                      "concat", "done", "error", "saved",
                                      "осталось", "готово", "склейка"))

    def _worker(self, files, cfg):
        py = console_python()
        out_dir = cfg["out_dir"]
        total, done, rc, stopped = len(files), 0, 0, False
        logf = None
        try:
            logf = open(os.path.join(out_dir, "launcher_log.txt"), "a",
                        encoding="utf-8", errors="replace")
            logf.write("\n===== run started %s =====\n" % time.strftime("%Y-%m-%d %H:%M:%S"))
            logf.flush()
        except Exception:
            logf = None

        try:
            for idx, f in enumerate(files, 1):
                if self.stopping.is_set():
                    stopped = True
                    break
                self._log("\n===== [%d/%d] %s =====\n" % (idx, total, os.path.basename(f)))
                self._status("File %d/%d: processing..." % (idx, total))

                cmd = [py, "-u", str(SCRIPT), f,
                       "--target", cfg["target"],
                       "--chunk-sec", str(cfg["chunk_sec"]),
                       "--detail", str(cfg["detail"]),
                       "--mode", cfg["fit_mode"]]
                if cfg.get("comfy_output_dir"):
                    cmd += ["--comfy-output-dir", cfg["comfy_output_dir"]]
                if cfg.get("comfy_input_dir"):
                    cmd += ["--comfy-input-dir", cfg["comfy_input_dir"]]
                self._log("[cmd] " + " ".join('"%s"' % a if " " in a else a for a in cmd) + "\n")

                try:
                    proc = subprocess.Popen(cmd, cwd=out_dir,
                                            stdout=subprocess.PIPE,
                                            stderr=subprocess.STDOUT,
                                            text=True, encoding="utf-8",
                                            errors="replace", bufsize=1,
                                            env=child_env(),
                                            creationflags=CREATE_NO_WINDOW)
                except Exception as exc:
                    self._log("[X] Cannot start the engine: %s\n" % exc)
                    rc = -1
                    break

                self.proc = proc
                try:
                    for line in proc.stdout:
                        if logf:
                            logf.write(line)
                            logf.flush()
                        self._log(line)
                        t = line.strip()
                        if t and self._is_progress(t):
                            self._status(t[:110])
                except Exception as exc:
                    self._log("[!] Log read error: %s\n" % exc)
                finally:
                    try:
                        proc.stdout.close()
                    except Exception:
                        pass
                rc = proc.wait()
                self.proc = None

                if self.stopping.is_set():
                    stopped = True
                    self._log("[!] Stopped by user. Relaunch later to continue.\n")
                    break
                if rc != 0:
                    self._log("[X] Engine exited with code %s. Progress is saved.\n" % rc)
                    break

                done += 1
                if cfg["cleanup"]:
                    self._status("File %d/%d: cleanup..." % (idx, total))
                    self._cleanup(f, cfg, out_dir)
        finally:
            if logf:
                try:
                    logf.close()
                except Exception:
                    pass
            self.proc = None
            self.msg_queue.put(("done", {"done": done, "total": total,
                                         "rc": rc, "stopped": stopped}))

    def _run_finished(self, info):
        self.running = False
        self.progress.stop()
        self.start_btn.config(state="normal")
        self.stop_btn.config(state="disabled")
        if info["stopped"]:
            self.status_var.set("Stopped. Finished %d of %d. Progress saved."
                                % (info["done"], info["total"]))
        elif info["rc"] != 0:
            self.status_var.set("Error on file %d of %d (code %s). Relaunch to continue."
                                % (info["done"] + 1, info["total"], info["rc"]))
        else:
            self.status_var.set("Done. Files processed: %d" % info["done"])
            self._log("\n[OK] All done. Results: %s\n" % resolve_out_dir(self.s))

    # ------------------------------------------------------------ cleanup
    def _cleanup(self, video_path, cfg, out_dir):
        mode = str(cfg.get("cleanup_mode", "trash")).lower()
        if mode not in CLEAN_TO_LABEL:
            mode = "trash"
        if mode == "keep":
            self._log("[cleanup] kept everything (cleanup method = keep)\n")
            return
        work = Path(out_dir) / (Path(video_path).stem + "_relayvsr")
        state = send_to_trash(str(work), mode)
        text = {
            "trash": "moved to Recycle Bin",
            "deleted": "deleted permanently",
            "missing": "already gone",
            "kept": "kept",
            "timeout": "Recycle Bin timed out - folder left in place",
            "failed": "could not be removed (files in use?) - folder left in place",
        }.get(state, state)
        self._log("[cleanup] workdir: %s\n" % text)
        if state in ("failed", "timeout"):
            self._log("[cleanup] tip: switch Cleanup method to 'Delete permanently'\n")

        removed = 0
        cin = cfg.get("comfy_input_dir") or ""
        cod = cfg.get("comfy_output_dir") or ""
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
        self._log("[cleanup] %d temporary chunk file(s) removed\n" % removed)

    # ------------------------------------------------------------ close
    def _on_close(self):
        if self.running:
            if not messagebox.askyesno("Exit",
                                       "Processing is still running.\n"
                                       "Stop it and close the launcher?"):
                return
            self.stopping.set()
            self._kill_proc()
        try:
            self.s = self._snapshot()
        except Exception:
            self.s = self._snapshot_paths()
        try:
            self.s["geometry"] = self.root.geometry()
        except Exception:
            pass
        save_settings(self.s)
        try:
            self.root.destroy()
        except Exception:
            pass


def main():
    if IS_WIN:
        try:
            import ctypes
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(1)
            except Exception:
                ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
    root = tk.Tk()
    try:
        style = ttk.Style()
        if "vista" in style.theme_names():
            style.theme_use("vista")
    except Exception:
        pass
    Launcher(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception:
        report_fatal("RelayVSR launcher crashed", traceback.format_exc())
        sys.exit(1)