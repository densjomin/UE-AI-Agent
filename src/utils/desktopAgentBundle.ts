import JSZip from 'jszip';
import { buildInitUnrealPy, buildUeEditorBridgePy } from './ueBridgeBundle';

export const APP_VERSION = '1.1.2';

function encodeUtf8Base64(text: string): string {
  const bytes = new TextEncoder().encode(text);
  let bin = '';
  for (let i = 0; i < bytes.length; i++) {
    bin += String.fromCharCode(bytes[i]);
  }
  return btoa(bin);
}

export interface DesktopAgentConfig {
  projectName: string;
  projectPath: string;
  enginePath: string;
  model: string;
}

export function buildAgentLauncherCmd(): string {
  return [
    '@echo off',
    'chcp 65001 >nul',
    'where py >nul 2>nul',
    'if not errorlevel 1 (',
    '    py -3 -X utf8 "%~dp0ai_agent.py"',
    '    if not errorlevel 1 exit /b 0',
    '    echo.',
    '    echo Программа завершилась с ошибкой (код %errorlevel%^).',
    '    pause',
    '    exit /b %errorlevel%',
    ')',
    'where python >nul 2>nul',
    'if not errorlevel 1 (',
    '    python -X utf8 "%~dp0ai_agent.py"',
    '    if not errorlevel 1 exit /b 0',
    '    echo.',
    '    echo Программа завершилась с ошибкой (код %errorlevel%^).',
    '    pause',
    '    exit /b %errorlevel%',
    ')',
    'echo.',
    'echo Python 3.10+ не найден. Установите Python с https://www.python.org/downloads/windows/',
    'echo При установке отметьте галку "Add python.exe to PATH".',
    'pause',
    '',
  ].join('\r\n');
}

export function buildAgentEnvExample(): string {
  return [
    '# Вставьте ваш ключ из Google AI Studio (https://aistudio.google.com/apikey)',
    '# и переименуйте этот файл в .env перед запуском ЗАПУСТИТЬ_АГЕНТ.cmd',
    'GEMINI_API_KEY=',
    '',
    '# Отдельный локальный токен для живого моста Unreal Engine 5.8 (127.0.0.1).',
    '# Если оставить пустым, программа сгенерирует его автоматически при установке моста.',
    'UE_BRIDGE_TOKEN=',
    '',
  ].join('\r\n');
}

export function buildAgentSettingsJson(config: DesktopAgentConfig): string {
  const name = config.projectName.trim() || 'ActiveProject';
  const cleanProject = config.projectPath.trim();
  const cleanEngine = config.enginePath.trim();

  return (
    JSON.stringify(
      {
        schema: 1,
        version: APP_VERSION,
        active_project: name,
        projects: {
          [name]: cleanProject,
        },
        engine: cleanEngine || null,
        model: config.model || 'gemini-4-hydrogen',
        thinking_enabled: true,
        thinking_effort: 'MEDIUM',
        url_read_enabled: true,
        auto_run_scripts: false,
        ue_execute_python: false,
        keep_ue_open_after_script: false,
      },
      null,
      2
    ) + '\n'
  );
}

export function buildStandaloneAgentPy(): string {
  return `"""Самостоятельный десктоп-агент для проектов и Unreal Engine 5.8 через Gemini API (Python 3.10+)."""
import base64
import contextlib
import difflib
import hashlib
from html import unescape
from html.parser import HTMLParser
import io
import ipaddress
import json
import os
from pathlib import Path
import queue
import re
import secrets
import socket
import stat
import subprocess
import sys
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

APP_VERSION = "${APP_VERSION}"
CONFIG_FILE = "settings.json"
ENV_FILE = ".env"
META_DIR = "_AIAgent"
BUILD_LOCK_NAME = "build.lock"
SNAPSHOT_NAME = "ДЛЯ_НОВОГО_ЧАТА.zip"
SUMMARY_REL_PATH = "Docs/Выжимка_чата.md"
BRIDGE_STATE_FILE = "bridge_state.json"
BRIDGE_CONFIG_FILE = "bridge_config.json"
UE_BRIDGE_PY_B64 = "${encodeUtf8Base64(buildUeEditorBridgePy())}"
INIT_UNREAL_PY_B64 = "${encodeUtf8Base64(buildInitUnrealPy())}"
SNAPSHOT_FILE_LIMIT = 2 * 1024 * 1024
SNAPSHOT_MAX_EXPANDED = 32 * 1024 * 1024
SNAPSHOT_MAX_FILES = 1000
MAX_ZIP_EXPANDED = 8 * 1024 * 1024
MAX_ZIP_ENTRIES = 120
URL_READ_MAX_COUNT = 3
URL_READ_TIMEOUT = 12
URL_READ_MAX_BYTES = 1_500_000
URL_READ_MAX_CHARS = 24_000
URL_EXTRACT_RE = re.compile(r"https?://[^\\s<>\\x22\\x27]+", re.I)

ALLOWED = {
    "Docs": {".txt", ".md"},
    "Source": {".cpp", ".c", ".h", ".hpp", ".inl", ".cs", ".py", ".js", ".ts"},
    "Config": {".ini", ".json", ".toml"},
    "Scripts": {".py"},
}

RESERVED_RE = re.compile(r"CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³]", re.I)
SENSITIVE_RE = re.compile(
    rb"BEGIN [A-Z ]*PRIVATE KEY|(?:password|secret|token|api[_-]?key)[\\x22\\x27]?\\s*[:=]\\s*[\\x22\\x27]?\\S{8,}",
    re.I,
)
PRIVATE_KEY_TEXT_RE = re.compile(r"BEGIN [A-Z ]*PRIVATE KEY", re.I)
MAX_CONTEXT_FILE = 512 * 1024

SNAPSHOT_AGENTS_FALLBACK = """# Память и старт в новом чате (UE 5.8)

Если тебе отправили этот архив \`ДЛЯ_НОВОГО_ЧАТА.zip\`, сначала прочитай:
1. \`AGENTS.md\` (если есть) и \`00_ПРОВЕРЬ_ПЕРЕД_ОТПРАВКОЙ.txt\`;
2. \`Docs/Выжимка_чата.md\` (если есть) и правила/документацию в папке \`Docs/\`;
3. \`*.uproject\` и нужные файлы в \`Source/\`, \`Config/\`, \`Scripts/\`.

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
    atomic_write(path, (json.dumps(data, ensure_ascii=False, indent=2) + "\\n").encode("utf-8"))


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
    clean = raw_name.replace("\\\\", "/").strip()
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
            or any(ord(ch) < 32 or ch in '<>:"\\\\|?*' for ch in part)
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
        atomic_write(env_path, ("\\n".join(new_lines) + "\\n").encode("utf-8"))
    else:
        atomic_write(env_path, f"UE_BRIDGE_TOKEN={token}\\n".encode("utf-8"))
    return token


def load_settings(base_dir: Path) -> dict:
    cfg = base_dir / CONFIG_FILE
    if not cfg.is_file():
        return {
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
        }
    return read_json(cfg)


def active_project_root(settings: dict) -> Path:
    name = settings.get("active_project", "")
    raw = settings.get("projects", {}).get(name, "")
    if not raw:
        raise ValueError("Не выбран активный проект.")
    root = Path(os.path.expandvars(raw)).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"Папка проекта не найдена: {root}")
    return root


def collect_safe_context(root: Path) -> list[str]:
    snippets = []
    candidates = [*sorted(root.glob("*.uproject")), root / "AGENTS.md"]
    for folder in ("Docs", "Source", "Config", "Scripts"):
        base = root / folder
        if base.is_dir() and not is_reparse_or_link(base):
            for cur, dirs, files in os.walk(base):
                cur_path = Path(cur)
                dirs[:] = sorted(d for d in dirs if not d.startswith((".", "_")) and not is_reparse_or_link(cur_path / d))
                for fname in sorted(files):
                    fp = cur_path / fname
                    if fp.suffix.lower() in ALLOWED[folder]:
                        candidates.append(fp)
    for fp in candidates:
        if fp.name.startswith((".", "_")) or is_reparse_or_link(fp) or not fp.is_file():
            continue
        if fp.stat().st_size > MAX_CONTEXT_FILE:
            continue
        raw = fp.read_bytes()
        if b"\\0" in raw or SENSITIVE_RE.search(raw):
            continue
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeError:
            continue
        rel = fp.relative_to(root).as_posix()
        snippets.append(f"=== FILE: {rel} ===\\n{text[:24000]}")
    return snippets


CHAT_HISTORY_FILE = "chat_history.json"
CHAT_CONTEXT_TURNS = 12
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
    except Exception:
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


def extract_docx_text(raw: bytes) -> str:
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile as exc:
        raise ValueError("Файл .docx повреждён или не является корректным документом Word.") from exc
    with zf:
        if "word/document.xml" not in zf.namelist():
            raise ValueError("В файле .docx не найдено содержимое word/document.xml.")
        root = ET.fromstring(zf.read("word/document.xml"))

    def para_text(p_elem) -> str:
        buf: list[str] = []
        for node in p_elem.iter():
            ln = _xml_local_name(node.tag)
            if ln == "t" and node.text:
                buf.append(node.text)
            elif ln == "tab":
                buf.append("\\t")
            elif ln in ("br", "cr"):
                buf.append("\\n")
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
    text = "\\n".join(lines).strip()
    return text or "(Документ Word пуст)"


def extract_xlsx_text(raw: bytes) -> str:
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile as exc:
        raise ValueError("Файл .xlsx повреждён или не является корректной таблицей Excel.") from exc

    with zf:
        names = set(zf.namelist())
        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in names:
            ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in ss_root:
                if _xml_local_name(si.tag) == "si":
                    parts = [n.text or "" for n in si.iter() if _xml_local_name(n.tag) == "t"]
                    shared_strings.append("".join(parts))

        sheet_targets: list[tuple[str, str]] = []
        rels_map: dict[str, str] = {}
        if "xl/_rels/workbook.xml.rels" in names:
            rel_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
            for rel in rel_root:
                rid = rel.attrib.get("Id")
                target = rel.attrib.get("Target", "")
                if rid and target:
                    clean_target = target.lstrip("/")
                    if not clean_target.startswith("xl/"):
                        clean_target = "xl/" + clean_target
                    rels_map[rid] = clean_target

        if "xl/workbook.xml" in names:
            wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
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
            ws_root = ET.fromstring(zf.read(target_path))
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
                    vals.append(val_str.replace("\\r", " ").replace("\\n", " "))
                if any(v != "" for v in vals):
                    rows_out.append(" | ".join(vals))
            if rows_out:
                output_sections.append(f"### Лист: {sheet_name}\\n" + "\\n".join(rows_out))
            else:
                output_sections.append(f"### Лист: {sheet_name}\\n(пусто)")
    return "\\n\\n".join(output_sections).strip()


def _decode_text_bytes(raw: bytes) -> str:
    if b"\\0" in raw:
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
            entry_name = info.filename.replace("\\\\", "/").strip("/")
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
            data = zf.read(info)
            total_expanded += len(data)
            processed += 1
            if ext == ".docx":
                try:
                    entry_text = extract_docx_text(data)
                except Exception:
                    skipped += 1
                    continue
            elif ext == ".xlsx":
                try:
                    entry_text = extract_xlsx_text(data)
                except Exception:
                    skipped += 1
                    continue
            elif ext in TEXT_ATTACHMENT_EXTS:
                if b"\\0" in data or SENSITIVE_RE.search(data):
                    skipped += 1
                    continue
                try:
                    entry_text = _decode_text_bytes(data)
                except Exception:
                    skipped += 1
                    continue
            else:
                skipped += 1
                continue

            if PRIVATE_KEY_TEXT_RE.search(entry_text):
                skipped += 1
                continue
            sections.append(f"=== ВНУТРИ АРХИВА ({archive_name}): {entry_name} ===\\n{entry_text[:24000]}")

    if not sections:
        raise ValueError(f"В архиве {archive_name} не найдено безопасных текстовых файлов или документов.")
    header = f"[Распаковано из {archive_name}: {len(sections)} файл., пропущено/бинарных: {skipped}]"
    return header + "\\n\\n" + "\\n\\n".join(sections)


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
        if b"\\0" in raw:
            raise ValueError(f"Неподдерживаемый бинарный формат файла: {p.name}")
        text = _decode_text_bytes(raw)
        mime = "text/plain"

    if PRIVATE_KEY_TEXT_RE.search(text):
        raise ValueError(f"Обнаружен приватный ключ внутри {p.name}; отправка заблокирована.")
    if len(text) > ATTACHMENT_MAX_TEXT_CHARS:
        text = (
            text[:ATTACHMENT_MAX_TEXT_CHARS]
            + f"\\n\\n[... текст обрезан до {ATTACHMENT_MAX_TEXT_CHARS} символов ...]"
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
            except Exception:
                try:
                    old_ptr = old_proc_holder["ptr"]
                    if old_ptr:
                        return user32.CallWindowProcW(old_ptr, h, msg, wparam, lparam)
                    return user32.DefWindowProcW(h, msg, wparam, lparam)
                except Exception:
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
            except Exception:
                pass
            try:
                if root.winfo_exists():
                    root.after(80, poll_drops)
            except Exception:
                pass

        root._dnd_wndproc_ref = new_proc
        root._dnd_old_wndproc = old_proc
        root._dnd_queue = drop_queue
        root.after(80, poll_drops)
        return True
    except Exception:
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


def extract_urls_from_text(text: str) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()
    for match in URL_EXTRACT_RE.findall(text or ""):
        u = match.rstrip(".,;:!?\\x22\\x27>")
        while u.endswith(")") and u.count(")") > u.count("("):
            u = u[:-1].rstrip(".,;:!?\\x22\\x27>")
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


def validate_public_http_url(raw_url: str, resolver=None) -> str:
    parsed = urllib.parse.urlsplit((raw_url or "").strip())
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError("Разрешены только ссылки http:// или https://.")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("В ссылке отсутствует домен или адрес.")
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise ValueError(f"Локальный адрес заблокирован: {host}")
    try:
        ip_direct = ipaddress.ip_address(host)
    except ValueError:
        ip_direct = None
    if ip_direct is not None:
        if not _is_public_ip(ip_direct):
            raise ValueError(f"Частный или локальный IP заблокирован: {host}")
        return parsed.geturl()

    resolve_fn = resolver or socket.getaddrinfo
    try:
        infos = resolve_fn(host, parsed.port or (443 if scheme == "https" else 80), type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"Не удалось определить адрес сайта {host}: {exc}") from exc
    if not infos:
        raise ValueError(f"Сайт не найден по DNS: {host}")
    for info in infos:
        addr_str = info[4][0].split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(addr_str)
        except ValueError:
            continue
        if not _is_public_ip(ip_obj):
            raise ValueError(f"Ссылка ведёт на локальный/закрытый IP ({addr_str}) и заблокирована.")
    return parsed.geturl()


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        validate_public_http_url(target)
        return super().redirect_request(req, fp, code, msg, headers, target)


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

    def handle_starttag(self, tag: str, attrs) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS:
            self._skip_depth += 1
            return
        if t == "title" and self._skip_depth == 0:
            self._in_title = True
        if self._skip_depth > 0:
            return
        if t in self.BLOCK_TAGS:
            self.chunks.append("\\n")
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
            self.chunks.append("\\n")

    def handle_data(self, data: str) -> None:
        if not data:
            return
        if self._in_title:
            self.title_parts.append(data)
        if self._skip_depth == 0:
            self.chunks.append(data)

    def result(self) -> tuple[str, str]:
        title = re.sub(r"\\s+", " ", unescape("".join(self.title_parts))).strip()
        raw_text = unescape("".join(self.chunks))
        lines = [re.sub(r"[ \\t\\r\\f\\v]+", " ", ln).strip() for ln in raw_text.splitlines()]
        clean_lines = [ln for ln in lines if ln]
        return title, "\\n".join(clean_lines)


def _decode_http_bytes(raw: bytes, content_type: str) -> str:
    if b"\\0" in raw:
        raise ValueError("Ответ содержит бинарные данные.")
    m = re.search(r"charset=([a-zA-Z0-9._-]+)", content_type or "", re.I)
    encs: list[str] = []
    if m:
        encs.append(m.group(1).strip())
    encs.extend(["utf-8-sig", "utf-8", "cp1251"])
    for enc in encs:
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", errors="replace")


def extract_html_text(html_text: str) -> tuple[str, str]:
    parser = _ReadableHTMLParser()
    parser.feed(html_text)
    parser.close()
    return parser.result()


def fetch_url_page(raw_url: str, opener=None, resolver=None) -> dict:
    clean_url = validate_public_http_url(raw_url, resolver=resolver)
    req = urllib.request.Request(
        clean_url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,text/plain,text/markdown,application/json;q=0.9,*/*;q=0.5",
            "Accept-Language": "ru,en;q=0.9",
        },
        method="GET",
    )
    http_opener = opener or urllib.request.build_opener(_SafeRedirectHandler())
    try:
        with http_opener.open(req, timeout=URL_READ_TIMEOUT) as resp:
            final_url = resp.geturl() or clean_url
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
        text = text[:URL_READ_MAX_CHARS] + f"\\n\\n[... текст страницы обрезан до {URL_READ_MAX_CHARS} символов ...]"
    return {"url": final_url, "title": title or final_url, "text": text}


def fetch_urls_context(urls: list[str], opener=None, resolver=None) -> tuple[list[dict], list[dict]]:
    pages: list[dict] = []
    errors: list[dict] = []
    for u in urls[:URL_READ_MAX_COUNT]:
        try:
            pages.append(fetch_url_page(u, opener=opener, resolver=resolver))
        except Exception as exc:
            errors.append({"url": u, "reason": str(exc)})
    return pages, errors


def parse_json_reply(raw_text: str) -> dict:
    cleaned = (raw_text or "").strip()
    if cleaned.startswith("\`\`\`"):
        cleaned = re.sub(r"^\`\`\`(?:json)?\\s*|\\s*\`\`\`$", "", cleaned, flags=re.I | re.S).strip()
    try:
        data = json.loads(cleaned)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        try:
            data = json.loads(cleaned[start : end + 1])
            if isinstance(data, dict):
                return data
        except Exception:
            pass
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
) -> dict:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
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
        "Поле reply и planSteps пиши на русском языке." + url_rules + "\\n" + mode_rules
    )

    contents: list[dict] = []
    for item in history[-CHAT_CONTEXT_TURNS:]:
        role = item.get("role")
        if role not in ("user", "model"):
            continue
        txt = (item.get("text") or "").strip()
        if not txt:
            continue
        item_mode = (item.get("mode") or "code").upper()
        if role == "user":
            att_note = f"\\n[Вложения: {', '.join(item.get('attachments', []))}]" if item.get("attachments") else ""
            contents.append({"role": "user", "parts": [{"text": f"[Режим: {item_mode}] {txt}{att_note}"}]})
        else:
            extra = f"\\n(Предложены файлы: {', '.join(item.get('paths', []))})" if item.get("paths") else ""
            contents.append({"role": "model", "parts": [{"text": txt + extra}]})

    user_text = (
        f"[Текущий режим: {mode.upper()}]\\n"
        f"Проект: {project_name}\\n"
        f"Сборка UE 5.8 разрешена: {'Да' if (allow_build and mode == 'code') else 'Нет'}\\n"
        f"Сообщение пользователя: {message}\\n\\n"
        + ("Актуальные безопасные файлы проекта:\\n" + "\\n\\n".join(context_blocks) if context_blocks else "В проекте пока нет текстовых файлов.")
    )
    user_parts: list[dict] = [{"text": user_text}]
    for page in url_pages or []:
        user_parts.append(
            {
                "text": (
                    f"=== СОДЕРЖИМОЕ ПО ССЫЛКЕ ({page['title']} | {page['url']}) ===\\n"
                    f"{page['text']}"
                )
            }
        )
    if url_errors:
        err_lines = "\\n".join(f"- {e['url']}: {e['reason']}" for e in url_errors)
        user_parts.append(
            {
                "text": (
                    "=== ССЫЛКИ, КОТОРЫЕ НЕ УДАЛОСЬ ЗАГРУЗИТЬ ===\\n"
                    f"{err_lines}\\n(Не придумывай содержимое этих страниц; при необходимости скажи пользователю, что сайт не отдал текст.)"
                )
            }
        )
    for att in attachments or []:
        if att.get("kind") == "binary":
            user_parts.append({"inlineData": {"mimeType": att["mime"], "data": att["b64"]}})
        else:
            user_parts.append({"text": f"=== ПРИКРЕПЛЁННЫЙ ФАЙЛ ({att['name']}) ===\\n{att['text']}"})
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

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    req_timeout = 180 if (thinking_enabled and (thinking_effort or "").upper() in ("HIGH", "XHIGH")) else 120
    try:
        with urllib.request.urlopen(req, timeout=req_timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        if exc.code == 429:
            raise RuntimeError(
                "Превышен лимит запросов или квота Gemini API (429 RESOURCE_EXHAUSTED).\\n"
                "Подождите 1–2 минуты или проверьте лимиты ключа на https://ai.dev/rate-limit\\n\\n"
                f"Ответ сервера:\\n{err_body[:600]}"
            ) from exc
        raise RuntimeError(f"Ошибка Gemini API ({exc.code}): {err_body}") from exc

    candidates = body.get("candidates") or []
    if not candidates:
        raise RuntimeError("Gemini API не вернул ответ.")
    cand = candidates[0]
    parts = cand.get("content", {}).get("parts", [])
    text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
    parsed = parse_json_reply(text)
    parsed["sources"] = [{"title": p["title"], "url": p["url"]} for p in (url_pages or [])]
    return parsed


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
                if b"\\0" in raw or SENSITIVE_RE.search(raw):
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
                f"Снимок проекта для передачи в новый чат (UE AI Agent v{APP_VERSION}).\\n"
                "Старт для AI: сначала прочитай AGENTS.md, Docs/Выжимка_чата.md (если есть) и правила в Docs/.\\n"
                "Если задача уже указана пользователем — приступай по актуальным файлам.\\n"
                "Если отправлен только архив — кратко опиши проект и спроси «Какую задачу берём дальше?».\\n\\n"
                "Состав снимка:\\n" + "\\n".join(exported) + "\\n"
            )
            bundle.writestr("00_ПРОВЕРЬ_ПЕРЕД_ОТПРАВКОЙ.txt", manifest_text.encode("utf-8"))
        os.replace(temp_path, snap_path)
    finally:
        temp_path.unlink(missing_ok=True)
    return snap_path, len(exported)


def safe_refresh_snapshot(root: Path) -> None:
    try:
        create_chat_snapshot(root)
    except Exception:
        pass


def request_chat_summary(
    api_key: str,
    model: str,
    project_name: str,
    history: list[dict],
    existing_summary: str,
) -> str:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    system_text = (
        "Ты составляешь компактную, практичную Markdown-выжимку (память проекта) для передачи в следующий новый чат.\\n"
        "Объедини прошлую выжимку (если она есть) с итогами нового диалога так, чтобы ничего важного не потерялось, но без лишней воды.\\n"
        "Пиши строго на русском языке, структура разделов:\\n"
        "# Выжимка проекта <Имя>\\n"
        "## 1. Кратко о проекте и архитектуре\\n"
        "## 2. Принятые решения и правила\\n"
        "## 3. Ключевые файлы и классы\\n"
        "## 4. Что уже сделано\\n"
        "## 5. Следующие шаги\\n"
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
        f"Проект: {project_name}\\n\\n"
        + (f"Предыдущая выжимка ({SUMMARY_REL_PATH}):\\n{existing_summary[:16000]}\\n\\n" if existing_summary.strip() else "")
        + "История завершаемого чата:\\n"
        + "\\n\\n".join(turns)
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
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Ошибка Gemini API ({exc.code}): {err_body}") from exc

    candidates = body.get("candidates") or []
    if not candidates:
        raise RuntimeError("Gemini API не вернул ответ для выжимки.")
    parts = candidates[0].get("content", {}).get("parts", [])
    text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
    data = json.loads(text)
    md = (data.get("summaryMarkdown") or "").strip()
    if not md:
        raise RuntimeError("Модель вернула пустую выжимку.")
    return md + "\\n"


def editor_is_running() -> bool:
    if os.name != "nt":
        return False
    tasklist = Path(os.environ.get("SystemRoot", r"C:\\Windows")) / "System32" / "tasklist.exe"
    res = subprocess.run(
        [str(tasklist), "/FI", "IMAGENAME eq UnrealEditor.exe", "/NH"],
        capture_output=True,
        check=True,
        timeout=15,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    return b"unrealeditor.exe" in res.stdout.lower()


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
    if editor_is_running():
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
                f"[UE AI Agent] Engine: {engine}\\n"
                f"[UE AI Agent] Bundled .NET 10: {bundled_dotnet or 'не найден'}\\n"
                f"[UE AI Agent] Command: {' '.join(cmd)}\\n\\n"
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
                        "На ПК не найден .NET 10.0.0 (установлен только .NET 9), и он не найден в папке движка.\\n"
                        "Установите .NET 10 Runtime/SDK (или выполните в PowerShell: winget install Microsoft.DotNet.DesktopRuntime.10).\\n"
                        f"Лог: _AIAgent/Логи/{log_path.name}"
                    )
                raise RuntimeError(f"Сборка завершилась с кодом {res.returncode}. Подробности в _AIAgent/Логи/{log_path.name}")
    return log_path


def has_cpp_changes(changes: list[dict]) -> bool:
    cpp_exts = {".cpp", ".c", ".h", ".hpp", ".inl", ".cs"}
    for item in changes:
        clean = str(item.get("path", "")).replace("\\\\", "/")
        if clean.startswith("Source/") and Path(clean).suffix.lower() in cpp_exts:
            return True
    return False


def list_changed_scripts(changes: list[dict]) -> list[str]:
    scripts: list[str] = []
    for item in changes:
        clean = str(item.get("path", "")).replace("\\\\", "/").strip()
        if clean.startswith("Scripts/") and Path(clean).suffix.lower() == ".py":
            if clean not in scripts:
                scripts.append(clean)
    return scripts


def find_uproject_file(root: Path) -> Path | None:
    found = sorted(root.resolve().glob("*.uproject"))
    return found[0] if len(found) == 1 else None


def check_python_plugin_enabled(root: Path) -> bool:
    uproj = find_uproject_file(root)
    if uproj is None:
        return False
    try:
        data = read_json(uproj)
    except Exception:
        return False
    for pl in data.get("Plugins") or []:
        if isinstance(pl, dict) and pl.get("Name") == "PythonScriptPlugin":
            return bool(pl.get("Enabled"))
    return False


def enable_python_plugin_in_uproject(root: Path) -> Path:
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
        if isinstance(pl, dict) and pl.get("Name") == "PythonScriptPlugin":
            pl["Enabled"] = True
            found = True
            break
    if not found:
        plugins.append({"Name": "PythonScriptPlugin", "Enabled": True})
    job = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:8]
    backup_dir = root / META_DIR / "Резервные копии" / job
    atomic_write(backup_dir / "before" / uproj.name, raw)
    write_json(backup_dir / "journal.json", {"phase": "uproject-python-plugin", "file": uproj.name})
    write_json(uproj, data)
    return uproj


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
            try:
                rel = fp.relative_to(root).as_posix()
                mtime = fp.stat().st_mtime_ns
                found.append((mtime, rel))
            except Exception:
                continue
    found.sort(key=lambda pair: (-pair[0], pair[1]))
    return [rel for _mtime, rel in found]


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
        raw = log_file.read_bytes()
        if raw[:2] in (b"\\xff\\xfe", b"\\xfe\\xff"):
            text = raw.decode("utf-16", errors="replace")
        else:
            text = raw.decode("utf-8-sig", errors="replace")
    except Exception:
        return ""
    lines = text.splitlines()
    err_lines = [
        ln.strip()
        for ln in lines
        if re.search(r"Error:|Fatal error|Assertion failed|LogPython: Error:|Traceback", ln, re.I)
    ]
    out_parts: list[str] = [f"Файл лога UE: {log_file.relative_to(root).as_posix()}"]
    if err_lines:
        out_parts.append("Ключевые ошибки из лога UE:")
        out_parts.extend("  " + ln for ln in err_lines[-25:])
    out_parts.append(f"Последние строки лога ({min(max_lines, len(lines))}):")
    out_parts.extend(lines[-max_lines:])
    return "\\n".join(out_parts)


def install_ue_bridge(root: Path, base_dir: Path, ue_execute_python: bool = False) -> dict:
    root_resolved = root.resolve()
    ensure_ue_bridge_token(base_dir)
    py_dir = root_resolved / "Content" / "Python"
    if is_reparse_or_link(root_resolved / "Content") or is_reparse_or_link(py_dir):
        raise ValueError("Папка Content/Python содержит симлинк или junction — установка заблокирована.")
    py_dir.mkdir(parents=True, exist_ok=True)

    src_bridge = base_dir / "ue_editor_bridge.py"
    if src_bridge.is_file():
        bridge_bytes = src_bridge.read_bytes()
    else:
        bridge_bytes = base64.b64decode(UE_BRIDGE_PY_B64)
    dst_bridge = py_dir / "ue_editor_bridge.py"
    atomic_write(dst_bridge, bridge_bytes)

    init_path = py_dir / "init_unreal.py"
    init_block = base64.b64decode(INIT_UNREAL_PY_B64).decode("utf-8")
    init_status = "created"
    if init_path.is_file():
        existing_init = init_path.read_text(encoding="utf-8-sig", errors="replace")
        if "ue_editor_bridge" in existing_init:
            init_status = "already_hooked"
        else:
            job = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:8]
            atomic_write(root_resolved / META_DIR / "Резервные копии" / job / "before" / "init_unreal.py", existing_init.encode("utf-8"))
            merged = existing_init.rstrip() + "\\n\\n" + init_block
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
    return {
        "bridge_path": dst_bridge.relative_to(root_resolved).as_posix(),
        "init_path": init_path.relative_to(root_resolved).as_posix(),
        "init_status": init_status,
        "plugin_enabled": check_python_plugin_enabled(root_resolved),
    }


def read_bridge_state(root: Path) -> dict | None:
    state_path = root.resolve() / META_DIR / BRIDGE_STATE_FILE
    if not state_path.is_file():
        return None
    try:
        data = read_json(state_path)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def probe_ue_bridge_status(root: Path, base_dir: Path) -> dict:
    root_resolved = root.resolve()
    installed = (root_resolved / "Content" / "Python" / "ue_editor_bridge.py").is_file()
    state_data = read_bridge_state(root_resolved)
    token = load_ue_bridge_token(base_dir)
    if state_data and token:
        port = state_data.get("port")
        state_proj = str(state_data.get("project_root") or "")
        same_proj = (
            os.path.normcase(state_proj) == os.path.normcase(str(root_resolved))
            if state_proj
            else False
        )
        if isinstance(port, int) and 1 <= port <= 65535 and same_proj:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/health",
                headers={"Authorization": f"Bearer {token}"},
                method="GET",
            )
            try:
                with urllib.request.urlopen(req, timeout=1.2) as resp:
                    health = json.loads(resp.read().decode("utf-8"))
                if health.get("ok"):
                    return {
                        "status": "bridge_ready",
                        "installed": installed,
                        "port": port,
                        "pid": health.get("pid"),
                        "busy": bool(health.get("busy")),
                        "ue_execute_python": bool(health.get("ue_execute_python")),
                    }
            except Exception:
                pass
    if editor_is_running():
        return {"status": "editor_no_bridge", "installed": installed}
    return {"status": "editor_closed", "installed": installed}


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
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/run-script",
        data=payload,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Authorization": f"Bearer {token}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout + 10.0) as resp:
            res = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_raw = exc.read().decode("utf-8", errors="replace")
        try:
            res = json.loads(err_raw)
        except Exception:
            res = {"ok": False, "duration_ms": 0, "stdout": "", "stderr": "", "error": f"HTTP {exc.code}: {err_raw}"}

    job = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:8]
    log_path = root / META_DIR / "Логи" / f"script-{job}.log"
    ue_tail = "" if res.get("ok") else collect_ue_log_tail(root, max_lines=50)
    log_body = (
        f"[UE AI Agent] Bridge run: {rel.as_posix()}\\n"
        f"[UE AI Agent] Port: 127.0.0.1:{port} | OK: {bool(res.get('ok'))} | Duration: {res.get('duration_ms', 0)} ms\\n\\n"
        f"=== STDOUT ===\\n{res.get('stdout') or '(пусто)'}\\n\\n"
        f"=== STDERR ===\\n{res.get('stderr') or '(пусто)'}\\n\\n"
        + (f"=== ERROR ===\\n{res.get('error')}\\n\\n" if res.get("error") else "")
        + (f"=== UNREAL LOG ===\\n{ue_tail}\\n" if ue_tail else "")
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
        "import contextlib, io, json, sys, time, traceback\\n"
        "from pathlib import Path\\n"
        "import unreal\\n\\n"
        f"SCRIPT_PATH = Path({json.dumps(script_posix)})\\n"
        f"RESULT_PATH = Path({json.dumps(result_posix)})\\n"
        f"KEEP_OPEN = {repr(bool(keep_open))}\\n"
        "started = time.time()\\n"
        "out_buf = io.StringIO()\\n"
        "err_buf = io.StringIO()\\n"
        "ok = True\\n"
        "err_text = ''\\n"
        "try:\\n"
        "    src = SCRIPT_PATH.read_text(encoding='utf-8-sig')\\n"
        "    g = {'__name__': '__main__', '__file__': str(SCRIPT_PATH)}\\n"
        "    sdir = str(SCRIPT_PATH.parent)\\n"
        "    if sdir not in sys.path:\\n"
        "        sys.path.insert(0, sdir)\\n"
        "    with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):\\n"
        "        tx = getattr(unreal, 'ScopedEditorTransaction', None)\\n"
        "        if tx is not None:\\n"
        "            with tx(f'UE AI Agent: {SCRIPT_PATH.name}'):\\n"
        "                exec(compile(src, str(SCRIPT_PATH), 'exec'), g)\\n"
        "        else:\\n"
        "            exec(compile(src, str(SCRIPT_PATH), 'exec'), g)\\n"
        "except Exception:\\n"
        "    ok = False\\n"
        "    err_text = traceback.format_exc()\\n"
        "payload = {\\n"
        "    'ok': ok,\\n"
        "    'duration_ms': int((time.time() - started) * 1000),\\n"
        "    'stdout': out_buf.getvalue()[-24000:],\\n"
        "    'stderr': err_buf.getvalue()[-12000:],\\n"
        "    'error': err_text[-12000:] if err_text else '',\\n"
        "}\\n"
        "RESULT_PATH.parent.mkdir(parents=True, exist_ok=True)\\n"
        "RESULT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')\\n"
        "if not KEEP_OPEN:\\n"
        "    unreal.SystemLibrary.quit_editor()\\n"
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
                    except Exception:
                        pass
                rc = proc.poll()
                if rc is not None:
                    proc_code = rc
                    if result_path.is_file():
                        try:
                            res = read_json(result_path)
                        except Exception:
                            res = None
                    break
                time.sleep(0.5)

            if res is None:
                if proc.poll() is None:
                    with contextlib.suppress(Exception):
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
            with contextlib.suppress(Exception):
                wrapper_path.unlink(missing_ok=True)
            with contextlib.suppress(Exception):
                result_path.unlink(missing_ok=True)

    ok = bool(res.get("ok"))
    ue_tail = "" if ok else collect_ue_log_tail(root, max_lines=60)
    log_body = (
        f"[UE AI Agent] Offline run ({'ExecCmds/KeepOpen' if keep_open else 'ExecutePythonScript'}): {rel.as_posix()}\\n"
        f"[UE AI Agent] Command: {' '.join(cmd)}\\n"
        f"[UE AI Agent] OK: {ok} | Keep open: {keep_open} | Duration: {res.get('duration_ms', 0)} ms\\n\\n"
        f"=== STDOUT ===\\n{res.get('stdout') or '(пусто)'}\\n\\n"
        f"=== STDERR ===\\n{res.get('stderr') or '(пусто)'}\\n\\n"
        + (f"=== ERROR ===\\n{res.get('error')}\\n\\n" if res.get("error") else "")
        + (f"=== UNREAL LOG ===\\n{ue_tail}\\n" if ue_tail else "")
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
            "UnrealEditor.exe открыт, но живой мост не отвечает для этого проекта.\\n"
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
        if b"\\0" in data:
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


def launch_gui(base_dir: Path) -> None:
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
    status_var = tk.StringVar(value="Готов к диалогу. Выберите режим Plan или Code и напишите сообщение.")
    chat_history: list[dict] = []

    def on_mode_change(*_args):
        if mode_var.get() == "plan":
            mode_hint_var.set("Plan: рассуждения и планирование без кода (при явном запросе — только Docs/*.md).")
        else:
            mode_hint_var.set("Code: написание кода, создание и изменение файлов проекта.")

    mode_var.trace_add("write", on_mode_change)

    ttk.Label(main, text=f"UE AI Studio Agent v{APP_VERSION} (чат + Plan / Code)", font=("Segoe UI", 14, "bold")).pack(anchor="w")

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
        cur.setdefault("ue_execute_python", False)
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

    def render_chat_feed():
        chat_box.configure(state="normal")
        chat_box.delete("1.0", "end")
        for tg in list(chat_box.tag_names()):
            if tg.startswith("src_link_"):
                chat_box.tag_delete(tg)
        link_idx = 0
        if not chat_history:
            chat_box.insert(
                "end",
                "Чат по проекту пуст.\\n"
                "• В режиме Plan можно обсуждать архитектуру и задачи без изменения кода.\\n"
                "• В режиме Code — создавать и редактировать файлы проекта с проверкой diff.\\n",
                "sys_note",
            )
        for msg in chat_history:
            role = msg.get("role")
            m_mode = (msg.get("mode") or "plan").capitalize()
            ts = msg.get("ts") or ""
            if role == "system":
                chat_box.insert("end", clean_for_tk(f"{msg.get('text', '')}\\n"), "sys_note")
                continue
            if role == "user":
                th_lbl = msg.get("thinking")
                hdr_extra = f" • Мышление: {th_lbl}" if th_lbl else ""
                if msg.get("urlCount"):
                    hdr_extra += f" • Ссылки: {msg['urlCount']} шт."
                chat_box.insert("end", clean_for_tk(f"Вы  •  {ts}  [{m_mode}{hdr_extra}]\\n"), "user_hdr")
                atts = msg.get("attachments") or []
                if atts:
                    chat_box.insert("end", clean_for_tk("[Файл] Вложения: " + ", ".join(atts) + "\\n"), "sys_note")
                chat_box.insert("end", clean_for_tk(f"{msg.get('text', '')}\\n\\n"), "msg_body")
            else:
                chat_box.insert("end", clean_for_tk(f"UE AI Agent  •  {ts}  [{m_mode}]\\n"), "ai_hdr")
                chat_box.insert("end", clean_for_tk(f"{msg.get('text', '')}\\n"), "msg_body")
                steps = msg.get("planSteps") or []
                if steps:
                    for idx, st in enumerate(steps, 1):
                        chat_box.insert("end", clean_for_tk(f"  {idx}. {st}\\n"), "msg_body")
                sources = msg.get("sources") or []
                if sources:
                    chat_box.insert("end", "Источники (прочитанные ссылки):\\n", "src_hdr")
                    for src in sources:
                        if not isinstance(src, dict):
                            continue
                        s_url = (src.get("url") or "").strip()
                        if not s_url.startswith(("https://", "http://")):
                            continue
                        s_title = clean_for_tk(src.get("title") or s_url)
                        safe_url = clean_for_tk(s_url)
                        tg = f"src_link_{link_idx}"
                        link_idx += 1
                        chat_box.tag_configure(tg, font=("Segoe UI", 9, "underline"), foreground="#0369a1")
                        chat_box.tag_bind(tg, "<Enter>", lambda _e: chat_box.configure(cursor="hand2"))
                        chat_box.tag_bind(tg, "<Leave>", lambda _e: chat_box.configure(cursor="xterm"))
                        chat_box.tag_bind(tg, "<Button-1>", lambda _e, u=s_url: webbrowser.open(u))
                        if s_title and s_title != safe_url:
                            chat_box.insert("end", f"  • {s_title}: ", "sys_note")
                            chat_box.insert("end", safe_url + "\\n", tg)
                        else:
                            chat_box.insert("end", "  • ", "sys_note")
                            chat_box.insert("end", safe_url + "\\n", tg)
                url_errs = msg.get("urlErrors") or []
                if url_errs:
                    chat_box.insert("end", "Не удалось прочитать ссылки (при необходимости вставьте текст или скриншот через Ctrl+V):\\n", "sys_note")
                    for ue in url_errs:
                        if isinstance(ue, dict):
                            chat_box.insert("end", clean_for_tk(f"  • {ue.get('url', '')}: {ue.get('reason', '')}\\n"), "sys_note")
                diff_lines = msg.get("diffLines") or []
                if diff_lines:
                    chat_box.insert("end", "\\n", "msg_body")
                    for line in diff_lines:
                        safe_line = clean_for_tk(line)
                        if line.startswith("=== "):
                            chat_box.insert("end", safe_line + "\\n", "diff_header")
                        elif line.startswith("+") and not line.startswith("+++"):
                            chat_box.insert("end", safe_line + "\\n", "diff_add")
                        elif line.startswith("-") and not line.startswith("---"):
                            chat_box.insert("end", safe_line + "\\n", "diff_del")
                        else:
                            chat_box.insert("end", safe_line + "\\n", "diff_meta")
                chat_box.insert("end", "\\n", "msg_body")
        chat_box.configure(state="disabled")
        chat_box.see("end")

    def reload_project_chat():
        chat_history.clear()
        pending_patch["data"] = None
        try:
            proj_root = active_project_root(load_settings(base_dir))
            chat_history.extend(load_chat_history(proj_root))
        except Exception:
            pass
        render_chat_feed()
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
            refresh_bridge_status()
            status_var.set(f"Переключено на проект: {selected}")

    active_combo.bind("<<ComboboxSelected>>", on_project_selected)

    mode_row = ttk.Frame(main)
    mode_row.pack(fill="x", pady=(2, 2))
    ttk.Label(mode_row, text="Режим:").pack(side="left", padx=(0, 6))
    ttk.Radiobutton(mode_row, text="Plan (без кода)", variable=mode_var, value="plan").pack(side="left", padx=(0, 8))
    ttk.Radiobutton(mode_row, text="Code (код и правки)", variable=mode_var, value="code").pack(side="left", padx=(0, 12))
    ttk.Label(mode_row, textvariable=mode_hint_var, foreground="#475569").pack(side="left", fill="x", expand=True)

    def reset_chat_only(note_text: str | None = None):
        pending_patch["data"] = None
        chat_history.clear()
        if note_text:
            chat_history.append({"role": "system", "text": note_text, "ts": time.strftime("%H:%M")})
        try:
            proj_root = active_project_root(load_settings(base_dir))
            save_chat_history(proj_root, chat_history)
        except Exception:
            pass
        render_chat_feed()
        update_apply_button()
        status_var.set("Начат новый чат.")

    def start_new_chat_with_summary():
        save_cfg(quiet=True)
        try:
            key = load_gemini_key(base_dir)
            cur = load_settings(base_dir)
            proj_root = active_project_root(cur)
        except Exception as exc:
            messagebox.showerror("UE AI Agent", str(exc), parent=root)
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
                err_msg = str(exc)

                def fail_summary(err_msg=err_msg):
                    set_busy(False)
                    status_var.set(f"Ошибка выжимки: {err_msg}")
                    messagebox.showerror("UE AI Agent", f"Не удалось сохранить выжимку: {err_msg}", parent=root)

                root.after(0, fail_summary)

        threading.Thread(target=summary_worker, daemon=True).start()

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
            except Exception:
                pass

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
            except Exception:
                pass

    url_read_var.trace_add("write", lambda *_a: update_url_read_ui(persist=True))
    update_url_read_ui(persist=False)

    pending_attachments: list[dict] = []
    temp_clip_dir = Path(tempfile.gettempdir()) / "ue_ai_agent_clips"

    attach_bar = ttk.Frame(main)
    attach_bar.pack(fill="x", pady=(2, 2))

    def cleanup_temp_attachment(att: dict) -> None:
        if att.get("is_temp"):
            try:
                Path(att["path"]).unlink(missing_ok=True)
            except Exception:
                pass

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
                errors.append(str(exc))
        render_attachments()
        if added:
            status_var.set(f"Прикреплено файлов: {len(pending_attachments)}")
        if errors:
            messagebox.showwarning("Вложения UE AI Agent", "\\n".join(errors), parent=root)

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
                parts.append(f"=== ОТЧЁТ ВЫПОЛНЕНИЯ ({extra_path.name}) ===\\n" + extra_path.read_text(encoding="utf-8-sig", errors="replace")[-16000:])
            else:
                logs_dir = proj_root / META_DIR / "Логи"
                if logs_dir.is_dir():
                    agent_logs = sorted(logs_dir.glob("*.log"), key=lambda p: p.stat().st_mtime_ns, reverse=True)
                    if agent_logs:
                        parts.append(f"=== ПОСЛЕДНИЙ ЛОГ АГЕНТА ({agent_logs[0].name}) ===\\n" + agent_logs[0].read_text(encoding="utf-8-sig", errors="replace")[-12000:])
            ue_tail = collect_ue_log_tail(proj_root, max_lines=90)
            if ue_tail:
                parts.append("=== ЛОГ UNREAL ENGINE (Saved/Logs) ===\\n" + ue_tail)
            if not parts:
                messagebox.showinfo("Логи UE 5.8", "Свежие логи UE 5.8 или сборки пока не найдены.", parent=root)
                return
            temp_clip_dir.mkdir(parents=True, exist_ok=True)
            out_log = temp_clip_dir / f"ue_log_{int(time.time())}.log"
            out_log.write_text("\\n\\n".join(parts), encoding="utf-8")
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

    def set_busy(busy: bool):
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
        install_bridge_btn.configure(state=state)
        run_script_btn.configure(state=state)
        if busy:
            think_combo.configure(state="disabled")
            script_combo.configure(state="disabled")
            apply_btn.configure(state="disabled")
            discard_btn.configure(state="disabled")
        else:
            think_combo.configure(state="readonly" if thinking_var.get() else "disabled")
            script_combo.configure(state="readonly" if script_combo["values"] else "disabled")
            update_apply_button()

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
            messagebox.showerror("UE AI Agent", str(exc), parent=root)
            return

        cur_mode = mode_var.get()
        cur_think_on = bool(thinking_var.get())
        cur_effort = THINKING_LABEL_TO_CODE.get(effort_label_var.get(), "MEDIUM")
        cur_url_read = bool(url_read_var.get())
        detected_urls = extract_urls_from_text(msg_text) if cur_url_read else []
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

        if detected_urls:
            status_var.set(f"Читаю ссылки из сообщения ({len(detected_urls)} шт.)...")
        else:
            status_var.set(f"Отправляю сообщение ({cur_mode.upper()}, мышление: {think_badge}) в Gemini...")
        set_busy(True)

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
                ctx = collect_safe_context(proj_root)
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
                        diff_lines.extend(l.rstrip("\\r\\n") for l in d)
                    else:
                        diff_lines.append("(без изменений — файл уже совпадает)")

                reply_text = (res.get("reply") or "").strip() or "Готово."
                if blocked_paths:
                    reply_text += (
                        "\\n\\n[Защита режима Plan: пропущены правки кода вне Docs/*.md: "
                        + ", ".join(blocked_paths)
                        + ". Переключитесь в режим Code, чтобы внести правки в код.]"
                    )

                ai_entry = {
                    "role": "model",
                    "mode": cur_mode,
                    "text": reply_text,
                    "planSteps": res.get("planSteps") or [],
                    "sources": res.get("sources") or [],
                    "urlErrors": url_errors,
                    "diffLines": diff_lines,
                    "paths": [c["path"] for c in allowed_changes],
                    "ts": time.strftime("%H:%M"),
                }

                def finish_ok():
                    chat_history.append(ai_entry)
                    save_chat_history(proj_root, chat_history)
                    if allowed_changes:
                        pending_patch["data"] = {
                            "buildRecommended": bool(res.get("buildRecommended")) and cur_mode == "code",
                            "changes": allowed_changes,
                        }
                        status_var.set(f"Получены правки ({len(allowed_changes)} файл.). Нажмите «Применить» или продолжайте чат.")
                    else:
                        pending_patch["data"] = None
                        turn_cnt = sum(1 for m in chat_history if m.get("role") in ("user", "model"))
                        if url_errors and not url_pages:
                            status_var.set("Ответ получен (часть ссылок не удалось загрузить — см. подсказку в чате).")
                        elif turn_cnt >= 16:
                            status_var.set(
                                f"Ответ получен. В чате {turn_cnt} сообщ. — при желании нажмите «Новый чат», чтобы сжать итоги в {SUMMARY_REL_PATH}."
                            )
                        else:
                            status_var.set("Ответ получен.")
                    render_chat_feed()
                    set_busy(False)

                root.after(0, finish_ok)
            except Exception as exc:
                err_msg = str(exc)

                def finish_err(err_msg=err_msg):
                    chat_history.append({"role": "system", "text": f"⚠ Ошибка: {err_msg}", "ts": time.strftime("%H:%M")})
                    save_chat_history(proj_root, chat_history)
                    render_chat_feed()
                    status_var.set(f"Ошибка: {err_msg}")
                    messagebox.showerror("UE AI Agent", err_msg, parent=root)
                    set_busy(False)

                root.after(0, finish_err)

        threading.Thread(target=worker, daemon=True).start()

    task_box.bind("<Control-Return>", lambda _e: (ask_ai(), "break")[1])

    def refresh_scripts_list(prefer_script: str | None = None):
        try:
            proj_root = active_project_root(load_settings(base_dir))
            scripts = list_project_scripts(proj_root)
        except Exception:
            scripts = []
        script_combo["values"] = scripts
        if prefer_script and prefer_script in scripts:
            script_var.set(prefer_script)
        elif scripts and script_var.get() not in scripts:
            script_var.set(scripts[0])
        elif not scripts:
            script_var.set("")
        script_combo.configure(state="readonly" if scripts else "disabled")

    def refresh_bridge_status():
        try:
            proj_root = active_project_root(load_settings(base_dir))
            info = probe_ue_bridge_status(proj_root, base_dir)
            st = info.get("status")
            if st == "bridge_ready":
                bridge_status_var.set(f"UE 5.8: открыт (мост :{info.get('port')})")
            elif st == "editor_no_bridge":
                if info.get("installed"):
                    bridge_status_var.set("UE 5.8: открыт (перезапустите UE для моста)")
                else:
                    bridge_status_var.set("UE 5.8: открыт (мост не установлен)")
            else:
                bridge_status_var.set("UE 5.8: закрыт" + (" (мост готов)" if info.get("installed") else ""))
        except Exception:
            bridge_status_var.set("UE 5.8: выберите проект")

    def schedule_bridge_poll():
        if str(ask_btn.cget("state")) != "disabled":
            refresh_bridge_status()
        root.after(4500, schedule_bridge_poll)

    def ensure_python_plugin_ready(proj_root: Path) -> bool:
        if check_python_plugin_enabled(proj_root):
            return True
        if messagebox.askyesno(
            "Python Editor Script Plugin",
            "В файле *.uproject этого проекта не включён плагин PythonScriptPlugin.\\n\\n"
            "Без него Python-скрипты и мост в Unreal Engine 5.8 не запустятся.\\n"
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
            chat_history.append({
                "role": "system",
                "text": (
                    f"✓ Мост UE 5.8 установлен: {res['bridge_path']} и {res['init_path']} "
                    f"(отдельный токен UE_BRIDGE_TOKEN сохранён в .env; ue_execute_python={'Вкл' if allow_exec else 'Выкл'})."
                ),
                "ts": time.strftime("%H:%M"),
            })
            save_chat_history(proj_root, chat_history)
            render_chat_feed()
            refresh_bridge_status()
            status_var.set("Мост UE 5.8 установлен в Content/Python/.")
            extra_msg = "\\n\\nТак как Unreal Editor сейчас открыт, один раз перезапустите его, чтобы мост активировался." if editor_is_running() else ""
            messagebox.showinfo(
                "Мост Unreal Engine 5.8",
                f"Файлы моста установлены в {res['bridge_path']} и {res['init_path']}.\\n"
                f"Локальный токен UE_BRIDGE_TOKEN настроен в .env.{extra_msg}",
                parent=root,
            )
        except Exception as exc:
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
                                msg += "\\n" + out_preview[-1200:]
                            chat_history.append({"role": "system", "text": msg, "ts": time.strftime("%H:%M")})
                        else:
                            had_err = True
                            err_preview = (r["error"] or r["stderr"] or "Неизвестная ошибка").strip()
                            msg = f"⚠ Ошибка скрипта {r['script']} ({mode_lbl}, {sec:.1f} сек). Лог: {r['log_rel']}\\n{err_preview[-1500:]}"
                            chat_history.append({"role": "system", "text": msg, "ts": time.strftime("%H:%M")})
                            last_err_log = proj_root / r["log_rel"]
                    save_chat_history(proj_root, chat_history)
                    render_chat_feed()
                    refresh_bridge_status()
                    set_busy(False)
                    if had_err:
                        status_var.set(f"Скрипт завершился с ошибкой. Лог: {results[-1]['log_rel']}")
                        if messagebox.askyesno(
                            "Ошибка скрипта UE 5.8",
                            f"Скрипт {results[-1]['script']} завершился с ошибкой.\\n\\n"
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
                err_msg = str(exc)

                def fail_scripts(err_msg=err_msg):
                    chat_history.append({"role": "system", "text": f"⚠ Запуск скрипта прерван: {err_msg}", "ts": time.strftime("%H:%M")})
                    save_chat_history(proj_root, chat_history)
                    render_chat_feed()
                    refresh_bridge_status()
                    status_var.set(f"Ошибка запуска скрипта: {err_msg}")
                    set_busy(False)
                    messagebox.showerror("Запуск скрипта UE 5.8", err_msg, parent=root)

                root.after(0, fail_scripts)

        threading.Thread(target=script_worker, daemon=True).start()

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
                        messagebox.showinfo("UE AI Agent", f"Сборка UE 5.8 успешно завершена.\\nЛог: {rel_log}", parent=root)

                root.after(0, ok_cb)
            except Exception as exc:
                err_msg = str(exc)

                def err_cb(err_msg=err_msg):
                    chat_history.append({"role": "system", "text": f"⚠ Ошибка сборки: {err_msg}"})
                    save_chat_history(proj_root, chat_history)
                    render_chat_feed()
                    status_var.set(f"Ошибка сборки: {err_msg}")
                    set_busy(False)
                    messagebox.showerror("UE AI Agent", err_msg, parent=root)

                root.after(0, err_cb)

        threading.Thread(target=build_worker, daemon=True).start()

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
                f"Архив {rel_snap} обновлён ({file_count} файл.).\\n\\nОткрыть папку со снимком в Проводнике?",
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
    refresh_bridge_status()
    root.after(150, lambda: enable_windows_drag_drop(root, add_attachment_paths))
    root.after(4500, schedule_bridge_poll)
    root.mainloop()


if __name__ == "__main__":
    launch_gui(here_dir())
`;
}

export function buildDesktopUserGuideMd(): string {
  const guide = `# UE AI Agent v${APP_VERSION} — инструкция для пользователя (Windows + Unreal Engine 5.8)

Это локальный AI-помощник для разработки на **Unreal Engine 5.8** и работы с текстовыми/кодовыми проектами. Программа запускается на вашем компьютере без браузера, общается с моделью Gemini напрямую через ваш личный API-ключ и никогда не меняет файлы без вашего подтверждения.

---

## 1. Что нужно установить заранее

1. **Windows 10 или Windows 11 (64-bit).**
2. **Python 3.10 или новее (рекомендуется 3.11+):**
   - Скачайте с официального сайта: https://www.python.org/downloads/windows/
   - **ОЧЕНЬ ВАЖНО:** на первом экране установщика поставьте галочку **\`Add python.exe to PATH\`** (Добавить Python в PATH) и только после этого нажмите *Install Now*.
   - Проверка: откройте «Командную строку» (Win+R → \`cmd\`) и введите \`python --version\`. Должен показаться номер версии (например, \`Python 3.11.x\`).
3. **Бесплатный API-ключ Gemini:**
   - Перейдите в Google AI Studio: https://aistudio.google.com/apikey
   - Войдите через Google-аккаунт и нажмите **Create API key**.
   - Скопируйте полученный ключ (начинается обычно с \`AIza...\`).
4. *(Необязательно — только если нужно собирать C++-код прямо из программы)*:
   - Установленный **Unreal Engine 5.8** и **Visual Studio 2022** с компонентом разработки игр на C++.

---

## 2. Установка и первый запуск за 3 шага

1. **Распакуйте архив в отдельную папку на диске** (например, \`C:\\Tools\\UE_AI_Agent\`).
   - Не распаковывайте программу внутрь папки самой игры и избегайте системных папок вроде \`Program Files\`.
2. **Создайте файл с ключом \`.env\`:**
   - Найдите рядом с программой файл \`.env.example\`.
   - Переименуйте его в \`.env\` (или создайте копию с именем \`.env\`).
   - Откройте его в Блокноте и вставьте ваш ключ после знака \`=\` без пробелов и кавычек:
     \`\`\`
     GEMINI_API_KEY=ваш_ключ_из_google_ai_studio
     \`\`\`
   - Сохраните файл. *(В Windows убедитесь, что файл не сохранился как \`.env.txt\` — в Проводнике включите показ расширений имён файлов.)*
3. **Запустите программу:**
   - Дважды кликните по **\`ЗАПУСТИТЬ_АГЕНТ.cmd\`**.
   - В открывшемся окне укажите:
     - **Активный проект** — любое удобное название вашего проекта (можно добавлять несколько проектов);
     - **Папка проекта** — путь к папке с вашим \`.uproject\` (кнопка **«Выбрать»**);
     - **Папка Unreal Engine 5.8** — путь к папке движка (например, \`C:\\Program Files\\Epic Games\\UE_5.8\`), если планируете запускать сборку C++.
   - Нажмите **«Сохранить пути»**.

---

## 3. Подробный разбор всех функций

### Несколько проектов
- В поле **«Активный проект»** можно выбрать проект из выпадающего списка или ввести новое имя, указать его папку и нажать **«Сохранить пути»**.
- Переписка, резервные копии, логи и снимки хранятся отдельно внутри каждого проекта в папке \`<Папка проекта>/_AIAgent/\`.

### Режимы Plan и Code
- **Plan (без кода)** — режим обсуждения, анализа ошибок, архитектуры и составления планов. Модель **не может** менять код в \`Source/\`, \`Config/\`, \`Scripts/\`. Единственное исключение: если вы сами попросите сохранить план в документ, модель может предложить файл в \`Docs/*.md\`.
- **Code (код и правки)** — режим работы с файлами. Модель отвечает и при необходимости предлагает готовые изменения файлов для проверки.

### Мышление модели и уровень усилий
- Галочка **«Мышление модели»** включает внутреннее рассуждение перед ответом.
- **Уровень усилий:**
  - \`Низкий\` — быстрые ответы на простые вопросы, минимальный расход лимитов;
  - \`Средний (рекомендуется)\` — лучший баланс скорости и качества на каждый день;
  - \`Высокий\` — глубокий разбор сложного кода и багов;
  - \`Максимальный\` — максимум анализа для очень сложных задач (ответ дольше, расход лимитов выше).
- При выключенной галочке используется самый лёгкий быстрый режим (\`LOW\` на моделях Gemini 4).

### Прикрепление файлов, картинок и архивов (\`+\`, Drag-and-Drop, Ctrl+V)
- **Кнопка \`+\` рядом с полем ввода:** выбор файлов с диска или вставка скриншота из буфера обмена.
- **Перетаскивание (Drag-and-Drop):** просто перетащите файл мышкой из Проводника в окно программы.
- **\`Ctrl+V\` в поле ввода:** если в буфере обмена скопирована картинка (например, скриншот экрана Win+Shift+S или «Копировать картинку» в браузере), она автоматически прикрепится к сообщению.
- **Что поддерживается:** изображения (\`.png\`, \`.jpg\`, \`.webp\`, \`.gif\`), \`PDF\`, Word (\`.docx\`), Excel (\`.xlsx\`, \`.csv\`, \`.tsv\`), текстовые файлы и код (\`.cpp\`, \`.h\`, \`.cs\`, \`.py\`, \`.ini\`, \`.json\`, \`.md\`, \`.txt\`, \`.log\`, \`.uproject\`), а также **\`.zip\`-архивы** (распаковываются в память без записи на диск).
- **Что не прикрепляется:** бинарные ассеты Unreal (\`.uasset\`, \`.umap\`), устаревшие \`doc\`/\`xls\`, а также файлы с ключами (\`.env\`, \`.pem\`, \`.key\`).

### Бесплатное чтение ссылок из сообщения (URL)
- Галочка **«Читать ссылки из сообщения (URL)»** позволяет вставлять в вопрос до 3 обычных ссылок (\`http://\` или \`https://\`) — например, на документацию Epic Games или открытую статью.
- Python сам скачивает страницу, очищает её от скриптов/меню и передаёт текст модели (бесплатно, без платного поиска Google). Прочитанные ссылки отображаются под ответом и открываются кликом в браузере.
- *Важно:* если сайт закрыт антибот-защитой (Cloudflare), требует входа в аккаунт или полностью строится через JavaScript без текста, агент предупредит об этом в чате — в таком случае просто скопируйте нужный текст или сделайте скриншот и вставьте через \`Ctrl+V\`.

### Проверка изменений (Diff), «Применить» и «Откат»
- Когда модель предлагает изменения файлов, в чате отображается **diff**: красные строки (\`-\`) — что было, зелёные (\`+\`) — что станет. Пока вы не нажали **«Применить»**, на диске ничего не меняется.
- При нажатии **«Применить»** старая версия каждого изменяемого файла автоматически сохраняется в \`_AIAgent/Резервные копии/\`.
- Кнопка **«Откат»** безопасно возвращает последнюю применённую правку обратно (если файлы не изменялись вручную после этого).
- Кнопка **«Сбросить правки»** очищает предложенный патч, если вы передумали его применять.

### Автозапуск Python-скриптов и живой мост UE 5.8
- В нижней части окна есть список **«Скрипт UE»** (показывает все файлы \`Scripts/*.py\` активного проекта) и кнопка **«Выполнить в UE 5.8»**.
- **Если Unreal Editor закрыт:** программа сама запустит \`UnrealEditor.exe <проект>.uproject -ExecutePythonScript=...\` под замком \`build.lock\`, запишет вывод и ошибки в \`_AIAgent/Логи/\` и сразу выведет итог в чат. Галочка **«Оставить UE открытым»** позволяет не закрывать редактор после завершения скрипта.
- **Если Unreal Editor уже открыт:** нажмите один раз **«Установить мост UE»** (установит \`Content/Python/ue_editor_bridge.py\` и стартёр \`init_unreal.py\`, проверит \`PythonScriptPlugin\` в \`.uproject\` и настроит отдельный локальный токен \`UE_BRIDGE_TOKEN\` в \`.env\`) и перезапустите редактор. После этого скрипты будут выполняться **мгновенно прямо в открытом редакторе** через \`register_slate_post_tick_callback()\` с поддержкой \`Ctrl+Z\` (\`ScopedEditorTransaction\`).
- Галочка **«Автозапуск Scripts/*.py после применения»** выключена по умолчанию; если включить её, применённый скрипт из патча запустится автоматически сразу после сборки C++ (если она требовалась).
- В меню **\`+\` → «Приложить последний лог UE 5.8 (Saved/Logs)»** можно в 1 клик прикрепить свежий лог редактора и последней ошибки для разбора моделью.

### Сборка Unreal Engine 5.8
- Перед сборкой C++ обязательно **закройте Unreal Editor** (иначе сборка будет заблокирована ради безопасности).
- Кнопка **«Собрать UE 5.8»** запускает сборку напрямую, а галочка **«Сборка UE 5.8 после C++»** делает это автоматически, если в применённых правках менялся код в \`Source/\`.
- Параллельные запуски координируются замком \`build.lock\`, подробные логи пишутся в \`_AIAgent/Логи/\`.

### Память, умный «Новый чат» и «Снимок для чата»
- Агент хранит до 60 последних сообщений в \`_AIAgent/chat_history.json\` и отправляет модели последние 12 сообщений вместе с актуальными файлами проекта и вложениями текущего хода.
- Кнопка **«Новый чат»** предлагает два варианта:
  1. **Сохранить выжимку в \`Docs/Выжимка_чата.md\` и очистить** — модель сожмёт ключевые решения и планы диалога в единый документ проекта и обновит снимок, чтобы новый чат сразу помнил контекст;
  2. **Просто очистить чат** — начнёт переписку с чистого листа.
- Кнопка **«Снимок для чата»** создаёт компактный безопасный архив \`_AIAgent/ДЛЯ_НОВОГО_ЧАТА.zip\` (с правилами \`AGENTS.md\`, памяткой \`00_ПРОВЕРЬ_ПЕРЕД_ОТПРАВКОЙ.txt\`, \`.uproject\`, \`Docs/\`, \`Source/\`, \`Config/\`, \`Scripts/\` — без секретов и бинарников). Этот архив можно передать в другой чат или загрузить сюда же через \`+\` / Drag-and-Drop.

### Защита и безопасность
- Агент работает строго внутри папки активного проекта: заблокированы выход через \`..\`, абсолютные пути, симлинки/junction, доступ к \`.git\`, чтение/отправка \`.env\` и приватных ключей, а также удаление любых файлов и папок.
- Живой мост UE 5.8 слушает строго \`127.0.0.1\`, проверяет \`UE_BRIDGE_TOKEN\`, а произвольное выполнение кода \`ue_execute_python\` выключено по умолчанию.

---

## 4. Пошаговые тесты для проверки всех функций

Проведите эти тесты — лучше в режиме **Plan** или на тестовом проекте:

1. **Тест связи и режима Plan:**
   - Выберите **Plan**, напишите: *«Кратко опиши, какие файлы ты видишь в этом проекте»*, нажмите **«Отправить»** (или \`Ctrl+Enter\`).
   - *Ожидаемо:* модель перечислит файлы из \`Docs/\`, \`Source/\`, \`Config/\`, кнопка **«Применить»** останется неактивной.
2. **Тест вложений и \`Ctrl+V\`:**
   - Сделайте скриншот фрагмента экрана (\`Win+Shift+S\`), кликните в поле ввода, нажмите \`Ctrl+V\` и отправьте с текстом *«Что изображено на скриншоте?»*. Попробуйте также перетащить мышкой любой \`.txt\` или \`.png\` файл в окно.
   - *Ожидаемо:* под строкой ввода появится плашка \`[Файл] ...\`, модель корректно опишет картинку/файл без вылетов программы.
3. **Тест diff, «Применить» и «Откат»:**
   - В режиме **Plan** попросите: *«Создай тестовую заметку в Docs/TestCheck.md с заголовком Проверка»*.
   - *Ожидаемо:* в чате появится зелёный diff, кнопка **«Применить (1)»** станет активной. Нажмите **«Применить (1)»** → файл \`Docs/TestCheck.md\` появится в проекте. Нажмите **«Откат»** → файл удалится обратно.
4. **Тест переключения уровней мышления:**
   - Поставьте уровень **Низкий**, задайте короткий вопрос; затем переключите на **Высокий** и задайте вопрос про архитектуру. Выключите галочку **«Мышление модели»** — выпадающий список должен стать серым (неактивным).
5. **Тест чтения ссылки по URL:**
   - Убедитесь, что галочка **«Читать ссылки из сообщения (URL)»** включена. Отправьте: *«Кратко перескажи, о чём страница https://example.com»*.
   - *Ожидаемо:* статус покажет *«Читаю ссылки из сообщения (1 шт.)...»*, в ответе появится краткий пересказ и кликабельная ссылка в разделе **«Источники (прочитанные ссылки)»**.
6. **Тест умного «Нового чата» и выжимки:**
   - Отправьте сообщение в **Plan**: *«Зафиксируй тестовое правило: наш игровой персонаж называется TestKnight»*. Нажмите **«Новый чат»** → **«Сохранить выжимку в Docs/Выжимка_чата.md и очистить»**.
   - *Ожидаемо:* появится файл \`Docs/Выжимка_чата.md\`, чат очистится, а на вопрос *«Как зовут нашего персонажа?»* в новом чате модель ответит \`TestKnight\`.
7. **Тест «Снимок для чата» и чтения \`.zip\`:**
   - Нажмите **«Снимок для чата»** и согласитесь открыть папку в Проводнике. Перетащите полученный \`_AIAgent/ДЛЯ_НОВОГО_ЧАТА.zip\` обратно в окно программы и отправьте: *«Прочитай этот архив и скажи, какие файлы в нём есть»*.
   - *Ожидаемо:* программа распакует архив в память и назовёт список файлов проекта.
8. **Тест гибридного запуска Python-скрипта и живого моста UE 5.8:**
   - В режиме **Code** попросите: *«Создай простой тестовый скрипт Scripts/test_hello.py, который печатает версию движка через unreal.SystemLibrary.get_engine_version()»* и нажмите **«Применить»**.
   - Проверьте в двух вариантах: (а) при закрытом UE нажмите **«Выполнить в UE 5.8»** — программа запустит \`UnrealEditor.exe -ExecutePythonScript\`, выведет результат в чат и закроет редактор; (б) нажмите **«Установить мост UE»**, откройте проект в Unreal Editor (статус станет *«UE 5.8: открыт (мост :...)»*) и снова нажмите **«Выполнить в UE 5.8»** — скрипт выполнится мгновенно в открытом редакторе.

---

## 5. Частые проблемы и решения

- **«Python 3.10+ не найден» при запуске \`ЗАПУСТИТЬ_АГЕНТ.cmd\`:** переустановите Python с сайта python.org и обязательно отметьте галочку **\`Add python.exe to PATH\`**.
- **«Не найден GEMINI_API_KEY»:** убедитесь, что файл называется ровно \`.env\` (без \`.txt\` в конце) и лежит в одной папке с \`ai_agent.py\`.
- **Ошибка \`429 RESOURCE_EXHAUSTED\`:** превышен лимит запросов бесплатного ключа в минуту или в сутки. Подождите 1–2 минуты или выберите более лёгкий уровень мышления (\`Низкий\` / \`Средний\`).
- **Сайт по ссылке не прочитался (403 или пусто):** сайт защищён от автоматического чтения или требует JavaScript. Скопируйте текст со страницы вручную или сделайте скриншот и вставьте в чат через \`Ctrl + V\`.
- **«Закройте UnrealEditor.exe перед запуском сборки C++»:** сохраните всё и закройте окно редактора UE 5.8, затем снова нажмите **«Собрать UE 5.8»**.
- **Мост UE не подключается при открытом редакторе:** нажмите **«Установить мост UE»** (убедитесь, что согласились включить \`PythonScriptPlugin\`), затем один раз перезапустите Unreal Editor.
`;
  return guide.replace(/\r?\n/g, '\r\n');
}

export async function buildStandaloneDesktopAgentBundle(config: DesktopAgentConfig): Promise<{
  fileName: string;
  bytes: Uint8Array;
  includedFiles: string[];
}> {
  const zip = new JSZip();
  zip.file('ЗАПУСТИТЬ_АГЕНТ.cmd', buildAgentLauncherCmd());
  zip.file('ai_agent.py', buildStandaloneAgentPy());
  zip.file('ue_editor_bridge.py', buildUeEditorBridgePy());
  zip.file('settings.json', buildAgentSettingsJson(config));
  zip.file('.env.example', buildAgentEnvExample());
  zip.file('ИНСТРУКЦИЯ.md', buildDesktopUserGuideMd());

  const bytes = await zip.generateAsync({ type: 'uint8array', compression: 'DEFLATE' });
  return {
    fileName: 'UE_AI_Agent_Windows.zip',
    bytes,
    includedFiles: [
      'ЗАПУСТИТЬ_АГЕНТ.cmd',
      'ai_agent.py',
      'ue_editor_bridge.py',
      'settings.json',
      '.env.example',
      'ИНСТРУКЦИЯ.md',
    ],
  };
}
