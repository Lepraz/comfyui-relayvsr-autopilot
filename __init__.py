"""
RelayVSR Autopilot - ComfyUI companion package (pure ASCII).

Node with launch buttons + server routes:
  GET /relayvsr/launch      start (or reuse) the web launcher
  GET /relayvsr/launch_gui  start the tkinter GUI launcher
  GET /relayvsr/status      what is really running
  GET /relayvsr/stop_gui    close the GUI launcher
  GET /relayvsr/stop_web    stop the web launcher

The web button is build-aware: it reads RELAYVSR_BUILD from the web script,
reuses a running server of that build, replaces an older instance of itself,
skips ports owned by other applications, waits long enough for a cold start
and reports the real error from tools/web_launch.log.
"""

import asyncio
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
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
PORT_SCAN = 12                                   # 8765..8776

try:
    PORT = int(os.environ.get("RELAYVSR_WEB_PORT", "8765"))
except ValueError:
    PORT = 8765

WEB_DIRECTORY = "./web"

_GUI_PROC = None
_WEB_PROC = None
_WEB_PORT = PORT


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


def _url(port):
    return "http://127.0.0.1:%d/" % port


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
    import socket
    with socket.socket() as s:
        s.settimeout(0.4)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _http_get(url, timeout=1.5):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status, r.read(200000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception:
        return None, ""


def _port_owner(port):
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


def _kill_pid(pid, tree=True):
    if not pid or pid == os.getpid():
        return False
    try:
        if IS_WIN:
            args = ["taskkill", "/PID", str(pid)]
            if tree:
                args.append("/T")
            args.append("/F")
            subprocess.run(args, capture_output=True, timeout=20,
                           creationflags=NO_WINDOW)
        else:
            os.kill(pid, signal.SIGTERM)
        return True
    except Exception:
        return False


# ------------------------------------------------------------------ web launcher
def _web_build():
    """Expected build, read from the script itself - no hardcoded number here."""
    try:
        text = WEB_SCRIPT.read_text(encoding="utf-8", errors="replace")
        m = re.search(r"^RELAYVSR_BUILD\s*=\s*(\d+)", text, re.M)
        if m:
            return int(m.group(1))
    except Exception:
        pass
    return None


def _web_info(port):
    st, body = _http_get("http://127.0.0.1:%d/api/build" % port)
    if st == 200:
        try:
            j = json.loads(body)
            if isinstance(j, dict) and "build" in j:
                return j
        except Exception:
            pass
    return None


def _web_alive(port):
    if _web_info(port) is not None:
        return True
    st, body = _http_get("http://127.0.0.1:%d/api/status" % port)
    return st == 200 and "running" in body


def _is_relayvsr(port):
    if _web_info(port) is not None:
        return True
    st, page = _http_get("http://127.0.0.1:%d/" % port, 2.0)
    return st == 200 and "relayvsr" in page.lower()


def _find_web(want):
    for p in range(PORT, PORT + PORT_SCAN):
        if not _port_busy(p):
            continue
        info = _web_info(p)
        if info is not None and (want is None or info.get("build") == want):
            return p, info
    return None, None


def _start_web():
    global _WEB_PROC, _WEB_PORT
    if not WEB_SCRIPT.exists():
        return {"ok": False, "error": "Web launcher not found:\n%s" % WEB_SCRIPT}

    want = _web_build()
    notes = []

    # 1. a server of the right build is already up (started by us or by the bat)
    p, info = _find_web(want)
    if p is not None:
        _WEB_PORT = p
        return {"ok": True, "already": True, "url": _url(p), "port": p,
                "build": info.get("build"), "pid": info.get("pid")}

    # 2. pick a port: replace our own older instance, never touch foreign apps
    port = None
    for p in range(PORT, PORT + PORT_SCAN):
        if not _port_busy(p):
            port = p
            break
        if _is_relayvsr(p):
            pid = _port_owner(p)
            notes.append("port %d: older RelayVSR server (pid %s) - replacing it" % (p, pid))
            if _kill_pid(pid):
                for _ in range(40):
                    time.sleep(0.15)
                    if not _port_busy(p):
                        port = p
                        break
            if port is not None:
                break
            notes.append("port %d: could not be freed" % p)
        else:
            notes.append("port %d belongs to another application - skipped" % p)

    if port is None:
        return {"ok": False,
                "error": "No usable port in %d..%d.\n%s\n\n"
                         "Set RELAYVSR_WEB_PORT to a free port and restart ComfyUI."
                         % (PORT, PORT + PORT_SCAN - 1, "\n".join(notes))}

    # 3. start it and actually wait for the HTTP endpoint
    exe = str(_console_exe(Path(sys.executable)))
    try:
        proc = _spawn(exe, WEB_SCRIPT, WEB_LOG)
    except Exception as exc:
        return {"ok": False, "error": "Cannot start the web launcher: %s" % exc}

    deadline = time.time() + 25.0
    while time.time() < deadline:
        p, info = _find_web(want)
        if p is None and _web_alive(port):
            p, info = port, {}
        if p is not None:
            _WEB_PROC = proc
            _WEB_PORT = p
            return {"ok": True, "already": False, "url": _url(p), "port": p,
                    "build": (info or {}).get("build", want), "pid": proc.pid,
                    "note": "; ".join(notes)}
        if proc.poll() is not None:
            return {"ok": False,
                    "error": "Web launcher exited with code %s:\n%s\n\nLog: %s"
                             % (proc.returncode, _tail(WEB_LOG), WEB_LOG)}
        time.sleep(0.4)

    return {"ok": False,
            "error": "Web launcher did not answer within 25 s.\n%s\n\nLog: %s"
                     % (_tail(WEB_LOG), WEB_LOG)}


def _stop_web():
    global _WEB_PROC
    stopped = []
    if _alive(_WEB_PROC) and _kill_pid(_WEB_PROC.pid):
        stopped.append(_WEB_PROC.pid)
    _WEB_PROC = None
    for p in range(PORT, PORT + PORT_SCAN):
        if not _port_busy(p):
            continue
        info = _web_info(p)
        if info and info.get("pid") and _kill_pid(info["pid"]):
            stopped.append(info["pid"])
    return {"ok": True, "stopped": stopped}


# ------------------------------------------------------------------ GUI launcher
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

        deadline = time.time() + 5.0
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
                       "or install the same Python version ComfyUI uses.\n"
                       "The web launcher works without tkinter.\n"
                       "Full log: %s" % GUI_LOG}


def _stop_gui():
    global _GUI_PROC
    if not _alive(_GUI_PROC):
        _GUI_PROC = None
        return {"ok": True, "running": False}
    pid = _GUI_PROC.pid
    if not _kill_pid(pid):
        return {"ok": False, "error": "Could not terminate pid %s" % pid}
    _GUI_PROC = None
    return {"ok": True, "running": False}


def _status():
    want = _web_build()
    p, info = _find_web(want)
    if p is None:
        p, info = _find_web(None)
    return {"gui": _alive(_GUI_PROC), "web": p is not None,
            "url": _url(p if p is not None else _WEB_PORT),
            "port": p, "web_build": (info or {}).get("build"),
            "expected_build": want,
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

    @_routes.get("/relayvsr/stop_web")
    async def relayvsr_stop_web(request):
        return web.json_response(await asyncio.to_thread(_stop_web))

    print("[RelayVSR] routes registered, web build %s, tools = %s"
          % (_web_build(), TOOLS))
except Exception as _exc:
    print("[RelayVSR] WARNING: routes not registered: %r" % (_exc,))


__all__ = ["NODE_CLASS_MAPPINGS", "NODE_DISPLAY_NAME_MAPPINGS", "WEB_DIRECTORY"]