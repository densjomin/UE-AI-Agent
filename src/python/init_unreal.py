"""Тонкий автостартёр моста UE AI Agent для Unreal Engine 5.8 (Content/Python/init_unreal.py)."""
import contextlib
import sys

try:
    import ue_editor_bridge
    ue_editor_bridge.start_bridge()
except Exception as exc:
    msg = f"[UE AI Agent] Не удалось запустить ue_editor_bridge: {exc}"
    try:
        import unreal
        unreal.log_warning(msg)
    except Exception:
        with contextlib.suppress(OSError):
            # Вывод в stderr может быть недоступен при нестандартном потоке процесса UE.
            sys.stderr.write(f"{msg}\n")
