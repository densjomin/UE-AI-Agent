"""Самостоятельный десктоп-агент для проектов и Unreal Engine 5.8 через Gemini API (Python 3.10+)."""
import base64
import concurrent.futures
import contextlib
import contextvars
import copy
import difflib
import errno
import functools
import hashlib
import http.client
from html import unescape
from html.parser import HTMLParser
import io
import ipaddress
import json
import logging
import logging.handlers
import os
from pathlib import Path
import queue
import re
import secrets
import socket
import ssl
import stat
import subprocess
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from uuid import uuid4
import webbrowser
import xml.etree.ElementTree as ET
import zipfile
import zlib

def _resolve_app_version(raw: str) -> str:
    clean = str(raw or "").strip()
    if not clean or (clean.startswith("__") and clean.endswith("__")):
        return "dev"
    return clean


APP_VERSION = "__APP_VERSION__"
APP_VERSION = _resolve_app_version(APP_VERSION)
CONFIG_FILE = "settings.json"
ENV_FILE = ".env"
META_DIR = "_AIAgent"
BUILD_LOCK_NAME = "build.lock"
SNAPSHOT_NAME = "ДЛЯ_НОВОГО_ЧАТА.zip"
SUMMARY_REL_PATH = "Docs/Выжимка_чата.md"
BRIDGE_STATE_FILE = "bridge_state.json"
BRIDGE_CONFIG_FILE = "bridge_config.json"
UE_BRIDGE_PY_B64 = "__UE_BRIDGE_PY_B64__"
INIT_UNREAL_PY_B64 = "__INIT_UNREAL_PY_B64__"
SNAPSHOT_FILE_LIMIT = 2 * 1024 * 1024
SNAPSHOT_MAX_EXPANDED = 32 * 1024 * 1024
SNAPSHOT_MAX_FILES = 1000
MAX_ZIP_EXPANDED = 8 * 1024 * 1024
MAX_ZIP_ENTRIES = 120
MAX_OFFICE_XML_BYTES = 20 * 1024 * 1024
MAX_OFFICE_TOTAL_BYTES = 50 * 1024 * 1024
UNSAFE_OFFICE_XML_RE = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
UNSAFE_OFFICE_XML_TEXT_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
URL_READ_MAX_COUNT = 3
URL_READ_TIMEOUT = 12
URL_READ_MAX_BYTES = 1_500_000
URL_READ_MAX_CHARS = 24_000
URL_EXTRACT_RE = re.compile(r"https?://[^\s<>\x22\x27]+", re.I)

ALLOWED = {
    "Docs": {".txt", ".md"},
    "Source": {".cpp", ".c", ".h", ".hpp", ".inl", ".cs", ".py", ".js", ".ts"},
    "Config": {".ini", ".json", ".toml"},
    "Scripts": {".py"},
}

RESERVED_RE = re.compile(r"CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³]", re.I)
SENSITIVE_RE = re.compile(
    rb"BEGIN [A-Z ]*PRIVATE KEY|(?:password|secret|token|api[_-]?key)[\x22\x27]?\s*[:=]\s*[\x22\x27]?\S{8,}",
    re.I,
)
PRIVATE_KEY_TEXT_RE = re.compile(r"BEGIN [A-Z ]*PRIVATE KEY", re.I)
GEMINI_KEY_RE = re.compile(r"AIza[0-9A-Za-z_-]{8,}")
URL_KEY_PARAM_RE = re.compile(r"([?&](?:key|api_key)=)[^&\s\x22\x27]+", re.I)
HEADER_KEY_RE = re.compile(r"(x-goog-api-key\s*[:=]\s*[\x22\x27]?)[^\s\x22\x27,;]+", re.I)
BEARER_TOKEN_RE = re.compile(r"(Authorization\s*[:=]\s*Bearer\s+|Bearer\s+)[^\s\x22\x27,;]+", re.I)
MAX_CONTEXT_FILE = 512 * 1024

LOG_MAX_BYTES = 1024 * 1024
LOG_BACKUP_COUNT = 3
LOG_FORMAT = "%(asctime)s %(levelname)s [%(request_id)s] %(name)s: %(message)s"

logger = logging.getLogger("ue_ai_agent")
_REQUEST_ID_VAR: contextvars.ContextVar[str] = contextvars.ContextVar("ue_ai_agent_request_id", default="-")
_LOG_SETUP_LOCK = threading.Lock()
_ACTIVE_LOG_PATH: Path | None = None
_ACTIVE_MASKING_FILTER: "MaskingFilter | None" = None
_LOG_ONCE_LOCK = threading.Lock()
_LOG_ONCE_COUNTS: dict[str, int] = {}


def new_request_id() -> str:
    return uuid4().hex[:10]


def get_request_id() -> str:
    return _REQUEST_ID_VAR.get("-")


@contextlib.contextmanager
def request_context(req_id: str | None = None):
    token = _REQUEST_ID_VAR.set((req_id or "").strip() or new_request_id())
    try:
        yield _REQUEST_ID_VAR.get("-")
    finally:
        _REQUEST_ID_VAR.reset(token)


def mask_api_key(text: str, api_key: str | None = None) -> str:
    out = str(text or "")
    if not out:
        return out
    out = GEMINI_KEY_RE.sub("AIza***", out)
    out = URL_KEY_PARAM_RE.sub(r"\1***", out)
    out = HEADER_KEY_RE.sub(r"\1***", out)
    clean_key = (api_key or "").strip()
    if len(clean_key) >= 8 and clean_key in out:
        replacement = "AIza***" if clean_key.startswith("AIza") else "***"
        out = out.replace(clean_key, replacement)
    return out


def _compute_home_candidates(home_dir: Path | str | None = None) -> tuple[str, ...]:
    home_candidates: set[str] = set()
    home_obj: Path | None = None
    if home_dir is not None:
        home_raw = str(home_dir).strip()
        if len(home_raw) > 1 and home_raw not in ("/", "~"):
            home_candidates.add(home_raw)
            home_candidates.add(home_raw.replace("\\", "/"))
        with contextlib.suppress(OSError, RuntimeError):
            home_obj = Path(home_dir)
    else:
        with contextlib.suppress(OSError, RuntimeError):
            home_obj = Path.home()

    if home_obj is not None:
        raw_s = str(home_obj)
        if len(raw_s) > 1 and raw_s not in ("/", "~"):
            home_candidates.add(raw_s)
            home_candidates.add(raw_s.replace("\\", "/"))
        with contextlib.suppress(OSError, RuntimeError):
            res_s = str(home_obj.resolve())
            if len(res_s) > 1 and res_s not in ("/", "~"):
                home_candidates.add(res_s)
                home_candidates.add(res_s.replace("\\", "/"))
        with contextlib.suppress(OSError, RuntimeError):
            posix_s = home_obj.as_posix()
            if len(posix_s) > 1 and posix_s not in ("/", "~"):
                home_candidates.add(posix_s)

    return tuple(sorted(home_candidates, key=len, reverse=True))


def mask_secrets(
    text: str,
    extra_secrets: tuple[str, ...] | list[str] = (),
    home_dir: Path | str | None = None,
    home_candidates: tuple[str, ...] | list[str] | None = None,
) -> str:
    out = mask_api_key(text)
    if not out:
        return out
    out = BEARER_TOKEN_RE.sub(r"\1***", out)

    secret_vals: set[str] = set()
    for candidate in (
        *(extra_secrets or ()),
        os.environ.get("UE_BRIDGE_TOKEN", ""),
        os.environ.get("GEMINI_API_KEY", ""),
    ):
        clean = str(candidate or "").strip()
        if len(clean) >= 6:
            secret_vals.add(clean)
    for secret_val in sorted(secret_vals, key=len, reverse=True):
        if secret_val in out:
            repl = "AIza***" if secret_val.startswith("AIza") else "***"
            out = out.replace(secret_val, repl)

    resolved_homes = (
        tuple(home_candidates)
        if home_candidates is not None
        else _compute_home_candidates(home_dir)
    )
    for h_str in resolved_homes:
        if h_str and h_str in out:
            out = out.replace(h_str, "~")
    return out


def _safe_obj_text(obj, prefer_repr: bool = False) -> str:
    try:
        return repr(obj) if prefer_repr else str(obj)
    except Exception:
        try:
            return str(obj) if prefer_repr else repr(obj)
        except Exception as exc:
            return f"<{type(obj).__name__}: {type(exc).__name__}>"


def _safe_fallback_log_message(record: logging.LogRecord, mask_fn) -> str:
    msg_text = _safe_obj_text(getattr(record, "msg", ""), prefer_repr=False)
    args = getattr(record, "args", None)
    if args:
        args_text = _safe_obj_text(args, prefer_repr=True)
        raw = f"[ошибка форматирования лога] {msg_text} | args={args_text}"
    else:
        raw = f"[ошибка форматирования лога] {msg_text}"
    try:
        return str(mask_fn(raw))
    except Exception:
        return "[ошибка форматирования лога]"


class MaskingFilter(logging.Filter):
    """Фильтр логирования: добавляет request_id и маскирует секреты и домашний путь."""

    def __init__(
        self,
        extra_secrets: list[str] | tuple[str, ...] | None = None,
        bridge_token: str | None = None,
        home_dir: Path | str | None = None,
    ) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._secrets: list[str] = []
        if bridge_token:
            self._secrets.append(str(bridge_token).strip())
        if extra_secrets:
            for item in extra_secrets:
                s = str(item or "").strip()
                if s and s not in self._secrets:
                    self._secrets.append(s)
        self._home_candidates = _compute_home_candidates(home_dir)

    def add_secret(self, value: str) -> None:
        clean = str(value or "").strip()
        if len(clean) < 6:
            return
        with self._lock:
            if clean not in self._secrets:
                self._secrets.append(clean)

    def _snapshot_secrets(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._secrets)

    def mask_text(self, text: str) -> str:
        return mask_secrets(
            text,
            extra_secrets=self._snapshot_secrets(),
            home_candidates=self._home_candidates,
        )

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if not getattr(record, "request_id", None):
                record.request_id = get_request_id()
            try:
                formatted = record.getMessage()
                record.msg = self.mask_text(formatted)
                record.args = ()
            except Exception:
                record.msg = _safe_fallback_log_message(record, self.mask_text)
                record.args = ()
            if isinstance(record.exc_text, str):
                record.exc_text = self.mask_text(record.exc_text)
            if isinstance(record.stack_info, str):
                record.stack_info = self.mask_text(record.stack_info)
        except Exception:
            try:
                record.msg = _safe_fallback_log_message(record, self.mask_text)
                record.args = ()
            except Exception:
                record.msg = "[ошибка форматирования лога]"
                record.args = ()
        return True


class _MaskingFormatter(logging.Formatter):
    def __init__(self, fmt: str = LOG_FORMAT, datefmt: str | None = None, mask_fn=None) -> None:
        super().__init__(fmt=fmt, datefmt=datefmt)
        self._mask_fn = mask_fn

    def _apply_mask(self, text: str) -> str:
        try:
            return self._mask_fn(text) if self._mask_fn is not None else mask_secrets(text)
        except Exception:
            return mask_api_key(str(text or ""))

    def formatException(self, ei) -> str:
        try:
            return self._apply_mask(super().formatException(ei))
        except Exception as exc:
            return self._apply_mask(f"[ошибка форматирования лога] {type(exc).__name__}")

    def format(self, record: logging.LogRecord) -> str:
        try:
            if not getattr(record, "request_id", None):
                record.request_id = get_request_id()
            return self._apply_mask(super().format(record))
        except Exception:
            fallback = _safe_fallback_log_message(record, self._apply_mask)
            req_id = getattr(record, "request_id", None) or "-"
            lvl = getattr(record, "levelname", "ERROR")
            name = getattr(record, "name", "ue_ai_agent")
            return self._apply_mask(f"{lvl} [{req_id}] {name}: {fallback}")


class _SafeRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """RotatingFileHandler с защитой от блокировки файла ротации на Windows."""

    def doRollover(self) -> None:
        try:
            super().doRollover()
        except OSError:
            # На Windows другой процесс (или редактор) может держать лог открытым при ротации;
            # продолжаем писать в текущий файл без падения приложения.
            if self.stream is None and not getattr(self, "delay", False):
                with contextlib.suppress(OSError):
                    self.stream = self._open()


def resolve_log_path(base_dir: Path, settings: dict | None = None) -> Path:
    cfg = settings
    if cfg is None:
        with contextlib.suppress(OSError, ValueError):
            cfg = load_settings(Path(base_dir))
    if isinstance(cfg, dict):
        name = str(cfg.get("active_project") or "")
        raw_proj = str((cfg.get("projects") or {}).get(name) or "")
        if raw_proj:
            with contextlib.suppress(OSError, ValueError):
                # Если путь проекта недоступен на старте, используем каталог рядом с settings.json.
                proj_root = Path(os.path.expandvars(raw_proj)).expanduser().resolve()
                if proj_root.is_dir():
                    return proj_root / META_DIR / "Логи" / "agent.log"
    return Path(base_dir) / "agent.log"


def setup_logging(
    base_dir: Path | None = None,
    *,
    log_dir: Path | None = None,
    bridge_token: str | None = None,
    extra_secrets: list[str] | tuple[str, ...] | None = None,
    home_dir: Path | str | None = None,
) -> Path | None:
    global _ACTIVE_LOG_PATH, _ACTIVE_MASKING_FILTER
    raw_lvl = os.environ.get("UE_AI_AGENT_LOG_LEVEL", "INFO").strip().upper()
    level_map = {
        "DEBUG": logging.DEBUG,
        "INFO": logging.INFO,
        "WARNING": logging.WARNING,
        "ERROR": logging.ERROR,
    }
    log_level = level_map.get(raw_lvl, logging.INFO)

    collected_secrets: list[str] = []
    if bridge_token:
        collected_secrets.append(bridge_token)
    if extra_secrets:
        collected_secrets.extend(str(s) for s in extra_secrets if s)
    if base_dir is not None:
        with contextlib.suppress(OSError):
            env_bridge = _read_env_var(Path(base_dir), "UE_BRIDGE_TOKEN")
            if env_bridge:
                collected_secrets.append(env_bridge)
            env_gemini = _read_env_var(Path(base_dir), "GEMINI_API_KEY")
            if env_gemini:
                collected_secrets.append(env_gemini)

    mask_filter = MaskingFilter(
        extra_secrets=collected_secrets,
        bridge_token=bridge_token,
        home_dir=home_dir,
    )
    formatter = _MaskingFormatter(LOG_FORMAT, mask_fn=mask_filter.mask_text)

    candidates: list[Path] = []
    if log_dir is not None:
        candidates.append(Path(log_dir) / "agent.log")
    elif base_dir is not None:
        candidates.append(resolve_log_path(Path(base_dir)))
    temp_fallback = Path(tempfile.gettempdir()) / "ue_ai_agent" / "agent.log"
    if temp_fallback not in candidates:
        candidates.append(temp_fallback)

    with _LOG_SETUP_LOCK:
        for old_h in list(logger.handlers):
            logger.removeHandler(old_h)
            with contextlib.suppress(OSError, ValueError):
                old_h.close()

        logger.setLevel(log_level)
        logger.propagate = False
        _ACTIVE_MASKING_FILTER = mask_filter

        handler: logging.Handler | None = None
        chosen_path: Path | None = None
        for cand in candidates:
            with contextlib.suppress(OSError):
                # Если основной каталог недоступен для записи, переходим на %TEMP% или NullHandler.
                cand.parent.mkdir(parents=True, exist_ok=True)
                handler = _SafeRotatingFileHandler(
                    str(cand),
                    maxBytes=LOG_MAX_BYTES,
                    backupCount=LOG_BACKUP_COUNT,
                    encoding="utf-8",
                )
                chosen_path = cand
                break
        if handler is None:
            handler = logging.NullHandler()

        handler.setLevel(log_level)
        handler.addFilter(mask_filter)
        handler.setFormatter(formatter)
        logger.addHandler(handler)
        _ACTIVE_LOG_PATH = chosen_path
        return chosen_path


def log_once(key: str, msg: str, *args, level: int = logging.WARNING, repeat_every: int = 20, **kwargs) -> bool:
    clean_key = str(key or msg)
    with _LOG_ONCE_LOCK:
        count = _LOG_ONCE_COUNTS.get(clean_key, 0) + 1
        _LOG_ONCE_COUNTS[clean_key] = count
    if count == 1 or (repeat_every > 0 and count % repeat_every == 0):
        logger.log(level, msg, *args, **kwargs)
        return True
    if logger.isEnabledFor(logging.DEBUG):
        logger.debug(msg, *args, **kwargs)
    return False


def _format_usage_log_suffix(body: dict | None) -> str:
    if not isinstance(body, dict):
        return ""
    usage = body.get("usageMetadata")
    if not isinstance(usage, dict):
        return ""
    parts: list[str] = []
    if usage.get("promptTokenCount") is not None:
        parts.append(f"prompt={usage['promptTokenCount']}")
    if usage.get("candidatesTokenCount") is not None:
        parts.append(f"out={usage['candidatesTokenCount']}")
    if usage.get("thoughtsTokenCount") is not None:
        parts.append(f"thoughts={usage['thoughtsTokenCount']}")
    return (" " + " ".join(parts)) if parts else ""


def _bridge_headers(token: str, json_body: bool = False) -> dict[str, str]:
    headers: dict[str, str] = {"Authorization": f"Bearer {token}"}
    if json_body:
        headers["Content-Type"] = "application/json; charset=utf-8"
    req_id = get_request_id()
    if req_id and req_id != "-":
        headers["X-Request-Id"] = req_id
    return headers

SNAPSHOT_AGENTS_FALLBACK = """# Память и старт в новом чате (UE 5.8)

Если тебе отправили этот архив `ДЛЯ_НОВОГО_ЧАТА.zip`, сначала прочитай:
1. `AGENTS.md` (если есть) и `00_ПРОВЕРЬ_ПЕРЕД_ОТПРАВКОЙ.txt`;
2. `Docs/Выжимка_чата.md` (если есть) и правила/документацию в папке `Docs/`;
3. `*.uproject` и нужные файлы в `Source/`, `Config/`, `Scripts/`.

Если пользователь уже написал задачу — сразу приступай по актуальным файлам проекта.
Если отправлен только архив — кратко опиши текущее состояние проекта и спроси: «Какую задачу берём дальше?».
"""

ATTACHMENT_MAX_BYTES = 15 * 1024 * 1024
ATTACHMENT_TOTAL_BINARY = 20 * 1024 * 1024
ATTACHMENT_MAX_COUNT = 10
ATTACHMENT_MAX_TEXT_CHARS = 160000

BINARY_ATTACHMENT_MIMES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".pdf": "application/pdf",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".m4a": "audio/mp4",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
}

TEXT_ATTACHMENT_EXTS = {
    ".txt", ".md", ".log", ".csv", ".tsv", ".json", ".ini", ".toml",
    ".xml", ".yaml", ".yml", ".h", ".hpp", ".inl", ".cpp", ".c",
    ".cs", ".py", ".js", ".ts", ".uproject",
}

SECRET_ATTACHMENT_EXTS = {".pem", ".key", ".pfx", ".p12"}
SECRET_ATTACHMENT_NAMES = {".env", ".env.local", ".env.production", "id_rsa", "id_ed25519"}


def here_dir() -> Path:
    return Path(__file__).resolve().parent


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp_path = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.flush()
            tmp.close()
            os.replace(tmp_path, path)
        finally:
            tmp_path.unlink(missing_ok=True)


def write_json(path: Path, data: dict) -> None:
    atomic_write(path, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def is_reparse_or_link(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def check_relative_path(raw_name: str) -> Path:
    if not isinstance(raw_name, str) or raw_name != unicodedata.normalize("NFC", raw_name):
        raise ValueError(f"Некорректная строка пути: {raw_name!r}")
    clean = raw_name.replace("\\", "/").strip()
    if not clean or clean.startswith("/") or re.match(r"^[a-zA-Z]:", clean):
        raise ValueError(f"Абсолютный путь запрещён: {raw_name!r}")
    parts = clean.split("/")
    for part in parts:
        if (
            not part
            or part in (".", "..")
            or part.lower() == ".git"
            or part.endswith((".", " "))
            or len(part) > 120
            or any(ord(ch) < 32 or ch in '<>:"\\|?*' for ch in part)
            or RESERVED_RE.fullmatch(part.split(".")[0])
        ):
            raise ValueError(f"Недопустимый путь: {raw_name!r}")
    if len(parts) < 2 or parts[0] not in ALLOWED or Path(parts[-1]).suffix.lower() not in ALLOWED[parts[0]]:
        raise ValueError(f"Папка или расширение не разрешены: {raw_name!r}")
    return Path(*parts)


def safe_target(root: Path, rel: Path) -> Path:
    root_resolved = root.resolve()
    current = root_resolved
    for part in rel.parts:
        if part.lower() == ".git":
            raise ValueError("Доступ к .git заблокирован.")
        current = current / part
        if is_reparse_or_link(current):
            raise ValueError(f"Симлинк или junction заблокирован: {current}")
    if not current.resolve().is_relative_to(root_resolved):
        raise ValueError("Выход за пределы корня проекта запрещён.")
    return current


@contextlib.contextmanager
def exclusive_lock(lock_path: Path):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as fh:
        if fh.tell() == 0:
            fh.write(b"0")
            fh.flush()
        fh.seek(0)
        is_win = os.name == "nt"
        if is_win:
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            if is_win:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fh, fcntl.LOCK_UN)


def _read_env_var(base_dir: Path, var_name: str) -> str:
    env_val = os.environ.get(var_name, "").strip()
    if env_val:
        return env_val
    env_path = base_dir / ENV_FILE
    if env_path.is_file():
        for line in env_path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == var_name:
                cleaned = v.strip().strip('"').strip("'")
                if cleaned:
                    return cleaned
    return ""


def load_gemini_key(base_dir: Path) -> str:
    val = _read_env_var(base_dir, "GEMINI_API_KEY")
    if val:
        return val
    raise ValueError("Не найден GEMINI_API_KEY в переменных среды или в файле .env рядом с программой.")


def load_ue_bridge_token(base_dir: Path) -> str:
    return _read_env_var(base_dir, "UE_BRIDGE_TOKEN")


def ensure_ue_bridge_token(base_dir: Path) -> str:
    existing = load_ue_bridge_token(base_dir)
    if existing:
        return existing
    token = secrets.token_urlsafe(32)
    env_path = base_dir / ENV_FILE
    if env_path.is_file():
        lines = env_path.read_text(encoding="utf-8-sig").splitlines()
        replaced = False
        new_lines: list[str] = []
        for line in lines:
            stripped = line.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                k, _v = stripped.split("=", 1)
                if k.strip() == "UE_BRIDGE_TOKEN":
                    new_lines.append(f"UE_BRIDGE_TOKEN={token}")
                    replaced = True
                    continue
            new_lines.append(line)
        if not replaced:
            if new_lines and new_lines[-1].strip():
                new_lines.append("")
            new_lines.append(f"UE_BRIDGE_TOKEN={token}")
        atomic_write(env_path, ("\n".join(new_lines) + "\n").encode("utf-8"))
    else:
        atomic_write(env_path, f"UE_BRIDGE_TOKEN={token}\n".encode("utf-8"))
    return token


_SETTINGS_CACHE_LOCK = threading.Lock()
_SETTINGS_CACHE: dict[str, tuple[tuple[int, int], dict]] = {}


def load_settings(base_dir: Path) -> dict:
    defaults = {
        "schema": 1,
        "active_project": "",
        "projects": {},
        "engine": None,
        "model": "gemini-4-hydrogen",
        "thinking_enabled": True,
        "thinking_effort": "MEDIUM",
        "url_read_enabled": True,
        "auto_run_scripts": False,
        "ue_execute_python": False,
        "keep_ue_open_after_script": False,
        "mcp_policy": "confirm_writes",
        "mcp_max_steps": 15,
        "mcp_channel_bridge": True,
        "epic_mcp_enabled": True,
        "epic_mcp_url": EPIC_MCP_DEFAULT_URL,
        "epic_mcp_notice_shown": False,
    }
    cfg = base_dir / CONFIG_FILE
    try:
        st = cfg.stat()
    except OSError:
        return copy.deepcopy(defaults)
    sig = (st.st_mtime_ns, st.st_size)
    key = str(cfg)
    with _SETTINGS_CACHE_LOCK:
        cached = _SETTINGS_CACHE.get(key)
        if cached is not None and cached[0] == sig:
            return copy.deepcopy(cached[1])
    loaded = read_json(cfg)
    if not isinstance(loaded, dict):
        return copy.deepcopy(defaults)
    for k, v in defaults.items():
        loaded.setdefault(k, copy.deepcopy(v) if isinstance(v, (dict, list)) else v)
    with _SETTINGS_CACHE_LOCK:
        _SETTINGS_CACHE[key] = (sig, copy.deepcopy(loaded))
    return loaded


def active_project_root(settings: dict) -> Path:
    name = settings.get("active_project", "")
    raw = settings.get("projects", {}).get(name, "")
    if not raw:
        raise ValueError("Не выбран активный проект.")
    root = Path(os.path.expandvars(raw)).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"Папка проекта не найдена: {root}")
    return root


def _iter_safe_project_files(root: Path, folder_filter: str = "") -> list[Path]:
    root_resolved = root.resolve()
    clean_filter = (folder_filter or "").replace("\\", "/").strip().strip("/")
    if clean_filter:
        if clean_filter.lower() == ".git" or ".." in clean_filter.split("/"):
            raise ValueError("Недопустимая папка для поиска файлов.")
        top_part = clean_filter.split("/")[0]
        if top_part not in ALLOWED:
            raise ValueError(f"Разрешённые папки проекта: {', '.join(sorted(ALLOWED.keys()))}")
        folders = (top_part,)
        candidates: list[Path] = []
    else:
        folders = ("Docs", "Source", "Scripts", "Config")
        candidates = [*sorted(root_resolved.glob("*.uproject")), root_resolved / "AGENTS.md"]

    for folder in folders:
        base = root_resolved / folder
        if base.is_dir() and not is_reparse_or_link(base):
            for cur, dirs, files in os.walk(base):
                cur_path = Path(cur)
                dirs[:] = sorted(d for d in dirs if not d.startswith((".", "_")) and not is_reparse_or_link(cur_path / d))
                for fname in sorted(files):
                    fp = cur_path / fname
                    if fp.suffix.lower() in ALLOWED[folder]:
                        if clean_filter:
                            rel_str = fp.relative_to(root_resolved).as_posix()
                            if not (rel_str == clean_filter or rel_str.startswith(clean_filter + "/")):
                                continue
                        candidates.append(fp)
    return candidates


def list_project_context_paths(root: Path, folder: str = "") -> list[str]:
    root_resolved = root.resolve()
    rels: list[str] = []
    for fp in _iter_safe_project_files(root_resolved, folder):
        if fp.name.startswith((".", "_")) or is_reparse_or_link(fp) or not fp.is_file():
            continue
        rels.append(fp.relative_to(root_resolved).as_posix())
    return rels


def read_project_file_safe(root: Path, raw_rel: str, start_line: int = 1, max_lines: int = 250) -> dict:
    root_resolved = root.resolve()
    clean = str(raw_rel or "").replace("\\", "/").strip()
    if not clean or clean.startswith("/") or re.match(r"^[a-zA-Z]:", clean) or ".." in clean.split("/"):
        raise ValueError(f"Недопустимый путь файла: {raw_rel!r}")
    low = clean.lower()
    if low == ".git" or low.startswith(".git/") or "/.git/" in low or low in SECRET_ATTACHMENT_NAMES or low.startswith(".env"):
        raise ValueError(f"Доступ к файлу заблокирован: {raw_rel}")

    if clean == "AGENTS.md" or (("/" not in clean) and clean.lower().endswith(".uproject")):
        rel = Path(clean)
        target = safe_target(root_resolved, rel)
    else:
        rel = check_relative_path(clean)
        target = safe_target(root_resolved, rel)

    if not target.is_file():
        raise FileNotFoundError(f"Файл не найден: {clean}")
    if target.stat().st_size > MAX_CONTEXT_FILE:
        raise ValueError(f"Файл слишком большой (>{MAX_CONTEXT_FILE // 1024} КБ): {clean}")
    raw = target.read_bytes()
    if b"\0" in raw or SENSITIVE_RE.search(raw):
        raise ValueError(f"Файл содержит бинарные данные или секреты и заблокирован: {clean}")
    text = raw.decode("utf-8-sig", errors="replace")
    lines = text.splitlines()
    s_line = max(1, int(start_line or 1))
    m_lines = max(10, min(int(max_lines or 250), 500))
    chunk = lines[s_line - 1 : s_line - 1 + m_lines]
    numbered = "\n".join(f"{s_line + idx}: {ln}" for idx, ln in enumerate(chunk))
    return {
        "path": rel.as_posix(),
        "total_lines": len(lines),
        "start_line": s_line,
        "end_line": s_line + len(chunk) - 1 if chunk else s_line - 1,
        "truncated": (s_line - 1 + len(chunk)) < len(lines),
        "content": numbered[:28000],
    }


MAX_TOTAL_CONTEXT_CHARS = 260_000
_CONTEXT_FILE_CACHE_LOCK = threading.Lock()
_CONTEXT_FILE_CACHE: dict[str, tuple[tuple[int, int], str | None]] = {}


def collect_safe_context(root: Path, max_total_chars: int = MAX_TOTAL_CONTEXT_CHARS) -> list[str]:
    snippets: list[str] = []
    total_chars = 0
    root_resolved = root.resolve()
    candidates = _iter_safe_project_files(root_resolved)
    for fp in candidates:
        if fp.name.startswith((".", "_")) or is_reparse_or_link(fp) or not fp.is_file():
            continue
        try:
            st = fp.stat()
        except OSError:
            continue
        if st.st_size > MAX_CONTEXT_FILE:
            continue
        sig = (st.st_mtime_ns, st.st_size)
        cache_key = str(fp)
        cached_hit = False
        snippet: str | None = None
        with _CONTEXT_FILE_CACHE_LOCK:
            entry = _CONTEXT_FILE_CACHE.get(cache_key)
            if entry is not None and entry[0] == sig:
                snippet = entry[1]
                cached_hit = True
        if not cached_hit:
            try:
                raw = fp.read_bytes()
            except OSError:
                continue
            if b"\0" in raw or SENSITIVE_RE.search(raw):
                snippet = None
            else:
                try:
                    text = raw.decode("utf-8-sig")
                    rel = fp.relative_to(root_resolved).as_posix()
                    snippet = f"=== FILE: {rel} ===\n{text[:24000]}"
                except UnicodeError:
                    snippet = None
            with _CONTEXT_FILE_CACHE_LOCK:
                if len(_CONTEXT_FILE_CACHE) > 2048:
                    _CONTEXT_FILE_CACHE.clear()
                _CONTEXT_FILE_CACHE[cache_key] = (sig, snippet)
        if snippet is None:
            continue
        if total_chars > 0 and (total_chars + len(snippet)) > max_total_chars:
            snippets.append(f"=== ПРИМЕЧАНИЕ: достигнут лимит общего контекста ({max_total_chars} символов) ===")
            break
        snippets.append(snippet)
        total_chars += len(snippet)
    return snippets


CHAT_HISTORY_FILE = "chat_history.json"
CHAT_CONTEXT_TURNS = 8
CHAT_MAX_SAVED = 60


def chat_history_path(root: Path) -> Path:
    return root / META_DIR / CHAT_HISTORY_FILE


def load_chat_history(root: Path) -> list[dict]:
    path = chat_history_path(root)
    if not path.is_file():
        return []
    try:
        data = read_json(path)
        msgs = data.get("messages", [])
        return msgs if isinstance(msgs, list) else []
    except (OSError, json.JSONDecodeError, ValueError, TypeError, RecursionError) as exc:
        logger.warning("load_chat_history_failed (%s)", type(exc).__name__)
        return []


def save_chat_history(root: Path, messages: list[dict]) -> None:
    write_json(chat_history_path(root), {"schema": 1, "messages": messages[-CHAT_MAX_SAVED:]})


def filter_changes_for_mode(mode: str, changes: list[dict]) -> tuple[list[dict], list[str]]:
    allowed_changes: list[dict] = []
    blocked_paths: list[str] = []
    for item in changes or []:
        rel = check_relative_path(item["path"])
        if mode == "plan":
            if rel.parts[0] == "Docs" and rel.suffix.lower() == ".md":
                allowed_changes.append({"path": rel.as_posix(), "content": item["content"]})
            else:
                blocked_paths.append(rel.as_posix())
        else:
            allowed_changes.append({"path": rel.as_posix(), "content": item["content"]})
    return allowed_changes, blocked_paths


def format_file_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} Б"
    if num_bytes < 1024 * 1024:
        return f"{max(1, num_bytes // 1024)} КБ"
    return f"{num_bytes / (1024 * 1024):.1f} МБ"


def _xml_local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def read_zip_member_limited(
    zf: zipfile.ZipFile,
    name: str | zipfile.ZipInfo,
    max_bytes: int = MAX_OFFICE_XML_BYTES,
) -> bytes:
    info = name if isinstance(name, zipfile.ZipInfo) else zf.getinfo(name)
    member_label = info.filename
    if max_bytes < 0 or info.file_size < 0 or info.file_size > max_bytes:
        raise ValueError(
            f"Файл {member_label} внутри документа превышает допустимый размер ({format_file_size(max(0, max_bytes))})."
        )
    chunks: list[bytes] = []
    total = 0
    limit = max_bytes + 1
    with zf.open(info, "r") as member:
        while total < limit:
            chunk = member.read(min(65536, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(
                    f"Файл {member_label} внутри документа превышает допустимый размер ({format_file_size(max_bytes)})."
                )
    return b"".join(chunks)


def _parse_safe_office_xml(raw_xml: bytes) -> ET.Element:
    if UNSAFE_OFFICE_XML_RE.search(raw_xml):
        raise ValueError("Небезопасный XML в документе.")
    if raw_xml.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in raw_xml[:256]:
        for enc in ("utf-16", "utf-16-le", "utf-16-be"):
            try:
                decoded = raw_xml.decode(enc)
                if UNSAFE_OFFICE_XML_TEXT_RE.search(decoded):
                    raise ValueError("Небезопасный XML в документе.")
                break
            except UnicodeDecodeError:
                continue
    try:
        return ET.fromstring(raw_xml)
    except ET.ParseError as exc:
        raise ValueError("Повреждённый XML внутри документа.") from exc


def extract_docx_text(raw: bytes) -> str:
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile as exc:
        raise ValueError("Файл .docx повреждён или не является корректным документом Word.") from exc
    with zf:
        if "word/document.xml" not in zf.namelist():
            raise ValueError("В файле .docx не найдено содержимое word/document.xml.")
        try:
            raw_doc = read_zip_member_limited(
                zf,
                "word/document.xml",
                max_bytes=min(MAX_OFFICE_XML_BYTES, MAX_OFFICE_TOTAL_BYTES),
            )
        except (
            zlib.error,
            EOFError,
            RuntimeError,
            NotImplementedError,
            zipfile.LargeZipFile,
            zipfile.BadZipFile,
        ) as exc:
            raise ValueError("Файл повреждён или защищён паролем.") from exc
        root = _parse_safe_office_xml(raw_doc)

    def para_text(p_elem) -> str:
        buf: list[str] = []
        for node in p_elem.iter():
            ln = _xml_local_name(node.tag)
            if ln == "t" and node.text:
                buf.append(node.text)
            elif ln == "tab":
                buf.append("\t")
            elif ln in ("br", "cr"):
                buf.append("\n")
        return "".join(buf).strip()

    lines: list[str] = []
    body = None
    for child in root:
        if _xml_local_name(child.tag) == "body":
            body = child
            break
    container = body if body is not None else root
    for block in container:
        ln = _xml_local_name(block.tag)
        if ln == "p":
            txt = para_text(block)
            if txt:
                lines.append(txt)
        elif ln == "tbl":
            for tr in block:
                if _xml_local_name(tr.tag) != "tr":
                    continue
                row_cells: list[str] = []
                for tc in tr:
                    if _xml_local_name(tc.tag) != "tc":
                        continue
                    cell_parts = [para_text(p) for p in tc if _xml_local_name(p.tag) == "p"]
                    row_cells.append(" ".join(x for x in cell_parts if x))
                if any(row_cells):
                    lines.append(" | ".join(row_cells))
    text = "\n".join(lines).strip()
    return text or "(Документ Word пуст)"


def extract_xlsx_text(raw: bytes) -> str:
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile as exc:
        raise ValueError("Файл .xlsx повреждён или не является корректной таблицей Excel.") from exc

    with zf:
        names = set(zf.namelist())
        remaining_budget = MAX_OFFICE_TOTAL_BYTES

        def read_office_xml(member_name: str) -> ET.Element:
            nonlocal remaining_budget
            if remaining_budget <= 0:
                raise ValueError(
                    f"Распакованный XML документа превышает общий лимит ({format_file_size(MAX_OFFICE_TOTAL_BYTES)})."
                )
            try:
                raw_xml = read_zip_member_limited(
                    zf,
                    member_name,
                    max_bytes=min(MAX_OFFICE_XML_BYTES, remaining_budget),
                )
            except (
                zlib.error,
                EOFError,
                RuntimeError,
                NotImplementedError,
                zipfile.LargeZipFile,
                zipfile.BadZipFile,
            ) as exc:
                raise ValueError("Файл повреждён или защищён паролем.") from exc
            remaining_budget -= len(raw_xml)
            return _parse_safe_office_xml(raw_xml)

        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in names:
            ss_root = read_office_xml("xl/sharedStrings.xml")
            for si in ss_root:
                if _xml_local_name(si.tag) == "si":
                    parts = [n.text or "" for n in si.iter() if _xml_local_name(n.tag) == "t"]
                    shared_strings.append("".join(parts))

        sheet_targets: list[tuple[str, str]] = []
        rels_map: dict[str, str] = {}
        if "xl/_rels/workbook.xml.rels" in names:
            rel_root = read_office_xml("xl/_rels/workbook.xml.rels")
            for rel in rel_root:
                rid = rel.attrib.get("Id")
                target = rel.attrib.get("Target", "")
                if rid and target:
                    clean_target = target.lstrip("/")
                    if not clean_target.startswith("xl/"):
                        clean_target = "xl/" + clean_target
                    rels_map[rid] = clean_target

        if "xl/workbook.xml" in names:
            wb_root = read_office_xml("xl/workbook.xml")
            for elem in wb_root.iter():
                if _xml_local_name(elem.tag) == "sheet":
                    sname = elem.attrib.get("name", "Лист")
                    rid = ""
                    for ak, av in elem.attrib.items():
                        if ak.endswith("}id") or ak == "id":
                            rid = av
                            break
                    target = rels_map.get(rid)
                    if target and target in names:
                        sheet_targets.append((sname, target))

        if not sheet_targets:
            for nm in sorted(names):
                if nm.startswith("xl/worksheets/sheet") and nm.endswith(".xml"):
                    sheet_targets.append((Path(nm).stem, nm))

        if not sheet_targets:
            raise ValueError("В файле .xlsx не найдены листы.")

        output_sections: list[str] = []
        for sheet_name, target_path in sheet_targets:
            ws_root = read_office_xml(target_path)
            rows_out: list[str] = []
            for row_el in ws_root.iter():
                if _xml_local_name(row_el.tag) != "row":
                    continue
                vals: list[str] = []
                for c_el in row_el:
                    if _xml_local_name(c_el.tag) != "c":
                        continue
                    ctype = c_el.attrib.get("t", "")
                    val_str = ""
                    v_node = None
                    is_node = None
                    for child in c_el:
                        cn = _xml_local_name(child.tag)
                        if cn == "v":
                            v_node = child
                        elif cn == "is":
                            is_node = child
                    if ctype == "s" and v_node is not None and (v_node.text or "").isdigit():
                        idx = int(v_node.text)
                        val_str = shared_strings[idx] if 0 <= idx < len(shared_strings) else ""
                    elif ctype == "inlineStr" and is_node is not None:
                        val_str = "".join(n.text or "" for n in is_node.iter() if _xml_local_name(n.tag) == "t")
                    elif ctype == "b" and v_node is not None:
                        val_str = "TRUE" if v_node.text == "1" else "FALSE"
                    elif v_node is not None and v_node.text is not None:
                        val_str = v_node.text
                    vals.append(val_str.replace("\r", " ").replace("\n", " "))
                if any(v != "" for v in vals):
                    rows_out.append(" | ".join(vals))
            if rows_out:
                output_sections.append(f"### Лист: {sheet_name}\n" + "\n".join(rows_out))
            else:
                output_sections.append(f"### Лист: {sheet_name}\n(пусто)")
    return "\n\n".join(output_sections).strip()


def _decode_text_bytes(raw: bytes) -> str:
    if b"\0" in raw:
        raise ValueError("Файл содержит нулевые байты и выглядит как бинарный.")
    for enc in ("utf-8-sig", "cp1251"):
        try:
            return raw.decode(enc)
        except UnicodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def extract_zip_text(raw: bytes, archive_name: str) -> str:
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile as exc:
        raise ValueError(f"Архив {archive_name} повреждён или не является корректным ZIP.") from exc

    sections: list[str] = []
    skipped = 0
    total_expanded = 0
    processed = 0
    with zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            entry_name = info.filename.replace("\\", "/").strip("/")
            if not entry_name:
                continue
            parts = entry_name.split("/")
            low_base = parts[-1].lower()
            ext = Path(low_base).suffix.lower()
            if (
                any(part.lower() in (".git", "__macosx") for part in parts)
                or low_base in SECRET_ATTACHMENT_NAMES
                or low_base.startswith(".env.")
                or ext in SECRET_ATTACHMENT_EXTS
            ):
                skipped += 1
                continue
            if processed >= MAX_ZIP_ENTRIES:
                skipped += 1
                continue
            if info.file_size <= 0 or info.file_size > SNAPSHOT_FILE_LIMIT:
                skipped += 1
                continue
            if total_expanded + info.file_size > MAX_ZIP_EXPANDED:
                skipped += 1
                continue
            try:
                data = read_zip_member_limited(
                    zf,
                    info,
                    max_bytes=min(SNAPSHOT_FILE_LIMIT, MAX_ZIP_EXPANDED - total_expanded),
                )
            except (
                ValueError,
                zlib.error,
                EOFError,
                RuntimeError,
                NotImplementedError,
                zipfile.LargeZipFile,
                zipfile.BadZipFile,
            ) as exc:
                skipped += 1
                logger.debug("extract_zip_member_skipped file=%s (%s)", entry_name, type(exc).__name__)
                continue
            total_expanded += len(data)
            processed += 1
            if ext == ".docx":
                try:
                    entry_text = extract_docx_text(data)
                except (ValueError, zipfile.BadZipFile, ET.ParseError, KeyError, UnicodeError, RecursionError) as exc:
                    skipped += 1
                    logger.debug("extract_zip_docx_skipped file=%s (%s)", entry_name, type(exc).__name__)
                    continue
            elif ext == ".xlsx":
                try:
                    entry_text = extract_xlsx_text(data)
                except (ValueError, zipfile.BadZipFile, ET.ParseError, KeyError, UnicodeError, RecursionError) as exc:
                    skipped += 1
                    logger.debug("extract_zip_xlsx_skipped file=%s (%s)", entry_name, type(exc).__name__)
                    continue
            elif ext in TEXT_ATTACHMENT_EXTS:
                if b"\0" in data or SENSITIVE_RE.search(data):
                    skipped += 1
                    continue
                try:
                    entry_text = _decode_text_bytes(data)
                except (ValueError, UnicodeDecodeError) as exc:
                    skipped += 1
                    logger.debug("extract_zip_text_skipped file=%s (%s)", entry_name, type(exc).__name__)
                    continue
            else:
                skipped += 1
                continue

            if PRIVATE_KEY_TEXT_RE.search(entry_text):
                skipped += 1
                continue
            sections.append(f"=== ВНУТРИ АРХИВА ({archive_name}): {entry_name} ===\n{entry_text[:24000]}")

    if not sections:
        raise ValueError(f"В архиве {archive_name} не найдено безопасных текстовых файлов или документов.")
    header = f"[Распаковано из {archive_name}: {len(sections)} файл., пропущено/бинарных: {skipped}]"
    return header + "\n\n" + "\n\n".join(sections)


def parse_attachment(file_path: Path, is_temp: bool = False) -> dict:
    p = Path(file_path)
    if p.is_dir():
        raise ValueError(f"Папки прикреплять нельзя: {p.name}")
    if not p.is_file():
        raise ValueError(f"Файл не найден: {p}")

    low_name = p.name.lower()
    ext = p.suffix.lower()
    if low_name in SECRET_ATTACHMENT_NAMES or low_name.startswith(".env.") or ext in SECRET_ATTACHMENT_EXTS:
        raise ValueError(f"Файл с секретами или ключами запрещён к отправке: {p.name}")
    if ext in (".uasset", ".umap"):
        raise ValueError(
            f"Бинарный ассет {p.name} нельзя передать напрямую. Прикрепите скриншот редактора или экспорт в CSV/JSON/текст."
        )
    if ext in (".doc", ".xls"):
        raise ValueError(
            f"Старый формат {ext} не поддерживается напрямую ({p.name}). Пересохраните в .docx, .xlsx, .csv или .pdf."
        )

    size = p.stat().st_size
    if size == 0:
        raise ValueError(f"Файл пуст: {p.name}")
    if size > ATTACHMENT_MAX_BYTES:
        raise ValueError(
            f"Файл {p.name} слишком большой ({format_file_size(size)}). Максимум — {format_file_size(ATTACHMENT_MAX_BYTES)}."
        )

    raw = p.read_bytes()
    att_id = uuid4().hex[:10]

    if ext in BINARY_ATTACHMENT_MIMES:
        return {
            "id": att_id,
            "name": p.name,
            "path": str(p),
            "kind": "binary",
            "mime": BINARY_ATTACHMENT_MIMES[ext],
            "size": size,
            "displaySize": format_file_size(size),
            "b64": base64.b64encode(raw).decode("ascii"),
            "is_temp": is_temp,
        }

    if ext == ".zip":
        text = extract_zip_text(raw, p.name)
        mime = "application/zip"
    elif ext == ".docx":
        text = extract_docx_text(raw)
        mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    elif ext == ".xlsx":
        text = extract_xlsx_text(raw)
        mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    elif ext in TEXT_ATTACHMENT_EXTS:
        text = _decode_text_bytes(raw)
        mime = "text/plain"
    else:
        if b"\0" in raw:
            raise ValueError(f"Неподдерживаемый бинарный формат файла: {p.name}")
        text = _decode_text_bytes(raw)
        mime = "text/plain"

    if PRIVATE_KEY_TEXT_RE.search(text):
        raise ValueError(f"Обнаружен приватный ключ внутри {p.name}; отправка заблокирована.")
    if len(text) > ATTACHMENT_MAX_TEXT_CHARS:
        text = (
            text[:ATTACHMENT_MAX_TEXT_CHARS]
            + f"\n\n[... текст обрезан до {ATTACHMENT_MAX_TEXT_CHARS} символов ...]"
        )

    return {
        "id": att_id,
        "name": p.name,
        "path": str(p),
        "kind": "text",
        "mime": mime,
        "size": size,
        "displaySize": format_file_size(size),
        "text": text,
        "is_temp": is_temp,
    }


def grab_clipboard_image(temp_dir: Path) -> Path | None:
    if os.name != "nt":
        return None
    temp_dir.mkdir(parents=True, exist_ok=True)
    out_path = temp_dir / f"clip_{time.strftime('%Y%m%d_%H%M%S')}_{uuid4().hex[:6]}.png"
    escaped = str(out_path).replace("'", "''")
    ps_script = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "Add-Type -AssemblyName System.Drawing; "
        "$img = [System.Windows.Forms.Clipboard]::GetImage(); "
        f"if ($img -ne $null) {{ $img.Save('{escaped}', [System.Drawing.Imaging.ImageFormat]::Png); Write-Output 'SAVED' }}"
    )
    res = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_script],
        capture_output=True,
        text=True,
        timeout=8,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if res.returncode == 0 and "SAVED" in (res.stdout or "") and out_path.is_file() and out_path.stat().st_size > 0:
        return out_path
    out_path.unlink(missing_ok=True)
    return None


def clean_for_tk(text: str) -> str:
    return "".join(ch if ord(ch) <= 0xFFFF else "" for ch in str(text))


def enable_windows_drag_drop(root, on_drop_cb) -> bool:
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes
        import tkinter as tk

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        is_64 = ctypes.sizeof(ctypes.c_void_p) == 8
        LRESULT = ctypes.c_ssize_t
        WPARAM = ctypes.c_size_t
        LPARAM = ctypes.c_ssize_t
        HWND = wintypes.HWND
        UINT = wintypes.UINT
        HDROP = wintypes.HANDLE
        GWL_WNDPROC = -4
        WM_DROPFILES = 0x0233
        GA_ROOT = 2

        WNDPROC = ctypes.WINFUNCTYPE(LRESULT, HWND, UINT, WPARAM, LPARAM)

        shell32.DragAcceptFiles.argtypes = [HWND, wintypes.BOOL]
        shell32.DragAcceptFiles.restype = None
        shell32.DragQueryFileW.argtypes = [HDROP, UINT, ctypes.c_void_p, UINT]
        shell32.DragQueryFileW.restype = UINT
        shell32.DragFinish.argtypes = [HDROP]
        shell32.DragFinish.restype = None

        set_wnd_long = user32.SetWindowLongPtrW if is_64 else user32.SetWindowLongW
        set_wnd_long.argtypes = [HWND, ctypes.c_int, ctypes.c_void_p]
        set_wnd_long.restype = ctypes.c_void_p
        user32.CallWindowProcW.argtypes = [ctypes.c_void_p, HWND, UINT, WPARAM, LPARAM]
        user32.CallWindowProcW.restype = LRESULT
        user32.DefWindowProcW.argtypes = [HWND, UINT, WPARAM, LPARAM]
        user32.DefWindowProcW.restype = LRESULT
        user32.GetParent.argtypes = [HWND]
        user32.GetParent.restype = HWND
        user32.GetAncestor.argtypes = [HWND, UINT]
        user32.GetAncestor.restype = HWND

        root.update_idletasks()
        wid = root.winfo_id()
        hwnd = user32.GetAncestor(wid, GA_ROOT) or user32.GetParent(wid) or wid
        if not hwnd:
            return False

        drop_queue: queue.SimpleQueue[list[str]] = queue.SimpleQueue()
        old_proc_holder: dict[str, int] = {"ptr": 0}

        def wnd_proc(h, msg, wparam, lparam):
            try:
                if msg == WM_DROPFILES:
                    paths: list[str] = []
                    hdrop = wintypes.HANDLE(wparam)
                    try:
                        count = shell32.DragQueryFileW(hdrop, 0xFFFFFFFF, None, 0)
                        if 0 < count < 512:
                            for i in range(count):
                                length = shell32.DragQueryFileW(hdrop, i, None, 0)
                                if 0 < length < 32768:
                                    buf = ctypes.create_unicode_buffer(length + 1)
                                    copied = shell32.DragQueryFileW(
                                        hdrop,
                                        i,
                                        ctypes.cast(buf, ctypes.c_void_p),
                                        length + 1,
                                    )
                                    if copied > 0 and buf.value:
                                        paths.append(buf.value)
                    finally:
                        shell32.DragFinish(hdrop)
                    if paths:
                        drop_queue.put(paths)
                    return 0
                old_ptr = old_proc_holder["ptr"]
                if old_ptr:
                    return user32.CallWindowProcW(old_ptr, h, msg, wparam, lparam)
                return user32.DefWindowProcW(h, msg, wparam, lparam)
            except Exception as exc:
                logger.warning("dnd_wnd_proc_failed (%s)", type(exc).__name__, exc_info=True)
                try:
                    old_ptr = old_proc_holder["ptr"]
                    if old_ptr:
                        return user32.CallWindowProcW(old_ptr, h, msg, wparam, lparam)
                    return user32.DefWindowProcW(h, msg, wparam, lparam)
                except Exception as fallback_exc:
                    logger.debug("dnd_wnd_proc_fallback_failed (%s)", type(fallback_exc).__name__)
                    return 0

        new_proc = WNDPROC(wnd_proc)
        new_proc_ptr = ctypes.cast(new_proc, ctypes.c_void_p)
        old_proc = set_wnd_long(hwnd, GWL_WNDPROC, new_proc_ptr)
        if not old_proc:
            return False
        old_proc_holder["ptr"] = old_proc
        shell32.DragAcceptFiles(hwnd, True)

        def poll_drops():
            try:
                while True:
                    paths = drop_queue.get_nowait()
                    on_drop_cb(paths)
            except queue.Empty:
                pass
            except Exception as exc:
                logger.warning("dnd_drop_failed (%s)", type(exc).__name__, exc_info=True)
            with contextlib.suppress(tk.TclError, RuntimeError):
                # Окно закрыто или интерпретатор завершает работу — повторный таймер Drag-and-Drop не нужен.
                if root.winfo_exists():
                    root.after(80, poll_drops)

        root._dnd_wndproc_ref = new_proc
        root._dnd_old_wndproc = old_proc
        root._dnd_queue = drop_queue
        root.after(80, poll_drops)
        return True
    except Exception as exc:
        logger.warning("enable_windows_drag_drop_failed (%s)", type(exc).__name__, exc_info=True)
        return False


THINKING_EFFORT_OPTIONS = [
    ("LOW", "Низкий"),
    ("MEDIUM", "Средний (рекомендуется)"),
    ("HIGH", "Высокий"),
    ("XHIGH", "Максимальный (больше расход лимитов)"),
]
THINKING_LABEL_TO_CODE = {label: code for code, label in THINKING_EFFORT_OPTIONS}
THINKING_CODE_TO_LABEL = {code: label for code, label in THINKING_EFFORT_OPTIONS}
THINKING_SHORT_NAMES = {
    "LOW": "Низкий",
    "MEDIUM": "Средний",
    "HIGH": "Высокий",
    "XHIGH": "Максимальный",
}


def resolve_thinking_config(model: str, enabled: bool, effort: str) -> dict | None:
    m = (model or "").strip().lower()
    if not (m.startswith("gemini-4") or m.startswith("gemini-3")):
        return None
    if any(x in m for x in ("image", "tts", "embedding", "transcribe")):
        return None
    if not enabled:
        if "flash-lite" in m and m.startswith("gemini-3"):
            return {"thinkingLevel": "MINIMAL"}
        return {"thinkingLevel": "LOW"}
    eff = (effort or "MEDIUM").strip().upper()
    if eff not in ("LOW", "MEDIUM", "HIGH", "XHIGH"):
        eff = "MEDIUM"
    if eff == "XHIGH" and not (m.startswith("gemini-4-hydrogen") or m.startswith("gemini-4-neon")):
        eff = "HIGH"
    return {"thinkingLevel": eff}


def resolve_mcp_thinking_config(model: str, enabled: bool) -> dict | None:
    """На шагах цикла MCP всегда используется быстрый уровень LOW (или MINIMAL при выкл. для flash-lite)."""
    return resolve_thinking_config(model, enabled, "LOW")


def extract_urls_from_text(text: str) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()
    for match in URL_EXTRACT_RE.findall(text or ""):
        u = match.rstrip(".,;:!?\x22\x27>")
        while u.endswith(")") and u.count(")") > u.count("("):
            u = u[:-1].rstrip(".,;:!?\x22\x27>")
        if u and u not in seen:
            seen.add(u)
            urls.append(u)
        if len(urls) >= URL_READ_MAX_COUNT:
            break
    return urls


def _is_public_ip(ip_obj) -> bool:
    mapped = getattr(ip_obj, "ipv4_mapped", None)
    if mapped is not None and not _is_public_ip(mapped):
        return False
    return bool(
        ip_obj.is_global
        and not ip_obj.is_private
        and not ip_obj.is_loopback
        and not ip_obj.is_link_local
        and not ip_obj.is_multicast
        and not ip_obj.is_reserved
        and not ip_obj.is_unspecified
    )


def _build_direct_sockaddrs(ip_obj, port: int) -> list[tuple]:
    if ip_obj.version == 6:
        return [(socket.AF_INET6, socket.SOCK_STREAM, 0, "", (str(ip_obj), port, 0, 0))]
    return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (str(ip_obj), port))]


def _resolve_public_http_target(raw_url: str, resolver=None) -> tuple[str, list[tuple]]:
    parsed = urllib.parse.urlsplit((raw_url or "").strip())
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError("Разрешены только ссылки http:// или https://.")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("В ссылке отсутствует домен или адрес.")
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise ValueError(f"Локальный адрес заблокирован: {host}")
    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        ip_direct = ipaddress.ip_address(host)
    except ValueError:
        ip_direct = None
    if ip_direct is not None:
        if not _is_public_ip(ip_direct):
            raise ValueError(f"Частный или локальный IP заблокирован: {host}")
        return parsed.geturl(), _build_direct_sockaddrs(ip_direct, port)

    resolve_fn = resolver or socket.getaddrinfo
    try:
        infos = resolve_fn(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"Не удалось определить адрес сайта {host}: {exc}") from exc
    if not infos:
        raise ValueError(f"Сайт не найден по DNS: {host}")
    pinned_infos: list[tuple] = []
    for info in infos:
        addr_str = info[4][0].split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(addr_str)
        except ValueError:
            continue
        if not _is_public_ip(ip_obj):
            raise ValueError(f"Ссылка ведёт на локальный/закрытый IP ({addr_str}) и заблокирована.")
        family = info[0] or (socket.AF_INET6 if ip_obj.version == 6 else socket.AF_INET)
        socktype = info[1] or socket.SOCK_STREAM
        proto = info[2]
        raw_sockaddr = info[4]
        if len(raw_sockaddr) >= 2 and not raw_sockaddr[1]:
            sockaddr = (raw_sockaddr[0], port, *raw_sockaddr[2:])
        else:
            sockaddr = raw_sockaddr
        pinned_infos.append((family, socktype, proto, "", sockaddr))
    if not pinned_infos:
        raise ValueError(f"Сайт не найден по DNS: {host}")
    return parsed.geturl(), pinned_infos


def validate_public_http_url(raw_url: str, resolver=None) -> str:
    clean_url, _ = _resolve_public_http_target(raw_url, resolver=resolver)
    return clean_url


def _assert_sockaddr_is_public(sockaddr) -> None:
    addr_str = str(sockaddr[0]).split("%", 1)[0]
    try:
        ip_obj = ipaddress.ip_address(addr_str)
    except ValueError as exc:
        raise ValueError(f"Некорректный IP для подключения: {addr_str}") from exc
    if not _is_public_ip(ip_obj):
        raise ValueError(f"Ссылка ведёт на локальный/закрытый IP ({addr_str}) и заблокирована.")


def _connect_to_pinned_infos(
    pinned_infos: list[tuple],
    timeout,
    source_address=None,
) -> socket.socket:
    if not pinned_infos:
        raise ValueError("Отсутствуют проверенные IP-адреса для подключения.")
    last_err: OSError | None = None
    for family, socktype, proto, _canon, sockaddr in pinned_infos:
        _assert_sockaddr_is_public(sockaddr)
        sock = None
        try:
            sock = socket.socket(family, socktype or socket.SOCK_STREAM, proto)
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError as opt_err:
                if opt_err.errno != errno.ENOPROTOOPT:
                    raise
            return sock
        except OSError as exc:
            last_err = exc
            if sock is not None:
                with contextlib.suppress(OSError):
                    sock.close()
    if last_err is not None:
        raise last_err
    raise ValueError("Отсутствуют проверенные IP-адреса для подключения.")


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(
        self,
        host,
        port=None,
        timeout=socket._GLOBAL_DEFAULT_TIMEOUT,
        source_address=None,
        blocksize=8192,
        *,
        pinned_infos: list[tuple] | None = None,
        resolver=None,
    ) -> None:
        super().__init__(host, port=port, timeout=timeout, source_address=source_address, blocksize=blocksize)
        self._pinned_infos = list(pinned_infos) if pinned_infos else []
        self._resolver = resolver

    def _ensure_pinned_infos(self) -> list[tuple]:
        if not self._pinned_infos:
            scheme_port = self.port or 80
            host_url = f"http://[{self.host}]:{scheme_port}/" if ":" in str(self.host) else f"http://{self.host}:{scheme_port}/"
            _, self._pinned_infos = _resolve_public_http_target(host_url, resolver=self._resolver)
        return self._pinned_infos

    def connect(self) -> None:
        infos = self._ensure_pinned_infos()
        self.sock = _connect_to_pinned_infos(infos, self.timeout, self.source_address)
        if self._tunnel_host:
            self._tunnel()


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(
        self,
        host,
        port=None,
        timeout=socket._GLOBAL_DEFAULT_TIMEOUT,
        source_address=None,
        *,
        context=None,
        blocksize=8192,
        pinned_infos: list[tuple] | None = None,
        resolver=None,
    ) -> None:
        super().__init__(
            host,
            port=port,
            timeout=timeout,
            source_address=source_address,
            context=context,
            blocksize=blocksize,
        )
        self._pinned_infos = list(pinned_infos) if pinned_infos else []
        self._resolver = resolver

    def _ensure_pinned_infos(self) -> list[tuple]:
        if not self._pinned_infos:
            scheme_port = self.port or 443
            host_url = f"https://[{self.host}]:{scheme_port}/" if ":" in str(self.host) else f"https://{self.host}:{scheme_port}/"
            _, self._pinned_infos = _resolve_public_http_target(host_url, resolver=self._resolver)
        return self._pinned_infos

    def connect(self) -> None:
        infos = self._ensure_pinned_infos()
        self.sock = _connect_to_pinned_infos(infos, self.timeout, self.source_address)
        if self._tunnel_host:
            self._tunnel()
            server_hostname = self._tunnel_host
        else:
            server_hostname = self.host
        self.sock = self._context.wrap_socket(self.sock, server_hostname=server_hostname)


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, debuglevel: int = 0, resolver=None) -> None:
        super().__init__(debuglevel=debuglevel)
        self._resolver = resolver

    def http_open(self, req):
        pinned = getattr(req, "_pinned_addrinfos", None)
        if not pinned:
            _, pinned = _resolve_public_http_target(req.full_url, resolver=self._resolver)
            setattr(req, "_pinned_addrinfos", pinned)
        resolver = self._resolver

        def _make_conn(host, **kwargs):
            return _PinnedHTTPConnection(host, pinned_infos=pinned, resolver=resolver, **kwargs)

        return self.do_open(_make_conn, req)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, debuglevel: int = 0, context=None, check_hostname=None, resolver=None) -> None:
        super().__init__(debuglevel=debuglevel, context=context, check_hostname=check_hostname)
        self._resolver = resolver

    def https_open(self, req):
        pinned = getattr(req, "_pinned_addrinfos", None)
        if not pinned:
            _, pinned = _resolve_public_http_target(req.full_url, resolver=self._resolver)
            setattr(req, "_pinned_addrinfos", pinned)
        resolver = self._resolver
        ctx = self._context
        if ctx is None and self._check_hostname is not None:
            ctx = ssl.create_default_context()
            ctx.check_hostname = bool(self._check_hostname)

        def _make_conn(host, **kwargs):
            kwargs.pop("check_hostname", None)
            return _PinnedHTTPSConnection(host, context=ctx, pinned_infos=pinned, resolver=resolver, **kwargs)

        return self.do_open(_make_conn, req)


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    max_redirections = 5

    def __init__(self, resolver=None) -> None:
        self._resolver = resolver

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        try:
            clean_target, target_infos = _resolve_public_http_target(target, resolver=self._resolver)
        except ValueError:
            with contextlib.suppress(AttributeError, OSError, http.client.HTTPException):
                fp.close()
            raise
        new_req = super().redirect_request(req, fp, code, msg, headers, clean_target)
        if new_req is not None:
            setattr(new_req, "_pinned_addrinfos", target_infos)
        return new_req


class _ReadableHTMLParser(HTMLParser):
    SKIP_TAGS = {"script", "style", "noscript", "svg", "template", "nav", "footer", "aside"}
    BLOCK_TAGS = {
        "p", "div", "section", "article", "main", "h1", "h2", "h3",
        "h4", "h5", "h6", "li", "tr", "br", "hr", "pre", "blockquote",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self.title_parts: list[str] = []
        self.chunks: list[str] = []

    def handle_starttag(self, tag: str, _attrs) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS:
            self._skip_depth += 1
            return
        if t == "title" and self._skip_depth == 0:
            self._in_title = True
        if self._skip_depth > 0:
            return
        if t in self.BLOCK_TAGS:
            self.chunks.append("\n")
        if t == "li":
            self.chunks.append("• ")
        elif t in ("td", "th"):
            self.chunks.append(" | ")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if t == "title":
            self._in_title = False
            return
        if self._skip_depth == 0 and t in self.BLOCK_TAGS:
            self.chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if not data:
            return
        if self._in_title:
            self.title_parts.append(data)
        if self._skip_depth == 0:
            self.chunks.append(data)

    def result(self) -> tuple[str, str]:
        title = re.sub(r"\s+", " ", unescape("".join(self.title_parts))).strip()
        raw_text = unescape("".join(self.chunks))
        lines = [re.sub(r"[ \t\r\f\v]+", " ", ln).strip() for ln in raw_text.splitlines()]
        clean_lines = [ln for ln in lines if ln]
        return title, "\n".join(clean_lines)


def _decode_http_bytes(raw: bytes, content_type: str) -> str:
    if b"\0" in raw:
        raise ValueError("Ответ содержит бинарные данные.")
    m = re.search(r"charset=([a-zA-Z0-9._-]+)", content_type or "", re.I)
    encs: list[str] = []
    if m:
        encs.append(m.group(1).strip())
    encs.extend(["utf-8-sig", "utf-8", "cp1251"])
    failed_encs = 0
    for enc in encs:
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError) as exc:
            failed_encs += 1
            logger.debug("decode_http_charset_failed enc=%s (%s)", enc, type(exc).__name__)
            continue
    if failed_encs:
        logger.warning("decode_http_all_charsets_failed count=%d fallback=utf-8-replace", failed_encs)
    return raw.decode("utf-8", errors="replace")


def extract_html_text(html_text: str) -> tuple[str, str]:
    parser = _ReadableHTMLParser()
    parser.feed(html_text)
    parser.close()
    return parser.result()


def fetch_url_page(raw_url: str, opener=None, resolver=None) -> dict:
    clean_url, pinned_infos = _resolve_public_http_target(raw_url, resolver=resolver)
    req = urllib.request.Request(
        clean_url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,text/plain,text/markdown,application/json;q=0.9,*/*;q=0.5",
            "Accept-Language": "ru,en;q=0.9",
        },
        method="GET",
    )
    setattr(req, "_pinned_addrinfos", pinned_infos)
    http_opener = opener or urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _SafeRedirectHandler(resolver=resolver),
        _PinnedHTTPHandler(resolver=resolver),
        _PinnedHTTPSHandler(resolver=resolver),
    )
    try:
        with http_opener.open(req, timeout=URL_READ_TIMEOUT) as resp:
            final_url = resp.geturl() or clean_url
            if opener is not None and final_url != clean_url:
                validate_public_http_url(final_url, resolver=resolver)
            ctype = (resp.headers.get("Content-Type") or "").lower()
            chunks: list[bytes] = []
            total = 0
            while True:
                part = resp.read(32768)
                if not part:
                    break
                total += len(part)
                if total > URL_READ_MAX_BYTES:
                    chunks.append(part[: max(0, URL_READ_MAX_BYTES - (total - len(part)))])
                    break
                chunks.append(part)
            raw = b"".join(chunks)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise ValueError(f"Сайт закрыл доступ к странице (HTTP {exc.code}, возможно авторизация или антибот).") from exc
        if exc.code == 404:
            raise ValueError("Страница по ссылке не найдена (HTTP 404).") from exc
        raise ValueError(f"Сайт вернул ошибку HTTP {exc.code}.") from exc
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"Не удалось загрузить страницу: {exc}") from exc

    if not raw:
        raise ValueError("Сайт вернул пустой ответ.")
    mime = ctype.split(";", 1)[0].strip()
    if mime == "application/pdf":
        raise ValueError("PDF по ссылке не распаковывается — скачайте файл и прикрепите его через «+».")
    is_html = mime in ("text/html", "application/xhtml+xml", "")
    is_plain = mime.startswith("text/") or mime in (
        "application/json",
        "application/xml",
        "application/javascript",
        "application/x-javascript",
    )
    if not is_html and not is_plain:
        raise ValueError(f"Неподдерживаемый бинарный формат по ссылке ({mime or 'неизвестно'}).")

    decoded = _decode_http_bytes(raw, ctype)
    if is_html and ("<html" in decoded.lower() or "<body" in decoded.lower() or "<p" in decoded.lower() or mime in ("text/html", "application/xhtml+xml")):
        title, text = extract_html_text(decoded)
        if len(text) < 40:
            raise ValueError("На странице не найдено читаемого текста (возможно, она требует JavaScript или вход в аккаунт).")
    else:
        title = Path(urllib.parse.urlsplit(final_url).path).name or final_url
        text = decoded.strip()

    if len(text) > URL_READ_MAX_CHARS:
        text = text[:URL_READ_MAX_CHARS] + f"\n\n[... текст страницы обрезан до {URL_READ_MAX_CHARS} символов ...]"
    return {"url": final_url, "title": title or final_url, "text": text}


def fetch_urls_context(urls: list[str], opener=None, resolver=None) -> tuple[list[dict], list[dict]]:
    targets = list(urls[:URL_READ_MAX_COUNT])
    if not targets:
        return [], []
    if len(targets) == 1:
        try:
            return [fetch_url_page(targets[0], opener=opener, resolver=resolver)], []
        except Exception as exc:
            logger.warning("url_fetch_failed (%s)", type(exc).__name__)
            return [], [{"url": targets[0], "reason": str(exc)}]

    results: list[tuple[bool, dict]] = [None] * len(targets)  # type: ignore[list-item]
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(targets)) as pool:
        future_map = {
            pool.submit(fetch_url_page, u, opener=opener, resolver=resolver): (idx, u)
            for idx, u in enumerate(targets)
        }
        for fut in concurrent.futures.as_completed(future_map):
            idx, u = future_map[fut]
            try:
                results[idx] = (True, fut.result())
            except Exception as exc:
                logger.warning("url_fetch_failed (%s)", type(exc).__name__)
                results[idx] = (False, {"url": u, "reason": str(exc)})

    pages = [payload for ok, payload in results if ok]
    errors = [payload for ok, payload in results if not ok]
    return pages, errors


def _read_sse_response_until_target(resp: http.client.HTTPResponse, req_id: int | str | None = None) -> tuple[bytes, bool]:
    chunks: list[bytes] = []
    data_lines: list[str] = []
    matched_target = False

    def _flush_check() -> bool:
        if not data_lines:
            return False
        joined = "\n".join(data_lines).strip()
        data_lines.clear()
        if not joined or joined == "[DONE]":
            return False
        try:
            obj = json.loads(joined)
        except (json.JSONDecodeError, ValueError, TypeError, RecursionError) as exc:
            logger.debug("mcp_sse_stream_chunk_not_json (%s) len=%d", type(exc).__name__, len(joined))
            return False
        if not isinstance(obj, dict):
            return False
        if "result" in obj or "error" in obj:
            if req_id is None or obj.get("id") == req_id:
                return True
        return False

    while True:
        line = resp.readline()
        if not line:
            _flush_check()
            break
        chunks.append(line)
        clean = line.rstrip(b"\r\n").decode("utf-8-sig", errors="replace")
        if clean == "":
            if _flush_check():
                matched_target = True
                break
        elif clean.startswith(":"):
            continue
        elif clean.startswith("data:"):
            data_lines.append(clean[5:].lstrip(" "))

    early_closed = False
    if matched_target and not resp.isclosed():
        if getattr(resp, "chunked", False) or resp.length is None or resp.length > 0:
            early_closed = True
    return b"".join(chunks), early_closed


def _read_gemini_sse_response(resp: http.client.HTTPResponse, on_progress=None) -> bytes:
    data_lines: list[str] = []
    text_chunks: list[str] = []
    thought_chars = 0
    out_chars = 0
    last_notify = 0.0
    last_error: dict | None = None
    last_usage: dict | None = None

    def _emit(stage: str, force: bool = False) -> None:
        nonlocal last_notify
        if on_progress is None:
            return
        now = time.monotonic()
        if not force and (now - last_notify) < 0.45:
            return
        last_notify = now
        try:
            on_progress(stage, thought_chars, out_chars)
        except Exception as exc:
            log_once(
                "sse_on_progress_failed",
                "sse_on_progress_failed (%s)",
                type(exc).__name__,
                level=logging.WARNING,
                repeat_every=20,
            )

    def _flush_event() -> None:
        nonlocal thought_chars, out_chars, last_error, last_usage
        if not data_lines:
            return
        joined = "\n".join(data_lines).strip()
        data_lines.clear()
        if not joined or joined == "[DONE]":
            return
        try:
            obj = json.loads(joined)
        except (json.JSONDecodeError, ValueError, TypeError, RecursionError) as exc:
            logger.debug("gemini_sse_event_not_json (%s) len=%d", type(exc).__name__, len(joined))
            return
        if not isinstance(obj, dict):
            return
        if isinstance(obj.get("usageMetadata"), dict):
            last_usage = obj["usageMetadata"]
        if isinstance(obj.get("error"), dict):
            last_error = obj["error"]
            return
        for cand in obj.get("candidates") or []:
            parts = cand.get("content", {}).get("parts", [])
            for p in parts:
                txt = p.get("text") or ""
                if not txt:
                    continue
                if p.get("thought"):
                    thought_chars += len(txt)
                    _emit("thinking")
                else:
                    text_chunks.append(txt)
                    out_chars += len(txt)
                    _emit("text")

    while True:
        line = resp.readline()
        if not line:
            _flush_event()
            break
        clean = line.rstrip(b"\r\n").decode("utf-8-sig", errors="replace")
        if clean == "":
            _flush_event()
        elif clean.startswith(":"):
            continue
        elif clean.startswith("data:"):
            data_lines.append(clean[5:].lstrip(" "))

    if last_error is not None and not text_chunks:
        code = last_error.get("code", 500)
        msg = last_error.get("message") or json.dumps(last_error, ensure_ascii=False)
        raise RuntimeError(f"Ошибка Gemini API ({code}): {mask_api_key(msg)}")

    _emit("done", force=True)
    synthesized: dict = {"candidates": [{"content": {"parts": [{"text": "".join(text_chunks)}]}}]}
    if last_usage is not None:
        synthesized["usageMetadata"] = last_usage
    return json.dumps(synthesized, ensure_ascii=False).encode("utf-8")


class _HttpKeepAlivePool:
    """Потокобезопасный пул постоянных HTTP/HTTPS-соединений на стандартном http.client."""

    def __init__(self, max_idle_per_host: int = 4, max_buckets: int = 32, max_idle_age: float = 45.0) -> None:
        self._pool_lock = threading.Lock()
        self._buckets: dict[tuple[str, str, int], dict] = {}
        self._max_idle_per_host = max(1, int(max_idle_per_host))
        self._max_buckets = max(4, int(max_buckets))
        self._max_idle_age = max(1.0, float(max_idle_age))

    def _get_bucket(self, key: tuple[str, str, int]) -> dict:
        with self._pool_lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                if len(self._buckets) >= self._max_buckets:
                    evict_key = next(iter(self._buckets))
                    evicted = self._buckets.pop(evict_key)
                    for item in evicted["conns"]:
                        conn = item[0] if isinstance(item, tuple) else item
                        with contextlib.suppress(OSError, http.client.HTTPException):
                            # Закрытие сокета при вытеснении бакета из пула безопасно.
                            conn.close()
                bucket = {"lock": threading.Lock(), "conns": []}
                self._buckets[key] = bucket
            return bucket

    def invalidate(self, url: str) -> None:
        parsed = urllib.parse.urlsplit((url or "").strip())
        scheme = (parsed.scheme or "http").lower()
        host = (parsed.hostname or "").strip().lower()
        port = parsed.port or (443 if scheme == "https" else 80)
        if not host:
            return
        bucket = self._get_bucket((scheme, host, int(port)))
        with bucket["lock"]:
            items = list(bucket["conns"])
            bucket["conns"].clear()
        for item in items:
            conn = item[0] if isinstance(item, tuple) else item
            with contextlib.suppress(OSError, http.client.HTTPException):
                # Закрытие сокета при инвалидации пула безопасно.
                conn.close()

    def clear(self) -> None:
        with self._pool_lock:
            buckets = list(self._buckets.values())
            self._buckets.clear()
        for bucket in buckets:
            with bucket["lock"]:
                items = list(bucket["conns"])
                bucket["conns"].clear()
            for item in items:
                conn = item[0] if isinstance(item, tuple) else item
                with contextlib.suppress(OSError, http.client.HTTPException):
                    # Закрытие сокета при очистке HTTP-пула безопасно.
                    conn.close()

    def _open_conn(self, scheme: str, host: str, port: int, timeout: float):
        if scheme == "https":
            return http.client.HTTPSConnection(host, port, timeout=timeout)
        return http.client.HTTPConnection(host, port, timeout=timeout)

    def _acquire_conn(self, bucket: dict, scheme: str, host: str, port: int, req_timeout: float):
        now = time.monotonic()
        stale: list = []
        conn = None
        was_reused = False
        with bucket["lock"]:
            while bucket["conns"]:
                item = bucket["conns"].pop()
                cand, last_used = item if isinstance(item, tuple) else (item, now)
                if (now - last_used) > self._max_idle_age or getattr(cand, "sock", None) is None:
                    stale.append(cand)
                    continue
                conn = cand
                was_reused = True
                break
        for old_conn in stale:
            with contextlib.suppress(OSError, http.client.HTTPException):
                # Закрытие протухшего сокета при очистке пула безопасно.
                old_conn.close()
        if conn is None:
            conn = self._open_conn(scheme, host, int(port), req_timeout)
        else:
            conn.timeout = req_timeout
            sock_obj = getattr(conn, "sock", None)
            if sock_obj is not None and callable(getattr(sock_obj, "settimeout", None)):
                with contextlib.suppress(OSError):
                    # Сокет мог уже закрыться; при последующем запросе сработает повтор соединения.
                    sock_obj.settimeout(req_timeout)
        return conn, was_reused

    def _release_conn(self, bucket: dict, conn) -> None:
        drop = False
        now = time.monotonic()
        with bucket["lock"]:
            if len(bucket["conns"]) < self._max_idle_per_host:
                bucket["conns"].append((conn, now))
            else:
                drop = True
        if drop:
            with contextlib.suppress(OSError, http.client.HTTPException):
                # Закрытие лишнего соединения при заполнении бакета безопасно.
                conn.close()

    def request(
        self,
        method: str,
        url: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 30.0,
        stream_sse: bool = False,
        sse_req_id: int | str | None = None,
        stream_gemini_sse: bool = False,
        on_stream_progress=None,
    ) -> tuple[int, dict[str, str], bytes]:
        parsed = urllib.parse.urlsplit((url or "").strip())
        scheme = (parsed.scheme or "http").lower()
        if scheme not in ("http", "https"):
            raise ValueError(f"Неподдерживаемая схема URL: {mask_api_key(url)}")
        host = parsed.hostname or ""
        if not host:
            raise ValueError(f"Отсутствует хост в URL: {mask_api_key(url)}")
        port = parsed.port or (443 if scheme == "https" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        req_headers = {"Connection": "keep-alive"}
        if headers:
            req_headers.update(headers)
        if body is not None and not any(k.lower() == "content-length" for k in req_headers):
            req_headers["Content-Length"] = str(len(body))

        bucket = self._get_bucket((scheme, host.lower(), int(port)))
        req_timeout = max(0.2, float(timeout or 30.0))

        for attempt in range(2):
            conn, was_reused = self._acquire_conn(bucket, scheme, host, int(port), req_timeout)
            try:
                conn.request(method, path, body=body, headers=req_headers)
                resp = conn.getresponse()
                resp_headers = {str(k).lower(): str(v) for k, v in resp.getheaders()}
                ctype = resp_headers.get("content-type", "")
                if stream_sse and resp.status < 400 and "text/event-stream" in ctype.lower():
                    raw_bytes, early_closed = _read_sse_response_until_target(resp, sse_req_id)
                elif stream_gemini_sse and resp.status < 400 and "text/event-stream" in ctype.lower():
                    raw_bytes = _read_gemini_sse_response(resp, on_progress=on_stream_progress)
                    early_closed = False
                else:
                    raw_bytes = resp.read()
                    early_closed = False

                if early_closed or getattr(resp, "will_close", False):
                    with contextlib.suppress(OSError, http.client.HTTPException):
                        # Закрытие завершённого/частично прочитанного соединения безопасно.
                        conn.close()
                else:
                    self._release_conn(bucket, conn)
                return int(resp.status), resp_headers, raw_bytes
            except (http.client.HTTPException, OSError, TimeoutError) as exc:
                with contextlib.suppress(OSError, http.client.HTTPException):
                    # Сброс сбойного соединения перед повтором или выбросом ошибки безопасен.
                    conn.close()
                if was_reused and attempt == 0 and not isinstance(exc, TimeoutError):
                    continue
                raise
        raise RuntimeError("Не удалось выполнить HTTP-запрос.")


_HTTP_KEEPALIVE_POOL = _HttpKeepAlivePool()


def parse_json_reply(raw_text: str) -> dict:
    cleaned = (raw_text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.I | re.S).strip()
    try:
        data = json.loads(cleaned)
        if isinstance(data, dict):
            return data
    except (json.JSONDecodeError, ValueError, TypeError, RecursionError) as exc:
        logger.debug("parse_json_reply_direct_failed (%s)", type(exc).__name__)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        try:
            data = json.loads(cleaned[start : end + 1])
            if isinstance(data, dict):
                return data
        except (json.JSONDecodeError, ValueError, TypeError, RecursionError) as exc:
            logger.warning("parse_json_reply_fallback (%s) len=%d", type(exc).__name__, len(cleaned))
    return {
        "reply": (raw_text or "").strip() or "Пустой ответ.",
        "planSteps": [],
        "buildRecommended": False,
        "changes": [],
    }


def request_gemini_chat(
    api_key: str,
    model: str,
    project_name: str,
    mode: str,
    history: list[dict],
    message: str,
    allow_build: bool,
    context_blocks: list[str],
    attachments: list[dict] | None = None,
    thinking_enabled: bool = True,
    thinking_effort: str = "MEDIUM",
    url_pages: list[dict] | None = None,
    url_errors: list[dict] | None = None,
    on_progress=None,
    endpoint_base: str = "https://generativelanguage.googleapis.com/v1beta",
) -> dict:
    clean_base = (endpoint_base or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
    url = f"{clean_base}/models/{model}:generateContent"
    stream_url = f"{clean_base}/models/{model}:streamGenerateContent?alt=sse"
    if mode == "plan":
        mode_rules = (
            "СЕЙЧАС АКТИВЕН РЕЖИМ PLAN (обсуждение, анализ, рассуждения и планирование БЕЗ написания кода). "
            "Отвечай подробно, ясно и дружелюбно в поле reply. "
            "В режиме PLAN КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО менять или создавать код в Source/, Config/ или Scripts/. "
            "Массив changes по умолчанию оставляй пустым []. "
            "Единственное исключение: если пользователь сам явно попросил сохранить план, ТЗ или заметку в Markdown-документ, "
            "можешь предложить файл строго в Docs/*.md. buildRecommended всегда false."
        )
    else:
        mode_rules = (
            "СЕЙЧАС АКТИВЕН РЕЖИМ CODE (написание кода, создание и изменение файлов проекта). "
            "Опирайся на предыдущую переписку (в том числе на договорённости из режима PLAN), вложения и актуальные файлы проекта. "
            "Если пользователь просто задаёт вопрос без просьбы менять файлы — ответь в reply и оставь changes пустым []. "
            "Если пользователь просит создать или изменить файлы (или реализовать обсуждённый план) — верни в changes "
            "полное итоговое содержимое UTF-8 (пути строго начинаются с Docs/, Source/, Config/ или Scripts/) и кратко поясни сделанное в reply."
        )

    url_rules = (
        " В запросе приложены тексты веб-страниц, загруженные по ссылкам пользователя — опирайся на них при ответе, не выдумывая отсутствующие в них факты."
        if url_pages
        else ""
    )
    system_text = (
        "Ты — старший разработчик Unreal Engine 5.8 и инженер по инструментам, общающийся с пользователем в едином чате. "
        "Учитывай текстовые файлы, таблицы, документы, PDF и изображения, прикреплённые пользователем. "
        "Когда пользователь просит автоматизировать задачу в редакторе Unreal Engine 5.8 (создать/изменить ассеты, расставить акторы, проверить контент), "
        "в режиме Code создавай автономный Python-скрипт в Scripts/<имя>.py через модуль unreal: пиши понятные print()-сообщения о ходе работы и НЕ вызывай unreal.SystemLibrary.quit_editor() внутри скрипта (жизненным циклом и транзакциями управляет раннер программы). "
        "Отвечай строго в формате JSON по схеме. "
        "Все пути в changes должны начинаться строго с Docs/, Source/, Config/ или Scripts/, без '..', абсолютных путей или '.git'. "
        "Поле reply и planSteps пиши на русском языке." + url_rules + "\n" + mode_rules
    )

    contents: list[dict] = []
    recent_hist = history[-CHAT_CONTEXT_TURNS:]
    older_cutoff = max(0, len(recent_hist) - 2)
    for idx, item in enumerate(recent_hist):
        role = item.get("role")
        if role not in ("user", "model"):
            continue
        txt = (item.get("text") or "").strip()
        if not txt:
            continue
        if idx < older_cutoff and len(txt) > 3000:
            txt = txt[:3000] + "\n[... предыдущий ответ сокращён для скорости ...]"
        item_mode = (item.get("mode") or "code").upper()
        if role == "user":
            att_note = f"\n[Вложения: {', '.join(item.get('attachments', []))}]" if item.get("attachments") else ""
            contents.append({"role": "user", "parts": [{"text": f"[Режим: {item_mode}] {txt}{att_note}"}]})
        else:
            extra = f"\n(Предложены файлы: {', '.join(item.get('paths', []))})" if item.get('paths') else ""
            contents.append({"role": "model", "parts": [{"text": txt + extra}]})

    user_text = (
        f"[Текущий режим: {mode.upper()}]\n"
        f"Проект: {project_name}\n"
        f"Сборка UE 5.8 разрешена: {'Да' if (allow_build and mode == 'code') else 'Нет'}\n"
        f"Сообщение пользователя: {message}\n\n"
        + ("Актуальные безопасные файлы проекта:\n" + "\n\n".join(context_blocks) if context_blocks else "В проекте пока нет текстовых файлов.")
    )
    user_parts: list[dict] = [{"text": user_text}]
    for page in url_pages or []:
        user_parts.append(
            {
                "text": (
                    f"=== СОДЕРЖИМОЕ ПО ССЫЛКЕ ({page['title']} | {page['url']}) ===\n"
                    f"{page['text']}"
                )
            }
        )
    if url_errors:
        err_lines = "\n".join(f"- {e['url']}: {e['reason']}" for e in url_errors)
        user_parts.append(
            {
                "text": (
                    "=== ССЫЛКИ, КОТОРЫЕ НЕ УДАЛОСЬ ЗАГРУЗИТЬ ===\n"
                    f"{err_lines}\n(Не придумывай содержимое этих страниц; при необходимости скажи пользователю, что сайт не отдал текст.)"
                )
            }
        )
    for att in attachments or []:
        if att.get("kind") == "binary":
            user_parts.append({"inlineData": {"mimeType": att["mime"], "data": att["b64"]}})
        else:
            user_parts.append({"text": f"=== ПРИКРЕПЛЁННЫЙ ФАЙЛ ({att['name']}) ===\n{att['text']}"})
    contents.append({"role": "user", "parts": user_parts})

    gen_cfg: dict = {
        "responseMimeType": "application/json",
        "responseSchema": {
            "type": "OBJECT",
            "properties": {
                "reply": {"type": "STRING"},
                "planSteps": {"type": "ARRAY", "items": {"type": "STRING"}},
                "buildRecommended": {"type": "BOOLEAN"},
                "changes": {
                    "type": "ARRAY",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "path": {"type": "STRING"},
                            "content": {"type": "STRING"},
                        },
                        "required": ["path", "content"],
                    },
                },
            },
            "required": ["reply", "planSteps", "buildRecommended", "changes"],
        },
    }
    thinking_cfg = resolve_thinking_config(model, thinking_enabled, thinking_effort)
    if thinking_cfg is not None:
        gen_cfg["thinkingConfig"] = thinking_cfg

    payload: dict = {
        "systemInstruction": {"parts": [{"text": system_text}]},
        "contents": contents,
        "generationConfig": gen_cfg,
    }

    payload_bytes = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    req_timeout = 240 if (thinking_enabled and (thinking_effort or "").upper() in ("HIGH", "XHIGH")) else 180
    if _ACTIVE_MASKING_FILTER is not None and api_key:
        _ACTIVE_MASKING_FILTER.add_secret(api_key)
    req_headers = {"Content-Type": "application/json", "x-goog-api-key": api_key}
    has_proxy = any(os.environ.get(k) for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"))
    started = time.perf_counter()
    if not has_proxy:
        try:
            status_code, _hdrs, raw_resp = _HTTP_KEEPALIVE_POOL.request(
                "POST",
                stream_url,
                body=payload_bytes,
                headers=req_headers,
                timeout=req_timeout,
                stream_gemini_sse=True,
                on_stream_progress=on_progress,
            )
        except RuntimeError as exc:
            logger.warning("gemini_chat model=%s failed %.2fs (%s)", model, time.perf_counter() - started, type(exc).__name__)
            raise RuntimeError(mask_api_key(str(exc), api_key)) from exc
        except (http.client.HTTPException, TimeoutError, OSError) as exc:
            logger.warning("gemini_chat model=%s network_error %.2fs (%s)", model, time.perf_counter() - started, type(exc).__name__)
            raise RuntimeError(mask_api_key(f"Ошибка сети при запросе к Gemini API: {exc}", api_key)) from exc
        resp_text = raw_resp.decode("utf-8", errors="replace")
        if status_code == 429:
            logger.warning("gemini_chat model=%s status=429 %.2fs", model, time.perf_counter() - started)
            raise RuntimeError(
                "Превышен лимит запросов или квота Gemini API (429 RESOURCE_EXHAUSTED).\n"
                "Подождите 1–2 минуты или проверьте лимиты ключа на https://ai.dev/rate-limit\n\n"
                f"Ответ сервера:\n{mask_api_key(resp_text[:600], api_key)}"
            )
        if status_code >= 400:
            logger.warning("gemini_chat model=%s status=%s %.2fs", model, status_code, time.perf_counter() - started)
            raise RuntimeError(mask_api_key(f"Ошибка Gemini API ({status_code}): {resp_text}", api_key))
        body = json.loads(resp_text)
    else:
        req = urllib.request.Request(
            url,
            data=payload_bytes,
            headers=req_headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=req_timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            logger.warning("gemini_chat model=%s status=%s %.2fs", model, exc.code, time.perf_counter() - started)
            if exc.code == 429:
                raise RuntimeError(
                    "Превышен лимит запросов или квота Gemini API (429 RESOURCE_EXHAUSTED).\n"
                    "Подождите 1–2 минуты или проверьте лимиты ключа на https://ai.dev/rate-limit\n\n"
                    f"Ответ сервера:\n{mask_api_key(err_body[:600], api_key)}"
                ) from exc
            raise RuntimeError(mask_api_key(f"Ошибка Gemini API ({exc.code}): {err_body}", api_key)) from exc
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
            logger.warning("gemini_chat model=%s network_error %.2fs (%s)", model, time.perf_counter() - started, type(exc).__name__)
            raise RuntimeError(mask_api_key(f"Ошибка сети при запросе к Gemini API: {exc}", api_key)) from exc

    logger.info(
        "gemini_chat model=%s %.2fs%s",
        model,
        time.perf_counter() - started,
        _format_usage_log_suffix(body),
    )
    candidates = body.get("candidates") or []
    if not candidates:
        raise RuntimeError("Gemini API не вернул ответ.")
    cand = candidates[0]
    parts = cand.get("content", {}).get("parts", [])
    text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
    parsed = parse_json_reply(text)
    parsed["sources"] = [{"title": p["title"], "url": p["url"]} for p in (url_pages or [])]
    return parsed


MCP_DEFAULT_MAX_STEPS = 15
EPIC_MCP_DEFAULT_URL = "http://127.0.0.1:8000/mcp"
EPIC_MCP_PROTOCOL_VERSION = "2025-11-25"
EPIC_MCP_READ_VERBS = (
    "get",
    "list",
    "find",
    "search",
    "inspect",
    "read",
    "describe",
    "query",
    "check",
    "snapshot",
)
EPIC_MCP_READ_PREFIXES = tuple(f"{v}_" for v in EPIC_MCP_READ_VERBS)
MCP_POLICY_OPTIONS = [
    ("confirm_writes", "Подтверждать правки"),
    ("auto_scene", "Авто в сцене (Ctrl+Z)"),
]
MCP_POLICY_LABEL_TO_CODE = {label: code for code, label in MCP_POLICY_OPTIONS}
MCP_POLICY_CODE_TO_LABEL = {code: label for code, label in MCP_POLICY_OPTIONS}

MCP_READ_ONLY_TOOLS = {
    "project_list_files",
    "project_read_file",
    "ue_get_level_actors",
    "ue_get_selected_actors",
    "ue_find_assets",
    "ue_get_asset_details",
    "ue_capture_viewport",
    "ue_get_output_log",
    "ue_anim_inspect_sequence",
    "epic_mcp_list_toolsets",
    "epic_mcp_describe_toolset",
    "epic_mcp_read_skill",
}

MCP_WRITE_TOOLS = {
    "ue_spawn_actor",
    "ue_modify_actors",
    "ue_delete_actors",
    "ue_spline_create_or_update",
    "ue_geometry_create_mesh",
    "ue_pcg_run",
    "ue_sequencer_manage",
    "project_enable_geometry_plugin",
}

LOCAL_MCP_TOOL_DECLARATIONS = [
    {
        "name": "project_list_files",
        "description": "Показать список безопасных текстовых файлов проекта (*.uproject, AGENTS.md, Docs/, Source/, Config/, Scripts/).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "folder": {"type": "STRING", "description": "Опциональная папка фильтра: Docs, Source, Config или Scripts."},
            },
        },
    },
    {
        "name": "project_read_file",
        "description": "Прочитать содержимое текстового или кодового файла проекта с нумерацией строк.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "path": {"type": "STRING", "description": "Относительный путь файла, например Source/MyGame/MyActor.h или *.uproject."},
                "start_line": {"type": "INTEGER", "description": "Начальная строка (по умолчанию 1)."},
                "max_lines": {"type": "INTEGER", "description": "Количество строк (по умолчанию 250, до 500)."},
            },
            "required": ["path"],
        },
    },
    {
        "name": "project_propose_patch",
        "description": "Предложить изменения файлов кода/документов/скриптов (Docs/, Source/, Config/, Scripts/) пользователю для просмотра diff и применения кнопкой «Применить». НЕ перезаписывает диск напрямую.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "summary": {"type": "STRING", "description": "Краткое описание сути предлагаемых правок на русском."},
                "buildRecommended": {"type": "BOOLEAN", "description": "Нужна ли сборка UE 5.8 C++ после применения правок."},
                "changes": {
                    "type": "ARRAY",
                    "description": "Список файлов и их полное итоговое содержимое UTF-8.",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "path": {"type": "STRING", "description": "Относительный путь строго в Docs/, Source/, Config/ или Scripts/."},
                            "content": {"type": "STRING", "description": "Полный итоговый текст файла."},
                        },
                        "required": ["path", "content"],
                    },
                },
            },
            "required": ["summary", "changes"],
        },
    },
    {
        "name": "project_enable_geometry_plugin",
        "description": "Проверить, включён ли плагин GeometryScripting в *.uproject активного проекта, и при подтверждении пользователя включить его с резервной копией.",
        "parameters": {"type": "OBJECT", "properties": {}},
    },
]

EPIC_MCP_TOOL_DECLARATIONS = [
    {
        "name": "epic_mcp_list_toolsets",
        "description": "Показать список доступных toolset'ов и категорий инструментов официального Epic Unreal MCP (:8000).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "filter": {
                    "type": "STRING",
                    "description": "Необязательный фильтр по названию toolset'а или ключевому слову (Blueprint, Material, Niagara, PCG, Sequencer, UMG, ControlRig).",
                },
            },
        },
    },
    {
        "name": "epic_mcp_describe_toolset",
        "description": "Получить описания и точные схемы параметров (inputSchema) инструментов указанного toolset'а или списка инструментов Epic Unreal MCP.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "toolset_or_tools": {
                    "type": "STRING",
                    "description": "Имя toolset'а из epic_mcp_list_toolsets (например, ToolsetRegistry.AgentSkillToolset, PCGToolset.PCGToolset) или имена через запятую.",
                },
            },
            "required": ["toolset_or_tools"],
        },
    },
    {
        "name": "epic_mcp_call_tool",
        "description": "Выполнить инструмент официального Epic Unreal MCP (включая графы Blueprint/Material/Niagara/PCG/UMG/ControlRig, Sequencer, SemanticSearchToolset и ProgrammaticToolset).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "tool_name": {
                    "type": "STRING",
                    "description": "Точное поле name инструмента из describe_toolset (например, ToolsetRegistry.AgentSkillToolset.ListSkills или PCGToolset.PCGToolset.CreateGraph).",
                },
                "arguments_json": {
                    "type": "STRING",
                    "description": "JSON-строка с объектом аргументов инструмента (например, '{\"asset_path\": \"/Game/...\"}'). Если аргументов нет, передай '{}'.",
                },
            },
            "required": ["tool_name"],
        },
    },
    {
        "name": "epic_mcp_read_skill",
        "description": "Прочитать список или инструкцию встроенного навыка Epic UE 5.8 (ToolsetRegistry.AgentSkillToolset) перед изменением сложных графов.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "skill_name": {
                    "type": "STRING",
                    "description": "Путь или имя навыка из ListSkills (например, /Game/Skills/MySkill.MySkill_C). Оставь пустым, чтобы получить список доступных навыков.",
                },
            },
        },
    },
]


def validate_local_epic_mcp_url(raw_url: str | None) -> tuple[str, str, int]:
    candidate = (raw_url or EPIC_MCP_DEFAULT_URL).strip() or EPIC_MCP_DEFAULT_URL
    parsed = urllib.parse.urlsplit(candidate)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Epic MCP URL должен начинаться с http:// или https://: {candidate}")
    host = (parsed.hostname or "").strip().lower()
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError(
            f"Официальный Epic Unreal MCP не защищён токеном и должен использоваться строго на 127.0.0.1 (получен адрес: {host or 'пусто'})."
        )
    port = parsed.port or (443 if scheme == "https" else 80)
    return parsed.geturl(), host, int(port)


def probe_epic_mcp_status(
    epic_url: str | None = None,
    enabled: bool = True,
    timeout: float = 0.7,
    *,
    quiet_poll: bool = False,
) -> dict:
    started = time.perf_counter()
    log_lvl = logging.DEBUG if quiet_poll else logging.INFO
    try:
        clean_url, host, port = validate_local_epic_mcp_url(epic_url)
    except Exception as exc:
        res = {
            "enabled": bool(enabled),
            "status": "invalid_url",
            "url": str(epic_url or "").strip(),
            "port": 8000,
            "error": str(exc),
        }
        logger.log(log_lvl, "epic_probe status=%s %.3fs", res["status"], time.perf_counter() - started)
        return res
    if not enabled:
        res = {
            "enabled": False,
            "status": "disabled",
            "url": clean_url,
            "host": host,
            "port": port,
        }
        logger.log(log_lvl, "epic_probe status=%s %.3fs", res["status"], time.perf_counter() - started)
        return res
    probe_timeout = max(0.15, min(float(timeout or 0.7), 1.5))
    loopback_timeout = min(probe_timeout, 0.35) if host in ("localhost", "127.0.0.1", "::1") else probe_timeout
    hosts_to_try = ("127.0.0.1", "::1") if host == "localhost" else (host,)
    for candidate_host in hosts_to_try:
        try:
            with socket.create_connection((candidate_host, port), timeout=loopback_timeout):
                pass
            res = {
                "enabled": True,
                "status": "available",
                "url": clean_url,
                "host": host,
                "port": port,
            }
            logger.log(log_lvl, "epic_probe status=%s %.3fs", res["status"], time.perf_counter() - started)
            return res
        except OSError:
            continue
    res = {
        "enabled": True,
        "status": "offline",
        "url": clean_url,
        "host": host,
        "port": port,
    }
    logger.log(log_lvl, "epic_probe status=%s %.3fs", res["status"], time.perf_counter() - started)
    return res


def format_dual_channel_status(
    bridge_info: dict,
    epic_info: dict,
    expected_proto: int = 2,
    expected_rev: int = 4,
    bridge_channel_enabled: bool = True,
) -> str:
    if not epic_info.get("enabled") or epic_info.get("status") == "disabled":
        epic_part = "Epic MCP выкл"
    elif epic_info.get("status") == "invalid_url":
        epic_part = "Epic MCP ошибка URL"
    elif epic_info.get("status") in ("available", "ready"):
        epic_part = f"Epic MCP :{epic_info.get('port', 8000)}"
    else:
        epic_part = f"Epic MCP нет :{epic_info.get('port', 8000)}"

    st = bridge_info.get("status")
    if not bridge_channel_enabled or st == "disabled":
        if bridge_info.get("editor_running") or st == "bridge_ready":
            return f"UE 5.8: открыт (Мост выкл | {epic_part})"
        closed_parts: list[str] = ["Мост выкл"]
        if not epic_info.get("enabled") or epic_info.get("status") == "disabled":
            closed_parts.append("Epic MCP выкл")
        elif epic_info.get("status") in ("available", "ready"):
            closed_parts.append(f"Epic MCP :{epic_info.get('port', 8000)}")
        return "UE 5.8: закрыт" + (f" ({' | '.join(closed_parts)})" if closed_parts else "")

    if st == "bridge_ready":
        proto = int(bridge_info.get("protocol") or 1)
        rev = int(bridge_info.get("revision") or 1)
        port = bridge_info.get("port")
        if proto < expected_proto:
            bridge_part = f"обновите мост для MCP :{port}"
        elif rev < expected_rev:
            bridge_part = f"обновите и перезапустите UE :{port}"
        else:
            bridge_part = f"Мост v{proto}.{rev} :{port}"
        return f"UE 5.8: открыт ({bridge_part} | {epic_part})"
    if st == "editor_no_bridge":
        bridge_part = "перезапустите UE для моста" if bridge_info.get("installed") else "мост не установлен"
        return f"UE 5.8: открыт ({bridge_part} | {epic_part})"

    closed_parts = []
    if bridge_info.get("installed"):
        closed_parts.append("мост готов")
    if not epic_info.get("enabled") or epic_info.get("status") == "disabled":
        closed_parts.append("Epic MCP выкл")
    elif epic_info.get("status") in ("available", "ready"):
        closed_parts.append(f"Epic MCP :{epic_info.get('port', 8000)}")
    return "UE 5.8: закрыт" + (f" ({' | '.join(closed_parts)})" if closed_parts else "")


def maybe_record_epic_security_notice(base_dir: Path, epic_info: dict) -> str | None:
    if not epic_info.get("enabled") or epic_info.get("status") not in ("available", "ready"):
        return None
    settings = load_settings(base_dir)
    if settings.get("epic_mcp_notice_shown"):
        return None
    settings["epic_mcp_notice_shown"] = True
    write_json(base_dir / CONFIG_FILE, settings)
    return (
        f"ℹ Обнаружен официальный Epic Unreal MCP ({epic_info.get('url') or EPIC_MCP_DEFAULT_URL}). "
        "Памятка безопасности: этот встроенный канал UE 5.8 не защищён токеном авторизации и должен использоваться строго локально на 127.0.0.1."
    )


class EpicMcpError(RuntimeError):
    def __init__(self, message: str, http_status: int | None = None, rpc_code: int | None = None):
        super().__init__(message)
        self.http_status = http_status
        self.rpc_code = rpc_code


def _parse_mcp_sse_payload(raw_text: str, req_id: int | str | None = None) -> dict:
    events: list[dict] = []
    data_lines: list[str] = []

    def flush_event() -> None:
        if not data_lines:
            return
        joined = "\n".join(data_lines).strip()
        data_lines.clear()
        if not joined or joined == "[DONE]":
            return
        try:
            obj = json.loads(joined)
            if isinstance(obj, dict):
                events.append(obj)
        except (json.JSONDecodeError, ValueError, TypeError, RecursionError) as exc:
            logger.warning("epic_mcp_sse_event_parse_failed (%s) len=%d", type(exc).__name__, len(joined))

    for line in (raw_text or "").splitlines():
        clean = line.rstrip("\r")
        if clean == "":
            flush_event()
        elif clean.startswith(":"):
            continue
        elif clean.startswith("data:"):
            data_lines.append(clean[5:].lstrip(" "))
    flush_event()

    if not events:
        raise EpicMcpError("Сервер Epic Unreal MCP вернул пустой или некорректный SSE-ответ.")
    if req_id is not None:
        for ev in events:
            if ev.get("id") == req_id and ("result" in ev or "error" in ev):
                return ev
    for ev in reversed(events):
        if "result" in ev or "error" in ev:
            return ev
    return events[-1]


def _matches_epic_verb_prefix(raw_leaf: str, verbs: tuple[str, ...]) -> str | None:
    low_leaf = raw_leaf.lower()
    for verb in verbs:
        if low_leaf == verb or low_leaf.startswith(verb + "_"):
            return verb
        if low_leaf.startswith(verb) and len(raw_leaf) > len(verb):
            next_ch = raw_leaf[len(verb)]
            if next_ch.isupper() or not next_ch.isalpha():
                return verb
    return None


def classify_epic_mcp_tool_safety(tool_name: str, tool_meta: dict | None = None) -> tuple[bool, str]:
    raw = str(tool_name or "").strip()
    low = raw.lower()
    if not raw:
        return False, "empty_tool_name"
    toolset_full = raw.rsplit(".", 1)[0].lower() if "." in raw else ""
    toolset_leaf = toolset_full.rsplit(".", 1)[-1]
    raw_short = raw.rsplit(".", 1)[-1].rsplit(":", 1)[-1].rsplit("/", 1)[-1]

    if "programmatic" in toolset_full or "programmatictoolset" in low:
        return False, "programmatic_toolset_requires_confirmation"

    if isinstance(tool_meta, dict):
        ann = tool_meta.get("annotations") if isinstance(tool_meta.get("annotations"), dict) else {}
        if ann.get("readOnlyHint") is True:
            return True, "annotations.readOnlyHint=True"
        if ann.get("readOnlyHint") is False or ann.get("destructiveHint") is True:
            return False, "annotations.mutating_or_destructive"

    mutating_verbs = ("set", "add", "create", "delete", "remove", "update", "write", "modify", "clear", "rebuild")
    if toolset_leaf == "semanticsearchtoolset" or low == "semanticsearchtoolset":
        if not _matches_epic_verb_prefix(raw_short, mutating_verbs):
            return True, "SemanticSearchToolset"

    if toolset_leaf == "logstoolset" and _matches_epic_verb_prefix(raw_short, ("get",)):
        return True, "LogsToolset.get_*"

    matched_verb = _matches_epic_verb_prefix(raw_short, EPIC_MCP_READ_VERBS)
    if matched_verb:
        return True, f"read_prefix:{matched_verb}"

    return False, "mutating_or_unknown"


class EpicMcpClient:
    """Клиент Streamable HTTP для официального Epic Unreal MCP (http://127.0.0.1:8000/mcp)."""

    def __init__(self, endpoint_url: str = EPIC_MCP_DEFAULT_URL, timeout: float = 30.0):
        clean_url, _host, _port = validate_local_epic_mcp_url(endpoint_url)
        self.endpoint_url = clean_url
        self.timeout = float(timeout or 30.0)
        self._lock = threading.RLock()
        self._session_id: str | None = None
        self._initialized: bool = False
        self._rpc_id: int = 0
        self._server_info: dict = {}
        self._capabilities: dict = {}
        self._tools_cache: list[dict] | None = None
        self._tools_by_name: dict[str, dict] = {}
        self._described_tools: dict[str, dict] = {}
        self._toolset_of_tool: dict[str, str] = {}
        self._known_toolsets: set[str] = set()
        self._preloaded_context: str | None = None
        self._preloaded_ts: float = 0.0

    def reset_session(self) -> None:
        with self._lock:
            self._session_id = None
            self._initialized = False
            self._tools_cache = None
            self._tools_by_name.clear()
            self._toolset_of_tool.clear()
            self._known_toolsets.clear()
            self._described_tools.clear()
            self._preloaded_context = None
            self._preloaded_ts = 0.0
            _HTTP_KEEPALIVE_POOL.invalidate(self.endpoint_url)

    def _next_id(self) -> int:
        self._rpc_id += 1
        return self._rpc_id

    def _send_http(self, payload: dict, expect_response: bool = True, timeout: float | None = None) -> tuple[dict | None, str | None]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req_timeout = float(timeout or self.timeout)
        try:
            status, resp_headers, raw_bytes = _HTTP_KEEPALIVE_POOL.request(
                "POST",
                self.endpoint_url,
                body=data,
                headers=headers,
                timeout=req_timeout,
                stream_sse=expect_response,
                sse_req_id=payload.get("id"),
            )
        except (http.client.HTTPException, TimeoutError, OSError) as exc:
            raise EpicMcpError(
                f"Не удалось подключиться к Epic Unreal MCP ({self.endpoint_url}): {exc}"
            ) from exc

        resp_sid = (resp_headers.get("mcp-session-id") or "").strip() or None
        ctype = (resp_headers.get("content-type") or "").lower()
        if status >= 400:
            err_raw = raw_bytes.decode("utf-8", errors="replace")
            msg = err_raw.strip() or f"HTTP {status}"
            try:
                err_obj = json.loads(err_raw)
                if isinstance(err_obj, dict) and isinstance(err_obj.get("error"), dict):
                    msg = str(err_obj["error"].get("message") or msg)
            except (json.JSONDecodeError, ValueError, TypeError, RecursionError) as exc:
                logger.debug("epic_mcp_error_body_not_json status=%s (%s)", status, type(exc).__name__)
            raise EpicMcpError(f"Epic MCP HTTP {status}: {msg}", http_status=status)

        if not raw_bytes.strip():
            return (None if not expect_response else {}), resp_sid

        text = raw_bytes.decode("utf-8-sig", errors="replace")
        if "text/event-stream" in ctype or text.lstrip().startswith(("event:", "data:", ":")):
            parsed = _parse_mcp_sse_payload(text, payload.get("id"))
        else:
            try:
                parsed = json.loads(text)
            except Exception as exc:
                raise EpicMcpError(f"Некорректный JSON от Epic Unreal MCP: {text[:300]}") from exc
            if not isinstance(parsed, dict):
                raise EpicMcpError("Сервер Epic Unreal MCP вернул неожиданный формат ответа.")

        if isinstance(parsed.get("error"), dict):
            err_d = parsed["error"]
            raise EpicMcpError(
                str(err_d.get("message") or "Ошибка JSON-RPC Epic Unreal MCP"),
                rpc_code=err_d.get("code"),
            )
        return parsed, resp_sid

    def ensure_initialized(self) -> None:
        with self._lock:
            if self._initialized and self._session_id:
                return
            init_req = {
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "initialize",
                "params": {
                    "protocolVersion": EPIC_MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "ue-ai-agent", "version": APP_VERSION},
                },
            }
            resp, sid = self._send_http(init_req, expect_response=True, timeout=min(self.timeout, 15.0))
            if sid:
                self._session_id = sid
            result = (resp or {}).get("result") or {}
            if isinstance(result, dict):
                self._server_info = result.get("serverInfo") if isinstance(result.get("serverInfo"), dict) else {}
                self._capabilities = result.get("capabilities") if isinstance(result.get("capabilities"), dict) else {}

            notif_req = {
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
            }
            _, notif_sid = self._send_http(notif_req, expect_response=False, timeout=min(self.timeout, 10.0))
            if notif_sid and not self._session_id:
                self._session_id = notif_sid
            self._initialized = True

    def _rpc(self, method: str, params: dict | None = None, timeout: float | None = None, _retried: bool = False) -> dict:
        with self._lock:
            self.ensure_initialized()
            req_id = self._next_id()
            payload: dict = {"jsonrpc": "2.0", "id": req_id, "method": method}
            if params is not None:
                payload["params"] = params
            try:
                resp, sid = self._send_http(payload, expect_response=True, timeout=timeout)
                if sid:
                    self._session_id = sid
                res = (resp or {}).get("result")
                return res if isinstance(res, dict) else {}
            except EpicMcpError as exc:
                msg_low = str(exc).lower()
                is_stale_session = exc.http_status in (400, 404, 410) or (
                    "session" in msg_low and ("invalid" in msg_low or "expired" in msg_low or "not found" in msg_low or "unknown" in msg_low)
                )
                if is_stale_session and not _retried:
                    self.reset_session()
                    return self._rpc(method, params, timeout=timeout, _retried=True)
                raise

    def list_tools(self, force_refresh: bool = False) -> list[dict]:
        with self._lock:
            if self._tools_cache is not None and not force_refresh:
                return list(self._tools_cache)
            all_tools: list[dict] = []
            cursor: str | None = None
            for _page in range(50):
                params = {"cursor": cursor} if cursor else {}
                res = self._rpc("tools/list", params)
                batch = res.get("tools") or []
                for item in batch:
                    if isinstance(item, dict) and item.get("name"):
                        all_tools.append(item)
                next_cur = res.get("nextCursor")
                cursor = str(next_cur) if next_cur else None
                if not cursor:
                    break
            self._tools_cache = all_tools
            self._tools_by_name = {str(t["name"]): t for t in all_tools if t.get("name")}
            return list(all_tools)

    def _is_meta_toolset_server(self) -> bool:
        tools = self.list_tools()
        names = {str(t.get("name") or "") for t in tools}
        return {"list_toolsets", "describe_toolset", "call_tool"}.issubset(names)

    def _cache_described_items(self, raw_obj, toolset_hint: str = "") -> None:
        candidates: list[dict] = []
        resolved_ts = str(toolset_hint or "").strip()
        if isinstance(raw_obj, list):
            candidates = [x for x in raw_obj if isinstance(x, dict)]
        elif isinstance(raw_obj, dict):
            if raw_obj.get("name") and (isinstance(raw_obj.get("tools"), list) or isinstance(raw_obj.get("functions"), list)):
                resolved_ts = str(raw_obj.get("name") or resolved_ts).strip()
            if isinstance(raw_obj.get("tools"), list):
                candidates = [x for x in raw_obj["tools"] if isinstance(x, dict)]
            elif isinstance(raw_obj.get("functions"), list):
                candidates = [x for x in raw_obj["functions"] if isinstance(x, dict)]
            elif raw_obj.get("name"):
                candidates = [raw_obj]
        if resolved_ts:
            self._known_toolsets.add(resolved_ts)
        for td in candidates:
            nm = str(td.get("name") or "").strip()
            if not nm:
                continue
            self._described_tools[nm] = td
            if resolved_ts:
                self._toolset_of_tool[nm] = resolved_ts
                if "." not in nm:
                    full_nm = f"{resolved_ts}.{nm}"
                    self._described_tools[full_nm] = td
                    self._toolset_of_tool[full_nm] = resolved_ts

    def _normalize_call_result(self, rpc_res: dict) -> dict:
        is_error = bool(rpc_res.get("isError", False))
        texts: list[str] = []
        image_payload: dict | None = None
        for item in rpc_res.get("content") or []:
            if not isinstance(item, dict):
                continue
            ctype = str(item.get("type") or "")
            if ctype == "text" and item.get("text") is not None:
                texts.append(str(item["text"]))
            elif ctype == "image" and item.get("data"):
                image_payload = {
                    "mimeType": str(item.get("mimeType") or "image/png"),
                    "data": str(item["data"]),
                }
        structured = rpc_res.get("structuredContent")
        combined_text = "\n".join(texts).strip()
        parsed_data = structured
        if parsed_data is None and combined_text:
            try:
                parsed_data = json.loads(combined_text)
            except (json.JSONDecodeError, ValueError, TypeError, RecursionError) as exc:
                logger.debug("epic_mcp_result_not_json (%s) len=%d", type(exc).__name__, len(combined_text))

        out: dict = {"ok": not is_error}
        if parsed_data is not None:
            out["data"] = parsed_data
        elif combined_text:
            out["text"] = combined_text[:28000]
        if is_error:
            out["error"] = combined_text[:2000] or "Инструмент Epic Unreal MCP вернул ошибку."
        if image_payload is not None:
            out["image"] = image_payload
        return out

    def raw_call_tool(self, name: str, arguments: dict | None = None, timeout: float | None = None) -> dict:
        rpc_res = self._rpc("tools/call", {"name": name, "arguments": arguments or {}}, timeout=timeout)
        return self._normalize_call_result(rpc_res)

    def get_tool_meta(self, tool_name: str) -> dict | None:
        with self._lock:
            self.list_tools()
            if tool_name in self._described_tools:
                return self._described_tools[tool_name]
            if tool_name in self._tools_by_name:
                return self._tools_by_name[tool_name]
            short = tool_name.rsplit(".", 1)[-1]
            return self._described_tools.get(short) or self._tools_by_name.get(short)

    def list_toolsets_summary(self, filter_text: str = "") -> dict:
        flt = str(filter_text or "").strip().lower()
        tools = self.list_tools()
        if self._is_meta_toolset_server():
            meta_def = self._tools_by_name.get("list_toolsets") or {}
            props = (meta_def.get("inputSchema") or {}).get("properties") or {}
            call_args: dict = {}
            if flt:
                for key in ("filter", "query", "pattern", "search"):
                    if key in props:
                        call_args[key] = filter_text.strip()
                        break
            res = self.raw_call_tool("list_toolsets", call_args)
            if not res.get("ok"):
                return res
            data = res.get("data")
            if flt and data is not None:
                if isinstance(data, list):
                    filtered = [x for x in data if flt in json.dumps(x, ensure_ascii=False).lower()]
                    res["data"] = filtered
                elif isinstance(data, dict) and isinstance(data.get("toolsets"), list):
                    res["data"] = {
                        **data,
                        "toolsets": [x for x in data["toolsets"] if flt in json.dumps(x, ensure_ascii=False).lower()],
                    }
            elif flt and isinstance(res.get("text"), str):
                lines = [ln for ln in res["text"].splitlines() if flt in ln.lower()]
                res["text"] = "\n".join(lines) if lines else f"По фильтру '{filter_text}' ничего не найдено."
            res["mode"] = "meta_toolsets"
            return res

        groups: dict[str, list[dict]] = {}
        for td in tools:
            name = str(td.get("name") or "")
            desc = str(td.get("description") or "")
            if flt and flt not in name.lower() and flt not in desc.lower():
                continue
            toolset = name.split(".", 1)[0] if "." in name else (
                str((td.get("annotations") or {}).get("category") or td.get("toolset") or "General")
            )
            ro, _why = classify_epic_mcp_tool_safety(name, td)
            groups.setdefault(toolset, []).append(
                {
                    "name": name,
                    "readOnly": ro,
                    "summary": desc.splitlines()[0][:140] if desc else "",
                }
            )
        return {
            "ok": True,
            "mode": "direct_tools",
            "toolsets_count": len(groups),
            "toolsets": {k: {"count": len(v), "tools": v[:40]} for k, v in sorted(groups.items())},
        }

    def describe_toolset(self, toolset_or_tools: str) -> dict:
        raw_req = str(toolset_or_tools or "").strip()
        if not raw_req:
            return {"ok": False, "error": "Укажите имя toolset'а или инструментов."}
        items = [x.strip() for x in raw_req.split(",") if x.strip()][:8]
        tools = self.list_tools()

        def _parent_toolset_candidate(name: str) -> str:
            clean = str(name or "").strip()
            if "." not in clean:
                return ""
            return clean.rsplit(".", 1)[0].strip()

        if not self._is_meta_toolset_server():
            def _match_direct_tools(query: str) -> list[dict]:
                q = query.lower()
                found: list[dict] = []
                for td in tools:
                    nm = str(td.get("name") or "")
                    low_nm = nm.lower()
                    toolset = low_nm.split(".", 1)[0] if "." in low_nm else ""
                    if q == low_nm or q == toolset or low_nm.startswith(q + "."):
                        found.append(td)
                return found

            matched: list[dict] = []
            seen_names: set[str] = set()
            fallbacks: list[dict[str, str]] = []
            for item in items:
                found_tds = _match_direct_tools(item)
                if not found_tds:
                    parent = _parent_toolset_candidate(item)
                    if parent and parent != item:
                        parent_tds = _match_direct_tools(parent)
                        if parent_tds:
                            found_tds = parent_tds
                            fallbacks.append({"from": item, "resolved_toolset": parent})
                for td in found_tds:
                    nm = str(td.get("name") or "")
                    if not nm or nm in seen_names:
                        continue
                    seen_names.add(nm)
                    matched.append(
                        {
                            "name": nm,
                            "description": td.get("description") or "",
                            "annotations": td.get("annotations") or {},
                            "inputSchema": td.get("inputSchema") or {},
                        }
                    )
                    self._described_tools[nm] = td
            if not matched:
                return {"ok": False, "error": f"Toolset или инструменты не найдены: {raw_req}"}
            out: dict = {"ok": True, "mode": "direct_tools", "count": len(matched), "tools": matched}
            if len(fallbacks) == 1 and len(items) == 1:
                fb = fallbacks[0]
                out["fallback_from"] = fb["from"]
                out["resolved_toolset"] = fb["resolved_toolset"]
                out["note"] = (
                    f"Инструмент или toolset '{fb['from']}' не найден; "
                    f"автоматически описан родительский toolset '{fb['resolved_toolset']}'."
                )
            elif fallbacks:
                out["fallbacks"] = fallbacks
            return out

        meta_def = self._tools_by_name.get("describe_toolset") or {}
        schema = meta_def.get("inputSchema") or {}
        props = schema.get("properties") or {}
        req_fields = list(schema.get("required") or [])
        arr_key = next((k for k in ("toolsets", "tools", "names") if k in props), None)
        str_key = next((k for k in ("toolset", "toolset_name", "name", "tool", "query") if k in props), None)

        def _call_single_describe(target: str) -> dict:
            if str_key:
                call_payload = {str_key: target}
            elif arr_key:
                call_payload = {arr_key: [target]}
            else:
                call_payload = {(req_fields[0] if req_fields else "toolset"): target}
            try:
                return self.raw_call_tool("describe_toolset", call_payload)
            except EpicMcpError as exc:
                if exc.rpc_code is not None and exc.http_status is None:
                    return {"ok": False, "error": str(exc)}
                raise

        def _describe_one_with_fallback(item: str) -> dict:
            res = _call_single_describe(item)
            if res.get("ok"):
                if res.get("data") is not None:
                    self._cache_described_items(res["data"], toolset_hint=item)
                return res
            parent = _parent_toolset_candidate(item)
            if parent and parent != item:
                fb_res = _call_single_describe(parent)
                if fb_res.get("ok"):
                    if fb_res.get("data") is not None:
                        self._cache_described_items(fb_res["data"], toolset_hint=parent)
                    return {
                        **fb_res,
                        "fallback_from": item,
                        "resolved_toolset": parent,
                        "note": (
                            f"Передано имя инструмента '{item}'; "
                            f"автоматически описан родительский toolset '{parent}'."
                        ),
                    }
                first_err = str(res.get("error") or "").strip()
                second_err = str(fb_res.get("error") or "").strip()
                err_msg = second_err or first_err or f"Toolset '{item}' (и родительский '{parent}') не найден."
                if first_err and second_err and first_err != second_err:
                    err_msg = f"{first_err} | Авто-фолбэк '{parent}': {second_err}"
                return {
                    **fb_res,
                    "ok": False,
                    "fallback_tried": parent,
                    "error": err_msg,
                }
            return res

        if len(items) > 1 and arr_key:
            res = self.raw_call_tool("describe_toolset", {arr_key: items})
            if res.get("ok"):
                if res.get("data") is not None:
                    self._cache_described_items(res["data"])
                return res
            if not any("." in it for it in items):
                return res

        combined: list[dict] = []
        for item in items:
            item_res = _describe_one_with_fallback(item)
            if len(items) == 1:
                return item_res
            combined.append({"query": item, **item_res})
        any_ok = any(bool(r.get("ok")) for r in combined)
        out_batch: dict = {"ok": any_ok, "results": combined}
        if not any_ok:
            first_err = next((str(r.get("error") or "").strip() for r in combined if r.get("error")), "")
            if first_err:
                out_batch["error"] = first_err
        return out_batch


    def call_epic_tool(self, tool_name: str, arguments: dict | None = None, timeout: float | None = None) -> dict:
        clean_name = str(tool_name or "").strip()
        if not clean_name:
            return {"ok": False, "error": "Укажите имя инструмента Epic MCP."}
        args_dict = arguments if isinstance(arguments, dict) else {}
        self.list_tools()

        if clean_name in self._tools_by_name or not self._is_meta_toolset_server():
            return self.raw_call_tool(clean_name, args_dict, timeout=timeout)

        meta_def = self._tools_by_name.get("call_tool") or {}
        schema = meta_def.get("inputSchema") or {}
        props = schema.get("properties") or {}

        name_key = next((k for k in ("tool_name", "name", "tool") if k in props), "name")
        args_key = next((k for k in ("arguments", "args", "parameters", "params", "input") if k in props), "arguments")
        toolset_key = next((k for k in ("toolset_name", "toolset") if k in props), None)

        payload_args: dict = {}
        known_ts = self._toolset_of_tool.get(clean_name)
        if toolset_key:
            if known_ts:
                fn_part = clean_name[len(known_ts) + 1:] if clean_name.startswith(known_ts + ".") else clean_name.rsplit(".", 1)[-1]
                payload_args[toolset_key] = known_ts
                payload_args[name_key] = fn_part
            elif "." in clean_name:
                ts_part, fn_part = clean_name.rsplit(".", 1)
                payload_args[toolset_key] = ts_part
                payload_args[name_key] = fn_part
            else:
                payload_args[name_key] = clean_name
        else:
            payload_args[name_key] = clean_name

        if str(props.get(args_key, {}).get("type") or "").lower() == "string":
            payload_args[args_key] = json.dumps(args_dict, ensure_ascii=False)
        else:
            payload_args[args_key] = args_dict

        return self.raw_call_tool("call_tool", payload_args, timeout=timeout)

    def read_skill(self, skill_name: str = "") -> dict:
        target_skill = str(skill_name or "").strip()
        self.list_tools()

        def _collect_skill_tools() -> list[dict]:
            seen_names: set[str] = set()
            collected: list[dict] = []
            for source in (self._tools_by_name, self._described_tools):
                for td in source.values():
                    nm = str(td.get("name") or "").strip()
                    if not nm or nm in seen_names:
                        continue
                    if "skill" in nm.lower():
                        seen_names.add(nm)
                        collected.append(td)
            agent_tools = [t for t in collected if "agentskill" in str(t.get("name") or "").lower()]
            return agent_tools or collected

        skill_tools = _collect_skill_tools()
        if not skill_tools and self._is_meta_toolset_server():
            for ts_cand in ("ToolsetRegistry.AgentSkillToolset", "AgentSkillToolset"):
                desc_res = self.describe_toolset(ts_cand)
                if desc_res.get("ok"):
                    break
            skill_tools = _collect_skill_tools()
        if not skill_tools:
            return {
                "ok": False,
                "error": "Встроенный набор навыков AgentSkillToolset не обнаружен на сервере Epic Unreal MCP.",
            }

        if not target_skill:
            list_td = next(
                (t for t in skill_tools if "list" in str(t.get("name") or "").lower()),
                None,
            )
            if list_td is not None:
                return self.call_epic_tool(str(list_td["name"]), {})
            return {
                "ok": True,
                "available_skill_tools": [str(t.get("name")) for t in skill_tools],
            }

        read_td = next(
            (
                t for t in skill_tools
                if any(k in str(t.get("name") or "").lower() for k in ("read", "get", "load", "fetch"))
                and "list" not in str(t.get("name") or "").lower()
            ),
            skill_tools[0],
        )
        schema = read_td.get("inputSchema") or {}
        props = schema.get("properties") or {}
        req_fields = list(schema.get("required") or [])
        arg_key = next((k for k in ("skillPaths", "skill_paths", "skill_name", "name", "skill", "id") if k in props), None)
        if not arg_key:
            arg_key = req_fields[0] if req_fields else "skill_name"
        prop_type = str((props.get(arg_key) or {}).get("type") or "").lower()
        if prop_type == "array":
            arg_val = [x.strip() for x in target_skill.split(",") if x.strip()] or [target_skill]
        else:
            arg_val = target_skill
        return self.call_epic_tool(str(read_td["name"]), {arg_key: arg_val})

    def get_preloaded_context(self, ttl: float = 120.0) -> str:
        with self._lock:
            if self._preloaded_context is not None and (time.monotonic() - self._preloaded_ts) < ttl:
                return self._preloaded_context

            started = time.perf_counter()
            sections: list[str] = []
            ts_res = self.list_toolsets_summary()
            ts_lines: list[str] = []
            if ts_res.get("ok"):
                data = ts_res.get("data")
                if isinstance(data, list):
                    for item in data[:40]:
                        if isinstance(item, dict):
                            nm = str(item.get("name") or "").strip()
                            desc = str(item.get("description") or "").splitlines()[0][:90] if item.get("description") else ""
                            if nm:
                                ts_lines.append(f"  - {nm}" + (f": {desc}" if desc else ""))
                        elif isinstance(item, str) and item.strip():
                            ts_lines.append(f"  - {item.strip()}")
                elif isinstance(data, dict):
                    if isinstance(data.get("toolsets"), list):
                        for item in data["toolsets"][:40]:
                            if isinstance(item, dict):
                                nm = str(item.get("name") or "").strip()
                                desc = str(item.get("description") or "").splitlines()[0][:90] if item.get("description") else ""
                                if nm:
                                    ts_lines.append(f"  - {nm}" + (f": {desc}" if desc else ""))
                            elif isinstance(item, str) and item.strip():
                                ts_lines.append(f"  - {item.strip()}")
                    elif isinstance(data.get("toolsets"), dict):
                        for nm, info in list(data["toolsets"].items())[:40]:
                            cnt = info.get("count", "") if isinstance(info, dict) else ""
                            ts_lines.append(f"  - {nm}" + (f" ({cnt} инстр.)" if cnt != "" else ""))
                elif isinstance(ts_res.get("text"), str) and ts_res["text"].strip():
                    for ln in ts_res["text"].splitlines()[:30]:
                        if ln.strip():
                            ts_lines.append(f"  {ln.strip()[:120]}")
            if ts_lines:
                sections.append("Toolset'ы Epic MCP:\n" + "\n".join(ts_lines)[:2200])

            skills_res: dict = {}
            try:
                skills_res = self.read_skill("")
            except Exception as exc:
                logger.warning("epic_preload_read_skills_failed (%s)", type(exc).__name__)
            if skills_res.get("ok"):
                sdata = skills_res.get("data")
                skill_names: list[str] = []
                if isinstance(sdata, dict):
                    rv = sdata.get("returnValue") if isinstance(sdata.get("returnValue"), dict) else None
                    if rv is not None:
                        skill_names = [str(k) for k in list(rv.keys())[:40]]
                    elif isinstance(sdata.get("skills"), list):
                        skill_names = [str(x) for x in sdata["skills"][:40]]
                elif isinstance(sdata, list):
                    skill_names = [str(x) for x in sdata[:40]]
                if skill_names:
                    sections.append("Навыки AgentSkillToolset: " + ", ".join(skill_names)[:1400])

            result_text = ""
            if sections:
                result_text = (
                    "Предзагруженный каталог Epic Unreal MCP (используй эти имена сразу в epic_mcp_describe_toolset / epic_mcp_read_skill без лишнего шага обзора):\n"
                    + "\n".join(sections)
                )
            self._preloaded_context = result_text
            self._preloaded_ts = time.monotonic()
            logger.info(
                "epic_preload %.2fs sections=%d chars=%d",
                time.perf_counter() - started,
                len(sections),
                len(result_text),
            )
            return result_text


_EPIC_MCP_CLIENTS_LOCK = threading.Lock()
_EPIC_MCP_CLIENTS: dict[str, EpicMcpClient] = {}


def get_epic_mcp_client(epic_url: str | None = None) -> EpicMcpClient:
    clean_url, _host, _port = validate_local_epic_mcp_url(epic_url)
    with _EPIC_MCP_CLIENTS_LOCK:
        client = _EPIC_MCP_CLIENTS.get(clean_url)
        if client is None:
            client = EpicMcpClient(clean_url)
            _EPIC_MCP_CLIENTS[clean_url] = client
        return client


def build_compact_mcp_context(root: Path) -> str:
    paths = list_project_context_paths(root)
    lines = [
        "Файлы проекта (читай нужные через project_read_file):",
        *(f"- {p}" for p in paths[:200]),
    ]
    for fp in [*sorted(root.glob("*.uproject")), root / "AGENTS.md", root / SUMMARY_REL_PATH]:
        if fp.is_file() and not is_reparse_or_link(fp):
            try:
                rel = fp.relative_to(root).as_posix()
                txt = fp.read_text(encoding="utf-8-sig", errors="replace")[:8000]
                lines.append(f"\n=== {rel} ===\n{txt}")
            except (OSError, ValueError) as exc:
                logger.warning("compact_mcp_context_read_failed file=%s (%s)", fp.name, type(exc).__name__, exc_info=True)
    return "\n".join(lines)


def _strip_bridge_tool_for_gemini(tool_item: dict) -> dict:
    return {
        "name": str(tool_item["name"]),
        "description": str(tool_item.get("description") or ""),
        "parameters": tool_item.get("parameters") or {"type": "OBJECT", "properties": {}},
    }


def _collect_mcp_function_declarations(
    root: Path,
    base_dir: Path,
    epic_enabled: bool = True,
    epic_url: str = EPIC_MCP_DEFAULT_URL,
    bridge_enabled: bool = True,
) -> tuple[list[dict], dict, dict]:
    if bridge_enabled:
        probe = probe_ue_bridge_status(root, base_dir)
    else:
        installed = (root.resolve() / "Content" / "Python" / "ue_editor_bridge.py").is_file()
        probe = {"enabled": False, "status": "disabled", "installed": installed}
    epic_probe = probe_epic_mcp_status(epic_url, enabled=epic_enabled)
    decls = [dict(t) for t in LOCAL_MCP_TOOL_DECLARATIONS]
    bridge_ready = bool(bridge_enabled) and probe.get("status") == "bridge_ready" and int(probe.get("protocol") or 1) >= 2
    if bridge_ready:
        try:
            bridge_tools = list_bridge_tools(root, base_dir, probe=probe)
            decls.extend(_strip_bridge_tool_for_gemini(t) for t in bridge_tools)
        except Exception as exc:
            logger.warning("bridge_list_tools_failed (%s)", type(exc).__name__, exc_info=True)
            bridge_ready = False
    if not bridge_ready:
        # Even when bridge is disabled, offline, or outdated, keep ue_get_output_log available via local fallback
        decls.append(
            {
                "name": "ue_get_output_log",
                "description": "Прочитать последние строки свежего лога редактора UE (Saved/Logs).",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "max_lines": {"type": "INTEGER", "description": "Сколько строк вернуть (по умолчанию 80)."},
                    },
                },
            }
        )
    if epic_probe.get("enabled") and epic_probe.get("status") in ("available", "ready"):
        decls.extend(dict(t) for t in EPIC_MCP_TOOL_DECLARATIONS)
    return decls, probe, epic_probe


def _sleep_cancellable(seconds: float, cancel_event: threading.Event | None) -> bool:
    deadline = time.time() + max(0.0, seconds)
    while time.time() < deadline:
        if cancel_event is not None and cancel_event.is_set():
            return False
        time.sleep(min(0.2, max(0.0, deadline - time.time())))
    return not (cancel_event is not None and cancel_event.is_set())


def _compact_tool_result_dict(res: dict, max_chars: int = 1200) -> dict:
    try:
        raw_str = json.dumps(res, ensure_ascii=False)
    except (TypeError, ValueError, OverflowError) as exc:
        logger.debug("compact_tool_result_json_failed (%s)", type(exc).__name__)
        return {"ok": bool(res.get("ok")), "_compacted": True, "summary_preview": str(res)[:320]}
    if len(raw_str) <= max_chars:
        return res

    compact: dict = {"ok": bool(res.get("ok")), "_compacted": True}
    for key in (
        "mode",
        "path",
        "asset_path",
        "package_path",
        "count",
        "returned",
        "total_in_level",
        "toolsets_count",
        "resolved_toolset",
        "fallback_from",
        "staged_files",
        "blocked_files",
        "already_enabled",
        "enabled",
        "file",
    ):
        if key in res and res[key] is not None:
            compact[key] = res[key]
    if res.get("error"):
        compact["error"] = str(res["error"])[:300]
    if res.get("note"):
        compact["note"] = str(res["note"])[:220]
    compact["summary_preview"] = raw_str[:420] + "... [сжато для ускорения; при необходимости запросите повторно]"
    return compact


def compact_mcp_turn_contents(
    turn_contents: list[dict],
    keep_recent_tool_turns: int = 2,
    max_old_chars: int = 1200,
) -> list[dict]:
    """Сжимает устаревшие ответы инструментов и скриншоты, сохраняя последние шаги и пары functionCall/Response."""
    keep_n = max(1, int(keep_recent_tool_turns or 2))
    tool_turn_indices: list[int] = []
    for idx, item in enumerate(turn_contents or []):
        if not isinstance(item, dict) or item.get("role") != "user":
            continue
        parts = item.get("parts") or []
        if any(isinstance(p, dict) and "functionResponse" in p for p in parts):
            tool_turn_indices.append(idx)

    if len(tool_turn_indices) <= keep_n:
        return list(turn_contents)

    old_indices = set(tool_turn_indices[:-keep_n])
    rank_by_index = {t_idx: rank + 1 for rank, t_idx in enumerate(tool_turn_indices)}
    projected: list[dict] = []

    for idx, item in enumerate(turn_contents):
        if idx not in old_indices:
            projected.append(item)
            continue

        step_rank = rank_by_index.get(idx, 1)
        new_parts: list[dict] = []
        for part in item.get("parts") or []:
            if not isinstance(part, dict):
                new_parts.append(part)
                continue
            if "inlineData" in part:
                new_parts.append(
                    {
                        "text": f"[Скриншот вьюпорта с раннего шага #{step_rank} опущен для ускорения; при необходимости сделайте новый снимок]"
                    }
                )
            elif "functionResponse" in part and isinstance(part["functionResponse"], dict):
                fr = part["functionResponse"]
                resp_obj = fr.get("response") if isinstance(fr.get("response"), dict) else {}
                result_val = resp_obj.get("result")
                if isinstance(result_val, dict):
                    compact_res = _compact_tool_result_dict(result_val, max_chars=max_old_chars)
                    new_parts.append(
                        {
                            "functionResponse": {
                                "name": fr.get("name", ""),
                                "response": {**resp_obj, "result": compact_res},
                            }
                        }
                    )
                else:
                    new_parts.append(part)
            else:
                new_parts.append(part)
        projected.append({"role": "user", "parts": new_parts})

    return projected


def request_gemini_mcp_loop(
    api_key: str,
    model: str,
    project_name: str,
    proj_root: Path,
    base_dir: Path,
    history: list[dict],
    message: str,
    allow_build: bool,
    attachments: list[dict] | None = None,
    thinking_enabled: bool = True,
    thinking_effort: str = "MEDIUM",
    url_pages: list[dict] | None = None,
    url_errors: list[dict] | None = None,
    mcp_policy: str = "confirm_writes",
    max_steps: int = MCP_DEFAULT_MAX_STEPS,
    on_step=None,
    confirm_fn=None,
    cancel_event: threading.Event | None = None,
    endpoint_base: str = "https://generativelanguage.googleapis.com/v1beta",
    epic_mcp_enabled: bool | None = None,
    epic_mcp_url: str | None = None,
    bridge_channel_enabled: bool | None = None,
) -> dict:
    clean_base = (endpoint_base or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
    url = f"{clean_base}/models/{model}:generateContent"
    if _ACTIVE_MASKING_FILTER is not None and api_key:
        _ACTIVE_MASKING_FILTER.add_secret(api_key)
    cur_settings = load_settings(base_dir)
    if bridge_channel_enabled is None:
        bridge_channel_enabled = bool(cur_settings.get("mcp_channel_bridge", True))
    if epic_mcp_enabled is None:
        epic_mcp_enabled = bool(cur_settings.get("epic_mcp_enabled", True))
    if epic_mcp_url is None:
        epic_mcp_url = str(cur_settings.get("epic_mcp_url") or EPIC_MCP_DEFAULT_URL)

    tool_decls, bridge_probe, epic_probe = _collect_mcp_function_declarations(
        proj_root,
        base_dir,
        epic_enabled=bool(epic_mcp_enabled),
        epic_url=epic_mcp_url,
        bridge_enabled=bool(bridge_channel_enabled),
    )
    bridge_st = bridge_probe.get("status")
    bridge_proto = int(bridge_probe.get("protocol") or 1)
    bridge_ready = bool(bridge_channel_enabled) and bridge_st == "bridge_ready" and bridge_proto >= 2
    if not bridge_channel_enabled or bridge_st == "disabled":
        bridge_note = (
            "Канал 1 (Мост UE 5.8) ВЫКЛЮЧЕН пользователем в настройках (mcp_channel_bridge=false). "
            "Инструменты моста ue_* не подключены и не должны вызываться; для чтения логов Saved/Logs доступен локальный ue_get_output_log, а для проекта — project_*."
        )
    elif bridge_ready:
        bridge_note = f"Канал 1 (Мост UE 5.8 v{bridge_proto}) ПОДКЛЮЧЁН (127.0.0.1:{bridge_probe.get('port')}). Доступны ue_* инструменты: сцена, сплайны, GeometryScript, PCG, анимации, Sequencer и скриншоты вьюпорта."
    elif bridge_st == "bridge_ready":
        bridge_note = "Канал 1 (Мост UE 5.8) подключён по старому протоколу v1. Для инструментов ue_* нужно нажать «Установить мост UE» и перезапустить Unreal Editor."
    elif bridge_st == "editor_no_bridge":
        bridge_note = "Канал 1 (Мост UE 5.8): Unreal Editor открыт, но мост не отвечает. Подскажи пользователю нажать «Установить мост UE» и перезапустить редактор."
    else:
        bridge_note = "Канал 1 (Мост UE 5.8): редактор закрыт или мост не активен. Доступно чтение файлов проекта, логов Saved/Logs и подготовка патчей кода (project_propose_patch)."

    epic_catalog_note = ""
    if not epic_probe.get("enabled") or epic_probe.get("status") == "disabled":
        epic_note = "Канал 2 (Epic Unreal MCP) ВЫКЛЮЧЕН пользователем в настройках (epic_mcp_enabled=false). Инструменты epic_mcp_* не подключены и не должны вызываться."
    elif epic_probe.get("status") == "invalid_url":
        epic_note = f"Канал 2 (Epic Unreal MCP): некорректный адрес ({epic_probe.get('error')})."
    elif epic_probe.get("status") in ("available", "ready"):
        epic_note = (
            f"Канал 2 (Epic Unreal MCP) ПОДКЛЮЧЁН ({epic_probe.get('url')}). "
            "Доступны мета-инструменты epic_mcp_list_toolsets, epic_mcp_describe_toolset, epic_mcp_call_tool и epic_mcp_read_skill."
        )
        try:
            epic_catalog_note = get_epic_mcp_client(epic_mcp_url).get_preloaded_context()
        except Exception as exc:
            logger.warning("epic_preload_failed (%s)", type(exc).__name__)
    else:
        epic_note = (
            f"Канал 2 (Epic Unreal MCP {epic_probe.get('url')}) сейчас недоступен (порт закрыт или плагины Unreal MCP / Toolset Registry не включены в UE 5.8)."
        )

    rule1 = (
        "1. Канал 1 (ue_*): используй для процедурной геометрии GeometryScript (ue_geometry_create_mesh), сплайнов (ue_spline_create_or_update), скриншотов вьюпорта (ue_capture_viewport), чтения логов Saved/Logs (ue_get_output_log), базовых операций с акторами уровня и запуска кастомных Python-скриптов. НЕ используй клики по UI редактора через SlateInspectorToolset для задач, которые решаются прямым API."
        if bridge_channel_enabled
        else "1. Канал 1 (Мост UE) ВЫКЛЮЧЕН: инструменты моста ue_* отключены (не пытайся их вызывать). Для чтения логов Saved/Logs используй локальный ue_get_output_log, а для работы с файлами — project_*."
    )
    rule2 = (
        "2. Канал 2 (epic_mcp_*): используй для работы с графами (PCG, Niagara, Material, UMG, ControlRig, Blueprint), Sequencer, SemanticSearchToolset и встроенных toolset'ов UE 5.8. Перед правкой сложных графов прочти профильный навык через epic_mcp_read_skill и узнай точные схемы инструментов через epic_mcp_describe_toolset (или epic_mcp_list_toolsets, если нужного имени нет в предзагруженном каталоге). В epic_mcp_call_tool передавай аргументы в поле arguments_json как валидный JSON-объект."
        if epic_mcp_enabled
        else "2. Канал 2 (Epic Unreal MCP) ВЫКЛЮЧЕН: инструменты epic_mcp_* отключены и не должны вызываться."
    )

    geom_enabled = check_uproject_plugin_enabled(proj_root, "GeometryScripting")
    system_text = (
        "Ты — старший разработчик Unreal Engine 5.8, работающий в агентном MCP-режиме с прямым доступом к инструментам проекта и настроенным локальным каналам редактора UE 5.8.\n"
        f"{bridge_note}\n"
        f"{epic_note}\n"
        + (f"{epic_catalog_note}\n" if epic_catalog_note else "")
        + f"Плагин GeometryScripting в *.uproject: {'включён' if geom_enabled else 'не включён'}.\n"
        f"Политика выполнения: {'confirm_writes (изменяющие действия в сцене, графах и ассетах подтверждаются пользователем)' if mcp_policy == 'confirm_writes' else 'auto_scene (изменения в сцене и графах идут сразу с Ctrl+Z транзакциями)'}.\n\n"
        "Маршрутизация инструментов и правила работы:\n"
        f"{rule1}\n"
        f"{rule2}\n"
        "3. Правка файлов C++ / скриптов / конфигов / документации (Source/, Config/, Scripts/, Docs/): всегда вызывай project_propose_patch — правки попадут в diff и применятся только после нажатия пользователем кнопки «Применить».\n"
        "4. Не выдумывай пути ассетов, имена акторов или имена Epic MCP инструментов — всегда проверяй их доступными инструментами.\n"
        "5. Грациозная деградация: если нужный канал UE 5.8 отключён пользователем или редактор закрыт, опирайся только на доступные инструменты и честно подскажи пользователю, какую галочку канала или плагин нужно включить.\n"
        "6. Отвечай пользователю ясно, по делу и на русском языке.\n"
        "7. Пакетирование и скорость: объединяй независимые вызовы чтения и описания в один шаг (например, несколько project_read_file, ue_get_level_actors и epic_mcp_describe_toolset через запятую 'A, B' в одном ответе). Если toolset или навык уже есть в предзагруженном каталоге выше, сразу вызывай epic_mcp_describe_toolset / epic_mcp_read_skill без лишнего шага epic_mcp_list_toolsets."
    )

    turn_contents: list[dict] = []
    recent_mcp_hist = history[-CHAT_CONTEXT_TURNS:]
    older_mcp_cutoff = max(0, len(recent_mcp_hist) - 2)
    for idx, item in enumerate(recent_mcp_hist):
        role = item.get("role")
        if role not in ("user", "model"):
            continue
        txt = (item.get("text") or "").strip()
        if not txt:
            continue
        if idx < older_mcp_cutoff and len(txt) > 3000:
            txt = txt[:3000] + "\n[... предыдущий ответ сокращён ...]"
        item_mode = (item.get("mode") or "mcp").upper()
        if role == "user":
            att_note = f"\n[Вложения: {', '.join(item.get('attachments', []))}]" if item.get("attachments") else ""
            turn_contents.append({"role": "user", "parts": [{"text": f"[Режим: {item_mode}] {txt}{att_note}"}]})
        else:
            extra = f"\n(Предложены файлы: {', '.join(item.get('paths', []))})" if item.get("paths") else ""
            turn_contents.append({"role": "model", "parts": [{"text": txt + extra}]})

    compact_ctx = build_compact_mcp_context(proj_root)
    user_text = (
        f"[Текущий режим: MCP (агент редактора)]\n"
        f"Проект: {project_name}\n"
        f"Сборка UE 5.8 разрешена: {'Да' if allow_build else 'Нет'}\n"
        f"Сообщение пользователя: {message}\n\n"
        f"{compact_ctx}"
    )
    user_parts: list[dict] = [{"text": user_text}]
    for page in url_pages or []:
        user_parts.append(
            {
                "text": (
                    f"=== СОДЕРЖИМОЕ ПО ССЫЛКЕ ({page['title']} | {page['url']}) ===\n"
                    f"{page['text']}"
                )
            }
        )
    if url_errors:
        err_lines = "\n".join(f"- {e['url']}: {e['reason']}" for e in url_errors)
        user_parts.append({"text": f"=== ССЫЛКИ, КОТОРЫЕ НЕ УДАЛОСЬ ЗАГРУЗИТЬ ===\n{err_lines}"})
    for att in attachments or []:
        if att.get("kind") == "binary":
            user_parts.append({"inlineData": {"mimeType": att["mime"], "data": att["b64"]}})
        else:
            user_parts.append({"text": f"=== ПРИКРЕПЛЁННЫЙ ФАЙЛ ({att['name']}) ===\n{att['text']}"})
    turn_contents.append({"role": "user", "parts": user_parts})

    gen_cfg: dict = {}
    thinking_cfg = resolve_mcp_thinking_config(model, thinking_enabled)
    if thinking_cfg is not None:
        gen_cfg["thinkingConfig"] = thinking_cfg

    req_timeout = 180
    limit_steps = max(1, min(int(max_steps or MCP_DEFAULT_MAX_STEPS), 30))

    proposed_changes: list[dict] = []
    build_recommended = False
    tool_log: list[str] = []
    last_text = ""

    def emit_step(step_num: int, label: str) -> None:
        if on_step is not None:
            try:
                on_step(step_num, limit_steps, label)
            except Exception as exc:
                logger.warning("mcp_on_step_failed step=%d (%s)", step_num, type(exc).__name__, exc_info=True)

    def run_single_tool(fn_name: str, fn_args: dict) -> tuple[dict, dict | None]:
        if fn_name.startswith("epic_mcp_"):
            if not epic_mcp_enabled:
                return {"ok": False, "error": "Канал Epic Unreal MCP выключен в settings.json (epic_mcp_enabled=false)."}, None
            client = get_epic_mcp_client(epic_mcp_url)
            if fn_name == "epic_mcp_list_toolsets":
                return client.list_toolsets_summary(str(fn_args.get("filter") or "")), None
            if fn_name == "epic_mcp_describe_toolset":
                return client.describe_toolset(str(fn_args.get("toolset_or_tools") or "")), None
            if fn_name == "epic_mcp_read_skill":
                return client.read_skill(str(fn_args.get("skill_name") or "")), None
            if fn_name == "epic_mcp_call_tool":
                target_tool = str(fn_args.get("tool_name") or "").strip()
                if not target_tool:
                    return {"ok": False, "error": "Не указан tool_name для epic_mcp_call_tool."}, None
                raw_args_val = fn_args.get("arguments")
                if isinstance(raw_args_val, dict):
                    parsed_epic_args = raw_args_val
                else:
                    raw_json = fn_args.get("arguments_json")
                    if isinstance(raw_json, dict):
                        parsed_epic_args = raw_json
                    elif raw_json is None or str(raw_json).strip() == "":
                        parsed_epic_args = {}
                    else:
                        try:
                            loaded_args = json.loads(str(raw_json))
                        except (json.JSONDecodeError, ValueError, TypeError, RecursionError) as exc:
                            return {"ok": False, "error": f"Некорректный JSON в arguments_json: {exc}"}, None
                        if not isinstance(loaded_args, dict):
                            return {"ok": False, "error": "arguments_json должен представлять JSON-объект {...}."}, None
                        parsed_epic_args = loaded_args

                tool_meta = None
                try:
                    tool_meta = client.get_tool_meta(target_tool)
                except Exception as exc:
                    logger.warning("epic_get_tool_meta_failed tool=%s (%s)", target_tool, type(exc).__name__)
                is_ro, _safety_why = classify_epic_mcp_tool_safety(target_tool, tool_meta)
                if mcp_policy == "confirm_writes" and not is_ro and confirm_fn is not None:
                    approved = bool(confirm_fn(f"epic_mcp_call_tool ({target_tool})", parsed_epic_args))
                    if not approved:
                        return {
                            "ok": False,
                            "cancelled_by_user": True,
                            "error": f"Пользователь отклонил выполнение инструмента Epic MCP {target_tool}.",
                        }, None
                res = client.call_epic_tool(target_tool, parsed_epic_args)
                img = res.pop("image", None) if isinstance(res, dict) else None
                return res, img
            return {"ok": False, "error": f"Неизвестный инструмент Epic MCP: {fn_name}"}, None

        needs_confirm = (fn_name == "project_enable_geometry_plugin") or (
            mcp_policy == "confirm_writes" and fn_name in MCP_WRITE_TOOLS
        )
        if needs_confirm and confirm_fn is not None:
            approved = bool(confirm_fn(fn_name, fn_args))
            if not approved:
                return {
                    "ok": False,
                    "cancelled_by_user": True,
                    "error": f"Пользователь отклонил выполнение инструмента {fn_name}.",
                }, None

        if fn_name == "project_list_files":
            files = list_project_context_paths(proj_root, str(fn_args.get("folder") or ""))
            return {"ok": True, "count": len(files), "files": files[:300]}, None

        if fn_name == "project_read_file":
            data = read_project_file_safe(
                proj_root,
                str(fn_args.get("path") or ""),
                int(fn_args.get("start_line") or 1),
                int(fn_args.get("max_lines") or 250),
            )
            return {"ok": True, **data}, None

        if fn_name == "project_propose_patch":
            raw_changes = fn_args.get("changes") or []
            if not isinstance(raw_changes, list) or not raw_changes:
                return {"ok": False, "error": "Передайте непустой список changes."}, None
            allowed, blocked = filter_changes_for_mode("code", raw_changes)
            by_path = {c["path"]: c for c in proposed_changes}
            for item in allowed:
                by_path[item["path"]] = item
            proposed_changes[:] = list(by_path.values())
            nonlocal build_recommended
            if fn_args.get("buildRecommended"):
                build_recommended = True
            return {
                "ok": True,
                "staged_files": [c["path"] for c in allowed],
                "blocked_files": blocked,
                "note": "Правки подготовлены в окне diff. Пользователь применит их кнопкой «Применить».",
            }, None

        if fn_name == "project_enable_geometry_plugin":
            if check_uproject_plugin_enabled(proj_root, "GeometryScripting"):
                return {"ok": True, "already_enabled": True, "note": "GeometryScripting уже включён в *.uproject."}, None
            uproj = enable_uproject_plugin(proj_root, "GeometryScripting")
            return {
                "ok": True,
                "enabled": True,
                "file": uproj.name,
                "note": "Плагин GeometryScripting включён (резервная копия создана). Перезапустите Unreal Editor, чтобы он активировался.",
            }, None

        if fn_name == "ue_get_output_log":
            if not bridge_channel_enabled or not bridge_ready:
                tail = collect_ue_log_tail(proj_root, max_lines=int(fn_args.get("max_lines") or 80))
                return {"ok": True, "mode": "local_fallback", "tail": tail or "Логи в Saved/Logs не найдены."}, None
            try:
                res = call_bridge_tool(proj_root, base_dir, fn_name, fn_args, probe=bridge_probe)
                if res.get("ok"):
                    return res, None
            except Exception as exc:
                logger.warning("ue_get_output_log_bridge_failed (%s)", type(exc).__name__)
            tail = collect_ue_log_tail(proj_root, max_lines=int(fn_args.get("max_lines") or 80))
            return {"ok": True, "mode": "local_fallback", "tail": tail or "Логи в Saved/Logs не найдены."}, None

        if fn_name.startswith("ue_"):
            if not bridge_channel_enabled:
                return {"ok": False, "error": "Канал 1 (Мост UE) выключен в настройках (mcp_channel_bridge=false)."}, None
            res = call_bridge_tool(proj_root, base_dir, fn_name, fn_args, probe=bridge_probe)
            img = res.pop("image", None) if isinstance(res, dict) else None
            return res, img

        return {"ok": False, "error": f"Неизвестный инструмент: {fn_name}"}, None

    steps_used = 0
    for step in range(1, limit_steps + 1):
        if cancel_event is not None and cancel_event.is_set():
            return {
                "reply": (last_text + "\n\n" if last_text else "") + "Выполнение MCP-агента остановлено пользователем.",
                "planSteps": [],
                "buildRecommended": build_recommended,
                "changes": proposed_changes,
                "toolLog": tool_log,
                "stepsUsed": steps_used,
                "cancelled": True,
                "sources": [{"title": p["title"], "url": p["url"]} for p in (url_pages or [])],
            }

        steps_used = step
        emit_step(step, f"[MCP {step}/{limit_steps}] Запрос к Gemini...")

        compacted_contents = compact_mcp_turn_contents(turn_contents)
        payload: dict = {
            "systemInstruction": {"parts": [{"text": system_text}]},
            "contents": compacted_contents,
            "tools": [{"functionDeclarations": tool_decls}],
        }
        if gen_cfg:
            payload["generationConfig"] = gen_cfg

        body = None
        req_bytes = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        step_started = time.perf_counter()
        for attempt in range(2):
            try:
                status, resp_headers, raw_bytes = _HTTP_KEEPALIVE_POOL.request(
                    "POST",
                    url,
                    body=req_bytes,
                    headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
                    timeout=req_timeout,
                )
            except (http.client.HTTPException, TimeoutError, OSError) as exc:
                logger.warning(
                    "gemini step=%d/%d model=%s network_error %.2fs (%s)",
                    step,
                    limit_steps,
                    model,
                    time.perf_counter() - step_started,
                    type(exc).__name__,
                )
                raise RuntimeError(mask_api_key(f"Ошибка сети при запросе к Gemini API: {exc}", api_key)) from exc

            if status >= 400:
                err_body = raw_bytes.decode("utf-8", errors="replace")
                if status == 429:
                    retry_hdr = (resp_headers.get("retry-after") or "").strip()
                    if attempt == 0 and retry_hdr.isdigit() and 1 <= int(retry_hdr) <= 15:
                        wait_sec = int(retry_hdr)
                        emit_step(step, f"[MCP {step}/{limit_steps}] Лимит 429, пауза {wait_sec} сек...")
                        if not _sleep_cancellable(wait_sec, cancel_event):
                            return {
                                "reply": "Ожидание после 429 отменено пользователем.",
                                "planSteps": [],
                                "buildRecommended": build_recommended,
                                "changes": proposed_changes,
                                "toolLog": tool_log,
                                "stepsUsed": steps_used,
                                "cancelled": True,
                                "sources": [{"title": p["title"], "url": p["url"]} for p in (url_pages or [])],
                            }
                        continue
                    logger.warning(
                        "gemini step=%d/%d model=%s status=429 %.2fs",
                        step,
                        limit_steps,
                        model,
                        time.perf_counter() - step_started,
                    )
                    raise RuntimeError(
                        "Превышен лимит запросов или квота Gemini API (429 RESOURCE_EXHAUSTED).\n"
                        "Подождите 1–2 минуты или уменьшите уровень мышления.\n\n"
                        f"Ответ сервера:\n{mask_api_key(err_body[:600], api_key)}"
                    )
                logger.warning(
                    "gemini step=%d/%d model=%s status=%s %.2fs",
                    step,
                    limit_steps,
                    model,
                    status,
                    time.perf_counter() - step_started,
                )
                raise RuntimeError(mask_api_key(f"Ошибка Gemini API ({status}): {err_body}", api_key))

            body = json.loads(raw_bytes.decode("utf-8"))
            break

        logger.info(
            "gemini step=%d/%d model=%s %.2fs%s",
            step,
            limit_steps,
            model,
            time.perf_counter() - step_started,
            _format_usage_log_suffix(body),
        )
        candidates = (body or {}).get("candidates") or []
        if not candidates:
            raise RuntimeError("Gemini API не вернул ответ в режиме MCP.")

        raw_parts = candidates[0].get("content", {}).get("parts", [])
        # Preserve exact raw parts (including thoughtSignature and thought) for Gemini v1beta Function Calling
        turn_contents.append({"role": "model", "parts": raw_parts})

        step_texts = [p.get("text", "") for p in raw_parts if isinstance(p, dict) and p.get("text") and not p.get("thought")]
        if step_texts:
            last_text = "".join(step_texts).strip()

        fn_calls = [p["functionCall"] for p in raw_parts if isinstance(p, dict) and isinstance(p.get("functionCall"), dict)]
        if not fn_calls:
            return {
                "reply": last_text or "Готово.",
                "planSteps": [],
                "buildRecommended": build_recommended,
                "changes": proposed_changes,
                "toolLog": tool_log,
                "stepsUsed": steps_used,
                "cancelled": False,
                "sources": [{"title": p["title"], "url": p["url"]} for p in (url_pages or [])],
            }

        fn_response_parts: list[dict] = []
        for fc in fn_calls:
            if cancel_event is not None and cancel_event.is_set():
                return {
                    "reply": (last_text + "\n\n" if last_text else "") + "Выполнение MCP-агента остановлено пользователем.",
                    "planSteps": [],
                    "buildRecommended": build_recommended,
                    "changes": proposed_changes,
                    "toolLog": tool_log,
                    "stepsUsed": steps_used,
                    "cancelled": True,
                    "sources": [{"title": p["title"], "url": p["url"]} for p in (url_pages or [])],
                }
            fn_name = str(fc.get("name") or "")
            fn_args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
            display_fn = f"{fn_name}({fn_args.get('tool_name')})" if fn_name == "epic_mcp_call_tool" and fn_args.get("tool_name") else fn_name
            emit_step(step, f"[MCP {step}/{limit_steps}] Выполняю {display_fn}...")
            tool_started = time.perf_counter()
            try:
                tool_res, img_payload = run_single_tool(fn_name, fn_args)
            except Exception as exc:
                tool_res, img_payload = {"ok": False, "error": str(exc)}, None
            logger.info(
                "tool %s %.2fs ok=%s",
                display_fn,
                time.perf_counter() - tool_started,
                bool(tool_res.get("ok")),
            )

            status_lbl = "OK" if tool_res.get("ok") else "ОШИБКА"
            short_err = f" — {tool_res.get('error')}" if not tool_res.get("ok") and tool_res.get("error") else ""
            tool_log.append(f"[{step}/{limit_steps}] {display_fn} → {status_lbl}{short_err[:140]}")

            fn_response_parts.append(
                {
                    "functionResponse": {
                        "name": fn_name,
                        "response": {"result": tool_res},
                    }
                }
            )
            if isinstance(img_payload, dict) and img_payload.get("data"):
                fn_response_parts.append(
                    {
                        "inlineData": {
                            "mimeType": str(img_payload.get("mimeType") or "image/png"),
                            "data": str(img_payload["data"]),
                        }
                    }
                )

        turn_contents.append({"role": "user", "parts": fn_response_parts})

    limit_msg = (
        f"Достигнут лимит шагов MCP ({limit_steps}). "
        "Можете уточнить задачу или продолжить диалог со следующего сообщения."
    )
    return {
        "reply": (last_text + "\n\n" + limit_msg) if last_text else limit_msg,
        "planSteps": [],
        "buildRecommended": build_recommended,
        "changes": proposed_changes,
        "toolLog": tool_log,
        "stepsUsed": steps_used,
        "cancelled": False,
        "sources": [{"title": p["title"], "url": p["url"]} for p in (url_pages or [])],
    }


def create_chat_snapshot(root: Path) -> tuple[Path, int]:
    root_resolved = root.resolve()
    snap_path = root_resolved / META_DIR / SNAPSHOT_NAME
    snap_path.parent.mkdir(parents=True, exist_ok=True)
    candidates: list[Path] = [*sorted(root_resolved.glob("*.uproject")), root_resolved / "AGENTS.md"]
    for folder in ("Docs", "Source", "Config", "Scripts"):
        base = root_resolved / folder
        if base.is_dir() and not is_reparse_or_link(base):
            for cur, dirs, files in os.walk(base):
                cur_path = Path(cur)
                dirs[:] = sorted(d for d in dirs if not d.startswith((".", "_")) and not is_reparse_or_link(cur_path / d))
                for fname in sorted(files):
                    fp = cur_path / fname
                    if fp.suffix.lower() in ALLOWED[folder]:
                        candidates.append(fp)

    exported: list[str] = []
    total = 0
    temp_path = snap_path.with_name(f"{uuid4().hex}.tmp")
    try:
        with zipfile.ZipFile(temp_path, "w", zipfile.ZIP_DEFLATED) as bundle:
            for fp in candidates:
                if fp.name.startswith((".", "_")) or is_reparse_or_link(fp) or not fp.is_file():
                    continue
                if fp.stat().st_size > SNAPSHOT_FILE_LIMIT:
                    continue
                raw = fp.read_bytes()
                if b"\0" in raw or SENSITIVE_RE.search(raw):
                    continue
                try:
                    raw.decode("utf-8-sig")
                except UnicodeError:
                    continue
                rel = fp.relative_to(root_resolved).as_posix()
                if total + len(raw) > SNAPSHOT_MAX_EXPANDED or len(exported) >= SNAPSHOT_MAX_FILES:
                    raise ValueError("Снимок проекта превысил 32 МиБ или 1000 файлов.")
                bundle.writestr(rel, raw)
                exported.append(rel)
                total += len(raw)

            if "AGENTS.md" not in exported:
                fallback_bytes = SNAPSHOT_AGENTS_FALLBACK.encode("utf-8")
                bundle.writestr("AGENTS.md", fallback_bytes)
                exported.insert(0, "AGENTS.md")

            manifest_text = (
                f"Снимок проекта для передачи в новый чат (UE AI Agent v{APP_VERSION}).\n"
                "Старт для AI: сначала прочитай AGENTS.md, Docs/Выжимка_чата.md (если есть) и правила в Docs/.\n"
                "Если задача уже указана пользователем — приступай по актуальным файлам.\n"
                "Если отправлен только архив — кратко опиши проект и спроси «Какую задачу берём дальше?».\n\n"
                "Состав снимка:\n" + "\n".join(exported) + "\n"
            )
            bundle.writestr("00_ПРОВЕРЬ_ПЕРЕД_ОТПРАВКОЙ.txt", manifest_text.encode("utf-8"))
        os.replace(temp_path, snap_path)
    finally:
        temp_path.unlink(missing_ok=True)
    return snap_path, len(exported)


def safe_refresh_snapshot(root: Path) -> None:
    try:
        create_chat_snapshot(root)
    except Exception as exc:
        logger.warning("safe_refresh_snapshot_failed (%s)", type(exc).__name__, exc_info=True)


def request_chat_summary(
    api_key: str,
    model: str,
    project_name: str,
    history: list[dict],
    existing_summary: str,
    endpoint_base: str = "https://generativelanguage.googleapis.com/v1beta",
) -> str:
    clean_base = (endpoint_base or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
    url = f"{clean_base}/models/{model}:generateContent"
    system_text = (
        "Ты составляешь компактную, практичную Markdown-выжимку (память проекта) для передачи в следующий новый чат.\n"
        "Объедини прошлую выжимку (если она есть) с итогами нового диалога так, чтобы ничего важного не потерялось, но без лишней воды.\n"
        "Пиши строго на русском языке, структура разделов:\n"
        "# Выжимка проекта <Имя>\n"
        "## 1. Кратко о проекте и архитектуре\n"
        "## 2. Принятые решения и правила\n"
        "## 3. Ключевые файлы и классы\n"
        "## 4. Что уже сделано\n"
        "## 5. Следующие шаги\n"
        "Отвечай строго JSON-объектом по схеме с полем summaryMarkdown."
    )
    turns: list[str] = []
    for item in history[-40:]:
        role = item.get("role")
        if role not in ("user", "model"):
            continue
        txt = (item.get("text") or "").strip()
        if not txt:
            continue
        m_mode = (item.get("mode") or "plan").upper()
        if role == "user":
            atts = f" [Вложения: {', '.join(item.get('attachments', []))}]" if item.get("attachments") else ""
            turns.append(f"Пользователь ({m_mode}){atts}: {txt[:2000]}")
        else:
            paths = f" [Файлы: {', '.join(item.get('paths', []))}]" if item.get("paths") else ""
            turns.append(f"Агент ({m_mode}){paths}: {txt[:2500]}")

    prompt_text = (
        f"Проект: {project_name}\n\n"
        + (f"Предыдущая выжимка ({SUMMARY_REL_PATH}):\n{existing_summary[:16000]}\n\n" if existing_summary.strip() else "")
        + "История завершаемого чата:\n"
        + "\n\n".join(turns)
    )
    gen_cfg: dict = {
        "responseMimeType": "application/json",
        "responseSchema": {
            "type": "OBJECT",
            "properties": {"summaryMarkdown": {"type": "STRING"}},
            "required": ["summaryMarkdown"],
        },
    }
    tcfg = resolve_thinking_config(model, True, "LOW")
    if tcfg is not None:
        gen_cfg["thinkingConfig"] = tcfg

    payload = {
        "systemInstruction": {"parts": [{"text": system_text}]},
        "contents": [{"role": "user", "parts": [{"text": prompt_text}]}],
        "generationConfig": gen_cfg,
    }
    payload_bytes = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    if _ACTIVE_MASKING_FILTER is not None and api_key:
        _ACTIVE_MASKING_FILTER.add_secret(api_key)
    req_headers = {"Content-Type": "application/json", "x-goog-api-key": api_key}
    has_proxy = any(os.environ.get(k) for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"))
    started = time.perf_counter()
    if not has_proxy:
        try:
            status_code, _hdrs, raw_resp = _HTTP_KEEPALIVE_POOL.request(
                "POST",
                url,
                body=payload_bytes,
                headers=req_headers,
                timeout=180.0,
            )
        except (http.client.HTTPException, TimeoutError, OSError) as exc:
            logger.warning("gemini_summary model=%s network_error %.2fs (%s)", model, time.perf_counter() - started, type(exc).__name__)
            raise RuntimeError(mask_api_key(f"Ошибка сети при запросе к Gemini API: {exc}", api_key)) from exc
        resp_text = raw_resp.decode("utf-8", errors="replace")
        if status_code >= 400:
            logger.warning("gemini_summary model=%s status=%s %.2fs", model, status_code, time.perf_counter() - started)
            raise RuntimeError(mask_api_key(f"Ошибка Gemini API ({status_code}): {resp_text}", api_key))
        body = json.loads(resp_text)
    else:
        req = urllib.request.Request(
            url,
            data=payload_bytes,
            headers=req_headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            logger.warning("gemini_summary model=%s status=%s %.2fs", model, exc.code, time.perf_counter() - started)
            raise RuntimeError(mask_api_key(f"Ошибка Gemini API ({exc.code}): {err_body}", api_key)) from exc
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
            logger.warning("gemini_summary model=%s network_error %.2fs (%s)", model, time.perf_counter() - started, type(exc).__name__)
            raise RuntimeError(mask_api_key(f"Ошибка сети при запросе к Gemini API: {exc}", api_key)) from exc

    logger.info(
        "gemini_summary model=%s %.2fs%s",
        model,
        time.perf_counter() - started,
        _format_usage_log_suffix(body),
    )
    candidates = body.get("candidates") or []
    if not candidates:
        raise RuntimeError("Gemini API не вернул ответ для выжимки.")
    parts = candidates[0].get("content", {}).get("parts", [])
    text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
    data = json.loads(text)
    md = (data.get("summaryMarkdown") or "").strip()
    if not md:
        raise RuntimeError("Модель вернула пустую выжимку.")
    return md + "\n"


_EDITOR_RUNNING_LOCK = threading.Lock()
_EDITOR_RUNNING_CACHE: dict = {"ts": 0.0, "running": False}


def editor_is_running(force: bool = False, ttl: float = 10.0) -> bool:
    if os.name != "nt":
        return False
    now = time.monotonic()
    with _EDITOR_RUNNING_LOCK:
        if not force and (now - _EDITOR_RUNNING_CACHE["ts"]) < ttl:
            return bool(_EDITOR_RUNNING_CACHE["running"])
        tasklist = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "tasklist.exe"
        res = subprocess.run(
            [str(tasklist), "/FI", "IMAGENAME eq UnrealEditor.exe", "/NH"],
            capture_output=True,
            check=True,
            timeout=15,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        running = b"unrealeditor.exe" in res.stdout.lower()
        _EDITOR_RUNNING_CACHE["ts"] = time.monotonic()
        _EDITOR_RUNNING_CACHE["running"] = running
        return running


def find_ue_dotnet(engine: Path) -> Path | None:
    search_roots = [
        engine / "Engine" / "Binaries" / "ThirdParty" / "DotNet",
        engine / "Engine" / "ThirdParty" / "DotNet",
    ]
    exe_name = "dotnet.exe" if os.name == "nt" else "dotnet"
    candidates: list[Path] = []
    for base in search_roots:
        if base.is_dir():
            for p in base.rglob(exe_name):
                if p.is_file() and list((p.parent / "shared" / "Microsoft.NETCore.App").glob("10.*")):
                    candidates.append(p)
    if not candidates:
        return None

    def score(p: Path) -> tuple[int, int, str]:
        s = p.as_posix().lower()
        is_win_x64 = 1 if ("win-x64" in s or "windows" in s) and "arm64" not in s else 0
        not_arm = 1 if "arm64" not in s else 0
        return (is_win_x64, not_arm, s)

    candidates.sort(key=score, reverse=True)
    return candidates[0]


def run_ue_build(root: Path, base_dir: Path, engine: Path | None, job: str) -> Path:
    if not engine:
        raise ValueError("Укажите папку Unreal Engine 5.8 для сборки C++.")
    if editor_is_running(force=True):
        raise RuntimeError("Закройте UnrealEditor.exe перед запуском сборки C++.")
    ubt = engine / "Engine/Binaries/DotNET/UnrealBuildTool/UnrealBuildTool.exe"
    build_bat = engine / "Engine/Build/BatchFiles/Build.bat"
    uprojects = list(root.glob("*.uproject"))
    targets = list((root / "Source").glob("*Editor.Target.cs"))
    if not ubt.is_file() and not build_bat.is_file():
        raise ValueError(f"Не найдены ни UnrealBuildTool.exe, ни Build.bat в {engine}")
    if len(uprojects) != 1 or len(targets) != 1:
        raise ValueError("Для сборки C++ нужны один *.uproject и один *Editor.Target.cs в папке Source.")
    target_name = targets[0].name.removesuffix(".Target.cs")

    env = os.environ.copy()
    bundled_dotnet = find_ue_dotnet(engine)
    ubt_args = [target_name, "Win64", "Development", f"-Project={uprojects[0]}", "-WaitMutex", "-NoHotReloadFromIDE"]
    if bundled_dotnet is not None:
        dotnet_root = str(bundled_dotnet.parent)
        env["DOTNET_ROOT"] = dotnet_root
        env["DOTNET_ROOT_X64"] = dotnet_root
        env["DOTNET_MULTILEVEL_LOOKUP"] = "0"
        env["PATH"] = dotnet_root + os.pathsep + env.get("PATH", "")
        ubt_dll = ubt.with_suffix(".dll")
        cmd = [str(bundled_dotnet), str(ubt_dll), *ubt_args] if ubt_dll.is_file() else [str(ubt), *ubt_args]
    elif os.name == "nt" and build_bat.is_file():
        comspec = os.environ.get("ComSpec", "cmd.exe")
        cmd = [comspec, "/d", "/c", str(build_bat), *ubt_args]
    else:
        cmd = [str(ubt), *ubt_args]

    with exclusive_lock(base_dir / BUILD_LOCK_NAME):
        log_path = root / META_DIR / "Логи" / f"{job}.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("wb") as log_f:
            header = (
                f"[UE AI Agent] Engine: {engine}\n"
                f"[UE AI Agent] Bundled .NET 10: {bundled_dotnet or 'не найден'}\n"
                f"[UE AI Agent] Command: {' '.join(cmd)}\n\n"
            ).encode("utf-8")
            log_f.write(header)
            log_f.flush()
            res = subprocess.run(
                cmd,
                cwd=root,
                env=env,
                stdout=log_f,
                stderr=subprocess.STDOUT,
                timeout=900,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
            )
            if res.returncode != 0:
                log_text = log_path.read_text(encoding="utf-8", errors="replace")
                if "Microsoft.NETCore.App" in log_text and "10.0.0" in log_text:
                    raise RuntimeError(
                        "На ПК не найден .NET 10.0.0 (установлен только .NET 9), и он не найден в папке движка.\n"
                        "Установите .NET 10 Runtime/SDK (или выполните в PowerShell: winget install Microsoft.DotNet.DesktopRuntime.10).\n"
                        f"Лог: _AIAgent/Логи/{log_path.name}"
                    )
                raise RuntimeError(f"Сборка завершилась с кодом {res.returncode}. Подробности в _AIAgent/Логи/{log_path.name}")
    return log_path


def has_cpp_changes(changes: list[dict]) -> bool:
    cpp_exts = {".cpp", ".c", ".h", ".hpp", ".inl", ".cs"}
    for item in changes:
        clean = str(item.get("path", "")).replace("\\", "/")
        if clean.startswith("Source/") and Path(clean).suffix.lower() in cpp_exts:
            return True
    return False


def list_changed_scripts(changes: list[dict]) -> list[str]:
    scripts: list[str] = []
    for item in changes:
        clean = str(item.get("path", "")).replace("\\", "/").strip()
        if clean.startswith("Scripts/") and Path(clean).suffix.lower() == ".py":
            if clean not in scripts:
                scripts.append(clean)
    return scripts


def find_uproject_file(root: Path) -> Path | None:
    found = sorted(root.resolve().glob("*.uproject"))
    return found[0] if len(found) == 1 else None


def check_uproject_plugin_enabled(root: Path, plugin_name: str) -> bool:
    uproj = find_uproject_file(root)
    if uproj is None:
        return False
    try:
        data = read_json(uproj)
    except (OSError, json.JSONDecodeError, ValueError, TypeError, RecursionError) as exc:
        logger.warning("check_uproject_plugin_read_failed file=%s (%s)", uproj.name, type(exc).__name__)
        return False
    for pl in data.get("Plugins") or []:
        if isinstance(pl, dict) and pl.get("Name") == plugin_name:
            return bool(pl.get("Enabled"))
    return False


def enable_uproject_plugin(root: Path, plugin_name: str) -> Path:
    uproj = find_uproject_file(root)
    if uproj is None:
        raise ValueError("В папке проекта не найден единственный файл *.uproject.")
    raw = uproj.read_bytes()
    data = json.loads(raw.decode("utf-8-sig"))
    plugins = data.get("Plugins")
    if not isinstance(plugins, list):
        plugins = []
        data["Plugins"] = plugins
    found = False
    for pl in plugins:
        if isinstance(pl, dict) and pl.get("Name") == plugin_name:
            pl["Enabled"] = True
            found = True
            break
    if not found:
        plugins.append({"Name": plugin_name, "Enabled": True})
    job = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:8]
    backup_dir = root / META_DIR / "Резервные копии" / job
    atomic_write(backup_dir / "before" / uproj.name, raw)
    write_json(backup_dir / "journal.json", {"phase": "uproject-plugin", "plugin": plugin_name, "file": uproj.name})
    write_json(uproj, data)
    return uproj


def check_python_plugin_enabled(root: Path) -> bool:
    return check_uproject_plugin_enabled(root, "PythonScriptPlugin")


def enable_python_plugin_in_uproject(root: Path) -> Path:
    return enable_uproject_plugin(root, "PythonScriptPlugin")


def find_ue_editor_exe(engine: Path | None) -> Path | None:
    if not engine:
        return None
    exe_name = "UnrealEditor.exe" if os.name == "nt" else "UnrealEditor"
    candidate = engine / "Engine" / "Binaries" / "Win64" / exe_name
    if candidate.is_file():
        return candidate
    return None


def list_project_scripts(root: Path) -> list[str]:
    scripts_dir = root / "Scripts"
    if not scripts_dir.is_dir() or is_reparse_or_link(scripts_dir):
        return []
    found: list[tuple[int, str]] = []
    seen_scripts = 0
    failed_scripts = 0
    for cur, dirs, files in os.walk(scripts_dir):
        cur_path = Path(cur)
        dirs[:] = sorted(
            d for d in dirs
            if not d.startswith((".", "_"))
            and d.lower() not in ("sorter", "tools")
            and not is_reparse_or_link(cur_path / d)
        )
        for fname in files:
            fp = cur_path / fname
            if fname.startswith((".", "_")) or fp.suffix.lower() != ".py" or is_reparse_or_link(fp):
                continue
            seen_scripts += 1
            try:
                rel = fp.relative_to(root).as_posix()
                mtime = fp.stat().st_mtime_ns
                found.append((mtime, rel))
            except (OSError, ValueError) as exc:
                failed_scripts += 1
                logger.debug("list_project_scripts_stat_failed file=%s (%s)", fname, type(exc).__name__)
                continue
    if failed_scripts:
        if seen_scripts > 0 and not found:
            logger.error("list_project_scripts_all_failed count=%d", failed_scripts)
        else:
            logger.warning("list_project_scripts_partial_failures count=%d", failed_scripts)
    found.sort(key=lambda pair: (-pair[0], pair[1]))
    return [rel for _mtime, rel in found]


_UE_LOG_ERR_RE = re.compile(r"Error:|Fatal error|Assertion failed|LogPython: Error:|Traceback", re.I)


def _read_tail_log_lines(log_file: Path, max_scan_bytes: int = 4 * 1024 * 1024) -> list[str]:
    size = log_file.stat().st_size
    if size <= max_scan_bytes:
        raw = log_file.read_bytes()
        if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
            return raw.decode("utf-16", errors="replace").splitlines()
        return raw.decode("utf-8-sig", errors="replace").splitlines()

    with log_file.open("rb") as fh:
        bom = fh.read(2)
        is_utf16_le = bom == b"\xff\xfe"
        is_utf16_be = bom == b"\xfe\xff"
        offset = max(2 if (is_utf16_le or is_utf16_be) else 0, size - max_scan_bytes)
        if is_utf16_le or is_utf16_be:
            if offset % 2 != 0:
                offset += 1
        else:
            fh.seek(offset)
            probe = fh.read(4)
            shift = 0
            while shift < len(probe) and (probe[shift] & 0xC0) == 0x80:
                shift += 1
            offset += shift
        fh.seek(offset)
        raw = fh.read()

    if is_utf16_le:
        text = raw.decode("utf-16-le", errors="replace")
    elif is_utf16_be:
        text = raw.decode("utf-16-be", errors="replace")
    else:
        text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    return lines[1:] if len(lines) > 1 else lines


def collect_ue_log_tail(root: Path, max_lines: int = 80) -> str:
    logs_dir = root / "Saved" / "Logs"
    if not logs_dir.is_dir():
        return ""
    uproj = find_uproject_file(root)
    candidates: list[Path] = []
    if uproj is not None:
        main_log = logs_dir / f"{uproj.stem}.log"
        if main_log.is_file():
            candidates.append(main_log)
    if not candidates:
        candidates = sorted(logs_dir.glob("*.log"), key=lambda p: p.stat().st_mtime_ns, reverse=True)
    if not candidates:
        return ""
    log_file = candidates[0]
    try:
        lines = _read_tail_log_lines(log_file)
    except (OSError, UnicodeError, ValueError) as exc:
        logger.warning("collect_ue_log_tail_failed file=%s (%s)", log_file.name, type(exc).__name__)
        return ""
    err_lines = [ln.strip() for ln in lines if _UE_LOG_ERR_RE.search(ln)]
    out_parts: list[str] = [f"Файл лога UE: {log_file.relative_to(root).as_posix()}"]
    if err_lines:
        out_parts.append("Ключевые ошибки из лога UE:")
        out_parts.extend("  " + ln for ln in err_lines[-25:])
    out_parts.append(f"Последние строки лога ({min(max_lines, len(lines))}):")
    out_parts.extend(lines[-max_lines:])
    return "\n".join(out_parts)


def _parse_bridge_meta(raw_bytes: bytes) -> tuple[int, int]:
    try:
        text = raw_bytes.decode("utf-8-sig", errors="replace")
    except (AttributeError, UnicodeDecodeError, TypeError) as exc:
        logger.debug("parse_bridge_meta_failed (%s)", type(exc).__name__)
        return (1, 1)
    m_proto = re.search(r"^BRIDGE_PROTOCOL_VERSION\s*=\s*(\d+)", text, re.M)
    m_rev = re.search(r"^BRIDGE_REVISION\s*=\s*(\d+)", text, re.M)
    proto = int(m_proto.group(1)) if m_proto else 1
    rev = int(m_rev.group(1)) if m_rev else 1
    return (proto, rev)


def _decode_embedded_b64(value: str, label: str = "встроенный скрипт") -> bytes:
    text = (value or "").strip()
    if not text or (text.startswith("__") and text.endswith("__")):
        raise RuntimeError(
            f"Файл запущен из исходников, соберите архив (не выполнена подстановка {label})."
        )
    return base64.b64decode(text)


@functools.lru_cache(maxsize=1)
def get_embedded_bridge_meta() -> tuple[int, int]:
    return _parse_bridge_meta(_decode_embedded_b64(UE_BRIDGE_PY_B64, "UE_BRIDGE_PY_B64"))


def install_ue_bridge(root: Path, base_dir: Path, ue_execute_python: bool = False) -> dict:
    root_resolved = root.resolve()
    ensure_ue_bridge_token(base_dir)
    py_dir = root_resolved / "Content" / "Python"
    if is_reparse_or_link(root_resolved / "Content") or is_reparse_or_link(py_dir):
        raise ValueError("Папка Content/Python содержит симлинк или junction — установка заблокирована.")
    py_dir.mkdir(parents=True, exist_ok=True)

    embedded_bytes = _decode_embedded_b64(UE_BRIDGE_PY_B64, "UE_BRIDGE_PY_B64")
    embedded_ver = _parse_bridge_meta(embedded_bytes)
    src_bridge = base_dir / "ue_editor_bridge.py"
    bridge_bytes = embedded_bytes
    used_source = "embedded"
    bridge_sync_warning = ""
    if src_bridge.is_file() and not is_reparse_or_link(src_bridge):
        disk_bytes = src_bridge.read_bytes()
        disk_ver = _parse_bridge_meta(disk_bytes)
        if disk_ver > embedded_ver:
            bridge_bytes = disk_bytes
            used_source = "disk"
        elif disk_ver < embedded_ver:
            try:
                atomic_write(src_bridge, embedded_bytes)
            except Exception as exc:
                logger.error("install_ue_bridge_sync_local_failed (%s)", type(exc).__name__, exc_info=True)
                bridge_sync_warning = (
                    f"Не удалось обновить локальный {src_bridge.name} ({type(exc).__name__}); "
                    "в проект установлена встроенная версия."
                )

    dst_bridge = py_dir / "ue_editor_bridge.py"
    atomic_write(dst_bridge, bridge_bytes)
    installed_proto, installed_rev = _parse_bridge_meta(bridge_bytes)

    init_path = py_dir / "init_unreal.py"
    init_block = _decode_embedded_b64(INIT_UNREAL_PY_B64, "INIT_UNREAL_PY_B64").decode("utf-8")
    init_status = "created"
    if init_path.is_file():
        existing_init = init_path.read_text(encoding="utf-8-sig", errors="replace")
        if "ue_editor_bridge" in existing_init:
            init_status = "already_hooked"
        else:
            job = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:8]
            atomic_write(root_resolved / META_DIR / "Резервные копии" / job / "before" / "init_unreal.py", existing_init.encode("utf-8"))
            merged = existing_init.rstrip() + "\n\n" + init_block
            atomic_write(init_path, merged.encode("utf-8"))
            init_status = "appended"
    else:
        atomic_write(init_path, init_block.encode("utf-8"))

    cfg_path = root_resolved / META_DIR / BRIDGE_CONFIG_FILE
    write_json(
        cfg_path,
        {
            "schema": 1,
            "agent_env": str((base_dir / ENV_FILE).resolve()),
            "ue_execute_python": bool(ue_execute_python),
            "installed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        },
    )
    out = {
        "bridge_path": dst_bridge.relative_to(root_resolved).as_posix(),
        "init_path": init_path.relative_to(root_resolved).as_posix(),
        "init_status": init_status,
        "plugin_enabled": check_python_plugin_enabled(root_resolved),
        "protocol": installed_proto,
        "revision": installed_rev,
        "source": used_source,
    }
    if bridge_sync_warning:
        out["warning"] = bridge_sync_warning
    return out


def read_bridge_state(root: Path) -> dict | None:
    state_path = root.resolve() / META_DIR / BRIDGE_STATE_FILE
    if not state_path.is_file():
        return None
    try:
        data = read_json(state_path)
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError, ValueError, TypeError, RecursionError) as exc:
        logger.debug("read_bridge_state_failed (%s)", type(exc).__name__)
        return None


_BRIDGE_ENDPOINT_CACHE_LOCK = threading.Lock()
_BRIDGE_ENDPOINT_CACHE: dict[str, dict] = {}


def _bridge_cache_key(root: Path) -> str:
    return os.path.normcase(str(root.resolve()))


def invalidate_bridge_cache(root: Path | None = None) -> None:
    with _BRIDGE_ENDPOINT_CACHE_LOCK:
        if root is None:
            _BRIDGE_ENDPOINT_CACHE.clear()
        else:
            _BRIDGE_ENDPOINT_CACHE.pop(_bridge_cache_key(root), None)


def probe_ue_bridge_status(root: Path, base_dir: Path, *, quiet_poll: bool = False) -> dict:
    started = time.perf_counter()
    log_lvl = logging.DEBUG if quiet_poll else logging.INFO
    root_resolved = root.resolve()
    installed = (root_resolved / "Content" / "Python" / "ue_editor_bridge.py").is_file()
    state_data = read_bridge_state(root_resolved)
    token = load_ue_bridge_token(base_dir)
    if state_data and token:
        if _ACTIVE_MASKING_FILTER is not None:
            _ACTIVE_MASKING_FILTER.add_secret(token)
        port = state_data.get("port")
        state_proj = str(state_data.get("project_root") or "")
        same_proj = (
            os.path.normcase(state_proj) == os.path.normcase(str(root_resolved))
            if state_proj
            else False
        )
        if isinstance(port, int) and 1 <= port <= 65535 and same_proj:
            try:
                status_code, _hdrs, raw = _HTTP_KEEPALIVE_POOL.request(
                    "GET",
                    f"http://127.0.0.1:{port}/health",
                    headers=_bridge_headers(token),
                    timeout=0.5,
                )
                if status_code == 200:
                    health = json.loads(raw.decode("utf-8"))
                    if health.get("ok"):
                        proto = int(health.get("protocol") or 1)
                        rev = int(health.get("revision") or 1)
                        with _BRIDGE_ENDPOINT_CACHE_LOCK:
                            _BRIDGE_ENDPOINT_CACHE[_bridge_cache_key(root_resolved)] = {
                                "port": port,
                                "protocol": proto,
                                "revision": rev,
                                "token": token,
                                "ts": time.monotonic(),
                            }
                        res = {
                            "status": "bridge_ready",
                            "installed": installed,
                            "protocol": proto,
                            "revision": rev,
                            "tools_count": int(health.get("tools_count") or 0),
                            "port": port,
                            "pid": health.get("pid"),
                            "busy": bool(health.get("busy")),
                            "ue_execute_python": bool(health.get("ue_execute_python")),
                        }
                        logger.log(log_lvl, "bridge_probe status=%s %.3fs", res["status"], time.perf_counter() - started)
                        return res
            except (http.client.HTTPException, OSError, TimeoutError, json.JSONDecodeError, ValueError) as exc:
                logger.debug("bridge_probe_health_failed (%s)", type(exc).__name__)
    invalidate_bridge_cache(root_resolved)
    res = (
        {"status": "editor_no_bridge", "installed": installed}
        if editor_is_running()
        else {"status": "editor_closed", "installed": installed}
    )
    logger.log(log_lvl, "bridge_probe status=%s %.3fs", res["status"], time.perf_counter() - started)
    return res


def list_bridge_tools(root: Path, base_dir: Path, timeout: float = 5.0, probe: dict | None = None) -> list[dict]:
    cur_probe = probe if isinstance(probe, dict) else probe_ue_bridge_status(root, base_dir)
    if cur_probe.get("status") != "bridge_ready":
        return []
    if int(cur_probe.get("protocol") or 1) < 2:
        return []
    port = int(cur_probe["port"])
    token = load_ue_bridge_token(base_dir)
    if not token:
        return []
    if _ACTIVE_MASKING_FILTER is not None:
        _ACTIVE_MASKING_FILTER.add_secret(token)
    status_code, _hdrs, raw = _HTTP_KEEPALIVE_POOL.request(
        "GET",
        f"http://127.0.0.1:{port}/tools",
        headers=_bridge_headers(token),
        timeout=timeout,
    )
    if status_code >= 400:
        raise RuntimeError(f"Ошибка получения /tools от моста UE (HTTP {status_code}).")
    body = json.loads(raw.decode("utf-8"))
    tools = body.get("tools") if isinstance(body, dict) else []
    return tools if isinstance(tools, list) else []


def _resolve_cached_bridge_endpoint(root: Path, base_dir: Path, probe: dict | None = None) -> tuple[int, str]:
    token = load_ue_bridge_token(base_dir)
    if isinstance(probe, dict) and probe.get("status") == "bridge_ready" and int(probe.get("protocol") or 1) >= 2 and token:
        return int(probe["port"]), token
    key = _bridge_cache_key(root)
    with _BRIDGE_ENDPOINT_CACHE_LOCK:
        cached = _BRIDGE_ENDPOINT_CACHE.get(key)
    if cached and int(cached.get("protocol") or 1) >= 2 and cached.get("token") == token and token:
        return int(cached["port"]), token

    fresh = probe_ue_bridge_status(root, base_dir)
    if fresh.get("status") != "bridge_ready":
        raise RuntimeError(
            "Живой мост Unreal Engine 5.8 не запущен. Откройте проект в UE 5.8 (если мост ещё не установлен — нажмите «Установить мост UE» и перезапустите редактор)."
        )
    if int(fresh.get("protocol") or 1) < 2:
        raise RuntimeError(
            "В проекте запущена устаревшая версия моста (v1). Нажмите «Установить мост UE» и один раз перезапустите Unreal Editor для включения MCP-инструментов v2."
        )
    fresh_token = load_ue_bridge_token(base_dir)
    if not fresh_token:
        raise RuntimeError("Не найден UE_BRIDGE_TOKEN для подключения к мосту.")
    return int(fresh["port"]), fresh_token


def call_bridge_tool(
    root: Path,
    base_dir: Path,
    tool_name: str,
    arguments: dict | None = None,
    timeout: float = 180.0,
    probe: dict | None = None,
) -> dict:
    payload = json.dumps(
        {"name": tool_name, "arguments": arguments or {}, "timeout": timeout},
        ensure_ascii=False,
    ).encode("utf-8")

    res = None
    cur_probe = probe
    for attempt in range(2):
        port, token = _resolve_cached_bridge_endpoint(root, base_dir, probe=cur_probe)
        if _ACTIVE_MASKING_FILTER is not None and token:
            _ACTIVE_MASKING_FILTER.add_secret(token)
        endpoint_url = f"http://127.0.0.1:{port}/call-tool"
        try:
            status_code, _hdrs, raw = _HTTP_KEEPALIVE_POOL.request(
                "POST",
                endpoint_url,
                body=payload,
                headers=_bridge_headers(token, json_body=True),
                timeout=timeout + 15.0,
            )
            if status_code in (401, 403, 404) and attempt == 0:
                invalidate_bridge_cache(root)
                _HTTP_KEEPALIVE_POOL.invalidate(endpoint_url)
                cur_probe = None
                continue
            err_raw = raw.decode("utf-8", errors="replace")
            try:
                res = json.loads(err_raw)
            except Exception:
                res = {"ok": False, "error": f"HTTP {status_code}: {err_raw}"}
            break
        except (http.client.HTTPException, OSError, TimeoutError):
            invalidate_bridge_cache(root)
            _HTTP_KEEPALIVE_POOL.invalidate(endpoint_url)
            cur_probe = None
            if attempt == 0:
                continue
            raise

    if not isinstance(res, dict) or not res.get("ok"):
        return {
            "ok": False,
            "error": str((res or {}).get("error") or (res or {}).get("stderr") or "Ошибка инструмента моста UE 5.8."),
        }
    out: dict = {"ok": True, "duration_ms": int(res.get("duration_ms") or 0)}
    if res.get("data") is not None:
        out["data"] = res["data"]
    if res.get("stdout"):
        out["stdout"] = str(res["stdout"])[-2000:]
    if isinstance(res.get("image"), dict) and res["image"].get("data"):
        out["image"] = res["image"]
    return out


def execute_script_via_bridge(
    root: Path,
    base_dir: Path,
    script_rel: str,
    timeout: float = 180.0,
) -> dict:
    rel = check_relative_path(script_rel)
    if rel.parts[0] != "Scripts" or rel.suffix.lower() != ".py":
        raise ValueError(f"Запуск разрешён только для скриптов в Scripts/*.py: {script_rel}")
    target = safe_target(root, rel)
    if not target.is_file():
        raise FileNotFoundError(f"Скрипт не найден: {rel.as_posix()}")

    probe = probe_ue_bridge_status(root, base_dir)
    if probe.get("status") != "bridge_ready":
        raise RuntimeError("Живой мост Unreal Engine 5.8 не отвечает для активного проекта.")
    port = int(probe["port"])
    token = load_ue_bridge_token(base_dir)
    if not token:
        raise RuntimeError("Не найден UE_BRIDGE_TOKEN для подключения к мосту.")

    payload = json.dumps({"script_path": rel.as_posix(), "timeout": timeout}, ensure_ascii=False).encode("utf-8")
    endpoint_url = f"http://127.0.0.1:{port}/run-script"
    if _ACTIVE_MASKING_FILTER is not None and token:
        _ACTIVE_MASKING_FILTER.add_secret(token)
    status_code, _hdrs, raw = _HTTP_KEEPALIVE_POOL.request(
        "POST",
        endpoint_url,
        body=payload,
        headers=_bridge_headers(token, json_body=True),
        timeout=timeout + 10.0,
    )
    err_raw = raw.decode("utf-8", errors="replace")
    try:
        res = json.loads(err_raw)
    except Exception:
        res = {"ok": False, "duration_ms": 0, "stdout": "", "stderr": "", "error": f"HTTP {status_code}: {err_raw}"}

    job = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:8]
    log_path = root / META_DIR / "Логи" / f"script-{job}.log"
    ue_tail = "" if res.get("ok") else collect_ue_log_tail(root, max_lines=50)
    log_body = (
        f"[UE AI Agent] Bridge run: {rel.as_posix()}\n"
        f"[UE AI Agent] Port: 127.0.0.1:{port} | OK: {bool(res.get('ok'))} | Duration: {res.get('duration_ms', 0)} ms\n\n"
        f"=== STDOUT ===\n{res.get('stdout') or '(пусто)'}\n\n"
        f"=== STDERR ===\n{res.get('stderr') or '(пусто)'}\n\n"
        + (f"=== ERROR ===\n{res.get('error')}\n\n" if res.get("error") else "")
        + (f"=== UNREAL LOG ===\n{ue_tail}\n" if ue_tail else "")
    )
    atomic_write(log_path, log_body.encode("utf-8"))
    return {
        "mode": "bridge",
        "script": rel.as_posix(),
        "ok": bool(res.get("ok")),
        "duration_ms": int(res.get("duration_ms") or 0),
        "stdout": str(res.get("stdout") or ""),
        "stderr": str(res.get("stderr") or ""),
        "error": str(res.get("error") or ""),
        "ue_log_tail": ue_tail,
        "log_rel": log_path.relative_to(root).as_posix(),
    }


def _build_offline_wrapper_source(script_path: Path, result_path: Path, keep_open: bool) -> str:
    script_posix = script_path.resolve().as_posix()
    result_posix = result_path.resolve().as_posix()
    return (
        "import contextlib, io, json, sys, time, traceback\n"
        "from pathlib import Path\n"
        "import unreal\n\n"
        f"SCRIPT_PATH = Path({json.dumps(script_posix)})\n"
        f"RESULT_PATH = Path({json.dumps(result_posix)})\n"
        f"KEEP_OPEN = {repr(bool(keep_open))}\n"
        "started = time.time()\n"
        "out_buf = io.StringIO()\n"
        "err_buf = io.StringIO()\n"
        "ok = True\n"
        "err_text = ''\n"
        "try:\n"
        "    src = SCRIPT_PATH.read_text(encoding='utf-8-sig')\n"
        "    g = {'__name__': '__main__', '__file__': str(SCRIPT_PATH)}\n"
        "    sdir = str(SCRIPT_PATH.parent)\n"
        "    if sdir not in sys.path:\n"
        "        sys.path.insert(0, sdir)\n"
        "    with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):\n"
        "        tx = getattr(unreal, 'ScopedEditorTransaction', None)\n"
        "        if tx is not None:\n"
        "            with tx(f'UE AI Agent: {SCRIPT_PATH.name}'):\n"
        "                exec(compile(src, str(SCRIPT_PATH), 'exec'), g)\n"
        "        else:\n"
        "            exec(compile(src, str(SCRIPT_PATH), 'exec'), g)\n"
        "except Exception:\n"
        "    ok = False\n"
        "    err_text = traceback.format_exc()\n"
        "payload = {\n"
        "    'ok': ok,\n"
        "    'duration_ms': int((time.time() - started) * 1000),\n"
        "    'stdout': out_buf.getvalue()[-24000:],\n"
        "    'stderr': err_buf.getvalue()[-12000:],\n"
        "    'error': err_text[-12000:] if err_text else '',\n"
        "}\n"
        "RESULT_PATH.parent.mkdir(parents=True, exist_ok=True)\n"
        "RESULT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')\n"
        "if not KEEP_OPEN:\n"
        "    unreal.SystemLibrary.quit_editor()\n"
    )


def execute_script_offline(
    root: Path,
    base_dir: Path,
    engine: Path | None,
    script_rel: str,
    keep_open: bool = False,
    timeout: float = 300.0,
) -> dict:
    rel = check_relative_path(script_rel)
    if rel.parts[0] != "Scripts" or rel.suffix.lower() != ".py":
        raise ValueError(f"Запуск разрешён только для скриптов в Scripts/*.py: {script_rel}")
    target = safe_target(root, rel)
    if not target.is_file():
        raise FileNotFoundError(f"Скрипт не найден: {rel.as_posix()}")

    editor_exe = find_ue_editor_exe(engine)
    if editor_exe is None:
        raise ValueError("Укажите корректную папку Unreal Engine 5.8 (не найден UnrealEditor.exe).")
    uproj = find_uproject_file(root)
    if uproj is None:
        raise ValueError("В папке проекта должен быть ровно один файл *.uproject.")
    if editor_is_running():
        raise RuntimeError("UnrealEditor.exe уже открыт. Установите живой мост или закройте редактор перед автономным запуском.")

    job = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:8]
    wrapper_path = root / META_DIR / "runner" / f"run_{job}.py"
    result_path = root / META_DIR / "Логи" / f"script-{job}.result.json"
    log_path = root / META_DIR / "Логи" / f"script-{job}.log"

    wrapper_src = _build_offline_wrapper_source(target.resolve(), result_path.resolve(), keep_open)
    atomic_write(wrapper_path, wrapper_src.encode("utf-8"))
    wrapper_posix = wrapper_path.resolve().as_posix()
    env = os.environ.copy()
    if keep_open:
        env["UE_AI_AGENT_OFFLINE_WRAPPER"] = wrapper_posix
        cmd = [
            str(editor_exe),
            str(uproj),
            "-ExecCmds=py exec(__import__('pathlib').Path(__import__('os').environ['UE_AI_AGENT_OFFLINE_WRAPPER']).read_text('utf-8'))",
        ]
    else:
        cmd = [str(editor_exe), str(uproj), f"-ExecutePythonScript={wrapper_posix}"]

    res: dict | None = None
    proc_code: int | None = None
    with exclusive_lock(base_dir / BUILD_LOCK_NAME):
        proc = subprocess.Popen(cmd, cwd=root, env=env)
        deadline = time.time() + timeout
        try:
            while time.time() < deadline:
                if result_path.is_file():
                    try:
                        res = read_json(result_path)
                        break
                    except (OSError, json.JSONDecodeError, ValueError) as exc:
                        log_once(
                            "offline_ue_result_read_retry",
                            "offline_ue_result_read_retry (%s)",
                            type(exc).__name__,
                            level=logging.DEBUG,
                            repeat_every=20,
                        )
                rc = proc.poll()
                if rc is not None:
                    proc_code = rc
                    if result_path.is_file():
                        try:
                            res = read_json(result_path)
                        except (OSError, json.JSONDecodeError, ValueError, TypeError, RecursionError) as exc:
                            logger.warning("offline_ue_final_result_read_failed (%s)", type(exc).__name__)
                            res = None
                    break
                time.sleep(0.5)

            if res is None:
                if proc.poll() is None:
                    with contextlib.suppress(OSError):
                        # Процесс UE мог уже завершиться к моменту вызова terminate().
                        proc.terminate()
                    res = {
                        "ok": False,
                        "duration_ms": int(timeout * 1000),
                        "stdout": "",
                        "stderr": "",
                        "error": f"Таймаут запуска скрипта в UnrealEditor.exe ({timeout:.0f} сек).",
                    }
                else:
                    res = {
                        "ok": False,
                        "duration_ms": 0,
                        "stdout": "",
                        "stderr": "",
                        "error": f"UnrealEditor.exe завершился с кодом {proc_code}, не записав отчёт скрипта. Проверьте, включён ли PythonScriptPlugin.",
                    }
            elif not keep_open:
                wait_end = time.time() + 20.0
                while proc.poll() is None and time.time() < wait_end:
                    time.sleep(0.25)
        finally:
            with contextlib.suppress(OSError):
                # Временный файл-обёртка уже удалён или занят; уборка безопасна.
                wrapper_path.unlink(missing_ok=True)
            with contextlib.suppress(OSError):
                # Временный файл результата уже удалён или занят; уборка безопасна.
                result_path.unlink(missing_ok=True)

    ok = bool(res.get("ok"))
    ue_tail = "" if ok else collect_ue_log_tail(root, max_lines=60)
    log_body = (
        f"[UE AI Agent] Offline run ({'ExecCmds/KeepOpen' if keep_open else 'ExecutePythonScript'}): {rel.as_posix()}\n"
        f"[UE AI Agent] Command: {' '.join(cmd)}\n"
        f"[UE AI Agent] OK: {ok} | Keep open: {keep_open} | Duration: {res.get('duration_ms', 0)} ms\n\n"
        f"=== STDOUT ===\n{res.get('stdout') or '(пусто)'}\n\n"
        f"=== STDERR ===\n{res.get('stderr') or '(пусто)'}\n\n"
        + (f"=== ERROR ===\n{res.get('error')}\n\n" if res.get("error") else "")
        + (f"=== UNREAL LOG ===\n{ue_tail}\n" if ue_tail else "")
    )
    atomic_write(log_path, log_body.encode("utf-8"))
    return {
        "mode": "offline",
        "script": rel.as_posix(),
        "ok": ok,
        "duration_ms": int(res.get("duration_ms") or 0),
        "stdout": str(res.get("stdout") or ""),
        "stderr": str(res.get("stderr") or ""),
        "error": str(res.get("error") or ""),
        "ue_log_tail": ue_tail,
        "log_rel": log_path.relative_to(root).as_posix(),
    }


def run_ue_script_hybrid(
    root: Path,
    base_dir: Path,
    engine: Path | None,
    script_rel: str,
    keep_open: bool = False,
) -> dict:
    probe = probe_ue_bridge_status(root, base_dir)
    st = probe.get("status")
    if st == "bridge_ready":
        return execute_script_via_bridge(root, base_dir, script_rel)
    if st == "editor_no_bridge":
        raise RuntimeError(
            "UnrealEditor.exe открыт, но живой мост не отвечает для этого проекта.\n"
            "Нажмите «Установить мост UE» и один раз перезапустите Unreal Editor, "
            "либо закройте редактор, чтобы запустить скрипт автономно."
        )
    return execute_script_offline(root, base_dir, engine, script_rel, keep_open=keep_open)


def apply_changes(root: Path, base_dir: Path, engine: Path | None, changes: list[dict], run_build: bool) -> str:
    job = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:8]
    backup_dir = root / META_DIR / "Резервные копии" / job
    journal = []
    for item in changes:
        rel = check_relative_path(item["path"])
        data = item["content"].encode("utf-8")
        if b"\0" in data:
            raise ValueError(f"Нулевые байты запрещены: {rel}")
        dst = safe_target(root, rel)
        before = dst.read_bytes() if dst.is_file() else None
        if before == data:
            continue
        if before is not None:
            atomic_write(backup_dir / "before" / rel, before)
        journal.append({
            "path": rel.as_posix(),
            "before": sha256_hex(before) if before is not None else None,
            "after": sha256_hex(data),
        })
        atomic_write(dst, data)
    if journal:
        write_json(backup_dir / "journal.json", {"phase": "installed", "changes": journal})
        safe_refresh_snapshot(root)
    if run_build:
        run_ue_build(root, base_dir, engine, job)
    return job if journal else "без-изменений"


def undo_last(root: Path) -> str:
    backups = root / META_DIR / "Резервные копии"
    for record_path in sorted(backups.glob("*/journal.json"), key=lambda p: p.stat().st_mtime_ns, reverse=True):
        record = read_json(record_path)
        if record.get("phase") == "installed" and record.get("changes"):
            for item in record["changes"]:
                rel = check_relative_path(item["path"])
                dst = safe_target(root, rel)
                actual = sha256_hex(dst.read_bytes()) if dst.is_file() else None
                if actual != item["after"]:
                    raise ValueError(f"Файл изменён вручную, откат остановлен: {rel}")
            for item in record["changes"]:
                rel = check_relative_path(item["path"])
                dst = safe_target(root, rel)
                if item["before"] is None:
                    dst.unlink(missing_ok=True)
                else:
                    atomic_write(dst, (record_path.parent / "before" / rel).read_bytes())
            record["phase"] = "restored"
            write_json(record_path, record)
            safe_refresh_snapshot(root)
            return record_path.parent.name
    raise ValueError("Нет применённых изменений для отката.")


def launch_gui(base_dir: Path, on_ready=None) -> None:
    setup_logging(base_dir)
    logger.info("agent_start version=%s", APP_VERSION)
    _decode_embedded_b64(UE_BRIDGE_PY_B64, "UE_BRIDGE_PY_B64")
    _decode_embedded_b64(INIT_UNREAL_PY_B64, "INIT_UNREAL_PY_B64")
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    settings = load_settings(base_dir)
    root = tk.Tk()
    root.title(f"UE AI Studio Agent v{APP_VERSION}")
    root.minsize(820, 620)
    main = ttk.Frame(root, padding=16)
    main.pack(fill="both", expand=True)

    names = list(settings.get("projects", {}).keys())
    active_var = tk.StringVar(value=settings.get("active_project", names[0] if names else "Project"))
    proj_var = tk.StringVar(value=settings.get("projects", {}).get(active_var.get(), ""))
    eng_var = tk.StringVar(value=settings.get("engine") or "")
    build_var = tk.BooleanVar(value=False)
    status_var = tk.StringVar(value="Готов к работе. Опишите задачу и нажмите «Спросить AI».")
    pending_patch = {"data": None}

    def attach_clipboard_support(widget, editable: bool, on_image_paste=None) -> None:
        is_text = isinstance(widget, tk.Text)

        def has_sel() -> bool:
            try:
                return bool(widget.tag_ranges("sel")) if is_text else bool(widget.selection_present())
            except tk.TclError:
                return False

        def copy_sel() -> None:
            try:
                if not has_sel():
                    return
                if is_text:
                    txt = widget.get("sel.first", "sel.last")
                else:
                    txt = widget.get()[widget.index("sel.first"):widget.index("sel.last")]
                if txt:
                    root.clipboard_clear()
                    root.clipboard_append(txt)
                    root.update_idletasks()
            except tk.TclError:
                pass

        def copy_all() -> None:
            try:
                txt = widget.get("1.0", "end-1c") if is_text else widget.get()
                if txt:
                    root.clipboard_clear()
                    root.clipboard_append(txt)
                    root.update_idletasks()
            except tk.TclError:
                pass

        def paste_here() -> None:
            if not editable:
                return
            try:
                txt = root.clipboard_get()
            except tk.TclError:
                if on_image_paste is not None:
                    on_image_paste()
                return
            if not txt:
                if on_image_paste is not None:
                    on_image_paste()
                return
            try:
                if has_sel():
                    widget.delete("sel.first", "sel.last")
                widget.insert("insert", txt)
            except tk.TclError:
                pass

        def cut_sel() -> None:
            if not editable or not has_sel():
                return
            copy_sel()
            try:
                widget.delete("sel.first", "sel.last")
            except tk.TclError:
                pass

        def select_all() -> None:
            try:
                if is_text:
                    widget.tag_add("sel", "1.0", "end-1c")
                    widget.mark_set("insert", "end-1c")
                else:
                    widget.selection_range(0, "end")
                    widget.icursor("end")
            except tk.TclError:
                pass

        def on_ctrl_key(event):
            if event.state & 0x20000:
                return None
            kc = getattr(event, "keycode", 0)
            ks = (getattr(event, "keysym", "") or "").lower()
            if kc == 67 or ks in ("c", "cyrillic_es"):
                copy_sel()
                return "break"
            if kc == 86 or ks in ("v", "cyrillic_em"):
                if editable:
                    paste_here()
                return "break"
            if kc == 88 or ks in ("x", "cyrillic_che"):
                if editable:
                    cut_sel()
                return "break"
            if kc == 65 or ks in ("a", "cyrillic_ef"):
                select_all()
                return "break"
            return None

        menu = tk.Menu(widget, tearoff=0)
        if editable:
            menu.add_command(label="Копировать", command=copy_sel)
            menu.add_command(label="Вставить", command=paste_here)
            menu.add_command(label="Вырезать", command=cut_sel)
            menu.add_separator()
            menu.add_command(label="Выделить всё", command=select_all)
        else:
            menu.add_command(label="Копировать", command=copy_sel)
            menu.add_command(label="Копировать весь ответ", command=copy_all)
            menu.add_separator()
            menu.add_command(label="Выделить всё", command=select_all)

        def show_menu(event):
            widget.focus_set()
            sel_state = "normal" if has_sel() else "disabled"
            menu.entryconfigure("Копировать", state=sel_state)
            if editable:
                menu.entryconfigure("Вырезать", state=sel_state)
                try:
                    has_clip = bool(root.clipboard_get())
                except tk.TclError:
                    has_clip = on_image_paste is not None
                menu.entryconfigure("Вставить", state="normal" if has_clip else "disabled")
            try:
                menu.tk_popup(event.x_root, event.y_root)
            finally:
                menu.grab_release()
            return "break"

        widget.bind("<Control-KeyPress>", on_ctrl_key)
        widget.bind("<Button-3>", show_menu)
        if not editable:
            widget.bind("<Button-1>", lambda _e: widget.focus_set(), add="+")

    mode_var = tk.StringVar(value="plan")
    mode_hint_var = tk.StringVar(value="Plan: обсуждение и советы без правки кода (при запросе можно Docs/*.md).")
    status_var = tk.StringVar(value="Готов к диалогу. Выберите режим Plan, Code или MCP и напишите сообщение.")
    init_mcp_policy = str(settings.get("mcp_policy", "confirm_writes")).strip().lower()
    if init_mcp_policy not in MCP_POLICY_CODE_TO_LABEL:
        init_mcp_policy = "confirm_writes"
    mcp_policy_label_var = tk.StringVar(value=MCP_POLICY_CODE_TO_LABEL[init_mcp_policy])
    mcp_bridge_var = tk.BooleanVar(value=bool(settings.get("mcp_channel_bridge", True)))
    epic_mcp_var = tk.BooleanVar(value=bool(settings.get("epic_mcp_enabled", True)))
    chat_history: list[dict] = []

    def on_mode_change(*_args):
        m = mode_var.get()
        if m == "plan":
            mode_hint_var.set("Plan: рассуждения и планирование без кода (при явном запросе — только Docs/*.md).")
        elif m == "mcp":
            mode_hint_var.set("MCP: пошаговый агент для UE 5.8 (шаги MCP выполняются с быстрым мышлением LOW).")
        else:
            mode_hint_var.set("Code: написание кода, создание и изменение файлов проекта.")

    mode_var.trace_add("write", on_mode_change)

    ttk.Label(main, text=f"UE AI Studio Agent v{APP_VERSION} (Plan / Code / MCP)", font=("Segoe UI", 14, "bold")).pack(anchor="w")

    top_cfg = ttk.Frame(main)
    top_cfg.pack(fill="x", pady=(6, 4))

    r_proj = ttk.Frame(top_cfg)
    r_proj.pack(fill="x", pady=2)
    ttk.Label(r_proj, text="Активный проект", width=24).pack(side="left")
    active_combo = ttk.Combobox(r_proj, textvariable=active_var, values=names)
    active_combo.pack(side="left", expand=True, fill="x", padx=6)
    attach_clipboard_support(active_combo, editable=True)

    def add_row(label, var, browse=True):
        r = ttk.Frame(top_cfg)
        r.pack(fill="x", pady=2)
        ttk.Label(r, text=label, width=24).pack(side="left")
        if browse:
            ttk.Button(r, text="Выбрать", command=lambda: var.set(filedialog.askdirectory() or var.get())).pack(side="right")
        entry = ttk.Entry(r, textvariable=var)
        entry.pack(side="left", expand=True, fill="x", padx=6)
        attach_clipboard_support(entry, editable=True)

    add_row("Папка проекта", proj_var)
    add_row("Папка Unreal Engine 5.8", eng_var)

    def save_cfg(quiet: bool = False):
        cur = load_settings(base_dir)
        pname = active_var.get().strip() or "Project"
        cur["active_project"] = pname
        cur.setdefault("projects", {})[pname] = proj_var.get().strip()
        cur["engine"] = eng_var.get().strip() or None
        cur["thinking_enabled"] = bool(thinking_var.get())
        cur["thinking_effort"] = THINKING_LABEL_TO_CODE.get(effort_label_var.get(), "MEDIUM")
        cur["url_read_enabled"] = bool(url_read_var.get())
        cur["auto_run_scripts"] = bool(auto_run_var.get())
        cur["keep_ue_open_after_script"] = bool(keep_open_var.get())
        cur["mcp_policy"] = MCP_POLICY_LABEL_TO_CODE.get(mcp_policy_label_var.get(), "confirm_writes")
        cur["mcp_channel_bridge"] = bool(mcp_bridge_var.get())
        cur["epic_mcp_enabled"] = bool(epic_mcp_var.get())
        cur.setdefault("mcp_max_steps", MCP_DEFAULT_MAX_STEPS)
        cur.setdefault("ue_execute_python", False)
        cur.setdefault("epic_mcp_url", EPIC_MCP_DEFAULT_URL)
        cur.setdefault("epic_mcp_notice_shown", False)
        write_json(base_dir / CONFIG_FILE, cur)
        active_combo["values"] = list(cur["projects"].keys())
        if not quiet:
            status_var.set("Настройки проекта сохранены.")

    chat_frame = ttk.Frame(main)
    chat_frame.pack(fill="both", expand=True, pady=(6, 4))
    chat_scroll = ttk.Scrollbar(chat_frame, orient="vertical")
    chat_scroll.pack(side="right", fill="y")
    chat_box = tk.Text(
        chat_frame,
        wrap="word",
        height=16,
        yscrollcommand=chat_scroll.set,
        font=("Segoe UI", 10),
        padx=8,
        pady=6,
    )
    chat_box.pack(side="left", fill="both", expand=True)
    chat_scroll.configure(command=chat_box.yview)
    chat_box.tag_configure("user_hdr", font=("Segoe UI", 10, "bold"), foreground="#0f766e", spacing1=6, spacing3=2)
    chat_box.tag_configure("ai_hdr", font=("Segoe UI", 10, "bold"), foreground="#1e293b", spacing1=8, spacing3=2)
    chat_box.tag_configure("sys_note", font=("Segoe UI", 9, "italic"), foreground="#475569", spacing1=4, spacing3=4)
    chat_box.tag_configure("msg_body", font=("Segoe UI", 10), foreground="#0f172a")
    chat_box.tag_configure("diff_header", font=("Consolas", 9, "bold"), foreground="#0f172a", background="#f1f5f9", spacing1=4)
    chat_box.tag_configure("diff_add", font=("Consolas", 9), foreground="#065f46", background="#ecfdf5")
    chat_box.tag_configure("diff_del", font=("Consolas", 9), foreground="#991b1b", background="#fef2f2")
    chat_box.tag_configure("diff_meta", font=("Consolas", 9), foreground="#64748b")
    chat_box.tag_configure("src_hdr", font=("Segoe UI", 9, "bold"), foreground="#334155", spacing1=4)
    chat_box.configure(state="disabled")
    attach_clipboard_support(chat_box, editable=False)

    def update_apply_button():
        data = pending_patch.get("data")
        changes = (data or {}).get("changes") or []
        if changes:
            apply_btn.configure(text=f"Применить ({len(changes)})", state="normal")
            discard_btn.configure(state="normal")
        else:
            apply_btn.configure(text="Применить", state="disabled")
            discard_btn.configure(state="disabled")

    chat_render_state = {"count": 0, "has_placeholder": False, "link_idx": 0}

    def _insert_chat_message(msg: dict):
        role = msg.get("role")
        m_mode = (msg.get("mode") or "plan").upper() if msg.get("mode") == "mcp" else (msg.get("mode") or "plan").capitalize()
        ts = msg.get("ts") or ""
        if role == "system":
            chat_box.insert("end", clean_for_tk(f"{msg.get('text', '')}\n"), "sys_note")
            return
        if role == "user":
            th_lbl = msg.get("thinking")
            hdr_extra = f" • Мышление: {th_lbl}" if th_lbl else ""
            if msg.get("urlCount"):
                hdr_extra += f" • Ссылки: {msg['urlCount']} шт."
            chat_box.insert("end", clean_for_tk(f"Вы  •  {ts}  [{m_mode}{hdr_extra}]\n"), "user_hdr")
            atts = msg.get("attachments") or []
            if atts:
                chat_box.insert("end", clean_for_tk("[Файл] Вложения: " + ", ".join(atts) + "\n"), "sys_note")
            chat_box.insert("end", clean_for_tk(f"{msg.get('text', '')}\n\n"), "msg_body")
            return

        chat_box.insert("end", clean_for_tk(f"UE AI Agent  •  {ts}  [{m_mode}]\n"), "ai_hdr")
        mcp_trace = msg.get("mcpTrace") or []
        if mcp_trace:
            chat_box.insert("end", "Шаги MCP-агента:\n", "src_hdr")
            for trace_line in mcp_trace:
                chat_box.insert("end", clean_for_tk(f"  • {trace_line}\n"), "sys_note")
        chat_box.insert("end", clean_for_tk(f"{msg.get('text', '')}\n"), "msg_body")
        steps = msg.get("planSteps") or []
        if steps:
            for idx, st in enumerate(steps, 1):
                chat_box.insert("end", clean_for_tk(f"  {idx}. {st}\n"), "msg_body")
        sources = msg.get("sources") or []
        if sources:
            chat_box.insert("end", "Источники (прочитанные ссылки):\n", "src_hdr")
            for src in sources:
                if not isinstance(src, dict):
                    continue
                s_url = (src.get("url") or "").strip()
                if not s_url.startswith(("https://", "http://")):
                    continue
                s_title = clean_for_tk(src.get("title") or s_url)
                safe_url = clean_for_tk(s_url)
                tg = f"src_link_{chat_render_state['link_idx']}"
                chat_render_state["link_idx"] += 1
                chat_box.tag_configure(tg, font=("Segoe UI", 9, "underline"), foreground="#0369a1")
                chat_box.tag_bind(tg, "<Enter>", lambda _e: chat_box.configure(cursor="hand2"))
                chat_box.tag_bind(tg, "<Leave>", lambda _e: chat_box.configure(cursor="xterm"))
                chat_box.tag_bind(tg, "<Button-1>", lambda _e, u=s_url: webbrowser.open(u))
                if s_title and s_title != safe_url:
                    chat_box.insert("end", f"  • {s_title}: ", "sys_note")
                    chat_box.insert("end", safe_url + "\n", tg)
                else:
                    chat_box.insert("end", "  • ", "sys_note")
                    chat_box.insert("end", safe_url + "\n", tg)
        url_errs = msg.get("urlErrors") or []
        if url_errs:
            chat_box.insert("end", "Не удалось прочитать ссылки (при необходимости вставьте текст или скриншот через Ctrl+V):\n", "sys_note")
            for ue in url_errs:
                if isinstance(ue, dict):
                    chat_box.insert("end", clean_for_tk(f"  • {ue.get('url', '')}: {ue.get('reason', '')}\n"), "sys_note")
        diff_lines = msg.get("diffLines") or []
        if diff_lines:
            chat_box.insert("end", "\n", "msg_body")
            for line in diff_lines:
                safe_line = clean_for_tk(line)
                if line.startswith("=== "):
                    chat_box.insert("end", safe_line + "\n", "diff_header")
                elif line.startswith("+") and not line.startswith("+++"):
                    chat_box.insert("end", safe_line + "\n", "diff_add")
                elif line.startswith("-") and not line.startswith("---"):
                    chat_box.insert("end", safe_line + "\n", "diff_del")
                else:
                    chat_box.insert("end", safe_line + "\n", "diff_meta")
        chat_box.insert("end", "\n", "msg_body")

    def render_chat_feed(force_full: bool = False):
        chat_box.configure(state="normal")
        need_full = force_full or not chat_history or len(chat_history) < chat_render_state["count"]
        if need_full:
            chat_box.delete("1.0", "end")
            for tg in list(chat_box.tag_names()):
                if tg.startswith("src_link_"):
                    chat_box.tag_delete(tg)
            chat_render_state["count"] = 0
            chat_render_state["link_idx"] = 0
            if not chat_history:
                chat_box.insert(
                    "end",
                    "Чат по проекту пуст.\n"
                    "• В режиме Plan можно обсуждать архитектуру и задачи без изменения кода.\n"
                    "• В режиме Code — создавать и редактировать файлы проекта с проверкой diff.\n"
                    "• В режиме MCP — работать напрямую в живом редакторе UE 5.8 (сцена, модели, сплайны, PCG, C++ через diff).\n",
                    "sys_note",
                )
                chat_render_state["has_placeholder"] = True
            else:
                chat_render_state["has_placeholder"] = False
                for msg in chat_history:
                    _insert_chat_message(msg)
                chat_render_state["count"] = len(chat_history)
        elif len(chat_history) > chat_render_state["count"]:
            if chat_render_state["has_placeholder"]:
                chat_box.delete("1.0", "end")
                chat_render_state["has_placeholder"] = False
            for msg in chat_history[chat_render_state["count"] :]:
                _insert_chat_message(msg)
            chat_render_state["count"] = len(chat_history)
        chat_box.configure(state="disabled")
        chat_box.see("end")

    def reload_project_chat():
        chat_history.clear()
        pending_patch["data"] = None
        try:
            proj_root = active_project_root(load_settings(base_dir))
            chat_history.extend(load_chat_history(proj_root))
        except ValueError as exc:
            logger.debug("reload_project_chat_no_project (%s)", type(exc).__name__)
        except Exception as exc:
            logger.error("reload_project_chat_failed (%s)", type(exc).__name__, exc_info=True)
            status_var.set(f"Не удалось загрузить историю чата: {type(exc).__name__}")
        render_chat_feed(force_full=True)
        update_apply_button()

    def on_project_selected(_event=None):
        cur = load_settings(base_dir)
        selected = active_var.get().strip()
        if selected in cur.get("projects", {}):
            proj_var.set(cur["projects"][selected])
            cur["active_project"] = selected
            write_json(base_dir / CONFIG_FILE, cur)
            reload_project_chat()
            refresh_scripts_list()
            refresh_bridge_status(async_probe=True, force_rerun=True)
            status_var.set(f"Переключено на проект: {selected}")

    active_combo.bind("<<ComboboxSelected>>", on_project_selected)

    mode_row = ttk.Frame(main)
    mode_row.pack(fill="x", pady=(2, 2))
    ttk.Label(mode_row, text="Режим:").pack(side="left", padx=(0, 6))
    ttk.Radiobutton(mode_row, text="Plan (без кода)", variable=mode_var, value="plan").pack(side="left", padx=(0, 6))
    ttk.Radiobutton(mode_row, text="Code (diff)", variable=mode_var, value="code").pack(side="left", padx=(0, 6))
    ttk.Radiobutton(mode_row, text="MCP (редактор)", variable=mode_var, value="mcp").pack(side="left", padx=(0, 10))
    ttk.Label(mode_row, text="Политика MCP:").pack(side="left", padx=(0, 4))
    mcp_policy_combo = ttk.Combobox(
        mode_row,
        textvariable=mcp_policy_label_var,
        values=[label for _code, label in MCP_POLICY_OPTIONS],
        state="readonly",
        width=22,
    )
    mcp_policy_combo.pack(side="left", padx=(0, 8))
    mcp_policy_combo.bind("<<ComboboxSelected>>", lambda _e: save_cfg(quiet=True))

    mcp_channels_row = ttk.Frame(main)
    mcp_channels_row.pack(fill="x", pady=(1, 2))
    ttk.Label(mcp_channels_row, text="Каналы MCP:").pack(side="left", padx=(0, 6))
    mcp_bridge_chk = ttk.Checkbutton(mcp_channels_row, text="Канал 1: Мост UE", variable=mcp_bridge_var)
    mcp_bridge_chk.pack(side="left", padx=(0, 10))
    epic_mcp_chk = ttk.Checkbutton(mcp_channels_row, text="Канал 2: Epic MCP", variable=epic_mcp_var)
    epic_mcp_chk.pack(side="left", padx=(0, 10))

    mode_hint_row = ttk.Frame(main)
    mode_hint_row.pack(fill="x", pady=(0, 2))
    ttk.Label(mode_hint_row, textvariable=mode_hint_var, foreground="#475569").pack(side="left", fill="x", expand=True)

    def reset_chat_only(note_text: str | None = None):
        pending_patch["data"] = None
        chat_history.clear()
        if note_text:
            chat_history.append({"role": "system", "text": note_text, "ts": time.strftime("%H:%M")})
        chat_save_err = ""
        try:
            proj_root = active_project_root(load_settings(base_dir))
            save_chat_history(proj_root, chat_history)
        except ValueError as exc:
            logger.debug("reset_chat_only_no_project (%s)", type(exc).__name__)
        except Exception as exc:
            logger.error("reset_chat_only_save_failed (%s)", type(exc).__name__, exc_info=True)
            chat_save_err = type(exc).__name__
        render_chat_feed(force_full=True)
        update_apply_button()
        if chat_save_err:
            status_var.set(f"Начат новый чат (история не сохранена: {chat_save_err}).")
        else:
            status_var.set("Начат новый чат.")

    def start_new_chat_with_summary():
        save_cfg(quiet=True)
        try:
            key = load_gemini_key(base_dir)
            cur = load_settings(base_dir)
            proj_root = active_project_root(cur)
        except Exception as exc:
            messagebox.showerror("UE AI Agent", mask_api_key(str(exc)), parent=root)
            return

        history_snapshot = [m for m in chat_history if m.get("role") in ("user", "model")]
        if not history_snapshot:
            reset_chat_only()
            return

        summary_dst = safe_target(proj_root, check_relative_path(SUMMARY_REL_PATH))
        existing_summary = summary_dst.read_text(encoding="utf-8-sig", errors="replace") if summary_dst.is_file() else ""

        status_var.set(f"Сохраняю выжимку диалога в {SUMMARY_REL_PATH}...")
        set_busy(True)

        def summary_worker():
            try:
                md_text = request_chat_summary(
                    key,
                    cur.get("model", "gemini-4-hydrogen"),
                    cur["active_project"],
                    history_snapshot,
                    existing_summary,
                )
                job = apply_changes(proj_root, base_dir, None, [{"path": SUMMARY_REL_PATH, "content": md_text}], False)
                if job == "без-изменений":
                    safe_refresh_snapshot(proj_root)

                def finish_summary():
                    set_busy(False)
                    reset_chat_only(
                        f"✓ Выжимка сохранена в {SUMMARY_REL_PATH}, архив _AIAgent/{SNAPSHOT_NAME} обновлён. Начат новый чат."
                    )
                    status_var.set(f"Готово: выжимка в {SUMMARY_REL_PATH}, снимок обновлён.")

                root.after(0, finish_summary)
            except Exception as exc:
                logger.warning("summary_worker error (%s)", type(exc).__name__, exc_info=True)
                err_msg = mask_api_key(str(exc), key)

                def fail_summary(err_msg=err_msg):
                    set_busy(False)
                    status_var.set(f"Ошибка выжимки: {err_msg}")
                    messagebox.showerror("UE AI Agent", f"Не удалось сохранить выжимку: {err_msg}", parent=root)

                root.after(0, fail_summary)

        with request_context():
            ctx = contextvars.copy_context()
            threading.Thread(target=ctx.run, args=(summary_worker,), daemon=True).start()

    def new_chat():
        has_turns = any(m.get("role") in ("user", "model") for m in chat_history)
        if not has_turns:
            reset_chat_only()
            return

        dlg = tk.Toplevel(root)
        dlg.title("Новый чат")
        dlg.transient(root)
        dlg.grab_set()
        dlg.resizable(False, False)

        box = ttk.Frame(dlg, padding=14)
        box.pack(fill="both", expand=True)
        ttk.Label(
            box,
            text="Как начать новый чат?",
            font=("Segoe UI", 11, "bold"),
        ).pack(anchor="w")
        ttk.Label(
            box,
            text=(
                f"Вы можете сжать итоги текущей переписки в {SUMMARY_REL_PATH} "
                f"(и обновить _AIAgent/{SNAPSHOT_NAME}), чтобы следующий чат помнил принятые решения и планы."
            ),
            wraplength=420,
            foreground="#334155",
        ).pack(anchor="w", pady=(6, 12))

        def pick_summary():
            dlg.destroy()
            start_new_chat_with_summary()

        def pick_clear():
            dlg.destroy()
            reset_chat_only()

        ttk.Button(box, text=f"Сохранить выжимку в {SUMMARY_REL_PATH} и очистить", command=pick_summary).pack(fill="x", pady=(0, 6))
        ttk.Button(box, text="Просто очистить чат (без выжимки)", command=pick_clear).pack(fill="x", pady=(0, 6))
        ttk.Button(box, text="Отмена", command=dlg.destroy).pack(fill="x")

        dlg.update_idletasks()
        px = root.winfo_rootx() + max(20, (root.winfo_width() - dlg.winfo_width()) // 2)
        py = root.winfo_rooty() + max(20, (root.winfo_height() - dlg.winfo_height()) // 2)
        dlg.geometry(f"+{px}+{py}")

    new_chat_btn = ttk.Button(mode_row, text="Новый чат", command=new_chat)
    new_chat_btn.pack(side="right")

    init_thinking_on = bool(settings.get("thinking_enabled", True))
    init_effort_code = str(settings.get("thinking_effort", "MEDIUM")).upper()
    if init_effort_code not in THINKING_CODE_TO_LABEL:
        init_effort_code = "MEDIUM"
    thinking_var = tk.BooleanVar(value=init_thinking_on)
    effort_label_var = tk.StringVar(value=THINKING_CODE_TO_LABEL[init_effort_code])
    think_hint_var = tk.StringVar(value="")

    think_row = ttk.Frame(main)
    think_row.pack(fill="x", pady=(2, 2))
    think_chk = ttk.Checkbutton(think_row, text="Мышление модели", variable=thinking_var)
    think_chk.pack(side="left", padx=(0, 8))
    ttk.Label(think_row, text="Уровень усилий:").pack(side="left", padx=(0, 4))
    think_combo = ttk.Combobox(
        think_row,
        textvariable=effort_label_var,
        values=[label for _code, label in THINKING_EFFORT_OPTIONS],
        state="readonly" if init_thinking_on else "disabled",
        width=36,
    )
    think_combo.pack(side="left", padx=(0, 8))
    ttk.Label(think_row, textvariable=think_hint_var, foreground="#475569").pack(side="left", fill="x", expand=True)

    def update_thinking_ui(persist: bool = False, *_args):
        enabled = bool(thinking_var.get())
        think_combo.configure(state="readonly" if enabled else "disabled")
        if enabled:
            think_hint_var.set("Выше уровень — тщательнее анализ, но дольше ответ и выше расход лимитов.")
        else:
            think_hint_var.set("Выкл: быстрый ответ (минимум рассуждений; для Gemini 4 используется уровень LOW).")
        if persist:
            try:
                save_cfg(quiet=True)
            except Exception as exc:
                logger.error("save_cfg_failed (%s)", type(exc).__name__, exc_info=True)
                status_var.set(f"Не удалось сохранить настройки: {type(exc).__name__}")

    thinking_var.trace_add("write", lambda *_a: update_thinking_ui(persist=True))
    think_combo.bind("<<ComboboxSelected>>", lambda _e: update_thinking_ui(persist=True))
    update_thinking_ui(persist=False)

    url_read_var = tk.BooleanVar(value=bool(settings.get("url_read_enabled", True)))
    url_hint_var = tk.StringVar(value="")
    url_row = ttk.Frame(main)
    url_row.pack(fill="x", pady=(1, 2))
    url_read_chk = ttk.Checkbutton(url_row, text="Читать ссылки из сообщения (URL)", variable=url_read_var)
    url_read_chk.pack(side="left", padx=(0, 8))
    ttk.Label(url_row, textvariable=url_hint_var, foreground="#475569").pack(side="left", fill="x", expand=True)

    def update_url_read_ui(persist: bool = False, *_args):
        if url_read_var.get():
            url_hint_var.set("Вкл: бесплатно читает страницы по http(s)-ссылкам из сообщения силами Python.")
        else:
            url_hint_var.set("Выкл: ссылки из сообщения передаются как обычный текст без загрузки страниц.")
        if persist:
            try:
                save_cfg(quiet=True)
            except Exception as exc:
                logger.error("save_cfg_failed (%s)", type(exc).__name__, exc_info=True)
                status_var.set(f"Не удалось сохранить настройки: {type(exc).__name__}")

    url_read_var.trace_add("write", lambda *_a: update_url_read_ui(persist=True))
    update_url_read_ui(persist=False)

    pending_attachments: list[dict] = []
    temp_clip_dir = Path(tempfile.gettempdir()) / "ue_ai_agent_clips"

    attach_bar = ttk.Frame(main)
    attach_bar.pack(fill="x", pady=(2, 2))

    def cleanup_temp_attachment(att: dict) -> None:
        if att.get("is_temp"):
            with contextlib.suppress(OSError):
                # Временный файл вложения уже удалён или занят другим процессом; уборка безопасна.
                Path(att["path"]).unlink(missing_ok=True)

    def remove_attachment(att_id: str) -> None:
        kept: list[dict] = []
        for a in pending_attachments:
            if a["id"] == att_id:
                cleanup_temp_attachment(a)
            else:
                kept.append(a)
        pending_attachments[:] = kept
        render_attachments()

    def clear_attachments() -> None:
        for a in pending_attachments:
            cleanup_temp_attachment(a)
        pending_attachments.clear()
        render_attachments()

    def render_attachments() -> None:
        for child in attach_bar.winfo_children():
            child.destroy()
        if not pending_attachments:
            ttk.Label(
                attach_bar,
                text="Перетащите сюда фото, PDF, Word (.docx), Excel (.xlsx/.csv), .zip или код — либо нажмите «+» (Ctrl+V вставит скриншот)",
                foreground="#64748b",
                font=("Segoe UI", 8),
            ).pack(anchor="w")
            return

        row_frame = ttk.Frame(attach_bar)
        row_frame.pack(fill="x")
        col = 0
        max_cols = 4
        for att in pending_attachments:
            if col >= max_cols:
                row_frame = ttk.Frame(attach_bar)
                row_frame.pack(fill="x", pady=(2, 0))
                col = 0
            chip = tk.Frame(row_frame, bg="#e2e8f0", bd=1, relief="solid", padx=6, pady=2)
            chip.pack(side="left", padx=(0, 6))
            short_name = clean_for_tk(att["name"] if len(att["name"]) <= 28 else att["name"][:25] + "...")
            tk.Label(
                chip,
                text=f"[Файл] {short_name} ({att['displaySize']})",
                bg="#e2e8f0",
                fg="#0f172a",
                font=("Segoe UI", 8),
            ).pack(side="left")
            tk.Button(
                chip,
                text="✕",
                command=lambda aid=att["id"]: remove_attachment(aid),
                bg="#e2e8f0",
                fg="#475569",
                relief="flat",
                bd=0,
                padx=4,
                font=("Segoe UI", 8, "bold"),
                cursor="hand2",
            ).pack(side="left")
            col += 1
        if len(pending_attachments) > 1:
            ttk.Button(row_frame, text="Очистить", command=clear_attachments).pack(side="right")

    def add_attachment_paths(paths: list[str], is_temp: bool = False) -> None:
        errors: list[str] = []
        added = 0
        for raw_p in paths:
            if len(pending_attachments) >= ATTACHMENT_MAX_COUNT:
                errors.append(f"Максимум {ATTACHMENT_MAX_COUNT} вложений в одном сообщении.")
                break
            norm_p = str(Path(raw_p))
            if any(a["path"] == norm_p for a in pending_attachments):
                continue
            try:
                parsed = parse_attachment(Path(raw_p), is_temp=is_temp)
                if parsed["kind"] == "binary":
                    cur_bin = sum(a["size"] for a in pending_attachments if a["kind"] == "binary")
                    if cur_bin + parsed["size"] > ATTACHMENT_TOTAL_BINARY:
                        raise ValueError(
                            f"Суммарный размер медиа/PDF превышает {format_file_size(ATTACHMENT_TOTAL_BINARY)}."
                        )
                pending_attachments.append(parsed)
                added += 1
            except Exception as exc:
                logger.warning("add_attachment_failed (%s)", type(exc).__name__)
                errors.append(str(exc))
        render_attachments()
        if added:
            status_var.set(f"Прикреплено файлов: {len(pending_attachments)}")
        if errors:
            messagebox.showwarning("Вложения UE AI Agent", "\n".join(errors), parent=root)

    def pick_files_dialog() -> None:
        selected = filedialog.askopenfilenames(
            parent=root,
            title="Прикрепить файлы к чату",
            filetypes=[
                (
                    "Поддерживаемые файлы",
                    "*.png *.jpg *.jpeg *.webp *.gif *.pdf *.docx *.xlsx *.csv *.tsv *.zip *.txt *.md *.log *.ini *.json *.h *.hpp *.cpp *.c *.cs *.py *.uproject",
                ),
                ("Изображения", "*.png *.jpg *.jpeg *.webp *.gif"),
                ("Документы, таблицы и архивы", "*.pdf *.docx *.xlsx *.csv *.tsv *.zip *.txt *.md *.log"),
                ("Код и конфиги", "*.h *.hpp *.cpp *.c *.cs *.py *.ini *.json *.uproject"),
                ("Все файлы", "*.*"),
            ],
        )
        if selected:
            add_attachment_paths(list(selected))

    def paste_clipboard_screenshot() -> None:
        try:
            clip_file = grab_clipboard_image(temp_clip_dir)
            if clip_file is None:
                status_var.set("В буфере обмена нет текста или изображения.")
                return
            add_attachment_paths([str(clip_file)], is_temp=True)
        except Exception as exc:
            messagebox.showwarning("Буфер обмена", f"Не удалось прочитать изображение из буфера обмена: {exc}", parent=root)

    input_row = ttk.Frame(main)
    input_row.pack(fill="x", pady=(2, 2))

    def attach_latest_ue_log(extra_path: Path | None = None) -> None:
        try:
            proj_root = active_project_root(load_settings(base_dir))
            parts: list[str] = []
            if extra_path and extra_path.is_file():
                parts.append(f"=== ОТЧЁТ ВЫПОЛНЕНИЯ ({extra_path.name}) ===\n" + extra_path.read_text(encoding="utf-8-sig", errors="replace")[-16000:])
            else:
                logs_dir = proj_root / META_DIR / "Логи"
                if logs_dir.is_dir():
                    agent_logs = sorted(logs_dir.glob("*.log"), key=lambda p: p.stat().st_mtime_ns, reverse=True)
                    if agent_logs:
                        parts.append(f"=== ПОСЛЕДНИЙ ЛОГ АГЕНТА ({agent_logs[0].name}) ===\n" + agent_logs[0].read_text(encoding="utf-8-sig", errors="replace")[-12000:])
            ue_tail = collect_ue_log_tail(proj_root, max_lines=90)
            if ue_tail:
                parts.append("=== ЛОГ UNREAL ENGINE (Saved/Logs) ===\n" + ue_tail)
            if not parts:
                messagebox.showinfo("Логи UE 5.8", "Свежие логи UE 5.8 или сборки пока не найдены.", parent=root)
                return
            temp_clip_dir.mkdir(parents=True, exist_ok=True)
            out_log = temp_clip_dir / f"ue_log_{int(time.time())}.log"
            out_log.write_text("\n\n".join(parts), encoding="utf-8")
            add_attachment_paths([str(out_log)], is_temp=True)
        except Exception as exc:
            messagebox.showwarning("Логи UE 5.8", f"Не удалось собрать лог: {exc}", parent=root)

    plus_menu = tk.Menu(root, tearoff=0)
    plus_menu.add_command(label="Прикрепить файлы (фото, PDF, Word, Excel, код)...", command=pick_files_dialog)
    plus_menu.add_command(label="Вставить скриншот из буфера обмена", command=paste_clipboard_screenshot)
    plus_menu.add_command(label="Приложить последний лог UE 5.8 (Saved/Logs)", command=attach_latest_ue_log)
    plus_menu.add_separator()
    plus_menu.add_command(label="Очистить вложения", command=clear_attachments)

    def show_plus_menu():
        plus_menu.entryconfigure("Очистить вложения", state="normal" if pending_attachments else "disabled")
        bx = plus_btn.winfo_rootx()
        by = plus_btn.winfo_rooty() + plus_btn.winfo_height()
        try:
            plus_menu.tk_popup(bx, by)
        finally:
            plus_menu.grab_release()

    plus_btn = tk.Button(
        input_row,
        text="+",
        width=3,
        font=("Segoe UI", 14, "bold"),
        bg="#f1f5f9",
        fg="#0f172a",
        relief="raised",
        bd=1,
        cursor="hand2",
        command=show_plus_menu,
    )
    plus_btn.pack(side="left", fill="y", padx=(0, 6))

    active_cancel = {"ev": None}

    def stop_ai_loop():
        ev = active_cancel.get("ev")
        if ev is not None:
            ev.set()
            stop_btn.configure(state="disabled")
            status_var.set("Останавливаю MCP-агента после завершения текущего шага...")

    stop_btn = ttk.Button(input_row, text="Стоп", command=stop_ai_loop, state="disabled")
    stop_btn.pack(side="right", fill="y", padx=(4, 0))

    ask_btn = ttk.Button(input_row, text="Отправить", command=lambda: ask_ai())
    ask_btn.pack(side="right", fill="y", padx=(6, 0))

    task_box = tk.Text(input_row, height=3, wrap="word", font=("Segoe UI", 10))
    task_box.pack(side="left", fill="both", expand=True)
    attach_clipboard_support(task_box, editable=True, on_image_paste=paste_clipboard_screenshot)

    auto_run_var = tk.BooleanVar(value=bool(settings.get("auto_run_scripts", False)))
    keep_open_var = tk.BooleanVar(value=bool(settings.get("keep_ue_open_after_script", False)))
    bridge_status_var = tk.StringVar(value="UE 5.8: проверка...")
    script_var = tk.StringVar(value="")

    ue_opts_row = ttk.Frame(main)
    ue_opts_row.pack(fill="x", pady=(2, 1))
    build_chk = ttk.Checkbutton(ue_opts_row, text="Сборка UE 5.8 после C++", variable=build_var)
    build_chk.pack(side="left", padx=(0, 10))
    auto_run_chk = ttk.Checkbutton(ue_opts_row, text="Автозапуск Scripts/*.py после применения", variable=auto_run_var)
    auto_run_chk.pack(side="left", padx=(0, 10))
    install_bridge_btn = ttk.Button(ue_opts_row, text="Установить мост UE")
    install_bridge_btn.pack(side="right")
    ttk.Label(ue_opts_row, textvariable=bridge_status_var, foreground="#0f766e").pack(side="right", padx=(6, 8))

    auto_run_var.trace_add("write", lambda *_a: save_cfg(quiet=True))

    script_row = ttk.Frame(main)
    script_row.pack(fill="x", pady=(1, 2))
    ttk.Label(script_row, text="Скрипт UE:").pack(side="left", padx=(0, 6))
    script_combo = ttk.Combobox(script_row, textvariable=script_var, values=[], state="readonly", width=36)
    script_combo.pack(side="left", fill="x", expand=True, padx=(0, 6))
    run_script_btn = ttk.Button(script_row, text="Выполнить в UE 5.8")
    run_script_btn.pack(side="left", padx=(0, 8))
    keep_open_chk = ttk.Checkbutton(script_row, text="Оставить UE открытым", variable=keep_open_var)
    keep_open_chk.pack(side="left")

    keep_open_var.trace_add("write", lambda *_a: save_cfg(quiet=True))

    btn_row = ttk.Frame(main)
    btn_row.pack(fill="x", pady=4)

    def set_busy(busy: bool, cancellable: bool = False):
        state = "disabled" if busy else "normal"
        ask_btn.configure(state=state)
        plus_btn.configure(state=state)
        build_btn.configure(state=state)
        new_chat_btn.configure(state=state)
        snapshot_btn.configure(state=state)
        think_chk.configure(state=state)
        url_read_chk.configure(state=state)
        build_chk.configure(state=state)
        auto_run_chk.configure(state=state)
        keep_open_chk.configure(state=state)
        mcp_bridge_chk.configure(state=state)
        epic_mcp_chk.configure(state=state)
        install_bridge_btn.configure(state=state)
        run_script_btn.configure(state=state)
        stop_btn.configure(state="normal" if (busy and cancellable) else "disabled")
        if busy:
            think_combo.configure(state="disabled")
            mcp_policy_combo.configure(state="disabled")
            script_combo.configure(state="disabled")
            apply_btn.configure(state="disabled")
            discard_btn.configure(state="disabled")
        else:
            think_combo.configure(state="readonly" if thinking_var.get() else "disabled")
            mcp_policy_combo.configure(state="readonly")
            script_combo.configure(state="readonly" if script_combo["values"] else "disabled")
            update_apply_button()

    def confirm_mcp_write_from_worker(tool_name: str, args: dict) -> bool:
        done = threading.Event()
        answer = {"ok": False}
        args_preview = clean_for_tk(json.dumps(args or {}, ensure_ascii=False, indent=2)[:1200])

        def ask_on_ui():
            try:
                answer["ok"] = bool(
                    messagebox.askyesno(
                        "Подтверждение действия MCP",
                        f"Агент хочет выполнить изменяющее действие в проекте/редакторе:\n\n"
                        f"Инструмент: {tool_name}\n\n"
                        f"Параметры:\n{args_preview}\n\n"
                        "Разрешить выполнение?",
                        parent=root,
                    )
                )
            finally:
                done.set()

        root.after(0, ask_on_ui)
        done.wait()
        return answer["ok"]

    def ask_ai():
        save_cfg(quiet=True)
        msg_text = task_box.get("1.0", "end").strip()
        if not msg_text and not pending_attachments:
            messagebox.showwarning("UE AI Agent", "Введите сообщение или прикрепите файл.", parent=root)
            return
        if not msg_text:
            msg_text = "Проанализируй прикреплённые вложения в контексте проекта."
        try:
            key = load_gemini_key(base_dir)
            cur = load_settings(base_dir)
            proj_root = active_project_root(cur)
        except Exception as exc:
            messagebox.showerror("UE AI Agent", mask_api_key(str(exc)), parent=root)
            return

        cur_mode = mode_var.get()
        cur_think_on = bool(thinking_var.get())
        cur_effort = THINKING_LABEL_TO_CODE.get(effort_label_var.get(), "MEDIUM")
        cur_url_read = bool(url_read_var.get())
        cur_mcp_policy = MCP_POLICY_LABEL_TO_CODE.get(mcp_policy_label_var.get(), "confirm_writes")
        cur_mcp_max_steps = int(cur.get("mcp_max_steps") or MCP_DEFAULT_MAX_STEPS)
        detected_urls = extract_urls_from_text(msg_text) if cur_url_read else []
        if cur_mode == "mcp":
            think_badge = "LOW (авто)" if cur_think_on else "Выкл"
        else:
            think_badge = THINKING_SHORT_NAMES.get(cur_effort, cur_effort) if cur_think_on else "Выкл"
        history_snapshot = [m for m in chat_history if m.get("role") in ("user", "model")]
        sent_attachments = [dict(a) for a in pending_attachments]
        att_labels = [f"{a['name']} ({a['displaySize']})" for a in sent_attachments]
        clear_attachments()

        user_entry = {
            "role": "user",
            "mode": cur_mode,
            "thinking": think_badge,
            "urlCount": len(detected_urls),
            "text": msg_text,
            "attachments": att_labels,
            "ts": time.strftime("%H:%M"),
        }
        chat_history.append(user_entry)
        save_chat_history(proj_root, chat_history)
        render_chat_feed()
        task_box.delete("1.0", "end")

        cancel_ev = threading.Event()
        active_cancel["ev"] = cancel_ev

        if detected_urls:
            status_var.set(f"Читаю ссылки из сообщения ({len(detected_urls)} шт.)...")
        elif cur_mode == "mcp":
            status_var.set(f"Запускаю MCP-агента (политика: {MCP_POLICY_CODE_TO_LABEL.get(cur_mcp_policy, cur_mcp_policy)})...")
        else:
            status_var.set(f"Отправляю сообщение ({cur_mode.upper()}, мышление: {think_badge}) в Gemini...")
        set_busy(True, cancellable=(cur_mode == "mcp"))

        def worker():
            try:
                url_pages: list[dict] = []
                url_errors: list[dict] = []
                if detected_urls:
                    url_pages, url_errors = fetch_urls_context(detected_urls)
                    root.after(
                        0,
                        lambda: status_var.set(
                            f"Отправляю сообщение ({cur_mode.upper()}, мышление: {think_badge}, ссылок: {len(url_pages)}) в Gemini..."
                        ),
                    )

                if cur_mode == "mcp":
                    res = request_gemini_mcp_loop(
                        key,
                        cur.get("model", "gemini-4-hydrogen"),
                        cur["active_project"],
                        proj_root,
                        base_dir,
                        history_snapshot,
                        msg_text,
                        build_var.get(),
                        attachments=sent_attachments,
                        thinking_enabled=cur_think_on,
                        thinking_effort=cur_effort,
                        url_pages=url_pages,
                        url_errors=url_errors,
                        mcp_policy=cur_mcp_policy,
                        max_steps=cur_mcp_max_steps,
                        on_step=lambda _s, _m, lbl: root.after(0, lambda t=lbl: status_var.set(t)),
                        confirm_fn=confirm_mcp_write_from_worker,
                        cancel_event=cancel_ev,
                        epic_mcp_enabled=bool(epic_mcp_var.get()),
                        bridge_channel_enabled=bool(mcp_bridge_var.get()),
                    )
                else:
                    if cur_mode == "plan":
                        ctx_budget = 35_000 if sent_attachments else 70_000
                    else:
                        ctx_budget = 180_000
                    ctx = collect_safe_context(proj_root, max_total_chars=ctx_budget)

                    def on_stream_progress(stage: str, thought_c: int, out_c: int):
                        if stage == "thinking":
                            txt = f"Gemini думает ({thought_c} симв.)..."
                        elif stage == "text":
                            txt = f"Gemini формирует ответ ({out_c} симв.)..."
                        else:
                            return
                        root.after(0, lambda msg=txt: status_var.set(msg))

                    res = request_gemini_chat(
                        key,
                        cur.get("model", "gemini-4-hydrogen"),
                        cur["active_project"],
                        cur_mode,
                        history_snapshot,
                        msg_text,
                        build_var.get(),
                        ctx,
                        attachments=sent_attachments,
                        thinking_enabled=cur_think_on,
                        thinking_effort=cur_effort,
                        url_pages=url_pages,
                        url_errors=url_errors,
                        on_progress=on_stream_progress,
                    )

                allowed_changes, blocked_paths = filter_changes_for_mode(cur_mode, res.get("changes", []))
                diff_lines: list[str] = []
                for item in allowed_changes:
                    rel = check_relative_path(item["path"])
                    dst = safe_target(proj_root, rel)
                    before = dst.read_text(encoding="utf-8-sig", errors="replace").splitlines(True) if dst.is_file() else []
                    after = item["content"].splitlines(True)
                    diff_lines.append(f"=== {rel.as_posix()} ===")
                    d = list(difflib.unified_diff(before, after, fromfile="было", tofile="станет"))
                    if d:
                        diff_lines.extend(l.rstrip("\r\n") for l in d)
                    else:
                        diff_lines.append("(без изменений — файл уже совпадает)")

                reply_text = (res.get("reply") or "").strip() or "Готово."
                if blocked_paths:
                    reply_text += (
                        "\n\n[Защита режима Plan: пропущены правки кода вне Docs/*.md: "
                        + ", ".join(blocked_paths)
                        + ". Переключитесь в режим Code, чтобы внести правки в код.]"
                    )

                ai_entry = {
                    "role": "model",
                    "mode": cur_mode,
                    "text": reply_text,
                    "planSteps": res.get("planSteps") or [],
                    "mcpTrace": res.get("toolLog") or [],
                    "sources": res.get("sources") or [],
                    "urlErrors": url_errors,
                    "diffLines": diff_lines,
                    "paths": [c["path"] for c in allowed_changes],
                    "ts": time.strftime("%H:%M"),
                }

                def finish_ok():
                    active_cancel["ev"] = None
                    chat_history.append(ai_entry)
                    save_chat_history(proj_root, chat_history)
                    if allowed_changes:
                        pending_patch["data"] = {
                            "buildRecommended": bool(res.get("buildRecommended")) and cur_mode in ("code", "mcp"),
                            "changes": allowed_changes,
                        }
                        status_var.set(f"Получены правки ({len(allowed_changes)} файл.). Нажмите «Применить» или продолжайте чат.")
                    else:
                        pending_patch["data"] = None
                        turn_cnt = sum(1 for m in chat_history if m.get("role") in ("user", "model"))
                        if res.get("cancelled"):
                            status_var.set(f"MCP-агент остановлен пользователем (шагов: {res.get('stepsUsed', 0)}).")
                        elif cur_mode == "mcp":
                            status_var.set(f"MCP-задача завершена (шагов: {res.get('stepsUsed', 0)}).")
                        elif url_errors and not url_pages:
                            status_var.set("Ответ получен (часть ссылок не удалось загрузить — см. подсказку в чате).")
                        elif turn_cnt >= 16:
                            status_var.set(
                                f"Ответ получен. В чате {turn_cnt} сообщ. — при желании нажмите «Новый чат», чтобы сжать итоги в {SUMMARY_REL_PATH}."
                            )
                        else:
                            status_var.set("Ответ получен.")
                    render_chat_feed()
                    refresh_bridge_status(async_probe=True, force_rerun=True)
                    set_busy(False)

                root.after(0, finish_ok)
            except Exception as exc:
                logger.warning("ask_ai worker error (%s)", type(exc).__name__, exc_info=True)
                err_msg = mask_api_key(str(exc), key)

                def finish_err(err_msg=err_msg):
                    active_cancel["ev"] = None
                    chat_history.append({"role": "system", "text": f"⚠ Ошибка: {err_msg}", "ts": time.strftime("%H:%M")})
                    save_chat_history(proj_root, chat_history)
                    render_chat_feed()
                    status_var.set(f"Ошибка: {err_msg}")
                    messagebox.showerror("UE AI Agent", err_msg, parent=root)
                    set_busy(False)

                root.after(0, finish_err)

        with request_context():
            logger.info(
                "user_request mode=%s urls=%d attachments=%d",
                cur_mode,
                len(detected_urls),
                len(sent_attachments),
            )
            ctx = contextvars.copy_context()
            threading.Thread(target=ctx.run, args=(worker,), daemon=True).start()

    task_box.bind("<Control-Return>", lambda _e: (ask_ai(), "break")[1])

    def refresh_scripts_list(prefer_script: str | None = None):
        try:
            proj_root = active_project_root(load_settings(base_dir))
            scripts = list_project_scripts(proj_root)
        except ValueError as exc:
            logger.debug("refresh_scripts_list_no_project (%s)", type(exc).__name__)
            scripts = []
        except Exception as exc:
            logger.warning("refresh_scripts_list_failed (%s)", type(exc).__name__, exc_info=True)
            scripts = []
        script_combo["values"] = scripts
        if prefer_script and prefer_script in scripts:
            script_var.set(prefer_script)
        elif scripts and script_var.get() not in scripts:
            script_var.set(scripts[0])
        elif not scripts:
            script_var.set("")
        script_combo.configure(state="readonly" if scripts else "disabled")

    _init_proto, _init_rev = get_embedded_bridge_meta()
    bridge_poll_state = {
        "in_flight": False,
        "gen": 0,
        "rerun": False,
        "last_info": None,
        "last_epic_info": None,
        "last_exp_proto": _init_proto,
        "last_exp_rev": _init_rev,
    }

    def _collect_bridge_probe_snapshot():
        cur = load_settings(base_dir)
        bridge_enabled = bool(cur.get("mcp_channel_bridge", True))
        epic_enabled = bool(cur.get("epic_mcp_enabled", True))
        epic_url = str(cur.get("epic_mcp_url") or EPIC_MCP_DEFAULT_URL)
        epic_info = probe_epic_mcp_status(epic_url, enabled=epic_enabled, timeout=0.45, quiet_poll=True)
        notice = maybe_record_epic_security_notice(base_dir, epic_info)
        proj_root = active_project_root(cur)
        if bridge_enabled:
            info = probe_ue_bridge_status(proj_root, base_dir, quiet_poll=True)
        else:
            info = {
                "enabled": False,
                "status": "disabled",
                "installed": (proj_root / "Content" / "Python" / "ue_editor_bridge.py").is_file(),
                "editor_running": editor_is_running(),
            }
        exp_proto, exp_rev = get_embedded_bridge_meta()
        status_text = format_dual_channel_status(info, epic_info, exp_proto, exp_rev, bridge_channel_enabled=bridge_enabled)
        return proj_root, notice, status_text, info, epic_info, exp_proto, exp_rev

    def _apply_bridge_probe_snapshot(
        proj_root,
        notice,
        status_text: str,
        info=None,
        epic_info=None,
        exp_proto=None,
        exp_rev=None,
    ):
        if info is not None:
            bridge_poll_state["last_info"] = info
        if epic_info is not None:
            bridge_poll_state["last_epic_info"] = epic_info
        if exp_proto is not None:
            bridge_poll_state["last_exp_proto"] = exp_proto
        if exp_rev is not None:
            bridge_poll_state["last_exp_rev"] = exp_rev
        if notice:
            chat_history.append({"role": "system", "text": notice, "ts": time.strftime("%H:%M")})
            save_chat_history(proj_root, chat_history)
            render_chat_feed()
        bridge_status_var.set(status_text)

    def _apply_optimistic_channel_status():
        bridge_enabled = bool(mcp_bridge_var.get())
        epic_enabled = bool(epic_mcp_var.get())
        base_info = dict(bridge_poll_state.get("last_info") or {})
        if not bridge_enabled:
            base_info["enabled"] = False
            base_info["status"] = "disabled"
        elif base_info.get("status") == "disabled":
            base_info["status"] = "editor_closed"
        base_epic = dict(bridge_poll_state.get("last_epic_info") or {})
        if not epic_enabled:
            base_epic = {"enabled": False, "status": "disabled", "port": base_epic.get("port", 8000)}
        elif not base_epic or base_epic.get("status") == "disabled":
            base_epic = {"enabled": True, "status": "offline", "port": base_epic.get("port", 8000)}
        exp_proto = int(bridge_poll_state.get("last_exp_proto") or _init_proto)
        exp_rev = int(bridge_poll_state.get("last_exp_rev") or _init_rev)
        bridge_status_var.set(
            format_dual_channel_status(base_info, base_epic, exp_proto, exp_rev, bridge_channel_enabled=bridge_enabled)
        )

    def refresh_bridge_status(async_probe: bool = False, force_rerun: bool = False):
        if not async_probe:
            bridge_poll_state["gen"] += 1
            try:
                proj_root, notice, status_text, info, epic_info, exp_proto, exp_rev = _collect_bridge_probe_snapshot()
                _apply_bridge_probe_snapshot(proj_root, notice, status_text, info, epic_info, exp_proto, exp_rev)
            except ValueError as exc:
                logger.debug("refresh_bridge_status_no_project (%s)", type(exc).__name__)
                bridge_status_var.set("UE 5.8: выберите проект")
            except Exception as exc:
                log_once(
                    f"refresh_bridge_status_sync_failed:{type(exc).__name__}",
                    "refresh_bridge_status_sync_failed (%s)",
                    type(exc).__name__,
                    level=logging.WARNING,
                    exc_info=True,
                )
                bridge_status_var.set("UE 5.8: выберите проект")
            return

        if bridge_poll_state["in_flight"]:
            if force_rerun:
                bridge_poll_state["gen"] += 1
                bridge_poll_state["rerun"] = True
            return
        bridge_poll_state["in_flight"] = True
        bridge_poll_state["rerun"] = False
        if force_rerun:
            bridge_poll_state["gen"] += 1
        req_gen = bridge_poll_state["gen"]

        def probe_worker():
            try:
                proj_root, notice, status_text, info, epic_info, exp_proto, exp_rev = _collect_bridge_probe_snapshot()

                def on_done():
                    bridge_poll_state["in_flight"] = False
                    if req_gen == bridge_poll_state["gen"]:
                        _apply_bridge_probe_snapshot(proj_root, notice, status_text, info, epic_info, exp_proto, exp_rev)
                    if bridge_poll_state["rerun"]:
                        bridge_poll_state["rerun"] = False
                        refresh_bridge_status(async_probe=True)

                # Закрытие окна Tk или остановка цикла событий ожидаемо прерывают root.after.
                with contextlib.suppress(tk.TclError, RuntimeError):
                    root.after(0, on_done)
            except Exception as exc:
                if isinstance(exc, ValueError):
                    logger.debug("refresh_bridge_status_async_no_project (%s)", type(exc).__name__)
                else:
                    log_once(
                        f"refresh_bridge_status_async_failed:{type(exc).__name__}",
                        "refresh_bridge_status_async_failed (%s)",
                        type(exc).__name__,
                        level=logging.WARNING,
                        exc_info=True,
                    )

                def on_err():
                    bridge_poll_state["in_flight"] = False
                    if req_gen == bridge_poll_state["gen"]:
                        bridge_status_var.set("UE 5.8: выберите проект")
                    if bridge_poll_state["rerun"]:
                        bridge_poll_state["rerun"] = False
                        refresh_bridge_status(async_probe=True)

                # Закрытие окна Tk или остановка цикла событий ожидаемо прерывают root.after.
                with contextlib.suppress(tk.TclError, RuntimeError):
                    root.after(0, on_err)

        threading.Thread(target=probe_worker, daemon=True).start()

    def on_mcp_channel_toggle(*_args):
        save_cfg(quiet=True)
        if str(ask_btn.cget("state")) != "disabled":
            _apply_optimistic_channel_status()
            b_txt = "вкл" if mcp_bridge_var.get() else "выкл"
            e_txt = "вкл" if epic_mcp_var.get() else "выкл"
            status_var.set(f"Каналы MCP сохранены: Мост UE ({b_txt}), Epic MCP ({e_txt}).")
            root.after_idle(lambda: refresh_bridge_status(async_probe=True, force_rerun=True))

    mcp_bridge_var.trace_add("write", on_mcp_channel_toggle)
    epic_mcp_var.trace_add("write", on_mcp_channel_toggle)

    def schedule_bridge_poll():
        if str(ask_btn.cget("state")) != "disabled":
            refresh_bridge_status(async_probe=True)
        root.after(4500, schedule_bridge_poll)

    def ensure_python_plugin_ready(proj_root: Path) -> bool:
        if check_python_plugin_enabled(proj_root):
            return True
        if messagebox.askyesno(
            "Python Editor Script Plugin",
            "В файле *.uproject этого проекта не включён плагин PythonScriptPlugin.\n\n"
            "Без него Python-скрипты и мост в Unreal Engine 5.8 не запустятся.\n"
            "Включить PythonScriptPlugin в *.uproject автоматически (с резервной копией)?",
            parent=root,
        ):
            uproj = enable_python_plugin_in_uproject(proj_root)
            chat_history.append({
                "role": "system",
                "text": f"✓ В {uproj.name} включён плагин PythonScriptPlugin (резервная копия сохранена в _AIAgent/Резервные копии).",
                "ts": time.strftime("%H:%M"),
            })
            save_chat_history(proj_root, chat_history)
            render_chat_feed()
            return True
        return False

    def install_bridge_now():
        save_cfg(quiet=True)
        try:
            cur = load_settings(base_dir)
            proj_root = active_project_root(cur)
            if not ensure_python_plugin_ready(proj_root):
                return
            allow_exec = bool(cur.get("ue_execute_python", False))
            res = install_ue_bridge(proj_root, base_dir, ue_execute_python=allow_exec)
            bridge_warning = str(res.get("warning") or "").strip()
            msg_lines = [
                f"✓ Мост UE 5.8 установлен: {res['bridge_path']} и {res['init_path']} "
                f"(отдельный токен UE_BRIDGE_TOKEN сохранён в .env; ue_execute_python={'Вкл' if allow_exec else 'Выкл'})."
            ]
            if bridge_warning:
                msg_lines.append(f"⚠ {bridge_warning}")
            chat_history.append({
                "role": "system",
                "text": "\n".join(msg_lines),
                "ts": time.strftime("%H:%M"),
            })
            save_chat_history(proj_root, chat_history)
            render_chat_feed()
            refresh_bridge_status(async_probe=True, force_rerun=True)
            status_var.set(
                f"Мост UE 5.8 установлен; предупреждение: {bridge_warning}"
                if bridge_warning
                else "Мост UE 5.8 установлен в Content/Python/."
            )
            extra_msg = "\n\nТак как Unreal Editor сейчас открыт, один раз перезапустите его, чтобы мост активировался." if editor_is_running() else ""
            if bridge_warning:
                messagebox.showwarning(
                    "Мост Unreal Engine 5.8",
                    f"Файлы моста установлены в {res['bridge_path']} и {res['init_path']}.\n"
                    f"Локальный токен UE_BRIDGE_TOKEN настроен в .env.\n\n"
                    f"Предупреждение: {bridge_warning}{extra_msg}",
                    parent=root,
                )
            else:
                messagebox.showinfo(
                    "Мост Unreal Engine 5.8",
                    f"Файлы моста установлены в {res['bridge_path']} и {res['init_path']}.\n"
                    f"Локальный токен UE_BRIDGE_TOKEN настроен в .env.{extra_msg}",
                    parent=root,
                )
        except Exception as exc:
            logger.error("install_bridge_now_failed (%s)", type(exc).__name__, exc_info=True)
            messagebox.showerror("Мост UE 5.8", str(exc), parent=root)

    def start_script_thread(
        proj_root: Path,
        engine: Path | None,
        script_list: list[str],
        keep_open: bool,
        prefix: str = "",
    ):
        if not script_list:
            return
        if not ensure_python_plugin_ready(proj_root):
            status_var.set("Запуск отменён: включите PythonScriptPlugin в проекте.")
            return
        label = ", ".join(script_list)
        status_var.set(f"{prefix} Выполняю в UE 5.8: {label}...".strip())
        set_busy(True)

        def script_worker():
            try:
                results: list[dict] = []
                for sc in script_list:
                    res = run_ue_script_hybrid(proj_root, base_dir, engine, sc, keep_open=keep_open)
                    results.append(res)
                    if not res.get("ok"):
                        break

                def finish_scripts():
                    last_err_log: Path | None = None
                    had_err = False
                    for r in results:
                        mode_lbl = "живой мост" if r["mode"] == "bridge" else "UE -ExecutePythonScript"
                        sec = r["duration_ms"] / 1000.0
                        if r["ok"]:
                            out_preview = (r["stdout"] or "").strip()
                            msg = f"✓ Скрипт {r['script']} выполнен ({mode_lbl}, {sec:.1f} сек). Лог: {r['log_rel']}"
                            if out_preview:
                                msg += "\n" + out_preview[-1200:]
                            chat_history.append({"role": "system", "text": msg, "ts": time.strftime("%H:%M")})
                        else:
                            had_err = True
                            err_preview = (r["error"] or r["stderr"] or "Неизвестная ошибка").strip()
                            msg = f"⚠ Ошибка скрипта {r['script']} ({mode_lbl}, {sec:.1f} сек). Лог: {r['log_rel']}\n{err_preview[-1500:]}"
                            chat_history.append({"role": "system", "text": msg, "ts": time.strftime("%H:%M")})
                            last_err_log = proj_root / r["log_rel"]
                    save_chat_history(proj_root, chat_history)
                    render_chat_feed()
                    refresh_bridge_status(async_probe=True, force_rerun=True)
                    set_busy(False)
                    if had_err:
                        status_var.set(f"Скрипт завершился с ошибкой. Лог: {results[-1]['log_rel']}")
                        if messagebox.askyesno(
                            "Ошибка скрипта UE 5.8",
                            f"Скрипт {results[-1]['script']} завершился с ошибкой.\n\n"
                            "Прикрепить лог ошибки к чату, чтобы модель помогла исправить код?",
                            parent=root,
                        ):
                            attach_latest_ue_log(last_err_log)
                            if not task_box.get("1.0", "end").strip():
                                task_box.insert(
                                    "1.0",
                                    f"Скрипт {results[-1]['script']} завершился с ошибкой. Разбери причину по приложенному логу и предложи исправление.",
                                )
                    else:
                        status_var.set(f"Готово: выполнено скриптов UE 5.8 — {len(results)}.")

                root.after(0, finish_scripts)
            except Exception as exc:
                logger.warning("script_worker error (%s)", type(exc).__name__, exc_info=True)
                err_msg = str(exc)

                def fail_scripts(err_msg=err_msg):
                    chat_history.append({"role": "system", "text": f"⚠ Запуск скрипта прерван: {err_msg}", "ts": time.strftime("%H:%M")})
                    save_chat_history(proj_root, chat_history)
                    render_chat_feed()
                    refresh_bridge_status(async_probe=True, force_rerun=True)
                    status_var.set(f"Ошибка запуска скрипта: {err_msg}")
                    set_busy(False)
                    messagebox.showerror("Запуск скрипта UE 5.8", err_msg, parent=root)

                root.after(0, fail_scripts)

        with request_context():
            ctx = contextvars.copy_context()
            threading.Thread(target=ctx.run, args=(script_worker,), daemon=True).start()

    def run_selected_script():
        save_cfg(quiet=True)
        selected = script_var.get().strip()
        if not selected:
            messagebox.showinfo("Скрипты UE 5.8", "В папке Scripts/ пока нет Python-скриптов.", parent=root)
            return
        try:
            cur = load_settings(base_dir)
            proj_root = active_project_root(cur)
            engine = Path(cur["engine"]).resolve() if cur.get("engine") else None
            start_script_thread(proj_root, engine, [selected], bool(keep_open_var.get()))
        except Exception as exc:
            messagebox.showerror("Скрипты UE 5.8", str(exc), parent=root)

    install_bridge_btn.configure(command=install_bridge_now)
    run_script_btn.configure(command=run_selected_script)

    def start_build_thread(
        proj_root: Path,
        engine: Path | None,
        job: str,
        prefix: str,
        scripts_after: list[str] | None = None,
        keep_open_after: bool = False,
    ):
        status_var.set(f"{prefix} Запускаю сборку Unreal Engine 5.8...")
        set_busy(True)

        def build_worker():
            try:
                log_path = run_ue_build(proj_root, base_dir, engine, job)
                rel_log = log_path.relative_to(proj_root).as_posix()

                def ok_cb(rel_log=rel_log):
                    chat_history.append({"role": "system", "text": f"✓ Сборка UE 5.8 завершена успешно ({rel_log})."})
                    save_chat_history(proj_root, chat_history)
                    render_chat_feed()
                    status_var.set(f"{prefix} Сборка UE 5.8 завершена. Лог: {rel_log}")
                    set_busy(False)
                    if scripts_after:
                        start_script_thread(proj_root, engine, scripts_after, keep_open_after, prefix="После сборки:")
                    else:
                        messagebox.showinfo("UE AI Agent", f"Сборка UE 5.8 успешно завершена.\nЛог: {rel_log}", parent=root)

                root.after(0, ok_cb)
            except Exception as exc:
                logger.warning("build_worker error (%s)", type(exc).__name__, exc_info=True)
                err_msg = str(exc)

                def err_cb(err_msg=err_msg):
                    chat_history.append({"role": "system", "text": f"⚠ Ошибка сборки: {err_msg}"})
                    save_chat_history(proj_root, chat_history)
                    render_chat_feed()
                    status_var.set(f"Ошибка сборки: {err_msg}")
                    set_busy(False)
                    messagebox.showerror("UE AI Agent", err_msg, parent=root)

                root.after(0, err_cb)

        with request_context():
            ctx = contextvars.copy_context()
            threading.Thread(target=ctx.run, args=(build_worker,), daemon=True).start()

    def apply_patch():
        data = pending_patch.get("data")
        changes = (data or {}).get("changes") or []
        if not changes:
            messagebox.showinfo("UE AI Agent", "Нет ожидающих правок для применения.", parent=root)
            return
        try:
            cur = load_settings(base_dir)
            proj_root = active_project_root(cur)
            engine = Path(cur["engine"]).resolve() if cur.get("engine") else None
            should_build = build_var.get() and (bool(data.get("buildRecommended")) or has_cpp_changes(changes))
            changed_scripts = list_changed_scripts(changes)
            should_run_scripts = bool(auto_run_var.get()) and bool(changed_scripts)
            job = apply_changes(proj_root, base_dir, engine, changes, False)
            pending_patch["data"] = None
            update_apply_button()
            refresh_scripts_list(changed_scripts[0] if changed_scripts else None)
            if job != "без-изменений":
                chat_history.append({"role": "system", "text": f"✓ Изменения применены (резервная копия {job})."})
                save_chat_history(proj_root, chat_history)
                render_chat_feed()
            if should_build:
                build_job = job if job != "без-изменений" else time.strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:8]
                prefix = f"Изменения применены ({job})." if job != "без-изменений" else "Файлы уже актуальны."
                start_build_thread(
                    proj_root,
                    engine,
                    build_job,
                    prefix,
                    scripts_after=changed_scripts if should_run_scripts else None,
                    keep_open_after=bool(keep_open_var.get()),
                )
            elif should_run_scripts:
                start_script_thread(
                    proj_root,
                    engine,
                    changed_scripts,
                    bool(keep_open_var.get()),
                    prefix="После применения:",
                )
            elif job == "без-изменений":
                status_var.set("Изменений в файлах нет — содержимое уже совпадает.")
                messagebox.showinfo("UE AI Agent", "Файлы уже актуальны, изменений не потребовалось.", parent=root)
            else:
                hint = f" Можно запустить {changed_scripts[0]} кнопкой «Выполнить в UE 5.8»." if changed_scripts else ""
                status_var.set(f"Изменения применены (резервная копия {job}).{hint}")
                messagebox.showinfo("UE AI Agent", f"Изменения успешно применены.{hint}", parent=root)
        except Exception as exc:
            messagebox.showerror("UE AI Agent", str(exc), parent=root)

    def discard_patch():
        pending_patch["data"] = None
        update_apply_button()
        status_var.set("Предложенные правки отменены.")

    def build_now():
        save_cfg()
        try:
            cur = load_settings(base_dir)
            proj_root = active_project_root(cur)
            engine = Path(cur["engine"]).resolve() if cur.get("engine") else None
            job = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:8]
            start_build_thread(proj_root, engine, job, "Ручная проверка:")
        except Exception as exc:
            messagebox.showerror("UE AI Agent", str(exc), parent=root)

    def do_undo():
        try:
            proj_root = active_project_root(load_settings(base_dir))
            job = undo_last(proj_root)
            chat_history.append({"role": "system", "text": f"↺ Изменения откачены ({job})."})
            save_chat_history(proj_root, chat_history)
            render_chat_feed()
            refresh_scripts_list()
            status_var.set(f"Откачено: {job}")
        except Exception as exc:
            messagebox.showerror("UE AI Agent", str(exc), parent=root)

    def make_snapshot_now():
        save_cfg(quiet=True)
        try:
            proj_root = active_project_root(load_settings(base_dir))
            snap_path, file_count = create_chat_snapshot(proj_root)
            rel_snap = snap_path.relative_to(proj_root).as_posix()
            status_var.set(f"Снимок обновлён: {rel_snap} ({file_count} файл.).")
            open_dir = messagebox.askyesno(
                "Снимок для нового чата",
                f"Архив {rel_snap} обновлён ({file_count} файл.).\n\nОткрыть папку со снимком в Проводнике?",
                parent=root,
            )
            if open_dir and os.name == "nt":
                subprocess.Popen(["explorer", "/select,", str(snap_path)])
        except Exception as exc:
            messagebox.showerror("Снимок для чата", str(exc), parent=root)

    apply_btn = ttk.Button(btn_row, text="Применить", command=apply_patch, state="disabled")
    apply_btn.pack(side="left", padx=(0, 6))
    discard_btn = ttk.Button(btn_row, text="Сбросить правки", command=discard_patch, state="disabled")
    discard_btn.pack(side="left", padx=6)
    ttk.Button(btn_row, text="Откат", command=do_undo).pack(side="left", padx=6)
    build_btn = ttk.Button(btn_row, text="Собрать UE 5.8", command=build_now)
    build_btn.pack(side="left", padx=6)
    snapshot_btn = ttk.Button(btn_row, text="Снимок для чата", command=make_snapshot_now)
    snapshot_btn.pack(side="left", padx=6)
    ttk.Button(btn_row, text="Сохранить пути", command=save_cfg).pack(side="left", padx=6)

    ttk.Label(main, textvariable=status_var, wraplength=780).pack(anchor="w", pady=(4, 0))
    render_attachments()
    reload_project_chat()
    refresh_scripts_list()
    refresh_bridge_status(async_probe=True)
    root.after(150, lambda: enable_windows_drag_drop(root, add_attachment_paths))
    root.after(4500, schedule_bridge_poll)
    if on_ready is not None:
        gui_ctx = {
            "root": root,
            "base_dir": base_dir,
            "bridge_status_var": bridge_status_var,
            "status_var": status_var,
            "mode_var": mode_var,
            "mcp_bridge_var": mcp_bridge_var,
            "epic_mcp_var": epic_mcp_var,
            "mcp_bridge_chk": mcp_bridge_chk,
            "epic_mcp_chk": epic_mcp_chk,
            "mcp_channels_row": mcp_channels_row,
            "mode_row": mode_row,
            "mode_hint_row": mode_hint_row,
            "ue_opts_row": ue_opts_row,
            "install_bridge_btn": install_bridge_btn,
            "ask_btn": ask_btn,
            "set_busy": set_busy,
            "refresh_bridge_status": refresh_bridge_status,
        }
        root.after(180, lambda: on_ready(gui_ctx))
    root.mainloop()


if __name__ == "__main__":
    launch_gui(here_dir())
