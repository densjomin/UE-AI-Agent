import initUnrealPy from '../python/init_unreal.py?raw';
import ueEditorBridgePy from '../python/ue_editor_bridge.py?raw';

export function buildInitUnrealPy(): string {
  return initUnrealPy;
}

export function buildUeEditorBridgePy(): string {
  return ueEditorBridgePy;
}
