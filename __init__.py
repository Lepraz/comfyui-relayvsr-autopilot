"""
RelayVSR Autopilot - ComfyUI companion package (pure ASCII).

Node with launch buttons + server routes:
  GET /relayvsr/launch      start (or reuse) the web launcher
  GET /relayvsr/launch_gui  start the tkinter GUI launcher
  GET /relayvsr/status      what is really running
  GET /relayvsr/stop_gui    close the GUI launcher

Every child process writes to tools/gui_launch.log or tools/web_launch.log,
so a failure is never silent again.
"""

import asyncio
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent
TOOLS = BASE / "tools"
GUI_SCRIPT = TOOLS / "relayvsr_launcher.py"
WEB_SCRIPT = TOOLS / "relayvsr_launcher_web.py"
GUI_LOG = TOOLS / "gui_launch.log"
WEB_LOG = TOOLS / "web_launch.log"

IS_WIN = os.name == "nt"
NO_WINDOW = 0x08000000 if IS_WIN else 0          # CREATE_NO_WINDOW

try:
    PORT = int(os.environ.get("RELAYVSR_WEB_PORT", "8765"))
except ValueError:
    PORT = 8765
WEB_URL = "http://127.0.0.1:%d/" % PORT
WEB_DIRECTORY = "./web"

_GUI_PROC = None
_WEB_PROC = None


# ------------------------------------------------------------------ helpers
def _clean_env():
    env = dict(os.environ)
    for k in ("PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP", "PYTHONEXECUTABLE"):
        env.pop(k, None)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    return env


def _console_exe(path):
    p = Path(path)
    if IS_WIN and p.name.lower() == "pythonw.exe":
        c = p.with_name("python.exe")
        if c.is_file():
            return c
    return p


def _candidates():
    """Interpreters to try, best first. The SAME exe is probed and launched."""
    seen, out = set(), []

    def add(exe, label):
        try:
            p = _console_exe(Path(exe).resolve())
        except Exception:
            return
        key = str(p).lower()
        if key in seen or not p.is_file():
            return
        seen.add(key)
        out.append((str(p), label))

    add(sys.executable, "ComfyUI interpreter")

    p = BASE
    for _ in range(6):
        add(p / "python_embeded" / "python.exe", "python_embeded near the package")
        if p.parent == p:
            break
        p = p.parent

    py = shutil.which("py")
    if py:
        try:
            r = subprocess.run([py, "-3", "-c", "import sys;print(sys.executable)"],
                               capture_output=True, text=True, timeout=25,
                               creationflags=NO_WINDOW, env=_clean_env())
            if r.returncode == 0 and r.stdout.strip():
                add(r.stdout.strip().splitlines()[-1], "py -3 launcher")
        except Exception:
            pass

    for name in ("python", "python3"):
        w = shutil.which(name)
        if w:
            add(w, "PATH: " + name)
    return out


TK_PROBE = ("import tkinter,sys;"
            "r=tkinter.Tk();r.withdraw();r.destroy();"
            "sys.stdout.write('RELAYVSR_TK_OK')")


def _probe(exe):
    """Real test: not just import, but an actual (hidden) Tk root."""
    try:
        r = subprocess.run([exe, "-c", TK_PROBE], capture_output=True, text=True,
                           timeout=40, cwd=str(TOOLS), env=_clean_env(),
                           creationflags=NO_WINDOW)
    except Exception as exc:
        return False, "probe failed: %s" % exc
    if r.returncode == 0 and "RELAYVSR_TK_OK" in (r.stdout or ""):
        return True, ""
    return False, ((r.stderr or "") + (r.stdout or "")).strip()[-700:]


def _tail(path, limit=1600):
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")[-limit:].strip()
    except Exception:
        return ""


def _alive(proc):
    return proc is not None and proc.poll() is None


def _spawn(exe, script, log_path):
    with open(log_path, "ab") as fh:
        fh.write(("\n===== %s  %s =====\n"
                  % (time.strftime("%Y-%m-%d %H:%M:%S"), script.name)).encode("utf-8"))
    with open(log_path, "ab", buffering=0) as fh:
        return subprocess.Popen([exe, "-u", str(script)], cwd=str(TOOLS),
                                stdin=subprocess.DEVNULL, stdout=fh,
                                stderr=subprocess.STDOUT, env=_clean_env(),
                                creationflags=NO_WINDOW)


def _port_busy(port):
    with socket.socket() as s:
        s.settimeout(0.4)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _web_alive():
    try:
        with urllib.request.urlopen(WEB_URL + "api/status", timeout=1.5) as r:
            return r.status == 200 and b"running" in r.read(4096)
    except Exception:
        return False


# ------------------------------------------------------------------ actions
def _start_gui():
    global _GUI_PROC
    if _alive(_GUI_PROC):
        return {"ok": True, "already": True, "pid": _GUI_PROC.pid}
    if not GUI_SCRIPT.exists():
        return {"ok": False, "error": "GUI launcher not found:\n%s" % GUI_SCRIPT}

    tried = []
    for exe, label in _candidates():
        ok, err = _probe(exe)
        if not ok:
            tried.append("[%s] %s\n%s" % (label, exe, err or "no working tkinter"))
            continue
        try:
            proc = _spawn(exe, GUI_SCRIPT, GUI_LOG)
        except Exception as exc:
            tried.append("[%s] cannot start: %s" % (label, exc))
            continue

        deadline = time.time() + 4.0
        while time.time() < deadline and proc.poll() is None:
            time.sleep(0.2)

        if proc.poll() is not None:
            tried.append("[%s] exited immediately (code %s):\n%s"
                         % (label, proc.returncode, _tail(GUI_LOG)))
            continue

        _GUI_PROC = proc
        print("[RelayVSR] GUI started: pid=%s python=%s" % (proc.pid, exe))
        return {"ok": True, "pid": proc.pid, "python": exe,
                "label": label, "log": str(GUI_LOG)}

    return {"ok": False,
            "error": "No Python with a working tkinter was able to start the GUI.\n\n"
                     + "\n\n".join(tried)
                     + "\n\nFix: run tools\\install_tkinter_embedded.bat, "
                       "or install Python from python.org.\n"
                       "Full log: %s" % GUI_LOG}


def _stop_gui():
    global _GUI_PROC
    if not _alive(_GUI_PROC):
        _GUI_PROC = None
        return {"ok": True, "running": False}
    pid = _GUI_PROC.pid
    try:
        if IS_WIN:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, creationflags=NO_WINDOW)
        else:
            _GUI_PROC.terminate()
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    _GUI_PROC = None
    return {"ok": True, "running": False}


def _start_web():
    global _WEB_PROC
    if _web_alive():
        return {"ok": True, "already": True, "url": WEB_URL}
    if not WEB_SCRIPT.exists():
        return {"ok": False, "error": "Web launcher not found:\n%s" % WEB_SCRIPT}
    if _port_busy(PORT):
        return {"ok": False,
                "error": "Port %d is used by another application.\n"
                         "Set RELAYVSR_WEB_PORT to a free port and restart ComfyUI." % PORT}

    exe = str(_console_exe(Path(sys.executable)))
    try:
        proc = _spawn(exe, WEB_SCRIPT, WEB_LOG)
    except Exception as exc:
        return {"ok": False, "error": "Cannot start the web launcher: %s" % exc}

    deadline = time.time() + 8.0
    while time.time() < deadline:
        if _web_alive():
            _WEB_PROC = proc
            return {"ok": True, "already": False, "url": WEB_URL}
        if proc.poll() is not None:
            break
        time.sleep(0.3)

    return {"ok": False,
            "error": "Web launcher did not come up:\n%s\n\nLog: %s"
                     % (_tail(WEB_LOG), WEB_LOG)}


def _status():
    return {"gui": _alive(_GUI_PROC), "web": _web_alive(), "url": WEB_URL,
            "gui_log": str(GUI_LOG), "web_log": str(WEB_LOG)}


# ------------------------------------------------------------------ node
class RelayVSRLaunchButton:
    """UI-only node: hosts the launch buttons inside the checklist workflow."""
    CATEGORY = "RelayVSR"
    FUNCTION = "noop"
    RETURN_TYPES = ()
    OUTPUT_NODE = True
    DESCRIPTION = "Buttons that start the RelayVSR GUI or web launcher."

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {}}

    def noop(self):
        return ()


NODE_CLASS_MAPPINGS = {"RelayVSRLaunchButton": RelayVSRLaunchButton}
NODE_DISPLAY_NAME_MAPPINGS = {"RelayVSRLaunchButton": "RelayVSR Autopilot Launcher"}


# ------------------------------------------------------------------ routes
try:
    from server import PromptServer
    from aiohttp import web

    _routes = PromptServer.instance.routes

    @_routes.get("/relayvsr/launch")
    async def relayvsr_launch(request):
        return web.json_response(await asyncio.to_thread(_start_web))

    @_routes.get("/relayvsr/launch_gui")
    async def relayvsr_launch_gui(request):
        return web.json_response(await asyncio.to_thread(_start_gui))

    @_routes.get("/relayvsr/status")
    async def relayvsr_status(request):
        return web.json_response(await asyncio.to_thread(_status))

    @_routes.get("/relayvsr/stop_gui")
    async def relayvsr_stop_gui(request):
        return web.json_response(await asyncio.to_thread(_stop_gui))

    print("[RelayVSR] routes registered, tools = %s" % TOOLS)
except Exception as _exc:
    print("[RelayVSR] WARNING: routes not registered: %r" % (_exc,))


__all__ = ["NODE_CLASS_MAPPINGS", "NODE_DISPLAY_NAME_MAPPINGS", "WEB_DIRECTORY"]