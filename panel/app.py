"""Lumine2 local panel: start and stop the Windows-native inference server and the game
client from one page. Standard library only; run with the server's Python (pythonw.exe
keeps the console hidden). http://127.0.0.1:8765
"""
import ctypes
import json
import mimetypes
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

import psutil

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "launcher"))
from common import VERSION, child_env, runtime_ready
from checks import configured_port
from model_setup import ModelSetup
# Two layouts share this code: the development checkout (venvs and .install-cache beside
# the sources) and the one-click package (LUMINE_HOME: runtime\python, data\, models\).
HOME = Path(os.environ.get("LUMINE_HOME") or ROOT)
SERVER_DIR, CLIENT_DIR, WEB_DIR = ROOT / "server", ROOT / "client", Path(__file__).resolve().parent / "web"
RUNTIME_PY = HOME / "runtime" / "python" / "python.exe"
DATA = Path(os.environ.get("LUMINE_DATA") or (HOME / "data" if RUNTIME_PY.exists() else SERVER_DIR / ".install-cache"))
SERVER_PY = Path(os.environ.get("LUMINE_PYTHON") or (RUNTIME_PY if RUNTIME_PY.exists()
                                                     else SERVER_DIR / ".venv" / "Scripts" / "python.exe"))
CLIENT_PY = RUNTIME_PY if RUNTIME_PY.exists() else CLIENT_DIR / ".venv" / "Scripts" / "python.exe"
RUNTIME = DATA / "logs"                        # this panel's logs and settings
SETTINGS = RUNTIME / "settings.json"
SERVER_OUT = RUNTIME / "server.out.log"
CLIENT_OUT = RUNTIME / "client.out.log"
PANEL_HOST = "127.0.0.1"
PANEL_PORT = configured_port("LUMINE_PANEL_PORT", 8765)
SERVER_PORT = configured_port("LUMINE_SERVER_PORT", 8000)
SERVER_URL = f"http://{PANEL_HOST}:{SERVER_PORT}"
CREATE_NEW_PROCESS_GROUP, CREATE_NO_WINDOW = 0x00000200, 0x08000000
DEFAULT_GAME = "genshin_impact_cn"
DEFAULT_SETTINGS = {"margin_gb": 1.5, "max_len": 32768, "start_delay": 5, "autostart_server": True}
PANEL_PROTOCOL = "lumine2-windows-panel/1"
PANEL_AUTHORITY = f"{PANEL_HOST}:{PANEL_PORT}"
PANEL_ORIGIN = f"http://{PANEL_AUTHORITY}"


def _tail(path, lines=120, max_chars=12000):
    try:
        with path.open("rb") as log:
            log.seek(max(0, log.seek(0, os.SEEK_END) - max_chars))
            data = log.read()
    except OSError:
        return ""
    text = data.decode("utf-8", "replace").replace("\r\n", "\n")
    return "\n".join(text.split("\n")[-lines:])


def _game_options():
    cfg = json.loads((CLIENT_DIR / "config.json").read_text(encoding="utf-8"))
    names = sorted(p.stem for p in (CLIENT_DIR / "prompts" / "games").glob("*.txt"))
    return [{"id": n, "instruction": cfg.get("games", {}).get(n, {}).get("instruction", cfg["default_instruction"]),
             "process": cfg.get("games", {}).get(n, {}).get("process_name")} for n in names]


def _run_hidden(cmd, timeout):
    """Console tools (tasklist, nvidia-smi, netstat) must not flash a window: pythonw has no console."""
    return subprocess.run(cmd, capture_output=True, timeout=timeout,
                          creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP)


def _running_images():
    return {(proc.info["name"] or "").casefold() for proc in psutil.process_iter(["name"])}


def _model_port_busy():
    try:
        with socket.create_connection((PANEL_HOST, SERVER_PORT), timeout=0.2):
            return True
    except OSError:
        return False


def _kill_pid_tree(pid: int) -> None:
    _run_hidden(["taskkill", "/PID", str(pid), "/T", "/F"], 20)


def _gpu_memory():
    try:
        out = _run_hidden(["nvidia-smi", "--query-gpu=memory.used,memory.total", "--format=csv,noheader,nounits"], 5)
        first = out.stdout.decode("ascii", "replace").strip().splitlines()[0]
        used, total = (int(x.strip()) for x in first.split(","))
        return used, total
    except (ValueError, IndexError, OSError, subprocess.TimeoutExpired):
        return None


def _bounded_value(value, name, minimum, maximum):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not minimum <= value <= maximum:
        raise ValueError(f"{name}应为 {minimum:g} 到 {maximum:g} 之间的数字")
    return value


class Panel:
    def __init__(self):
        self.lock = threading.RLock()
        self.server_proc = None
        self.server_started = 0.0
        self.server_stopped = False
        self.server_error = None
        self.client_proc = None
        self.client_started = 0.0
        self.client_game = DEFAULT_GAME
        self.stop_handle = None
        self.client_delay = 0
        self.kernel32 = ctypes.windll.kernel32
        self.kernel32.CreateEventW.restype = ctypes.c_void_p
        self.kernel32.CreateEventW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_wchar_p]
        RUNTIME.mkdir(parents=True, exist_ok=True)
        self.settings = dict(DEFAULT_SETTINGS)
        if SETTINGS.exists():
            try:
                self.settings.update(json.loads(SETTINGS.read_text(encoding="utf-8")))
            except (OSError, ValueError, TypeError):
                pass

    def save_settings(self, **changes):
        with self.lock:
            settings = dict(self.settings, **changes)
            pending = SETTINGS.with_suffix(".json.pending")
            pending.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
            pending.replace(SETTINGS)
            self.settings = settings

    # ── model server ──────────────────────────────────────────────────────────
    def health(self):
        try:
            with urllib.request.urlopen(SERVER_URL + "/health", timeout=3) as response:
                return json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, ValueError):
            return None

    def start_server(self, margin_gb=None, max_len=None, *, restart=False):
        with self.lock:
            if not runtime_ready():
                raise ValueError("运行环境尚未就绪。请先在「环境与模型」中准备运行环境。")
            margin = self.settings["margin_gb"] if margin_gb is None else margin_gb
            margin = _bounded_value(margin, "显存安全余量", 0.25, 8)
            context = self.settings["max_len"] if max_len is None else max_len
            if context not in (16384, 32768, 49152):
                raise ValueError("请选择有效的上下文长度")
            if self.server_proc is not None and self.server_proc.poll() is None:
                if not restart:
                    raise ValueError("模型服务已在运行")
                self.stop_server()
            try:
                if _model_port_busy():
                    raise ValueError(f"端口 {SERVER_PORT} 已被其他进程占用。关闭占用程序后重试。")
                configured_model = os.environ.get("MODEL_PATH")
                if not configured_model and RUNTIME_PY.exists():
                    try:
                        configured_model = json.loads((DATA / "launcher-settings.json").read_text(encoding="utf-8")).get("model_dir")
                    except (OSError, ValueError, AttributeError):
                        pass
                models = HOME / "models" if RUNTIME_PY.exists() else DATA / "models"
                model_path = Path(configured_model or models / "Lumine2")
                if not (model_path / "config.json").is_file():
                    raise ValueError("找不到模型文件。请回到启动器下载或导入模型。")
                scratch = DATA / "tmp"
                scratch.mkdir(parents=True, exist_ok=True)
                bundled_cache = HOME / "runtime" / "triton-cache"
                triton_cache = DATA / "triton"
                if bundled_cache.is_dir() and not triton_cache.exists():
                    shutil.copytree(bundled_cache, triton_cache, dirs_exist_ok=True)
                env = child_env({
                    "SASH_FREE_MARGIN_GB": f"{margin:g}", "MAX_LEN": str(int(context)),
                    "MODEL_PATH": str(model_path), "PYTHONPATH": str(SERVER_DIR),
                    "TRITON_CACHE_DIR": str(triton_cache), "TORCH_EXTENSIONS_DIR": str(DATA / "torch-extensions"),
                    "HF_HOME": str(DATA / "huggingface"), "TEMP": str(scratch), "TMP": str(scratch),
                })
                self.save_settings(margin_gb=margin, max_len=int(context))
                with SERVER_OUT.open("wb") as log:
                    self.server_proc = subprocess.Popen(
                        [str(SERVER_PY), "-m", "sash.server", "--host", PANEL_HOST, "--port", str(SERVER_PORT),
                         "--idle-reset-secs", "3600", "--no-access-log", "--log-file", str(RUNTIME / "server.jsonl")],
                        cwd=SERVER_DIR, env=env, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                        creationflags=CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW)
            except (ValueError, OSError) as exc:
                self.server_error = str(exc)
                raise
            self.server_started = time.time()
            self.server_stopped = False
            self.server_error = None

    def _kill_tree(self, proc):
        if proc is None or proc.poll() is not None:
            return
        _kill_pid_tree(proc.pid)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired as exc:
            raise OSError(f"进程 {proc.pid} 未能退出，请重试停止。") from exc

    def stop_server(self):
        with self.lock:
            self.stop_client()
            self._kill_tree(self.server_proc)
            self.server_stopped = True
            self.server_error = None

    # ── game client ───────────────────────────────────────────────────────────
    def start_client(self, game=None, instruction=None, start_delay=None):
        with self.lock:
            option = next((g for g in _game_options() if g["id"] == (game or DEFAULT_GAME)), None)
            if option is None or not option["process"]:
                raise ValueError("请选择已有可执行文件配置的游戏")
            if self.server_proc is None or self.server_proc.poll() is not None or self.health() is None:
                raise ValueError("模型服务尚未就绪")
            if option["process"].casefold() not in _running_images():
                raise ValueError(f"未检测到 {option['process']}，请先启动所选游戏")
            if self.client_proc is not None and self.client_proc.poll() is None:
                raise ValueError("客户端已在运行")
            delay = _bounded_value(self.settings["start_delay"] if start_delay is None else start_delay,
                                   "启动倒计时", 0, 60)
            if not isinstance(instruction, (str, type(None))) or len(instruction or "") > 8000:
                raise ValueError("任务指令最多 8000 字符")
            instruction = (instruction or "").strip() or option["instruction"]
            self.save_settings(start_delay=delay, last_instruction=instruction, last_game=option["id"])
            self._release_stop_event()
            run_id = uuid4().hex[:10]
            event_name = f"Local\\Lumine2PanelStop-{run_id}"
            handle = self.kernel32.CreateEventW(None, 1, 0, event_name)
            if not handle:
                raise OSError("无法创建停止事件")
            run_log = DATA / "execution_data" / f"panel_{time.strftime('%Y%m%d_%H%M%S')}_{run_id}.jsonl"
            scratch = DATA / "tmp"
            env = child_env({"LUMINE_STOP_EVENT": event_name, "TEMP": str(scratch), "TMP": str(scratch),
                             "PYTHONPATH": str(CLIENT_DIR), "MODEL_API_URL": SERVER_URL + "/v1/chat/completions"})
            try:
                with CLIENT_OUT.open("wb") as log:
                    self.client_proc = subprocess.Popen(
                        [str(CLIENT_PY), "run.py", "--game", option["id"], "--process-name", option["process"],
                         "--instruction", instruction, "--start-delay", str(delay), "--max-steps", "0",
                         "--execution-data-path", str(run_log)],
                        cwd=CLIENT_DIR, env=env, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                        creationflags=CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW)
            except OSError:
                self.kernel32.CloseHandle(ctypes.c_void_p(handle))
                raise
            self.client_started, self.client_game, self.client_delay = time.time(), option["id"], delay
            self.stop_handle = handle

    def stop_client(self):
        with self.lock:
            proc, handle = self.client_proc, self.stop_handle
            if proc is not None and proc.poll() is None:
                if not handle or not self.kernel32.SetEvent(ctypes.c_void_p(handle)):
                    raise OSError("未能发送停止信号，请按 Ctrl+F12。")
                try:
                    proc.wait(timeout=12)
                except subprocess.TimeoutExpired as exc:
                    raise OSError("客户端正在等待退出，请按 Ctrl+F12，或稍后重试。") from exc
            self._release_stop_event()

    def _release_stop_event(self):
        with self.lock:
            handle, self.stop_handle = self.stop_handle, None
        if handle:
            self.kernel32.CloseHandle(ctypes.c_void_p(handle))

    # ── snapshot for the page ──────────────────────────────────────────────────
    def snapshot(self):
        with self.lock:
            server_proc, client_proc = self.server_proc, self.client_proc
            server_started, client_started = self.server_started, self.client_started
            settings, game = dict(self.settings), self.client_game
            server_error, server_stopped = self.server_error, self.server_stopped
            server_exit = server_proc.poll() if server_proc is not None else None
            client_exit = client_proc.poll() if client_proc is not None else None
            client_delay = self.client_delay
            if client_exit is not None:
                self._release_stop_event()
        health = self.health() if server_proc is not None and server_exit is None else None
        if server_error:
            state, detail = "error", server_error
        elif health is not None:
            state, detail = "ready", "就绪"
        elif server_proc is not None and server_exit is None:
            state, detail = "loading", "加载中"
        elif server_proc is not None and server_exit is not None and not server_stopped:
            state, detail = "error", f"异常退出（代码 {server_exit}）"
        else:
            state, detail = "stopped", "未启动"
        client_log = _tail(CLIENT_OUT)
        if client_proc is not None and client_exit is None:
            client_state = "countdown" if time.time() < client_started + client_delay else "running"
            if client_state == "running":
                focus_line = next((line for line in reversed(client_log.splitlines())
                                   if line.startswith(("Game input paused.", "Game focus restored."))), "")
                if focus_line.startswith("Game input paused."):
                    client_state = "waiting_focus"
        elif client_proc is not None and client_exit == 0:
            client_state = "stopped"
        elif client_proc is not None:
            client_state = "error"
        else:
            client_state = "idle"
        mem = _gpu_memory()
        games = _game_options()
        images = _running_images()
        for option in games:
            option["running"] = bool(option["process"] and option["process"].casefold() in images)
        return {
            "version": VERSION,
            "server": {"state": state, "detail": detail,
                       "pid": server_proc.pid if server_proc is not None and server_exit is None else None,
                       "started": server_started, "health": health, "log": _tail(SERVER_OUT)},
            "client": {"state": client_state, "pid": client_proc.pid if client_proc is not None else None,
                       "started": client_started, "countdown_until": client_started + client_delay,
                       "game": game, "log": client_log,
                       "exit_code": client_exit},
            "gpu": {"used_mb": mem[0], "total_mb": mem[1]} if mem else None,
            "settings": settings,
            "games": games,
            "default_game": DEFAULT_GAME,
            "now": time.time(),
        }


PANEL = Panel()
SETUP = ModelSetup()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body, content_type="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 <= length <= 65536:
            raise ValueError("请求内容过长")
        body = json.loads(self.rfile.read(length) or b"{}")
        if not isinstance(body, dict):
            raise ValueError("请求格式不正确")
        return body

    def do_GET(self):
        if self.headers.get("Host") != PANEL_AUTHORITY:
            return self._send(403, {"error": "请使用本机控制面板地址"})
        if self.path in ("/", "/index.html"):
            return self._send(200, (WEB_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
        if self.path.startswith("/assets/"):
            name = self.path.removeprefix("/assets/")
            if name and name.isascii() and all(ch.isalnum() or ch in "-_." for ch in name):
                path = WEB_DIR / "assets" / name
                if path.is_file():
                    return self._send(200, path.read_bytes(), mimetypes.guess_type(name)[0] or "application/octet-stream")
        if self.path == "/api/identity":
            return self._send(200, {"protocol": PANEL_PROTOCOL, "package": str(ROOT), "version": VERSION})
        if self.path == "/api/state":
            return self._send(200, PANEL.snapshot())
        if self.path == "/api/setup":
            return self._send(200, SETUP.snapshot())
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if (self.headers.get("Host") != PANEL_AUTHORITY
                or self.headers.get("Origin", PANEL_ORIGIN) != PANEL_ORIGIN
                or self.headers.get("X-Lumine2-Panel") != PANEL_PROTOCOL
                or self.headers.get_content_type() != "application/json"):
            return self._send(403, {"ok": False, "error": "请从本机控制面板执行此操作"})
        try:
            body = self._body()
            if self.path in ("/api/server/start", "/api/server/restart"):
                PANEL.start_server(body.get("margin_gb"), body.get("max_len"),
                                   restart=self.path.endswith("/restart"))
            elif self.path == "/api/server/stop":
                PANEL.stop_server()
            elif self.path == "/api/client/start":
                PANEL.start_client(body.get("game"), body.get("instruction"), body.get("start_delay"))
            elif self.path == "/api/client/stop":
                PANEL.stop_client()
            elif self.path == "/api/panel/shutdown":
                SETUP.close()
                PANEL.stop_server()
                self._send(200, {"ok": True})
                self.server.shutdown()
                return
            elif self.path == "/api/setup/check":
                SETUP.start("checking")
            elif self.path == "/api/setup/download":
                SETUP.start("downloading")
            elif self.path == "/api/setup/runtime":
                SETUP.start("preparing_runtime")
            elif self.path == "/api/setup/pause":
                SETUP.pause()
            elif self.path == "/api/setup/verify":
                SETUP.start("verifying")
            elif self.path == "/api/setup/import":
                path = body.get("path")
                if not isinstance(path, str) or not Path(path).is_absolute() or len(path) > 2048:
                    raise ValueError("请提供完整的本地模型目录路径")
                SETUP.start("importing", path)
            elif self.path == "/api/setup/browse":
                return self._send(200, {"ok": True, "path": SETUP.browse()})
            elif self.path == "/api/setup/logs":
                SETUP.open_logs()
            else:
                return self._send(404, {"error": "not found"})
            self._send(200, {"ok": True})
        except (ValueError, OSError) as exc:
            self._send(400, {"ok": False, "error": str(exc)})


class LocalPanelServer(ThreadingHTTPServer):
    allow_reuse_address = False

    def server_bind(self):
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def _autostart():
    try:
        PANEL.start_server()
    except (ValueError, OSError) as exc:
        print(f"[panel] {exc}", flush=True)


def main():
    with (RUNTIME / "panel.log").open("a", encoding="utf-8", buffering=1) as log:
        sys.stdout = sys.stderr = log
        try:
            with LocalPanelServer((PANEL_HOST, PANEL_PORT), Handler) as httpd:
                print(f"[panel] serving {PANEL_ORIGIN}", flush=True)
                SETUP.start("checking")
                if PANEL.settings.get("autostart_server", True) and "--manual-start" not in sys.argv:
                    _autostart()
                try:
                    httpd.serve_forever()
                except KeyboardInterrupt:
                    pass
                finally:
                    try:
                        SETUP.close()
                    finally:
                        PANEL.stop_server()
        except OSError as exc:
            print(f"[panel] {exc}", flush=True)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
