"""Локальный мост Unreal Engine 5.8 для UE AI Agent (Content/Python/ue_editor_bridge.py).

Принимает авторизованные команды строго по 127.0.0.1 (Bearer UE_BRIDGE_TOKEN),
ставит их в потокобезопасную очередь и выполняет в главном потоке редактора
через unreal.register_slate_post_tick_callback() с защитой от повторного входа
и обёрткой изменяющих операций в unreal.ScopedEditorTransaction (Ctrl+Z).
"""
from __future__ import annotations

import base64
import contextlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import queue
import re
import stat
import sys
import threading
import time
import traceback
import unicodedata
from uuid import uuid4

BRIDGE_PROTOCOL_VERSION = 2
BRIDGE_REVISION = 7
META_DIR = "_AIAgent"
BRIDGE_STATE_FILE = "bridge_state.json"
BRIDGE_CONFIG_FILE = "bridge_config.json"
DEFAULT_TASK_TIMEOUT = 180.0
MAX_BODY_BYTES = 2 * 1024 * 1024
MAX_SCREENSHOT_BYTES = 12 * 1024 * 1024
TICK_BATCH_BUDGET_SEC = 0.045
TICK_BATCH_MAX_TASKS = 8
_HEAVY_BATCH_BREAK_TOOLS = {"ue_capture_viewport", "ue_geometry_create_mesh", "ue_pcg_run"}

_TASK_QUEUE: queue.SimpleQueue = queue.SimpleQueue()
_TICK_STATE: dict = {"in_step": False, "stopped": False, "handle": None}
_SERVER_STATE: dict = {"server": None, "thread": None, "port": None, "project_root": None}
_INIT_LOCK = threading.Lock()
_LOG_ONCE_LOCK = threading.Lock()
_LOG_ONCE_COUNTS: dict[str, int] = {}
_BEARER_MASK_RE = re.compile(r"(Bearer\s+)\S+", re.I)
_GEMINI_KEY_MASK_RE = re.compile(r"AIza[0-9A-Za-z_-]{8,}")
_KNOWN_BRIDGE_TOKEN: str = ""


def _mask_bridge_secrets(text: str, extra_secret: str = "") -> str:
    out = _BEARER_MASK_RE.sub(r"\1***", str(text or ""))
    out = _GEMINI_KEY_MASK_RE.sub("AIza***", out)
    if extra_secret and len(extra_secret) >= 4:
        out = out.replace(extra_secret, "***")
    return out


def _log(level: str, msg: str) -> None:
    env_secret = os.environ.get("UE_BRIDGE_TOKEN", "").strip()
    known_secret = _KNOWN_BRIDGE_TOKEN
    clean = _mask_bridge_secrets(str(msg or ""), extra_secret=env_secret or known_secret)
    if known_secret and env_secret and known_secret != env_secret:
        clean = _mask_bridge_secrets(clean, extra_secret=known_secret)
    line = clean if clean.startswith("[UE AI Agent]") else f"[UE AI Agent] {clean}"
    lvl = (level or "info").lower()
    logged = False
    try:
        import unreal
        if lvl == "error" and hasattr(unreal, "log_error"):
            unreal.log_error(line)
            logged = True
        elif lvl == "warning" and hasattr(unreal, "log_warning"):
            unreal.log_warning(line)
            logged = True
        elif hasattr(unreal, "log"):
            unreal.log(line)
            logged = True
    except ImportError:
        logged = False
    except Exception as exc:
        line = f"{line} (unreal log failed: {type(exc).__name__})"
        logged = False
    if not logged:
        with contextlib.suppress(OSError):
            # Вывод в stderr может быть недоступен в процессе без консоли.
            sys.stderr.write(f"{line}\n")


def _log_once(key: str, level: str, msg: str, repeat_every: int = 50) -> None:
    with _LOG_ONCE_LOCK:
        cnt = _LOG_ONCE_COUNTS.get(key, 0) + 1
        _LOG_ONCE_COUNTS[key] = cnt
    if cnt == 1 or (repeat_every > 0 and cnt % repeat_every == 0):
        suffix = f" (x{cnt})" if cnt > 1 else ""
        _log(level, f"{msg}{suffix}")


def _detect_project_root() -> Path:
    env_root = os.environ.get("UE_BRIDGE_PROJECT_ROOT", "").strip()
    if env_root:
        return Path(env_root).expanduser().resolve()
    try:
        import unreal
        proj_dir = unreal.Paths.project_dir()
        if proj_dir:
            return Path(proj_dir).expanduser().resolve()
    except ImportError:
        _log_once(
            "detect_project_root_no_unreal",
            "info",
            "Модуль unreal недоступен при определении корня проекта, использован путь файла.",
        )
    except Exception as exc:
        _log("warning", f"detect_project_root fallback ({type(exc).__name__})")
    here = Path(__file__).resolve()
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
    clean = raw_path.replace("\\", "/").strip()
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


def validate_ue_asset_path(raw_path: str, allow_engine: bool = False) -> str:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("Не указан путь к ассету UE (например, /Game/MyFolder/MyAsset).")
    clean = raw_path.replace("\\", "/").strip()
    if ".." in clean.split("/") or any(ord(ch) < 32 for ch in clean):
        raise ValueError(f"Недопустимый путь ассета UE: {raw_path}")
    allowed_prefixes = ("/Game/", "/Engine/") if allow_engine else ("/Game/",)
    if clean not in ("/Game", "/Engine") and not clean.startswith(allowed_prefixes):
        raise ValueError(f"Путь ассета должен начинаться с /Game/: {raw_path}")
    if clean == "/Engine" and not allow_engine:
        raise ValueError(f"Запись или чтение разрешены только в /Game/: {raw_path}")
    return clean.rstrip("/") if clean not in ("/Game", "/Engine") else clean


_BRIDGE_FILE_CACHE_LOCK = threading.Lock()
_BRIDGE_CFG_CACHE: dict[str, tuple[tuple[int, int], dict]] = {}
_TOKEN_ENV_CACHE: dict[str, tuple[tuple[int, int], str]] = {}


def _read_bridge_config(project_root: Path) -> dict:
    cfg_path = project_root / META_DIR / BRIDGE_CONFIG_FILE
    try:
        st = cfg_path.stat()
    except OSError:
        return {}
    sig = (st.st_mtime_ns, st.st_size)
    key = str(cfg_path)
    with _BRIDGE_FILE_CACHE_LOCK:
        cached = _BRIDGE_CFG_CACHE.get(key)
        if cached is not None and cached[0] == sig:
            return dict(cached[1])
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        parsed = data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError, ValueError, TypeError, RecursionError) as exc:
        _log_once(
            f"read_bridge_config:{type(exc).__name__}",
            "warning",
            f"Ошибка чтения bridge_config.json ({type(exc).__name__})",
        )
        return {}
    with _BRIDGE_FILE_CACHE_LOCK:
        _BRIDGE_CFG_CACHE[key] = (sig, dict(parsed))
    return parsed


def _read_token_from_env_file(env_path: Path) -> str:
    try:
        st = env_path.stat()
    except OSError:
        return ""
    sig = (st.st_mtime_ns, st.st_size)
    key = str(env_path)
    with _BRIDGE_FILE_CACHE_LOCK:
        cached = _TOKEN_ENV_CACHE.get(key)
        if cached is not None and cached[0] == sig:
            return cached[1]
    token = ""
    try:
        for line in env_path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == "UE_BRIDGE_TOKEN":
                token = v.strip().strip('"').strip("'")
                break
    except (OSError, UnicodeError, ValueError) as exc:
        _log_once(
            f"read_token_env:{type(exc).__name__}",
            "warning",
            f"Ошибка чтения токена моста из .env ({type(exc).__name__})",
        )
        return ""
    with _BRIDGE_FILE_CACHE_LOCK:
        _TOKEN_ENV_CACHE[key] = (sig, token)
    return token


def load_bridge_token(project_root: Path) -> str:
    global _KNOWN_BRIDGE_TOKEN
    env_val = os.environ.get("UE_BRIDGE_TOKEN", "").strip()
    if env_val:
        _KNOWN_BRIDGE_TOKEN = env_val
        return env_val
    cfg = _read_bridge_config(project_root)
    agent_env = str(cfg.get("agent_env") or "").strip()
    if agent_env:
        tok = _read_token_from_env_file(Path(agent_env).expanduser())
        if tok:
            _KNOWN_BRIDGE_TOKEN = tok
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


def _num3(val, default=(0.0, 0.0, 0.0)) -> tuple[float, float, float]:
    if isinstance(val, (list, tuple)) and len(val) >= 3:
        return (float(val[0]), float(val[1]), float(val[2]))
    if isinstance(val, dict):
        x = val.get("x", val.get("pitch", default[0]))
        y = val.get("y", val.get("yaw", default[1]))
        z = val.get("z", val.get("roll", default[2]))
        return (float(x), float(y), float(z))
    return (float(default[0]), float(default[1]), float(default[2]))


def _import_unreal():
    try:
        import unreal
        return unreal
    except Exception as exc:
        raise RuntimeError(f"Модуль unreal доступен только внутри запущенного Unreal Engine 5.8 ({exc}).") from exc


def _get_all_actors(unreal) -> list:
    subsys = None
    with contextlib.suppress(Exception):
        subsys = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
    if subsys is not None:
        return list(subsys.get_all_level_actors())
    return list(unreal.EditorLevelLibrary.get_all_level_actors())


def _get_selected_actors(unreal) -> list:
    subsys = None
    with contextlib.suppress(Exception):
        subsys = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
    if subsys is not None:
        return list(subsys.get_selected_level_actors())
    return list(unreal.EditorLevelLibrary.get_selected_level_actors())


def _spawn_from_object(unreal, asset_obj, loc, rot):
    with contextlib.suppress(Exception):
        subsys = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
        if subsys is not None:
            return subsys.spawn_actor_from_object(asset_obj, loc, rot)
    return unreal.EditorLevelLibrary.spawn_actor_from_object(asset_obj, loc, rot)


def _spawn_from_class(unreal, actor_cls, loc, rot):
    with contextlib.suppress(Exception):
        subsys = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
        if subsys is not None:
            return subsys.spawn_actor_from_class(actor_cls, loc, rot)
    return unreal.EditorLevelLibrary.spawn_actor_from_class(actor_cls, loc, rot)


def _destroy_actor(unreal, actor) -> bool:
    with contextlib.suppress(Exception):
        subsys = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
        if subsys is not None:
            return bool(subsys.destroy_actor(actor))
    return bool(unreal.EditorLevelLibrary.destroy_actor(actor))


def _actor_to_dict(actor, unreal_mod=None) -> dict:
    loc = actor.get_actor_location()
    rot = actor.get_actor_rotation()
    scale = actor.get_actor_scale3d()
    comps: list[str] = []
    u_mod = unreal_mod or sys.modules.get("unreal")
    comp_cls = getattr(u_mod, "ActorComponent", None) if u_mod is not None else None
    if comp_cls is None:
        with contextlib.suppress(Exception):
            import unreal as _u
            comp_cls = getattr(_u, "ActorComponent", None)
    if comp_cls is not None:
        with contextlib.suppress(Exception):
            for comp in actor.get_components_by_class(comp_cls):
                comps.append(comp.get_class().get_name())
                if len(comps) >= 12:
                    break
    return {
        "name": str(actor.get_name()),
        "label": str(actor.get_actor_label()),
        "class": str(actor.get_class().get_name()),
        "location": [round(float(loc.x), 3), round(float(loc.y), 3), round(float(loc.z), 3)],
        "rotation": [round(float(rot.pitch), 3), round(float(rot.yaw), 3), round(float(rot.roll), 3)],
        "scale": [round(float(scale.x), 3), round(float(scale.y), 3), round(float(scale.z), 3)],
        "components": comps,
    }


def _guid_to_str(unreal, guid_obj) -> str:
    if guid_obj is None:
        return ""
    for meth in ("to_string", "export_text"):
        fn = getattr(guid_obj, meth, None)
        if callable(fn):
            with contextlib.suppress(Exception):
                val = str(fn()).strip()
                if val and not val.startswith("<Struct "):
                    return val
    with contextlib.suppress(Exception):
        sys_lib = getattr(unreal, "SystemLibrary", None)
        if sys_lib is not None and hasattr(sys_lib, "conv_guid_to_string"):
            val = str(sys_lib.conv_guid_to_string(guid_obj)).strip()
            if val and not val.startswith("<Struct "):
                return val
    with contextlib.suppress(Exception):
        parts = [int(getattr(guid_obj, k)) for k in ("a", "b", "c", "d")]
        return f"{parts[0] & 0xFFFFFFFF:08X}{parts[1] & 0xFFFFFFFF:08X}{parts[2] & 0xFFFFFFFF:08X}{parts[3] & 0xFFFFFFFF:08X}"
    return str(guid_obj)


def _extract_anim_sequence_info(unreal, anim, max_tracks: int = 60, include_lists: bool = True) -> dict:
    info: dict = {}
    play_len = None
    with contextlib.suppress(Exception):
        play_len = round(float(anim.get_play_length()), 4)
        info["play_length_sec"] = play_len

    if include_lists:
        with contextlib.suppress(Exception):
            skel = anim.get_skeleton()
            info["skeleton"] = skel.get_path_name() if skel else None

    dm = None
    for getter in (
        lambda: getattr(anim, "data_model_interface", None),
        lambda: anim.get_data_model() if hasattr(anim, "get_data_model") else None,
        lambda: anim.get_editor_property("data_model"),
    ):
        with contextlib.suppress(Exception):
            cand = getter()
            if cand is not None:
                dm = cand
                break

    al = getattr(unreal, "AnimationLibrary", None)

    num_frames = None
    if al is not None and hasattr(al, "get_num_frames"):
        with contextlib.suppress(Exception):
            num_frames = int(al.get_num_frames(anim))
    if num_frames is None and dm is not None and hasattr(dm, "get_number_of_frames"):
        with contextlib.suppress(Exception):
            num_frames = int(dm.get_number_of_frames())
    if num_frames is not None:
        info["num_frames"] = num_frames

    if al is not None and hasattr(al, "get_num_keys"):
        with contextlib.suppress(Exception):
            info["num_keys"] = int(al.get_num_keys(anim))

    fps_str = None
    if dm is not None and hasattr(dm, "get_frame_rate"):
        with contextlib.suppress(Exception):
            fr = dm.get_frame_rate()
            fps_str = f"{fr.numerator}/{fr.denominator}"
    if not fps_str and num_frames is not None and play_len and play_len > 0:
        fps_est = round(float(num_frames) / float(play_len), 2)
        fps_str = str(int(fps_est)) if abs(fps_est - round(fps_est)) < 0.01 else str(fps_est)
    if fps_str:
        info["fps" if include_lists else "frame_rate"] = fps_str

    track_names = None
    if al is not None and hasattr(al, "get_animation_track_names"):
        with contextlib.suppress(Exception):
            track_names = [str(n) for n in (al.get_animation_track_names(anim) or [])]
    if track_names is None and dm is not None and hasattr(dm, "get_bone_track_names"):
        with contextlib.suppress(Exception):
            track_names = [str(n) for n in (dm.get_bone_track_names() or [])]
    if track_names is not None:
        if include_lists:
            info["total_bone_tracks"] = len(track_names)
            info["bone_tracks"] = track_names[:max_tracks]
        else:
            info["bone_track_count"] = len(track_names)

    if include_lists:
        notifies: list = []
        got_notifies = False
        if al is not None and hasattr(al, "get_animation_notify_events"):
            with contextlib.suppress(Exception):
                evs = list(al.get_animation_notify_events(anim) or [])
                got_notifies = True
                for idx, ev in enumerate(evs[:50]):
                    item: dict = {}
                    with contextlib.suppress(Exception):
                        item["name"] = str(ev.get_editor_property("notify_name"))
                    if not item.get("name"):
                        with contextlib.suppress(Exception):
                            n_obj = ev.get_editor_property("notify") or ev.get_editor_property("notify_state_class")
                            if n_obj is not None:
                                item["name"] = str(n_obj.get_name())
                    if hasattr(al, "get_anim_notify_event_trigger_time"):
                        with contextlib.suppress(Exception):
                            item["time_sec"] = round(float(al.get_anim_notify_event_trigger_time(ev)), 4)
                    if hasattr(al, "get_anim_notify_event_duration"):
                        with contextlib.suppress(Exception):
                            dur = float(al.get_anim_notify_event_duration(ev))
                            if dur > 0.0:
                                item["duration_sec"] = round(dur, 4)
                    if not item:
                        item["index"] = idx
                    notifies.append(item)
        if not notifies and al is not None and hasattr(al, "get_animation_notify_event_names"):
            with contextlib.suppress(Exception):
                ev_names = [str(n) for n in (al.get_animation_notify_event_names(anim) or [])]
                got_notifies = True
                if ev_names:
                    notifies = ev_names[:50]
        if got_notifies:
            info["notifies"] = notifies

    return info


def _match_actors(unreal, args: dict) -> list:
    if args.get("use_selected"):
        return _get_selected_actors(unreal)
    labels = set(str(x) for x in (args.get("labels") or []) if str(x).strip())
    names = set(str(x) for x in (args.get("actor_names") or []) if str(x).strip())
    single_label = str(args.get("label") or "").strip()
    if single_label:
        labels.add(single_label)
    if not labels and not names:
        raise ValueError("Укажите labels, actor_names или use_selected=true.")
    matched = []
    for act in _get_all_actors(unreal):
        if str(act.get_actor_label()) in labels or str(act.get_name()) in names:
            matched.append(act)
    return matched


def _tool_ue_get_level_actors(_project_root: Path, args: dict) -> dict:
    unreal = _import_unreal()
    cls_filter = str(args.get("class_contains") or "").strip().lower()
    lbl_filter = str(args.get("label_contains") or "").strip().lower()
    limit = max(1, min(int(args.get("limit") or 80), 250))

    all_actors = _get_all_actors(unreal)
    items = []
    for act in all_actors:
        cls_name = str(act.get_class().get_name())
        lbl = str(act.get_actor_label())
        if cls_filter and cls_filter not in cls_name.lower():
            continue
        if lbl_filter and lbl_filter not in lbl.lower():
            continue
        items.append(_actor_to_dict(act))
        if len(items) >= limit:
            break
    return {
        "total_in_level": len(all_actors),
        "returned": len(items),
        "actors": items,
    }


def _tool_ue_get_selected_actors(_project_root: Path, _args: dict) -> dict:
    unreal = _import_unreal()
    selected = _get_selected_actors(unreal)
    return {
        "count": len(selected),
        "actors": [_actor_to_dict(a) for a in selected[:100]],
    }


def _tool_ue_find_assets(_project_root: Path, args: dict) -> dict:
    unreal = _import_unreal()
    pkg_path = validate_ue_asset_path(str(args.get("package_path") or "/Game"), allow_engine=True)
    cls_filter = str(args.get("class_name") or "").strip().lower()
    name_filter = str(args.get("name_contains") or "").strip().lower()
    recursive = bool(args.get("recursive", True))
    limit = max(1, min(int(args.get("limit") or 60), 200))

    reg = unreal.AssetRegistryHelpers.get_asset_registry()
    asset_datas = reg.get_assets_by_path(pkg_path, recursive=recursive)
    results = []
    for ad in asset_datas:
        aname = str(ad.asset_name)
        apath = str(ad.package_name)
        acls = ""
        with contextlib.suppress(Exception):
            acls = str(ad.asset_class_path.asset_name)
        if not acls:
            with contextlib.suppress(Exception):
                acls = str(getattr(ad, "asset_class", ""))
        if cls_filter and cls_filter not in acls.lower():
            continue
        if name_filter and name_filter not in aname.lower() and name_filter not in apath.lower():
            continue
        results.append({
            "asset_path": apath,
            "asset_name": aname,
            "asset_class": acls,
        })
        if len(results) >= limit:
            break
    return {
        "package_path": pkg_path,
        "count": len(results),
        "assets": results,
    }


def _tool_ue_get_asset_details(_project_root: Path, args: dict) -> dict:
    unreal = _import_unreal()
    asset_path = validate_ue_asset_path(str(args.get("asset_path") or ""), allow_engine=True)
    asset = unreal.load_asset(asset_path)
    if asset is None:
        raise FileNotFoundError(f"Ассет не найден в UE: {asset_path}")

    info: dict = {
        "asset_path": asset_path,
        "name": str(asset.get_name()),
        "class": str(asset.get_class().get_name()),
    }
    if isinstance(asset, unreal.StaticMesh):
        with contextlib.suppress(Exception):
            bounds = asset.get_bounding_box()
            info["bounds_min"] = [round(bounds.min.x, 2), round(bounds.min.y, 2), round(bounds.min.z, 2)]
            info["bounds_max"] = [round(bounds.max.x, 2), round(bounds.max.y, 2), round(bounds.max.z, 2)]
        with contextlib.suppress(Exception):
            info["num_lods"] = int(asset.get_num_lods())
        with contextlib.suppress(Exception):
            mats = []
            for sm in asset.static_materials:
                mat_name = sm.material_interface.get_path_name() if sm.material_interface else None
                mats.append({"slot": str(sm.material_slot_name), "material": mat_name})
            info["materials"] = mats
    elif isinstance(asset, unreal.AnimSequence):
        info.update(_extract_anim_sequence_info(unreal, asset, include_lists=False))
    elif isinstance(asset, unreal.Blueprint):
        with contextlib.suppress(Exception):
            gen_cls = asset.generated_class()
            info["generated_class"] = str(gen_cls.get_name()) if gen_cls else None
            if gen_cls and hasattr(gen_cls, "get_super_struct"):
                sup = gen_cls.get_super_struct()
                info["parent_class"] = str(sup.get_name()) if sup else None
    return info


def _tool_ue_capture_viewport(project_root: Path, args: dict) -> dict:
    unreal = _import_unreal()
    width = max(480, min(int(args.get("width") or 1024), 1600))
    height = max(270, min(int(args.get("height") or 576), 900))

    if args.get("camera_location") is not None:
        cx, cy, cz = _num3(args.get("camera_location"))
        rx, ry, rz = _num3(args.get("camera_rotation") or (0.0, 0.0, 0.0))
        loc = unreal.Vector(cx, cy, cz)
        rot = unreal.Rotator(rx, ry, rz)
        moved = False
        with contextlib.suppress(Exception):
            subsys = unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem)
            if subsys is not None:
                subsys.set_level_viewport_camera_info(loc, rot)
                moved = True
        if not moved:
            with contextlib.suppress(Exception):
                unreal.EditorLevelLibrary.set_level_viewport_camera_info(loc, rot)

    shot_dir = project_root / META_DIR / "screenshots"
    shot_dir.mkdir(parents=True, exist_ok=True)
    now_ts = time.time()
    for old_shot in shot_dir.glob("vp_*.png"):
        with contextlib.suppress(Exception):
            if now_ts - old_shot.stat().st_mtime > 300:
                old_shot.unlink(missing_ok=True)
    wait_timeout = max(5.0, min(float(args.get("timeout_sec") or 30.0), 120.0))
    shot_name = f"vp_{uuid4().hex[:10]}.png"
    target_path = (shot_dir / shot_name).resolve()
    unreal.AutomationLibrary.take_high_res_screenshot(width, height, str(target_path))

    return {
        "scheduled": True,
        "width": width,
        "height": height,
        "_screenshot_capture": {
            "target_path": str(target_path),
            "shot_name": shot_name,
            "started_at": now_ts,
            "timeout_sec": wait_timeout,
            "width": width,
            "height": height,
        },
    }


def _read_log_tail_lines(log_file: Path, max_scan_bytes: int = 4 * 1024 * 1024) -> tuple[list[str], bool]:
    size = log_file.stat().st_size
    if size <= max_scan_bytes:
        raw = log_file.read_bytes()
        if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
            return raw.decode("utf-16", errors="replace").splitlines(), False
        return raw.decode("utf-8-sig", errors="replace").splitlines(), False

    with log_file.open("rb") as fh:
        bom = fh.read(2)
        is_utf16_le = bom == b"\xff\xfe"
        is_utf16_be = bom == b"\xfe\xff"
        offset = max(2 if (is_utf16_le or is_utf16_be) else 0, size - max_scan_bytes)
        if is_utf16_le or is_utf16_be:
            if offset % 2 != 0:
                offset += 1
        else:
            # Skip partial UTF-8 continuation bytes so decode stays aligned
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
    if len(lines) > 1:
        lines = lines[1:]
    return lines, True


def _tool_ue_get_output_log(project_root: Path, args: dict) -> dict:
    logs_dir = project_root / "Saved" / "Logs"
    if not logs_dir.is_dir():
        return {"log_file": None, "lines": [], "note": "Папка Saved/Logs пока не создана."}
    candidates = sorted(logs_dir.glob("*.log"), key=lambda p: p.stat().st_mtime_ns, reverse=True)
    if not candidates:
        return {"log_file": None, "lines": [], "note": "Файлы логов в Saved/Logs отсутствуют."}
    uprojs = sorted(project_root.glob("*.uproject"))
    log_file = candidates[0]
    if uprojs:
        main_log = logs_dir / f"{uprojs[0].stem}.log"
        if main_log.is_file():
            log_file = main_log

    all_lines, tail_only = _read_log_tail_lines(log_file)
    errors_only = bool(args.get("errors_only", False))
    query = str(args.get("query") or "").strip().lower()
    max_lines = max(10, min(int(args.get("max_lines") or 80), 250))

    err_re = re.compile(r"Error:|Warning:|Fatal error|Assertion failed|Traceback", re.I)
    filtered = []
    for ln in all_lines:
        if errors_only and not err_re.search(ln):
            continue
        if query and query not in ln.lower():
            continue
        filtered.append(ln)
    tail = filtered[-max_lines:]
    out = {
        "log_file": log_file.relative_to(project_root).as_posix(),
        "total_lines": len(all_lines),
        "returned": len(tail),
        "lines": tail,
    }
    if tail_only:
        out["tail_scan_truncated"] = True
    return out


def _tool_ue_spawn_actor(_project_root: Path, args: dict) -> dict:
    unreal = _import_unreal()
    lx, ly, lz = _num3(args.get("location") or (0.0, 0.0, 0.0))
    rx, ry, rz = _num3(args.get("rotation") or (0.0, 0.0, 0.0))
    sx, sy, sz = _num3(args.get("scale") or (1.0, 1.0, 1.0))
    loc = unreal.Vector(lx, ly, lz)
    rot = unreal.Rotator(rx, ry, rz)

    asset_path_raw = str(args.get("asset_path") or "").strip()
    actor_class_name = str(args.get("actor_class") or "").strip()

    actor = None
    if asset_path_raw:
        asset_path = validate_ue_asset_path(asset_path_raw, allow_engine=True)
        asset_obj = unreal.load_asset(asset_path)
        if asset_obj is None:
            raise FileNotFoundError(f"Ассет для спавна не найден: {asset_path}")
        actor = _spawn_from_object(unreal, asset_obj, loc, rot)
    else:
        cls_map = {
            "Actor": getattr(unreal, "Actor", None),
            "EmptyActor": getattr(unreal, "Actor", None),
            "StaticMeshActor": getattr(unreal, "StaticMeshActor", None),
            "PointLight": getattr(unreal, "PointLight", None),
            "SpotLight": getattr(unreal, "SpotLight", None),
            "DirectionalLight": getattr(unreal, "DirectionalLight", None),
            "RectLight": getattr(unreal, "RectLight", None),
            "CameraActor": getattr(unreal, "CameraActor", None),
            "PlayerStart": getattr(unreal, "PlayerStart", None),
            "TriggerBox": getattr(unreal, "TriggerBox", None),
            "PCGVolume": getattr(unreal, "PCGVolume", None),
        }
        cls_key = actor_class_name or "StaticMeshActor"
        target_cls = cls_map.get(cls_key) or getattr(unreal, cls_key, None)
        if target_cls is None:
            raise ValueError(f"Неизвестный класс актора: {cls_key}")
        actor = _spawn_from_class(unreal, target_cls, loc, rot)

    if actor is None:
        raise RuntimeError("Unreal Editor не смог создать актор на уровне.")

    actor.set_actor_scale3d(unreal.Vector(sx, sy, sz))
    label = str(args.get("label") or "").strip()
    if label:
        actor.set_actor_label(label)
    folder_path = str(args.get("folder_path") or "").strip()
    if folder_path and hasattr(actor, "set_folder_path"):
        actor.set_folder_path(folder_path)
    return {"spawned": _actor_to_dict(actor)}


def _tool_ue_modify_actors(_project_root: Path, args: dict) -> dict:
    unreal = _import_unreal()
    actors = _match_actors(unreal, args)
    if not actors:
        raise LookupError("Не найдено ни одного подходящего актора на текущем уровне.")

    updated = []
    for act in actors:
        if args.get("location") is not None:
            x, y, z = _num3(args.get("location"))
            act.set_actor_location(unreal.Vector(x, y, z), False, True)
        if args.get("relative_offset") is not None:
            dx, dy, dz = _num3(args.get("relative_offset"))
            cur = act.get_actor_location()
            act.set_actor_location(unreal.Vector(cur.x + dx, cur.y + dy, cur.z + dz), False, True)
        if args.get("rotation") is not None:
            p, y, r = _num3(args.get("rotation"))
            act.set_actor_rotation(unreal.Rotator(p, y, r), False)
        if args.get("scale") is not None:
            sx, sy, sz = _num3(args.get("scale"))
            act.set_actor_scale3d(unreal.Vector(sx, sy, sz))
        new_label = str(args.get("new_label") or "").strip()
        if new_label and len(actors) == 1:
            act.set_actor_label(new_label)
        if "hidden" in args and args["hidden"] is not None:
            act.set_is_temporarily_hidden_in_editor(bool(args["hidden"]))
        mat_path_raw = str(args.get("material_path") or "").strip()
        if mat_path_raw:
            mat_path = validate_ue_asset_path(mat_path_raw, allow_engine=True)
            mat = unreal.load_asset(mat_path)
            if mat is None:
                raise FileNotFoundError(f"Материал не найден: {mat_path}")
            smc = act.get_component_by_class(unreal.StaticMeshComponent)
            if smc is not None:
                smc.set_material(0, mat)
        updated.append(_actor_to_dict(act))
    return {"modified_count": len(updated), "actors": updated}


def _tool_ue_delete_actors(_project_root: Path, args: dict) -> dict:
    unreal = _import_unreal()
    actors = _match_actors(unreal, args)
    if not actors:
        raise LookupError("Указанные акторы не найдены на уровне.")
    deleted = []
    for act in actors:
        info = {"name": str(act.get_name()), "label": str(act.get_actor_label())}
        if _destroy_actor(unreal, act):
            deleted.append(info)
    return {"deleted_count": len(deleted), "deleted": deleted}


def _resolve_subobject_parent_handle(unreal, actor, parent_comp=None):
    subsystem = unreal.get_engine_subsystem(unreal.SubobjectDataSubsystem)
    bfl = unreal.SubobjectDataBlueprintFunctionLibrary
    handles = list(subsystem.k2_gather_subobject_data_for_instance(actor) or [])
    if not handles:
        raise RuntimeError(f"Не удалось получить SubobjectData для актора {actor.get_actor_label()}.")
    parent_handle = handles[0]
    if parent_comp is not None:
        for h in handles:
            with contextlib.suppress(Exception):
                data = bfl.get_data(h)
                obj = bfl.get_object(data)
                if obj == parent_comp:
                    parent_handle = h
                    break
    return subsystem, bfl, parent_handle


def _add_component_to_actor_instance(
    unreal,
    actor,
    comp_cls,
    parent_comp=None,
    subsystem=None,
    bfl=None,
    parent_handle=None,
):
    if subsystem is None or bfl is None or parent_handle is None:
        subsystem, bfl, parent_handle = _resolve_subobject_parent_handle(unreal, actor, parent_comp=parent_comp)

    params = unreal.AddNewSubobjectParams(
        parent_handle=parent_handle,
        new_class=comp_cls,
    )
    new_handle, fail_reason = subsystem.add_new_subobject(params)
    fail_str = ""
    if fail_reason is not None:
        with contextlib.suppress(Exception):
            is_empty = getattr(fail_reason, "is_empty", None)
            if callable(is_empty):
                if not is_empty():
                    fail_str = str(fail_reason)
            else:
                fail_str = str(fail_reason).strip()
    if fail_str:
        raise RuntimeError(f"Ошибка добавления компонента {comp_cls.__name__}: {fail_str}")

    comp = None
    with contextlib.suppress(Exception):
        new_data = bfl.get_data(new_handle)
        comp = bfl.get_object(new_data)
    if comp is None:
        with contextlib.suppress(Exception):
            comps = list(actor.get_components_by_class(comp_cls) or [])
            comp = comps[-1] if comps else None
    if comp is None:
        raise RuntimeError(f"Компонент {comp_cls.__name__} добавлен, но не найден на акторе.")
    return comp


def _delete_components_of_class_from_actor(unreal, actor, comp_cls) -> int:
    deleted_total = 0
    with contextlib.suppress(Exception):
        subsystem = unreal.get_engine_subsystem(unreal.SubobjectDataSubsystem)
        bfl = unreal.SubobjectDataBlueprintFunctionLibrary
        handles = list(subsystem.k2_gather_subobject_data_for_instance(actor) or [])
        if handles:
            root_handle = handles[0]
            for h in handles[1:]:
                data = bfl.get_data(h)
                obj = bfl.get_object(data)
                if obj is not None and isinstance(obj, comp_cls):
                    res = subsystem.k2_delete_subobject_from_instance(
                        context_handle=root_handle,
                        subobject_to_delete=h,
                    )
                    if res:
                        deleted_total += int(res)
    if deleted_total == 0:
        with contextlib.suppress(Exception):
            for old_c in list(actor.get_components_by_class(comp_cls) or []):
                with contextlib.suppress(Exception):
                    old_c.destroy_component(old_c)
                    deleted_total += 1
    return deleted_total


def _tool_ue_spline_create_or_update(_project_root: Path, args: dict) -> dict:
    unreal = _import_unreal()
    label = str(args.get("label") or "AI_Spline").strip()
    raw_points = args.get("points") or []
    if not isinstance(raw_points, list) or len(raw_points) < 2:
        raise ValueError("Передайте минимум 2 точки в points (например, [[0,0,0], [500,0,0]]).")

    closed_loop = bool(args.get("closed_loop", False))
    point_type_raw = str(args.get("point_type") or "curve").strip().lower()
    pt_enum = {
        "linear": unreal.SplinePointType.LINEAR,
        "constant": unreal.SplinePointType.CONSTANT,
        "curve": unreal.SplinePointType.CURVE,
    }.get(point_type_raw, unreal.SplinePointType.CURVE)

    target_actor = None
    for act in _get_all_actors(unreal):
        if str(act.get_actor_label()) == label:
            target_actor = act
            break

    if target_actor is None:
        base_x, base_y, base_z = _num3(raw_points[0])
        target_actor = _spawn_from_class(unreal, unreal.Actor, unreal.Vector(base_x, base_y, base_z), unreal.Rotator(0, 0, 0))
        if target_actor is None:
            raise RuntimeError("Не удалось создать актор сплайна.")
        target_actor.set_actor_label(label)

    spline_comp = target_actor.get_component_by_class(unreal.SplineComponent)
    if spline_comp is None:
        spline_comp = _add_component_to_actor_instance(unreal, target_actor, unreal.SplineComponent)
        with contextlib.suppress(Exception):
            if target_actor.get_editor_property("root_component") is None:
                target_actor.set_editor_property("root_component", spline_comp)

    spline_comp.clear_spline_points(update_spline=False)
    for idx, pt in enumerate(raw_points):
        px, py, pz = _num3(pt)
        spline_comp.add_spline_point(
            unreal.Vector(px, py, pz),
            unreal.SplineCoordinateSpace.WORLD,
            update_spline=False,
        )
        with contextlib.suppress(Exception):
            spline_comp.set_spline_point_type(idx, pt_enum, update_spline=False)
    spline_comp.set_closed_loop(closed_loop, update_spline=True)
    spline_comp.update_spline()

    spline_len = float(spline_comp.get_spline_length())
    spawned_along = 0

    mesh_path_raw = str(args.get("mesh_path") or "").strip()
    if mesh_path_raw:
        mesh_path = validate_ue_asset_path(mesh_path_raw, allow_engine=True)
        static_mesh = unreal.load_asset(mesh_path)
        if static_mesh is None:
            raise FileNotFoundError(f"StaticMesh для сплайна не найден: {mesh_path}")
        _delete_components_of_class_from_actor(unreal, target_actor, unreal.SplineMeshComponent)

        num_pts = int(spline_comp.get_number_of_spline_points())
        seg_count = num_pts if closed_loop else max(0, num_pts - 1)
        sub_sys, sub_bfl, spline_parent_handle = _resolve_subobject_parent_handle(
            unreal, target_actor, parent_comp=spline_comp
        )
        for i in range(seg_count):
            next_i = (i + 1) % num_pts
            p0 = spline_comp.get_location_at_spline_point(i, unreal.SplineCoordinateSpace.LOCAL)
            t0 = spline_comp.get_tangent_at_spline_point(i, unreal.SplineCoordinateSpace.LOCAL)
            p1 = spline_comp.get_location_at_spline_point(next_i, unreal.SplineCoordinateSpace.LOCAL)
            t1 = spline_comp.get_tangent_at_spline_point(next_i, unreal.SplineCoordinateSpace.LOCAL)
            smc = _add_component_to_actor_instance(
                unreal,
                target_actor,
                unreal.SplineMeshComponent,
                parent_comp=spline_comp,
                subsystem=sub_sys,
                bfl=sub_bfl,
                parent_handle=spline_parent_handle,
            )
            with contextlib.suppress(Exception):
                smc.set_editor_property("mobility", unreal.ComponentMobility.MOVABLE)
            with contextlib.suppress(Exception):
                smc.set_forward_axis(unreal.SplineMeshAxis.X, False)
            smc.set_static_mesh(static_mesh)
            smc.set_start_and_end(p0, t0, p1, t1, True)
            spawned_along += 1

    spawn_asset_raw = str(args.get("spawn_actor_path") or "").strip()
    spacing = float(args.get("spacing") or 0.0)
    if spawn_asset_raw and spacing > 10.0:
        spawn_path = validate_ue_asset_path(spawn_asset_raw, allow_engine=True)
        spawn_obj = unreal.load_asset(spawn_path)
        if spawn_obj is None:
            raise FileNotFoundError(f"Ассет для расстановки вдоль сплайна не найден: {spawn_path}")
        dist = 0.0
        while dist <= spline_len and spawned_along < 150:
            wloc = spline_comp.get_location_at_distance_along_spline(dist, unreal.SplineCoordinateSpace.WORLD)
            wrot = spline_comp.get_rotation_at_distance_along_spline(dist, unreal.SplineCoordinateSpace.WORLD)
            a = _spawn_from_object(unreal, spawn_obj, wloc, wrot)
            if a is not None:
                a.set_actor_label(f"{label}_Item_{spawned_along + 1:02d}")
                spawned_along += 1
            dist += spacing

    return {
        "actor": _actor_to_dict(target_actor),
        "points_count": int(spline_comp.get_number_of_spline_points()),
        "closed_loop": closed_loop,
        "spline_length_cm": round(spline_len, 2),
        "generated_items": spawned_along,
    }


def _build_primitive_into_mesh(unreal, dyn_mesh, shape: str, dims: dict, loc_xyz, rot_pyr):
    prims = getattr(unreal, "GeometryScript_Primitives", None)
    if prims is None:
        raise RuntimeError(
            "Плагин GeometryScripting не активен в UE 5.8 (отсутствует unreal.GeometryScript_Primitives). "
            "Включите GeometryScripting в *.uproject и перезапустите редактор."
        )
    tx = unreal.Transform(
        location=unreal.Vector(*loc_xyz),
        rotation=unreal.Rotator(*rot_pyr),
        scale=unreal.Vector(1.0, 1.0, 1.0),
    )
    opts = unreal.GeometryScriptPrimitiveOptions()
    s = shape.lower().strip()
    if s == "box":
        prims.append_box(
            dyn_mesh,
            opts,
            tx,
            float(dims.get("x", dims.get("width", 100.0))),
            float(dims.get("y", dims.get("depth", 100.0))),
            float(dims.get("z", dims.get("height", 100.0))),
            int(dims.get("steps_x", 0)),
            int(dims.get("steps_y", 0)),
            int(dims.get("steps_z", 0)),
        )
    elif s == "sphere":
        prims.append_sphere_lat_long(
            dyn_mesh,
            opts,
            tx,
            float(dims.get("radius", 50.0)),
            int(dims.get("steps_phi", 16)),
            int(dims.get("steps_theta", 24)),
        )
    elif s == "cylinder":
        prims.append_cylinder(
            dyn_mesh,
            opts,
            tx,
            float(dims.get("radius", 50.0)),
            float(dims.get("height", 100.0)),
            int(dims.get("radial_steps", 20)),
            int(dims.get("height_steps", 1)),
            bool(dims.get("capped", True)),
        )
    elif s == "cone":
        prims.append_cone(
            dyn_mesh,
            opts,
            tx,
            float(dims.get("base_radius", dims.get("radius", 50.0))),
            float(dims.get("top_radius", 5.0)),
            float(dims.get("height", 100.0)),
            int(dims.get("radial_steps", 20)),
            int(dims.get("height_steps", 1)),
            bool(dims.get("capped", True)),
        )
    elif s == "torus":
        prims.append_torus(
            dyn_mesh,
            opts,
            tx,
            unreal.GeometryScriptRevolveOptions(),
            float(dims.get("major_radius", 60.0)),
            float(dims.get("minor_radius", 20.0)),
            int(dims.get("major_steps", 24)),
            int(dims.get("minor_steps", 12)),
        )
    elif s == "capsule":
        prims.append_capsule(
            dyn_mesh,
            opts,
            tx,
            float(dims.get("radius", 40.0)),
            float(dims.get("line_length", 80.0)),
            int(dims.get("hemisphere_steps", 10)),
            int(dims.get("circle_steps", 20)),
        )
    else:
        raise ValueError(f"Неизвестный примитив GeometryScript: {shape}. Доступны: box, sphere, cylinder, cone, torus, capsule.")


def _tool_ue_geometry_create_mesh(_project_root: Path, args: dict) -> dict:
    unreal = _import_unreal()
    if getattr(unreal, "GeometryScript_Primitives", None) is None or getattr(unreal, "GeometryScript_AssetUtils", None) is None:
        raise RuntimeError(
            "Плагин GeometryScripting не включён в проекте UE 5.8. "
            "Вызовите project_enable_geometry_plugin и перезапустите Unreal Editor."
        )

    asset_path = validate_ue_asset_path(str(args.get("asset_path") or ""), allow_engine=False)
    if "/" not in asset_path.lstrip("/"):
        raise ValueError("Укажите полный путь вида /Game/Папка/ИмяМеша.")
    package_path, asset_name = asset_path.rsplit("/", 1)
    if not asset_name:
        raise ValueError("Имя StaticMesh ассета не может быть пустым.")

    operations = args.get("operations") or []
    if not isinstance(operations, list) or not operations:
        raise ValueError("Передайте список operations минимум с одним примитивом.")

    target_mesh = unreal.DynamicMesh()
    booleans = getattr(unreal, "GeometryScript_MeshBooleans", None)

    for idx, step in enumerate(operations):
        if not isinstance(step, dict):
            continue
        op_kind = str(step.get("op") or "append").strip().lower()
        shape = str(step.get("shape") or "box").strip().lower()
        dims = step.get("dimensions") if isinstance(step.get("dimensions"), dict) else {}
        loc_xyz = _num3(step.get("location") or (0.0, 0.0, 0.0))
        rot_pyr = _num3(step.get("rotation") or (0.0, 0.0, 0.0))

        if idx == 0 or op_kind == "append":
            _build_primitive_into_mesh(unreal, target_mesh, shape, dims, loc_xyz, rot_pyr)
        else:
            if booleans is None:
                raise RuntimeError("GeometryScript_MeshBooleans недоступен для булевых операций.")
            tool_mesh = unreal.DynamicMesh()
            _build_primitive_into_mesh(unreal, tool_mesh, shape, dims, loc_xyz, rot_pyr)
            bool_opts = unreal.GeometryScriptMeshBooleanOptions()
            bool_op = {
                "union": unreal.GeometryScriptBooleanOperation.UNION,
                "subtract": unreal.GeometryScriptBooleanOperation.SUBTRACT,
                "intersect": unreal.GeometryScriptBooleanOperation.INTERSECTION,
            }.get(op_kind)
            if bool_op is None:
                raise ValueError(f"Неизвестная булева операция: {op_kind} (append/union/subtract/intersect).")
            booleans.apply_mesh_boolean(
                target_mesh,
                unreal.Transform(),
                tool_mesh,
                unreal.Transform(),
                bool_op,
                bool_opts,
            )

    with contextlib.suppress(Exception):
        unreal.EditorAssetLibrary.make_directory(package_path)

    dbg = unreal.GeometryScriptDebug()
    existing = unreal.load_asset(asset_path) if unreal.EditorAssetLibrary.does_asset_exist(asset_path) else None
    if existing is not None:
        if not bool(args.get("overwrite", True)):
            raise FileExistsError(f"Ассет уже существует (overwrite=false): {asset_path}")
        if not isinstance(existing, unreal.StaticMesh):
            raise TypeError(f"Существующий ассет не является StaticMesh: {asset_path}")
        static_mesh = existing
        copy_opts = unreal.GeometryScriptCopyMeshToAssetOptions()
        with contextlib.suppress(Exception):
            copy_opts.enable_recompute_normals = True
            copy_opts.enable_recompute_tangents = True
        write_lod = unreal.GeometryScriptMeshWriteLOD()
        _res_mesh, outcome = unreal.GeometryScript_AssetUtils.copy_mesh_to_static_mesh(
            target_mesh,
            static_mesh,
            copy_opts,
            write_lod,
            dbg,
        )
        if outcome != unreal.GeometryScriptOutcomePins.SUCCESS:
            raise RuntimeError(f"Ошибка запекания DynamicMesh в {asset_path}.")
    else:
        new_asset_utils = getattr(unreal, "GeometryScript_NewAssetUtils", None)
        if new_asset_utils is not None and hasattr(new_asset_utils, "create_new_static_mesh_asset_from_mesh"):
            create_opts = unreal.GeometryScriptCreateNewStaticMeshAssetOptions()
            with contextlib.suppress(Exception):
                create_opts.set_editor_property("enable_recompute_normals", True)
                create_opts.set_editor_property("enable_recompute_tangents", True)
                create_opts.set_editor_property("enable_collision", True)
            static_mesh, outcome = new_asset_utils.create_new_static_mesh_asset_from_mesh(
                target_mesh,
                asset_path,
                create_opts,
                dbg,
            )
            if outcome != unreal.GeometryScriptOutcomePins.SUCCESS or static_mesh is None:
                raise RuntimeError(f"Ошибка создания StaticMesh через GeometryScript_NewAssetUtils: {asset_path}.")
        else:
            asset_tools = unreal.AssetToolsHelpers.get_asset_tools()
            factory_cls = getattr(unreal, "StaticMeshFactory", None)
            factory = factory_cls() if factory_cls is not None else None
            static_mesh = asset_tools.create_asset(asset_name, package_path, unreal.StaticMesh, factory)
            if static_mesh is None:
                raise RuntimeError(f"Не удалось создать StaticMesh ассет {asset_path}.")
            copy_opts = unreal.GeometryScriptCopyMeshToAssetOptions()
            with contextlib.suppress(Exception):
                copy_opts.enable_recompute_normals = True
                copy_opts.enable_recompute_tangents = True
            write_lod = unreal.GeometryScriptMeshWriteLOD()
            _res_mesh, outcome = unreal.GeometryScript_AssetUtils.copy_mesh_to_static_mesh(
                target_mesh,
                static_mesh,
                copy_opts,
                write_lod,
                dbg,
            )
            if outcome != unreal.GeometryScriptOutcomePins.SUCCESS:
                raise RuntimeError(f"Ошибка запекания DynamicMesh в {asset_path}.")

    if not unreal.EditorAssetLibrary.save_asset(asset_path):
        with contextlib.suppress(Exception):
            unreal.EditorAssetLibrary.save_loaded_asset(static_mesh)

    spawned_actor = None
    if bool(args.get("spawn_in_level", False)):
        sx, sy, sz = _num3(args.get("spawn_location") or (0.0, 0.0, 0.0))
        rx, ry, rz = _num3(args.get("spawn_rotation") or (0.0, 0.0, 0.0))
        act = _spawn_from_object(unreal, static_mesh, unreal.Vector(sx, sy, sz), unreal.Rotator(rx, ry, rz))
        if act is not None:
            if args.get("label"):
                act.set_actor_label(str(args["label"]))
            spawned_actor = _actor_to_dict(act)

    return {
        "asset_path": asset_path,
        "operations_applied": len(operations),
        "saved": True,
        "spawned_actor": spawned_actor,
    }


def _tool_ue_pcg_run(_project_root: Path, args: dict) -> dict:
    unreal = _import_unreal()
    pcg_cls = getattr(unreal, "PCGComponent", None)
    if pcg_cls is None:
        raise RuntimeError("Плагин PCG не активен в текущем проекте UE 5.8.")

    action = str(args.get("action") or "generate").strip().lower()
    actor_label = str(args.get("actor_label") or "").strip()
    actor_name = str(args.get("actor_name") or "").strip()

    target = None
    for act in _get_all_actors(unreal):
        if (actor_label and str(act.get_actor_label()) == actor_label) or (actor_name and str(act.get_name()) == actor_name):
            target = act
            break

    if target is None and bool(args.get("spawn_if_missing", False)):
        vol_cls = getattr(unreal, "PCGVolume", None)
        if vol_cls is None:
            raise RuntimeError("Класс PCGVolume недоступен в UE 5.8.")
        lx, ly, lz = _num3(args.get("location") or (0.0, 0.0, 0.0))
        target = _spawn_from_class(unreal, vol_cls, unreal.Vector(lx, ly, lz), unreal.Rotator(0, 0, 0))
        if target is not None and actor_label:
            target.set_actor_label(actor_label)
        if target is not None and args.get("scale") is not None:
            sx, sy, sz = _num3(args.get("scale"))
            target.set_actor_scale3d(unreal.Vector(sx, sy, sz))

    if target is None:
        raise LookupError("Актор с PCGComponent не найден (и spawn_if_missing=false).")

    pcg_comp = target.get_component_by_class(pcg_cls)
    if pcg_comp is None:
        raise RuntimeError(f"У актора {target.get_actor_label()} нет PCGComponent.")

    graph_path_raw = str(args.get("graph_path") or "").strip()
    if graph_path_raw:
        graph_path = validate_ue_asset_path(graph_path_raw, allow_engine=True)
        graph_obj = unreal.load_asset(graph_path)
        if graph_obj is None:
            raise FileNotFoundError(f"PCGGraph не найден: {graph_path}")
        pcg_comp.set_graph(graph_obj)

    remove_components = bool(args.get("remove_components", False))
    if action == "cleanup":
        pcg_comp.cleanup(remove_components)
    elif action == "generate_local":
        if bool(args.get("cleanup_first", False)):
            pcg_comp.cleanup_local(True)
        pcg_comp.generate_local(True)
    elif action == "generate":
        if bool(args.get("cleanup_first", False)):
            pcg_comp.cleanup(remove_components)
        pcg_comp.generate(True)
    elif action != "inspect":
        raise ValueError(f"Неизвестное PCG действие: {action} (inspect/generate/cleanup/generate_local).")

    cur_graph = None
    with contextlib.suppress(Exception):
        g_inst = pcg_comp.get_graph()
        cur_graph = g_inst.get_path_name() if g_inst else None

    return {
        "actor": _actor_to_dict(target),
        "action": action,
        "graph": cur_graph,
    }


def _tool_ue_anim_inspect_sequence(_project_root: Path, args: dict) -> dict:
    unreal = _import_unreal()
    asset_path = validate_ue_asset_path(str(args.get("asset_path") or ""), allow_engine=True)
    anim = unreal.load_asset(asset_path)
    if anim is None:
        raise FileNotFoundError(f"AnimSequence не найден: {asset_path}")
    if not isinstance(anim, unreal.AnimSequence):
        raise TypeError(f"Ассет {asset_path} не является AnimSequence ({anim.get_class().get_name()}).")

    max_tracks = max(5, min(int(args.get("max_tracks") or 60), 250))
    info: dict = {
        "asset_path": asset_path,
        "name": str(anim.get_name()),
    }
    info.update(_extract_anim_sequence_info(unreal, anim, max_tracks=max_tracks, include_lists=True))
    return info


def _tool_ue_sequencer_manage(_project_root: Path, args: dict) -> dict:
    unreal = _import_unreal()
    ls_bp = getattr(unreal, "LevelSequenceEditorBlueprintLibrary", None)
    if ls_bp is None:
        raise RuntimeError("LevelSequenceEditorBlueprintLibrary недоступен в текущем проекте UE 5.8.")

    action = str(args.get("action") or "inspect_current").strip().lower()
    if action == "create_and_open":
        asset_path = validate_ue_asset_path(str(args.get("asset_path") or ""), allow_engine=False)
        if "/" not in asset_path.lstrip("/"):
            raise ValueError("Укажите путь вида /Game/Cinematics/Seq_Name.")
        pkg_path, seq_name = asset_path.rsplit("/", 1)
        asset_tools = unreal.AssetToolsHelpers.get_asset_tools()
        factory = unreal.LevelSequenceFactoryNew()
        seq = asset_tools.create_asset(seq_name, pkg_path, unreal.LevelSequence, factory)
        if seq is None:
            raise RuntimeError(f"Не удалось создать LevelSequence: {asset_path}")
        ls_bp.open_level_sequence(seq)
        unreal.EditorAssetLibrary.save_asset(asset_path)
    elif action == "open":
        asset_path = validate_ue_asset_path(str(args.get("asset_path") or ""), allow_engine=True)
        seq = unreal.load_asset(asset_path)
        if seq is None:
            raise FileNotFoundError(f"LevelSequence не найден: {asset_path}")
        ls_bp.open_level_sequence(seq)

    seq = ls_bp.get_current_level_sequence()
    if seq is None:
        return {"open": False, "note": "Сейчас в Sequencer не открыт ни один LevelSequence."}

    if action == "add_actors":
        actors = _match_actors(unreal, args)
        if not actors:
            raise LookupError("Не найдены акторы для добавления в Sequencer.")
        subsys = unreal.get_editor_subsystem(unreal.LevelSequenceEditorSubsystem)
        subsys.add_actors(actors)
        ls_bp.refresh_current_level_sequence()
    elif action == "set_playback_range":
        if args.get("start_frame") is not None:
            seq.set_playback_start(int(args["start_frame"]))
        if args.get("end_frame") is not None:
            seq.set_playback_end(int(args["end_frame"]))
        if args.get("fps") is not None and int(args["fps"]) > 0:
            seq.set_display_rate(unreal.FrameRate(int(args["fps"]), 1))
        ls_bp.refresh_current_level_sequence()
    elif action not in ("inspect_current", "create_and_open", "open"):
        raise ValueError(f"Неизвестное действие Sequencer: {action}")

    bindings = []
    with contextlib.suppress(Exception):
        for b in seq.get_bindings():
            bindings.append({"name": str(b.get_display_name()), "id": _guid_to_str(unreal, b.get_id())})
    return {
        "open": True,
        "sequence": seq.get_path_name(),
        "playback_start": int(seq.get_playback_start()),
        "playback_end": int(seq.get_playback_end()),
        "bindings_count": len(bindings),
        "bindings": bindings[:60],
    }


_TOOL_HANDLERS = {
    "ue_get_level_actors": _tool_ue_get_level_actors,
    "ue_get_selected_actors": _tool_ue_get_selected_actors,
    "ue_find_assets": _tool_ue_find_assets,
    "ue_get_asset_details": _tool_ue_get_asset_details,
    "ue_capture_viewport": _tool_ue_capture_viewport,
    "ue_get_output_log": _tool_ue_get_output_log,
    "ue_spawn_actor": _tool_ue_spawn_actor,
    "ue_modify_actors": _tool_ue_modify_actors,
    "ue_delete_actors": _tool_ue_delete_actors,
    "ue_spline_create_or_update": _tool_ue_spline_create_or_update,
    "ue_geometry_create_mesh": _tool_ue_geometry_create_mesh,
    "ue_pcg_run": _tool_ue_pcg_run,
    "ue_anim_inspect_sequence": _tool_ue_anim_inspect_sequence,
    "ue_sequencer_manage": _tool_ue_sequencer_manage,
}

READ_ONLY_TOOLS = {
    "ue_get_level_actors",
    "ue_get_selected_actors",
    "ue_find_assets",
    "ue_get_asset_details",
    "ue_capture_viewport",
    "ue_get_output_log",
    "ue_anim_inspect_sequence",
}

BRIDGE_TOOL_SCHEMAS = [
    {
        "name": "ue_get_level_actors",
        "category": "inspection",
        "read_only": True,
        "description": "Получить список акторов на текущем открытом уровне UE 5.8 (имя, метка, класс, координаты, поворот, масштаб).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "class_contains": {"type": "STRING", "description": "Фильтр по части имени класса актора (например, StaticMeshActor или PointLight)."},
                "label_contains": {"type": "STRING", "description": "Фильтр по части метки актора в World Outliner."},
                "limit": {"type": "INTEGER", "description": "Максимум возвращаемых акторов (по умолчанию 80, до 250)."},
            },
        },
    },
    {
        "name": "ue_get_selected_actors",
        "category": "inspection",
        "read_only": True,
        "description": "Получить акторы, выделенные пользователем прямо сейчас во вьюпорте UE 5.8.",
        "parameters": {"type": "OBJECT", "properties": {}},
    },
    {
        "name": "ue_find_assets",
        "category": "inspection",
        "read_only": True,
        "description": "Поиск ассетов в Content Browser проекта (/Game/...) по пути, классу и части имени.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "package_path": {"type": "STRING", "description": "Папка поиска в UE, например /Game или /Game/Props."},
                "class_name": {"type": "STRING", "description": "Имя класса ассета: StaticMesh, Material, Blueprint, PCGGraph, AnimSequence, LevelSequence."},
                "name_contains": {"type": "STRING", "description": "Подстрока в имени или пути ассета."},
                "recursive": {"type": "BOOLEAN", "description": "Искать рекурсивно в подпапках (по умолчанию true)."},
                "limit": {"type": "INTEGER", "description": "Лимит результатов (до 200)."},
            },
        },
    },
    {
        "name": "ue_get_asset_details",
        "category": "inspection",
        "read_only": True,
        "description": "Получить подробные параметры ассета UE (/Game/...): габариты StaticMesh, материалы, длительность AnimSequence или родительский класс Blueprint.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "asset_path": {"type": "STRING", "description": "Полный путь ассета в Content Browser, например /Game/Meshes/SM_Wall."},
            },
            "required": ["asset_path"],
        },
    },
    {
        "name": "ue_capture_viewport",
        "category": "vision",
        "read_only": True,
        "description": "Сделать скриншот активного вьюпорта UE 5.8 (при желании переставив камеру вьюпорта) и вернуть изображение для визуальной проверки результата.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "width": {"type": "INTEGER", "description": "Ширина скриншота в пикселях (480..1600, по умолчанию 1024)."},
                "height": {"type": "INTEGER", "description": "Высота скриншота в пикселях (270..900, по умолчанию 576)."},
                "camera_location": {"type": "ARRAY", "items": {"type": "NUMBER"}, "description": "Опционально [x, y, z] — позиция камеры вьюпорта перед снимком."},
                "camera_rotation": {"type": "ARRAY", "items": {"type": "NUMBER"}, "description": "Опционально [pitch, yaw, roll] — поворот камеры вьюпорта."},
                "timeout_sec": {"type": "NUMBER", "description": "Опционально — сколько секунд ждать записи скриншота на диск (по умолчанию 30, до 120)."},
            },
        },
    },
    {
        "name": "ue_get_output_log",
        "category": "inspection",
        "read_only": True,
        "description": "Прочитать последние строки или ошибки из свежего лога редактора UE (Saved/Logs).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "errors_only": {"type": "BOOLEAN", "description": "Показывать только строки с Error/Warning/Traceback."},
                "query": {"type": "STRING", "description": "Фильтр по тексту строки (без учёта регистра)."},
                "max_lines": {"type": "INTEGER", "description": "Сколько строк вернуть (по умолчанию 80)."},
            },
        },
    },
    {
        "name": "ue_spawn_actor",
        "category": "scene",
        "read_only": False,
        "description": "Создать актор на текущем уровне UE 5.8 из ассета Content Browser (/Game/...) или по классу (PointLight, CameraActor, StaticMeshActor, PCGVolume и т.д.) с отменой по Ctrl+Z.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "asset_path": {"type": "STRING", "description": "Путь к StaticMesh или Blueprint (/Game/...). Либо укажите actor_class."},
                "actor_class": {"type": "STRING", "description": "Класс: StaticMeshActor, PointLight, SpotLight, DirectionalLight, RectLight, CameraActor, PlayerStart, TriggerBox, PCGVolume, Actor."},
                "location": {"type": "ARRAY", "items": {"type": "NUMBER"}, "description": "Координаты [x, y, z] в см."},
                "rotation": {"type": "ARRAY", "items": {"type": "NUMBER"}, "description": "Поворот [pitch, yaw, roll] в градусах."},
                "scale": {"type": "ARRAY", "items": {"type": "NUMBER"}, "description": "Масштаб [x, y, z]."},
                "label": {"type": "STRING", "description": "Имя (метка) актора в World Outliner."},
                "folder_path": {"type": "STRING", "description": "Папка в World Outliner, например Props/Town."},
            },
        },
    },
    {
        "name": "ue_modify_actors",
        "category": "scene",
        "read_only": False,
        "description": "Изменить позицию, сдвиг, поворот, масштаб, видимость, метку или материал существующих акторов уровня (Ctrl+Z).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "labels": {"type": "ARRAY", "items": {"type": "STRING"}, "description": "Список меток акторов в World Outliner."},
                "actor_names": {"type": "ARRAY", "items": {"type": "STRING"}, "description": "Список внутренних имён акторов."},
                "use_selected": {"type": "BOOLEAN", "description": "Применить к текущему выделению во вьюпорте."},
                "location": {"type": "ARRAY", "items": {"type": "NUMBER"}, "description": "Абсолютные координаты [x, y, z]."},
                "relative_offset": {"type": "ARRAY", "items": {"type": "NUMBER"}, "description": "Относительное смещение [dx, dy, dz]."},
                "rotation": {"type": "ARRAY", "items": {"type": "NUMBER"}, "description": "Поворот [pitch, yaw, roll]."},
                "scale": {"type": "ARRAY", "items": {"type": "NUMBER"}, "description": "Масштаб [x, y, z]."},
                "new_label": {"type": "STRING", "description": "Новая метка (если обновляется один актор)."},
                "hidden": {"type": "BOOLEAN", "description": "Скрыть/показать актор в редакторе."},
                "material_path": {"type": "STRING", "description": "Путь материала (/Game/...) для слота 0 StaticMeshComponent."},
            },
        },
    },
    {
        "name": "ue_delete_actors",
        "category": "scene",
        "read_only": False,
        "description": "Удалить указанные акторы с текущего уровня (не удаляет файлы с диска; отменяется по Ctrl+Z).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "labels": {"type": "ARRAY", "items": {"type": "STRING"}, "description": "Список меток акторов для удаления."},
                "actor_names": {"type": "ARRAY", "items": {"type": "STRING"}, "description": "Список внутренних имён акторов для удаления."},
                "use_selected": {"type": "BOOLEAN", "description": "Удалить текущее выделение во вьюпорте."},
            },
        },
    },
    {
        "name": "ue_spline_create_or_update",
        "category": "spline",
        "read_only": False,
        "description": "Создать или обновить сплайн (SplineComponent) по точкам мира, опционально натянув StaticMesh вдоль сегментов (SplineMeshComponent) или расставив акторы вдоль трассы.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "label": {"type": "STRING", "description": "Метка актора со сплайном (если уже есть — обновится)."},
                "points": {
                    "type": "ARRAY",
                    "items": {"type": "ARRAY", "items": {"type": "NUMBER"}},
                    "description": "Массив мировых координат [[x,y,z], [x,y,z], ...], минимум 2 точки.",
                },
                "closed_loop": {"type": "BOOLEAN", "description": "Замкнуть сплайн в кольцо."},
                "point_type": {"type": "STRING", "description": "Тип точек: curve, linear или constant."},
                "mesh_path": {"type": "STRING", "description": "Опционально StaticMesh (/Game/...) для натяжки вдоль сегментов."},
                "spawn_actor_path": {"type": "STRING", "description": "Опционально ассет (/Game/...) для расстановки объектов с шагом spacing."},
                "spacing": {"type": "NUMBER", "description": "Шаг расстановки spawn_actor_path вдоль сплайна в см (например, 300)."},
            },
            "required": ["label", "points"],
        },
    },
    {
        "name": "ue_geometry_create_mesh",
        "category": "geometry",
        "read_only": False,
        "description": "Создать 3D-модель через GeometryScript (примитивы box, sphere, cylinder, cone, torus, capsule + булевы операции append/union/subtract/intersect), запечь в StaticMesh (/Game/...) и при желании сразу поставить на сцену.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "asset_path": {"type": "STRING", "description": "Целевой путь StaticMesh в /Game/..., например /Game/Generated/SM_BridgeArch."},
                "operations": {
                    "type": "ARRAY",
                    "description": "Последовательность примитивов и булевых операций.",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "op": {"type": "STRING", "description": "append, union, subtract или intersect."},
                            "shape": {"type": "STRING", "description": "box, sphere, cylinder, cone, torus или capsule."},
                            "dimensions": {"type": "OBJECT", "description": "Размеры примитива: для box x/y/z; для sphere radius; для cylinder radius/height; для cone base_radius/top_radius/height; для torus major_radius/minor_radius; для capsule radius/line_length."},
                            "location": {"type": "ARRAY", "items": {"type": "NUMBER"}, "description": "Локальное смещение [x, y, z] в см."},
                            "rotation": {"type": "ARRAY", "items": {"type": "NUMBER"}, "description": "Локальный поворот [pitch, yaw, roll]."},
                        },
                        "required": ["shape"],
                    },
                },
                "overwrite": {"type": "BOOLEAN", "description": "Перезаписать существующий StaticMesh, если он уже есть (по умолчанию true)."},
                "spawn_in_level": {"type": "BOOLEAN", "description": "Сразу заспавнить готовый меш на открытый уровень."},
                "spawn_location": {"type": "ARRAY", "items": {"type": "NUMBER"}, "description": "Координаты спавна [x, y, z]."},
                "spawn_rotation": {"type": "ARRAY", "items": {"type": "NUMBER"}, "description": "Поворот спавна [pitch, yaw, roll]."},
                "label": {"type": "STRING", "description": "Метка актора при спавне."},
            },
            "required": ["asset_path", "operations"],
        },
    },
    {
        "name": "ue_pcg_run",
        "category": "pcg",
        "read_only": False,
        "description": "Найти или создать PCGVolume/актор с PCGComponent, назначить PCGGraph и выполнить генерацию или очистку (generate / cleanup / generate_local / inspect).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "actor_label": {"type": "STRING", "description": "Метка актора с PCGComponent."},
                "actor_name": {"type": "STRING", "description": "Внутреннее имя актора с PCGComponent."},
                "action": {"type": "STRING", "description": "inspect, generate, cleanup или generate_local."},
                "graph_path": {"type": "STRING", "description": "Опциональный путь к ассету PCGGraph (/Game/...)."},
                "cleanup_first": {"type": "BOOLEAN", "description": "Очистить старую генерацию перед новой."},
                "remove_components": {"type": "BOOLEAN", "description": "Удалять ли сгенерированные компоненты при cleanup (по умолчанию false)."},
                "spawn_if_missing": {"type": "BOOLEAN", "description": "Создать новый PCGVolume, если актор с таким label не найден."},
                "location": {"type": "ARRAY", "items": {"type": "NUMBER"}, "description": "Координаты нового PCGVolume [x, y, z]."},
                "scale": {"type": "ARRAY", "items": {"type": "NUMBER"}, "description": "Масштаб нового PCGVolume [x, y, z]."},
            },
            "required": ["action"],
        },
    },
    {
        "name": "ue_anim_inspect_sequence",
        "category": "animation",
        "read_only": True,
        "description": "Инспектировать AnimSequence (/Game/...): длительность, FPS, число кадров, скелет, список костных треков и AnimNotify.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "asset_path": {"type": "STRING", "description": "Путь к AnimSequence в /Game/..."},
                "max_tracks": {"type": "INTEGER", "description": "Максимум имён костных треков (по умолчанию 60)."},
            },
            "required": ["asset_path"],
        },
    },
    {
        "name": "ue_sequencer_manage",
        "category": "animation",
        "read_only": False,
        "description": "Управление LevelSequence в Sequencer: проверка текущей секвенции, создание/открытие, добавление акторов в bindings и настройка диапазона кадров.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "description": "inspect_current, create_and_open, open, add_actors или set_playback_range."},
                "asset_path": {"type": "STRING", "description": "Путь LevelSequence (/Game/...) для create_and_open или open."},
                "labels": {"type": "ARRAY", "items": {"type": "STRING"}, "description": "Метки акторов для add_actors."},
                "actor_names": {"type": "ARRAY", "items": {"type": "STRING"}, "description": "Имена акторов для add_actors."},
                "use_selected": {"type": "BOOLEAN", "description": "Добавить выделенных акторов при add_actors."},
                "start_frame": {"type": "INTEGER", "description": "Начальный кадр диапазона воспроизведения."},
                "end_frame": {"type": "INTEGER", "description": "Конечный кадр диапазона воспроизведения."},
                "fps": {"type": "INTEGER", "description": "Частота кадров Display Rate (например, 30 или 60)."},
            },
            "required": ["action"],
        },
    },
]


def _wait_and_collect_screenshot(project_root: Path, cap: dict, timeout_sec: float = 30.0) -> dict:
    target_path = Path(str(cap.get("target_path") or ""))
    shot_name = str(cap.get("shot_name") or "")
    started_at = float(cap.get("started_at") or time.time())
    wait_timeout = max(5.0, min(float(cap.get("timeout_sec") or timeout_sec), 120.0))
    saved_shots = project_root / "Saved" / "Screenshots"

    deadline = time.time() + wait_timeout
    found_path: Path | None = None
    last_size = -1
    stable_hits = 0
    cand: Path | None = None
    poll_iter = 0

    while time.time() < deadline:
        poll_iter += 1
        if cand is not None and not cand.is_file():
            cand = None
        if cand is None:
            if target_path.is_file():
                cand = target_path
            elif saved_shots.is_dir() and (poll_iter == 1 or poll_iter % 4 == 0):
                direct_shot = saved_shots / shot_name if shot_name else None
                if direct_shot is not None and direct_shot.is_file():
                    cand = direct_shot
                elif shot_name:
                    matches = list(saved_shots.rglob(shot_name))
                    if matches:
                        cand = matches[0]
                if cand is None:
                    pngs = [
                        p for p in saved_shots.rglob("*.png")
                        if p.is_file() and p.stat().st_mtime >= started_at - 1.5
                    ]
                    if pngs:
                        pngs.sort(key=lambda p: p.stat().st_mtime_ns, reverse=True)
                        cand = pngs[0]
        if cand is not None and cand.is_file():
            sz = cand.stat().st_size
            if sz > 0 and sz == last_size:
                stable_hits += 1
                if stable_hits >= 2:
                    found_path = cand
                    break
            else:
                last_size = sz
                stable_hits = 0
        time.sleep(0.12)

    if found_path is None:
        raise TimeoutError(
            f"Скриншот вьюпорта UE 5.8 не успел записаться на диск за {wait_timeout:.0f} сек (проверьте, открыт ли активный 3D-вьюпорт)."
        )

    raw = found_path.read_bytes()
    with contextlib.suppress(OSError):
        # Временный файл скриншота уже прочитан; ошибка удаления некритична.
        found_path.unlink(missing_ok=True)
    if len(raw) > MAX_SCREENSHOT_BYTES:
        raise ValueError(f"Скриншот слишком большой ({len(raw)} байт); уменьшите width/height.")

    return {
        "mimeType": "image/png",
        "data": base64.b64encode(raw).decode("ascii"),
        "bytes": len(raw),
        "width": cap.get("width"),
        "height": cap.get("height"),
    }


def _exec_task_in_editor_thread(project_root: Path, task: dict) -> dict:
    started = time.time()
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    title = str(task.get("title") or "UE AI Agent Task")
    kind = task.get("kind")
    payload_data: dict | None = None
    use_transaction = True

    def run_inner():
        nonlocal payload_data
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
        elif kind == "call-tool":
            tool_name = str(task.get("name") or "").strip()
            handler = _TOOL_HANDLERS.get(tool_name)
            if handler is None:
                raise ValueError(f"Неизвестный инструмент моста: {tool_name}")
            tool_args = task.get("arguments")
            if tool_args is None:
                tool_args = {}
            if not isinstance(tool_args, dict):
                raise ValueError("Поле arguments должно быть JSON-объектом.")
            payload_data = handler(project_root, tool_args)
        else:
            raise ValueError(f"Неизвестный тип задачи моста: {kind}")

    if kind == "call-tool" and str(task.get("name") or "") in READ_ONLY_TOOLS:
        use_transaction = False

    try:
        tx_cls = None
        if use_transaction:
            try:
                import unreal
                tx_cls = getattr(unreal, "ScopedEditorTransaction", None)
            except Exception as exc:
                _log_once(
                    "scoped_tx_unavailable",
                    "warning",
                    f"ScopedEditorTransaction недоступна ({type(exc).__name__})",
                )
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
            "data": payload_data,
            "error": None,
        }
    except Exception as exc:
        task["_error_type"] = type(exc).__name__
        return {
            "ok": False,
            "duration_ms": int((time.time() - started) * 1000),
            "stdout": out_buf.getvalue()[-24000:],
            "stderr": err_buf.getvalue()[-12000:],
            "data": None,
            "error": traceback.format_exc()[-12000:],
        }


def on_slate_post_tick(_delta_time: float = 0.0) -> None:
    if _TICK_STATE.get("stopped") or _TICK_STATE.get("in_step"):
        return
    if _TASK_QUEUE.empty():
        return

    _TICK_STATE["in_step"] = True
    batch_started = time.monotonic()
    processed = 0
    try:
        proj_root = _SERVER_STATE.get("project_root") or _detect_project_root()
        while processed < TICK_BATCH_MAX_TASKS:
            if _TICK_STATE.get("stopped"):
                break
            try:
                task = _TASK_QUEUE.get_nowait()
            except queue.Empty:
                break
            try:
                task["result"] = _exec_task_in_editor_thread(proj_root, task)
            except Exception as exc:
                task["_error_type"] = type(exc).__name__
                _log(
                    "warning",
                    f"req={task.get('request_id') or '-'} сбой задачи в тик-обработчике ({type(exc).__name__})",
                )
                task["result"] = {
                    "ok": False,
                    "duration_ms": 0,
                    "stdout": "",
                    "stderr": "",
                    "data": None,
                    "error": traceback.format_exc()[-12000:],
                }
            finally:
                done_ev = task.get("done_event")
                if done_ev is not None:
                    done_ev.set()
            processed += 1
            kind = task.get("kind")
            t_name = str(task.get("name") or "")
            if kind in ("run-script", "execute-python") or t_name in _HEAVY_BATCH_BREAK_TOOLS:
                break
            if (time.monotonic() - batch_started) >= TICK_BATCH_BUDGET_SEC:
                break
    except Exception as exc:
        _log("error", f"сбой цикла on_slate_post_tick ({type(exc).__name__})")
    finally:
        _TICK_STATE["in_step"] = False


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

        def _get_request_id(self) -> str:
            raw = str(self.headers.get("X-Request-Id") or "").strip()
            if not raw:
                return "-"
            cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw)[:48]
            return cleaned or "-"

        def _check_auth(self, req_id: str = "-") -> bool:
            expected = load_bridge_token(project_root)
            if not expected:
                _log_once("auth_no_token", "warning", f"req={req_id} auth_rejected: UE_BRIDGE_TOKEN не настроен")
                self._send_json(503, {"ok": False, "error": "UE_BRIDGE_TOKEN не настроен."})
                return False
            auth_hdr = self.headers.get("Authorization", "")
            prefix = "Bearer "
            if not auth_hdr.startswith(prefix):
                _log_once("auth_missing_bearer", "warning", f"req={req_id} auth_rejected: отсутствует Bearer-токен")
                self._send_json(401, {"ok": False, "error": "Требуется заголовок Authorization: Bearer <token>."})
                return False
            token = auth_hdr[len(prefix):].strip()
            if not hmac.compare_digest(token, expected):
                _log_once("auth_invalid_token", "warning", f"req={req_id} auth_rejected: неверный токен")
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
            req_id = self._get_request_id()
            if not self._check_auth(req_id):
                return
            if self.path == "/health":
                _log_once("bridge_health_ok", "info", f"req={req_id} GET /health ok")
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "protocol": BRIDGE_PROTOCOL_VERSION,
                        "revision": BRIDGE_REVISION,
                        "pid": os.getpid(),
                        "project_root": str(project_root),
                        "busy": bool(_TICK_STATE.get("in_step")),
                        "ue_execute_python": is_execute_python_enabled(project_root),
                        "tools_count": len(BRIDGE_TOOL_SCHEMAS),
                    },
                )
                return
            if self.path == "/tools":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "protocol": BRIDGE_PROTOCOL_VERSION,
                        "revision": BRIDGE_REVISION,
                        "tools": BRIDGE_TOOL_SCHEMAS,
                    },
                )
                return
            self._send_json(404, {"ok": False, "error": "Маршрут не найден."})

        def do_POST(self) -> None:
            req_started = time.perf_counter()
            req_id = self._get_request_id()
            if not self._check_auth(req_id):
                return
            try:
                body = self._read_json_body()
            except Exception as exc:
                _log_once(
                    f"bad_json_body:{type(exc).__name__}",
                    "warning",
                    f"req={req_id} path={self.path} bad_body ({type(exc).__name__})",
                )
                self._send_json(400, {"ok": False, "error": str(exc)})
                return

            timeout = float(body.get("timeout") or DEFAULT_TASK_TIMEOUT)
            timeout = max(5.0, min(timeout, 900.0))
            action_label = self.path.lstrip("/") or "unknown"

            if self.path == "/run-script":
                raw_script = str(body.get("script_path") or "").strip()
                action_label = f"run-script:{Path(raw_script).name or 'unknown'}"
                try:
                    validate_bridge_script_path(project_root, raw_script)
                except Exception as exc:
                    _log("warning", f"req={req_id} tool={action_label} ok=False error={type(exc).__name__}")
                    self._send_json(400, {"ok": False, "error": str(exc)})
                    return
                task = {
                    "kind": "run-script",
                    "script_path": raw_script,
                    "title": f"UE AI Agent: {raw_script}",
                    "request_id": req_id,
                    "done_event": threading.Event(),
                    "result": None,
                }
            elif self.path == "/execute-python":
                action_label = "ue_execute_python"
                if not is_execute_python_enabled(project_root):
                    _log_once("exec_python_disabled", "warning", f"req={req_id} tool={action_label} ok=False disabled")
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
                    "request_id": req_id,
                    "done_event": threading.Event(),
                    "result": None,
                }
            elif self.path == "/call-tool":
                tool_name = str(body.get("name") or "").strip()
                action_label = tool_name or "call-tool"
                if tool_name not in _TOOL_HANDLERS:
                    _log("warning", f"req={req_id} tool={action_label} ok=False error=UnknownTool")
                    self._send_json(404, {"ok": False, "error": f"Неизвестный инструмент UE: {tool_name}"})
                    return
                args = body.get("arguments")
                if args is None:
                    args = {}
                if not isinstance(args, dict):
                    _log("warning", f"req={req_id} tool={action_label} ok=False error=InvalidArgumentsType")
                    self._send_json(400, {"ok": False, "error": "Поле arguments должно быть JSON-объектом."})
                    return
                task = {
                    "kind": "call-tool",
                    "name": tool_name,
                    "arguments": args,
                    "title": f"UE AI Agent: {tool_name}",
                    "request_id": req_id,
                    "done_event": threading.Event(),
                    "result": None,
                }
            else:
                self._send_json(404, {"ok": False, "error": "Маршрут не найден."})
                return

            _TASK_QUEUE.put(task)
            if not task["done_event"].wait(timeout=timeout):
                dur_ms = int((time.perf_counter() - req_started) * 1000)
                _log("warning", f"req={req_id} tool={action_label} ok=False duration_ms={dur_ms} error=TimeoutError")
                self._send_json(504, {"ok": False, "error": f"Таймаут ожидания тика редактора UE 5.8 ({timeout:.0f} сек)."})
                return

            result = task.get("result") or {"ok": False, "error": "Пустой результат выполнения."}
            data_obj = result.get("data")
            if result.get("ok") and isinstance(data_obj, dict) and "_screenshot_capture" in data_obj:
                cap = data_obj.pop("_screenshot_capture")
                try:
                    img = _wait_and_collect_screenshot(project_root, cap)
                    result["image"] = img
                    data_obj["captured_bytes"] = img["bytes"]
                except Exception as exc:
                    task["_error_type"] = type(exc).__name__
                    result = {
                        "ok": False,
                        "duration_ms": result.get("duration_ms", 0),
                        "stdout": result.get("stdout", ""),
                        "stderr": result.get("stderr", ""),
                        "data": None,
                        "error": str(exc),
                    }
            dur_ms = int((time.perf_counter() - req_started) * 1000)
            if result.get("ok"):
                _log("info", f"req={req_id} tool={action_label} ok=True duration_ms={dur_ms}")
            else:
                err_type = str(task.get("_error_type") or "ToolError")
                _log("warning", f"req={req_id} tool={action_label} ok=False duration_ms={dur_ms} error={err_type}")
            self._send_json(200 if result.get("ok") else 500, result)

    return BridgeHandler


def _write_bridge_state(project_root: Path, port: int) -> None:
    state_path = project_root / META_DIR / BRIDGE_STATE_FILE
    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "protocol": BRIDGE_PROTOCOL_VERSION,
        "revision": BRIDGE_REVISION,
        "host": "127.0.0.1",
        "port": port,
        "pid": os.getpid(),
        "project_root": str(project_root.resolve()),
        "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    state_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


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
                "protocol": BRIDGE_PROTOCOL_VERSION,
                "revision": BRIDGE_REVISION,
            }

        root = (project_root or _detect_project_root()).resolve()
        token = load_bridge_token(root)
        if not token:
            _log("warning", "Мост не запущен: не задан UE_BRIDGE_TOKEN.")
            return None

        _TICK_STATE["stopped"] = False
        _TICK_STATE["in_step"] = False

        if register_tick and _TICK_STATE.get("handle") is None:
            try:
                import unreal
                _TICK_STATE["handle"] = unreal.register_slate_post_tick_callback(on_slate_post_tick)
            except Exception as exc:
                _log("error", f"Не удалось зарегистрировать Slate post-tick callback ({type(exc).__name__})")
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

        _log("info", f"Мост v{BRIDGE_PROTOCOL_VERSION} запущен на 127.0.0.1:{actual_port} для {root.name}")
        return {
            "port": actual_port,
            "project_root": str(root),
            "protocol": BRIDGE_PROTOCOL_VERSION,
            "revision": BRIDGE_REVISION,
        }


def stop_bridge() -> None:
    with _INIT_LOCK:
        _TICK_STATE["stopped"] = True
        handle = _TICK_STATE.get("handle")
        if handle is not None:
            try:
                import unreal
                unreal.unregister_slate_post_tick_callback(handle)
            except Exception as exc:
                _log("warning", f"Не удалось снять Slate post-tick callback ({type(exc).__name__})")
            _TICK_STATE["handle"] = None

        server = _SERVER_STATE.get("server")
        proj_root = _SERVER_STATE.get("project_root")
        if server is not None:
            with contextlib.suppress(OSError, RuntimeError):
                # Остановка HTTP-сервера при закрытии моста; сокет мог быть уже закрыт.
                server.shutdown()
            with contextlib.suppress(OSError):
                # Закрытие сокета сервера при остановке моста безопасно.
                server.server_close()
        _SERVER_STATE["server"] = None
        _SERVER_STATE["thread"] = None
        _SERVER_STATE["port"] = None
        _SERVER_STATE["project_root"] = None

        if proj_root is not None:
            with contextlib.suppress(OSError):
                # Удаление временного bridge_state.json при остановке моста; сбой некритичен.
                (Path(proj_root) / META_DIR / BRIDGE_STATE_FILE).unlink(missing_ok=True)
