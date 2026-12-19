"""Тонкий автостартёр моста UE AI Agent для Unreal Engine 5.8 (Content/Python/init_unreal.py)."""
try:
    import ue_editor_bridge
    ue_editor_bridge.start_bridge()
except Exception as exc:
    try:
        import unreal
        unreal.log_warning(f"[UE AI Agent] Не удалось запустить ue_editor_bridge: {exc}")
    except Exception:
        pass
