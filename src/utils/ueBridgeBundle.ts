export function buildInitUnrealPy(): string {
  return `"""Тонкий автостартёр моста UE AI Agent для Unreal Engine 5.8 (Content/Python/init_unreal.py)."""
try:
    import ue_editor_bridge
    ue_editor_bridge.start_bridge()
except Exception as exc:
    try:
        import unreal
        unreal.log_warning(f"[UE AI Agent] Не удалось запустить ue_editor_bridge: {exc}")
    except Exception:
        pass
`;
}

export function buildUeEditorBridgePy(): string {
  return `"""Локальный мост Unreal Engine 5.8 для UE AI Agent (Content/Python/ue_editor_bridge.py).

Принимает авторизованные команды строго по 127.0.0.1 (Bearer UE_BRIDGE_TOKEN),
ставит их в потокобезопасную очередь и выполняет в главном потоке редактора
через unreal.register_slate_post_tick_callback() с защитой от повторного входа
и обёрткой операций в unreal.ScopedEditorTransaction.
"""
from __future__ import annotations

import contextlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import queue
import stat
import sys
import threading
import time
import traceback
import unicodedata

BRIDGE_PROTOCOL_VERSION = 1
META_DIR = "_AIAgent"
BRIDGE_STATE_FILE = "bridge_state.json"
BRIDGE_CONFIG_FILE = "bridge_config.json"
DEFAULT_TASK_TIMEOUT = 180.0
MAX_BODY_BYTES = 1024 * 1024

_TASK_QUEUE: queue.SimpleQueue = queue.SimpleQueue()
_TICK_STATE: dict = {"in_step": False, "stopped": False, "handle": None}
_SERVER_STATE: dict = {"server": None, "thread": None, "port": None, "project_root": None}
_INIT_LOCK = threading.Lock()


def _detect_project_root() -> Path:
    env_root = os.environ.get("UE_BRIDGE_PROJECT_ROOT", "").strip()
    if env_root:
        return Path(env_root).expanduser().resolve()
    try:
        import unreal
        proj_dir = unreal.Paths.project_dir()
        if proj_dir:
            return Path(proj_dir).expanduser().resolve()
    except Exception:
        pass
    here = Path(__file__).resolve()
    # Standard location: <Project>/Content/Python/ue_editor_bridge.py
    if here.parent.name.lower() == "python" and here.parent.parent.name.lower() == "content":
        return here.parent.parent.parent.resolve()
    return here.parent.resolve()


def _is_reparse_or_link(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def validate_bridge_script_path(project_root: Path, raw_path: str) -> Path:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("Не указан путь к скрипту.")
    if raw_path != unicodedata.normalize("NFC", raw_path):
        raise ValueError("Некорректная кодировка пути к скрипту.")
    clean = raw_path.replace("\\\\", "/").strip()
    if clean.startswith("/") or (len(clean) >= 2 and clean[1] == ":"):
        raise ValueError("Абсолютные пути запрещены для моста.")
    parts = clean.split("/")
    for part in parts:
        if not part or part in (".", "..") or part.lower() == ".git" or part.endswith((".", " ")):
            raise ValueError(f"Небезопасный сегмент пути: {raw_path}")
    if len(parts) < 2 or parts[0] != "Scripts" or Path(parts[-1]).suffix.lower() != ".py":
        raise ValueError("Мост разрешает запуск только .py файлов внутри папки Scripts/.")

    root_resolved = project_root.resolve()
    cur = root_resolved
    for part in parts:
        cur = cur / part
        if _is_reparse_or_link(cur):
            raise ValueError(f"Симлинк или junction заблокирован: {cur}")
    resolved = cur.resolve()
    if not resolved.is_relative_to(root_resolved):
        raise ValueError("Выход за пределы корня активного проекта запрещён.")
    if not resolved.is_file():
        raise FileNotFoundError(f"Скрипт не найден: {clean}")
    return resolved


def _read_bridge_config(project_root: Path) -> dict:
    cfg_path = project_root / META_DIR / BRIDGE_CONFIG_FILE
    if not cfg_path.is_file():
        return {}
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _read_token_from_env_file(env_path: Path) -> str:
    if not env_path.is_file():
        return ""
    try:
        for line in env_path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == "UE_BRIDGE_TOKEN":
                return v.strip().strip('"').strip("'")
    except Exception:
        return ""
    return ""


def load_bridge_token(project_root: Path) -> str:
    env_val = os.environ.get("UE_BRIDGE_TOKEN", "").strip()
    if env_val:
        return env_val
    cfg = _read_bridge_config(project_root)
    agent_env = str(cfg.get("agent_env") or "").strip()
    if agent_env:
        tok = _read_token_from_env_file(Path(agent_env).expanduser())
        if tok:
            return tok
    return ""


def is_execute_python_enabled(project_root: Path) -> bool:
    env_flag = os.environ.get("UE_BRIDGE_ALLOW_EXEC_PYTHON", "").strip().lower()
    if env_flag in ("1", "true", "yes", "on"):
        return True
    if env_flag in ("0", "false", "no", "off"):
        return False
    cfg = _read_bridge_config(project_root)
    return bool(cfg.get("ue_execute_python", False))


def _exec_task_in_editor_thread(project_root: Path, task: dict) -> dict:
    started = time.time()
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    title = str(task.get("title") or "UE AI Agent Script")
    kind = task.get("kind")

    def run_inner():
        if kind == "run-script":
            script_file = validate_bridge_script_path(project_root, str(task.get("script_path") or ""))
            code = script_file.read_text(encoding="utf-8-sig")
            exec_globals = {
                "__name__": "__main__",
                "__file__": str(script_file),
            }
            script_dir = str(script_file.parent)
            scripts_root = str((project_root / "Scripts").resolve())
            added_paths: list[str] = []
            for candidate_dir in (script_dir, scripts_root):
                if candidate_dir not in sys.path:
                    sys.path.insert(0, candidate_dir)
                    added_paths.append(candidate_dir)
            try:
                exec(compile(code, str(script_file), "exec"), exec_globals)
            finally:
                for p in added_paths:
                    with contextlib.suppress(ValueError):
                        sys.path.remove(p)
        elif kind == "execute-python":
            if not is_execute_python_enabled(project_root):
                raise PermissionError("Произвольный ue_execute_python отключён по умолчанию.")
            raw_code = str(task.get("code") or "")
            if not raw_code.strip():
                raise ValueError("Передан пустой Python-код.")
            exec_globals = {"__name__": "__main__"}
            exec(compile(raw_code, "<ue_execute_python>", "exec"), exec_globals)
        else:
            raise ValueError(f"Неизвестный тип задачи моста: {kind}")

    try:
        try:
            import unreal
            tx_cls = getattr(unreal, "ScopedEditorTransaction", None)
        except Exception:
            tx_cls = None

        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            if tx_cls is not None:
                with tx_cls(title):
                    run_inner()
            else:
                run_inner()

        return {
            "ok": True,
            "duration_ms": int((time.time() - started) * 1000),
            "stdout": out_buf.getvalue()[-24000:],
            "stderr": err_buf.getvalue()[-12000:],
            "error": None,
        }
    except Exception:
        return {
            "ok": False,
            "duration_ms": int((time.time() - started) * 1000),
            "stdout": out_buf.getvalue()[-24000:],
            "stderr": err_buf.getvalue()[-12000:],
            "error": traceback.format_exc()[-12000:],
        }


def on_slate_post_tick(_delta_time: float = 0.0) -> None:
    if _TICK_STATE.get("stopped") or _TICK_STATE.get("in_step"):
        return
    try:
        task = _TASK_QUEUE.get_nowait()
    except queue.Empty:
        return

    _TICK_STATE["in_step"] = True
    try:
        proj_root = _SERVER_STATE.get("project_root") or _detect_project_root()
        task["result"] = _exec_task_in_editor_thread(proj_root, task)
    except Exception:
        task["result"] = {
            "ok": False,
            "duration_ms": 0,
            "stdout": "",
            "stderr": "",
            "error": traceback.format_exc()[-12000:],
        }
    finally:
        _TICK_STATE["in_step"] = False
        done_ev = task.get("done_event")
        if done_ev is not None:
            done_ev.set()


def _make_handler(project_root: Path):
    class BridgeHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, _fmt: str, *_args) -> None:
            return

        def _send_json(self, code: int, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _check_auth(self) -> bool:
            expected = load_bridge_token(project_root)
            if not expected:
                self._send_json(503, {"ok": False, "error": "UE_BRIDGE_TOKEN не настроен."})
                return False
            auth_hdr = self.headers.get("Authorization", "")
            prefix = "Bearer "
            if not auth_hdr.startswith(prefix):
                self._send_json(401, {"ok": False, "error": "Требуется заголовок Authorization: Bearer <token>."})
                return False
            token = auth_hdr[len(prefix):].strip()
            if not hmac.compare_digest(token, expected):
                self._send_json(403, {"ok": False, "error": "Неверный токен UE_BRIDGE_TOKEN."})
                return False
            return True

        def _read_json_body(self) -> dict:
            raw_len = self.headers.get("Content-Length", "0").strip()
            try:
                length = int(raw_len)
            except ValueError as exc:
                raise ValueError("Некорректный Content-Length.") from exc
            if length < 0 or length > MAX_BODY_BYTES:
                raise ValueError("Слишком большой размер запроса.")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("Ожидался JSON-объект.")
            return data

        def do_GET(self) -> None:
            if not self._check_auth():
                return
            if self.path == "/health":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "protocol": BRIDGE_PROTOCOL_VERSION,
                        "pid": os.getpid(),
                        "project_root": str(project_root),
                        "busy": bool(_TICK_STATE.get("in_step")),
                        "ue_execute_python": is_execute_python_enabled(project_root),
                    },
                )
                return
            self._send_json(404, {"ok": False, "error": "Маршрут не найден."})

        def do_POST(self) -> None:
            if not self._check_auth():
                return
            try:
                body = self._read_json_body()
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
                return

            timeout = float(body.get("timeout") or DEFAULT_TASK_TIMEOUT)
            timeout = max(5.0, min(timeout, 900.0))

            if self.path == "/run-script":
                raw_script = str(body.get("script_path") or "").strip()
                try:
                    validate_bridge_script_path(project_root, raw_script)
                except Exception as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                    return
                task = {
                    "kind": "run-script",
                    "script_path": raw_script,
                    "title": f"UE AI Agent: {raw_script}",
                    "done_event": threading.Event(),
                    "result": None,
                }
            elif self.path == "/execute-python":
                if not is_execute_python_enabled(project_root):
                    self._send_json(
                        403,
                        {
                            "ok": False,
                            "error": "Произвольное выполнение Python (ue_execute_python) выключено по умолчанию.",
                        },
                    )
                    return
                task = {
                    "kind": "execute-python",
                    "code": str(body.get("code") or ""),
                    "title": str(body.get("title") or "UE AI Agent: Execute Python"),
                    "done_event": threading.Event(),
                    "result": None,
                }
            else:
                self._send_json(404, {"ok": False, "error": "Маршрут не найден."})
                return

            _TASK_QUEUE.put(task)
            if not task["done_event"].wait(timeout=timeout):
                self._send_json(504, {"ok": False, "error": f"Таймаут ожидания тика редактора UE 5.8 ({timeout:.0f} сек)."})
                return

            result = task.get("result") or {"ok": False, "error": "Пустой результат выполнения."}
            self._send_json(200 if result.get("ok") else 500, result)

    return BridgeHandler


def _write_bridge_state(project_root: Path, port: int) -> None:
    state_path = project_root / META_DIR / BRIDGE_STATE_FILE
    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "protocol": BRIDGE_PROTOCOL_VERSION,
        "host": "127.0.0.1",
        "port": port,
        "pid": os.getpid(),
        "project_root": str(project_root.resolve()),
        "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    state_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\\n", encoding="utf-8")


def start_bridge(
    project_root: Path | None = None,
    port: int = 0,
    register_tick: bool = True,
) -> dict | None:
    with _INIT_LOCK:
        if _SERVER_STATE.get("server") is not None:
            return {
                "port": _SERVER_STATE["port"],
                "project_root": str(_SERVER_STATE["project_root"]),
            }

        root = (project_root or _detect_project_root()).resolve()
        token = load_bridge_token(root)
        if not token:
            try:
                import unreal
                unreal.log_warning("[UE AI Agent] Мост не запущен: не задан UE_BRIDGE_TOKEN.")
            except Exception:
                pass
            return None

        _TICK_STATE["stopped"] = False
        _TICK_STATE["in_step"] = False

        if register_tick and _TICK_STATE.get("handle") is None:
            try:
                import unreal
                _TICK_STATE["handle"] = unreal.register_slate_post_tick_callback(on_slate_post_tick)
            except Exception as exc:
                raise RuntimeError(f"Не удалось зарегистрировать Slate post-tick callback: {exc}") from exc

        server = ThreadingHTTPServer(("127.0.0.1", int(port)), _make_handler(root))
        server.daemon_threads = True
        actual_port = int(server.server_address[1])
        thread = threading.Thread(target=server.serve_forever, daemon=True, name="UEAIAgentBridgeHTTP")
        thread.start()

        _SERVER_STATE["server"] = server
        _SERVER_STATE["thread"] = thread
        _SERVER_STATE["port"] = actual_port
        _SERVER_STATE["project_root"] = root
        _write_bridge_state(root, actual_port)

        try:
            import unreal
            unreal.log(f"[UE AI Agent] Мост запущен на 127.0.0.1:{actual_port} для {root.name}")
        except Exception:
            pass
        return {"port": actual_port, "project_root": str(root)}


def stop_bridge() -> None:
    with _INIT_LOCK:
        _TICK_STATE["stopped"] = True
        handle = _TICK_STATE.get("handle")
        if handle is not None:
            try:
                import unreal
                unreal.unregister_slate_post_tick_callback(handle)
            except Exception:
                pass
            _TICK_STATE["handle"] = None

        server = _SERVER_STATE.get("server")
        proj_root = _SERVER_STATE.get("project_root")
        if server is not None:
            with contextlib.suppress(Exception):
                server.shutdown()
            with contextlib.suppress(Exception):
                server.server_close()
        _SERVER_STATE["server"] = None
        _SERVER_STATE["thread"] = None
        _SERVER_STATE["port"] = None
        _SERVER_STATE["project_root"] = None

        if proj_root is not None:
            with contextlib.suppress(Exception):
                (Path(proj_root) / META_DIR / BRIDGE_STATE_FILE).unlink(missing_ok=True)
`;
}
