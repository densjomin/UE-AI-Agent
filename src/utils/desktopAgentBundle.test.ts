import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import JSZip from 'jszip';
import {
  APP_VERSION,
  buildAgentEnvExample,
  buildAgentLauncherCmd,
  buildAgentSettingsJson,
  buildDesktopUserGuideMd,
  buildStandaloneAgentPy,
  buildStandaloneDesktopAgentBundle,
  encodeUtf8Base64,
} from './desktopAgentBundle.ts';
import { buildInitUnrealPy, buildUeEditorBridgePy } from './ueBridgeBundle.ts';

test('encodeUtf8Base64 matches Node Buffer base64 for multi-byte UTF-8 and large payloads', () => {
  const sample = 'Привет UE 5.8! 🚀 ' + 'Тест-строка_12345\n'.repeat(4000);
  const expected = Buffer.from(sample, 'utf8').toString('base64');
  assert.equal(encodeUtf8Base64(sample), expected);
});

test('buildAgentSettingsJson returns neutral empty defaults when called without arguments', () => {
  const parsed = JSON.parse(buildAgentSettingsJson());
  assert.equal(parsed.schema, 1);
  assert.equal(parsed.version, APP_VERSION);
  assert.equal(parsed.active_project, '');
  assert.deepEqual(parsed.projects, {});
  assert.equal(parsed.engine, null);
  assert.equal(parsed.model, 'gemini-4-hydrogen');
  assert.equal(parsed.thinking_enabled, true);
  assert.equal(parsed.thinking_effort, 'MEDIUM');
  assert.equal(parsed.url_read_enabled, true);
  assert.equal(parsed.auto_run_scripts, false);
  assert.equal(parsed.ue_execute_python, false);
  assert.equal(parsed.keep_ue_open_after_script, false);
  assert.equal(parsed.mcp_policy, 'confirm_writes');
  assert.equal(parsed.mcp_max_steps, 15);
  assert.equal(parsed.mcp_channel_bridge, true);
  assert.equal(parsed.epic_mcp_enabled, true);
  assert.equal(parsed.epic_mcp_url, 'http://127.0.0.1:8000/mcp');
});

test('buildAgentSettingsJson populates project entry when initial config is supplied', () => {
  const parsed = JSON.parse(
    buildAgentSettingsJson({
      projectName: 'MyUE58Game',
      projectPath: 'D:\\Unreal Projects\\MyUE58Game',
      enginePath: 'C:\\Program Files\\Epic Games\\UE_5.8',
      model: 'gemini-4-hydrogen',
    })
  );
  assert.equal(parsed.active_project, 'MyUE58Game');
  assert.deepEqual(parsed.projects, { MyUE58Game: 'D:\\Unreal Projects\\MyUE58Game' });
  assert.equal(parsed.engine, 'C:\\Program Files\\Epic Games\\UE_5.8');
  assert.equal(parsed.mcp_policy, 'confirm_writes');
});

test('buildStandaloneDesktopAgentBundle builds UE_AI_Agent_Windows.zip with all 6 Windows files and neutral MCP settings', async () => {
  const bundle = await buildStandaloneDesktopAgentBundle();
  assert.equal(bundle.fileName, 'UE_AI_Agent_Windows.zip');
  assert.deepEqual(bundle.includedFiles, [
    'ЗАПУСТИТЬ_АГЕНТ.cmd',
    'ai_agent.py',
    'ue_editor_bridge.py',
    'settings.json',
    '.env.example',
    'ИНСТРУКЦИЯ.md',
  ]);
  assert.ok(bundle.bytes.byteLength > 25_000);

  const zip = await JSZip.loadAsync(bundle.bytes);
  for (const name of bundle.includedFiles) {
    assert.ok(zip.file(name), `Expected ${name} inside zip`);
  }

  const settingsText = await zip.file('settings.json')!.async('string');
  const settings = JSON.parse(settingsText);
  assert.equal(settings.active_project, '');
  assert.deepEqual(settings.projects, {});
  assert.equal(settings.engine, null);
  assert.equal(settings.version, APP_VERSION);
  assert.equal(settings.mcp_policy, 'confirm_writes');
  assert.equal(settings.mcp_max_steps, 15);
  assert.equal(settings.mcp_channel_bridge, true);
  assert.equal(settings.epic_mcp_enabled, true);
  assert.equal(settings.epic_mcp_url, 'http://127.0.0.1:8000/mcp');

  const agentPy = await zip.file('ai_agent.py')!.async('string');
  assert.ok(agentPy.includes(`APP_VERSION = "${APP_VERSION}"`));
  assert.ok(agentPy.includes('UE_AI_AGENT_OFFLINE_WRAPPER'));
  assert.ok(agentPy.includes('.resolve().as_posix()'));
  assert.ok(agentPy.includes('build.lock'));
  assert.ok(agentPy.includes('request_gemini_mcp_loop'));
  assert.ok(agentPy.includes('thoughtSignature'));
  assert.ok(agentPy.includes('MCP (редактор)'));
  assert.ok(agentPy.includes('Канал 1: Мост UE'));
  assert.ok(agentPy.includes('Канал 2: Epic MCP'));
  assert.ok(agentPy.includes('mcp_channel_bridge'));
  assert.ok(agentPy.includes('call_bridge_tool'));
  assert.ok(agentPy.includes('_parse_bridge_meta'));
  assert.ok(agentPy.includes('get_embedded_bridge_meta'));
  assert.ok(agentPy.includes('_read_tail_log_lines'));
  assert.ok(agentPy.includes('MAX_TOTAL_CONTEXT_CHARS'));
  assert.ok(agentPy.includes('class EpicMcpClient'));
  assert.ok(agentPy.includes('epic_mcp_list_toolsets'));
  assert.ok(agentPy.includes('epic_mcp_describe_toolset'));
  assert.ok(agentPy.includes('epic_mcp_call_tool'));
  assert.ok(agentPy.includes('epic_mcp_read_skill'));
  assert.ok(agentPy.includes('probe_epic_mcp_status'));
  assert.ok(agentPy.includes('format_dual_channel_status'));
  assert.ok(agentPy.includes('classify_epic_mcp_tool_safety'));
  assert.ok(agentPy.includes('resolve_mcp_thinking_config'));
  assert.ok(agentPy.includes('compact_mcp_turn_contents'));
  assert.ok(agentPy.includes('class _HttpKeepAlivePool'));
  assert.ok(agentPy.includes('def get_preloaded_context'));
  assert.ok(agentPy.includes('def invalidate_bridge_cache'));
  assert.ok(agentPy.includes('NAMING_DICT_REL_PATH = "Docs/Словарь_имен.md"'));
  assert.ok(agentPy.includes('def ensure_project_memory_docs('));
  assert.ok(agentPy.includes('DEFAULT_PROJECT_AGENTS_MD'));
  assert.ok(agentPy.includes('Открытые вопросы и долги'));
  assert.ok(agentPy.includes('def build_chat_system_instruction('));
  assert.ok(agentPy.includes('UE58_SHARED_WORKFLOW_RULES'));
  assert.ok(agentPy.includes('UE58_PLAN_WORKFLOW_RULES'));
  assert.ok(agentPy.includes('UE58_CODE_AND_SCRIPT_STANDARDS'));
  assert.ok(agentPy.includes('register_slate_post_tick_callback()'));
  assert.ok(!agentPy.includes('TEST_GPT'));
  assert.ok(!agentPy.includes('densj'));
});

test('UE 5.8 Python bridge v2 scripts enforce 127.0.0.1, editor tick queue, SubobjectDataSubsystem, and 14 named tools', () => {
  const bridgePy = buildUeEditorBridgePy();
  assert.ok(bridgePy.includes('BRIDGE_PROTOCOL_VERSION = 2'));
  assert.ok(bridgePy.includes('BRIDGE_REVISION = 6'));
  assert.ok(bridgePy.includes('TICK_BATCH_BUDGET_SEC = 0.045'));
  assert.ok(bridgePy.includes('TICK_BATCH_MAX_TASKS = 8'));
  assert.ok(bridgePy.includes('timeout_sec: float = 30.0'));
  assert.ok(bridgePy.includes('127.0.0.1'));
  assert.ok(bridgePy.includes('queue.SimpleQueue'));
  assert.ok(bridgePy.includes('register_slate_post_tick_callback'));
  assert.ok(bridgePy.includes('ScopedEditorTransaction'));
  assert.ok(bridgePy.includes('SubobjectDataSubsystem'));
  assert.ok(bridgePy.includes('AddNewSubobjectParams'));
  assert.ok(!bridgePy.includes('add_component_by_class'));
  assert.ok(!bridgePy.includes('__mro__[-1]'));
  assert.ok(bridgePy.includes('_read_log_tail_lines'));
  assert.ok(bridgePy.includes('_resolve_subobject_parent_handle'));
  assert.ok(bridgePy.includes('GeometryScript_NewAssetUtils'));
  assert.ok(!bridgePy.includes('unreal.StaticMeshFactory()'));
  assert.ok(bridgePy.includes('AnimationLibrary'));
  assert.ok(bridgePy.includes('get_animation_notify_events'));
  assert.ok(bridgePy.includes('pcg_comp.cleanup(remove_components)'));
  assert.ok(!bridgePy.includes('pcg_comp.cleanup()'));
  assert.ok(bridgePy.includes('_guid_to_str'));
  assert.ok(bridgePy.includes('ue_execute_python'));
  assert.ok(bridgePy.includes('"/tools"'));
  assert.ok(bridgePy.includes('"/call-tool"'));
  assert.ok(bridgePy.includes('ue_capture_viewport'));
  assert.ok(bridgePy.includes('ue_geometry_create_mesh'));
  assert.ok(bridgePy.includes('ue_spline_create_or_update'));
  assert.ok(bridgePy.includes('ue_pcg_run'));
  assert.ok(bridgePy.includes('ue_anim_inspect_sequence'));
  assert.ok(bridgePy.includes('ue_sequencer_manage'));

  const initPy = buildInitUnrealPy();
  assert.ok(initPy.includes('ue_editor_bridge'));
  assert.ok(initPy.includes('start_bridge'));
});

test('Launcher, env template, and user guide are valid and free of hardcoded user paths', () => {
  const cmd = buildAgentLauncherCmd();
  assert.ok(cmd.includes('ai_agent.py'));
  assert.ok(cmd.includes('\r\n'));

  const envExample = buildAgentEnvExample();
  assert.ok(envExample.includes('GEMINI_API_KEY='));
  assert.ok(envExample.includes('UE_BRIDGE_TOKEN='));

  const guide = buildDesktopUserGuideMd();
  assert.ok(guide.includes(`v${APP_VERSION}`));
  assert.ok(guide.includes('MCP (редактор)'));
  assert.ok(guide.includes('Unreal MCP'));
  assert.ok(guide.includes('Toolset Registry'));
  assert.ok(guide.includes('127.0.0.1:8000/mcp'));
  assert.ok(guide.includes('Docs/Словарь_имен.md'));
  assert.ok(guide.includes('Создать шаблоны Docs/ и AGENTS.md'));
  assert.ok(!guide.includes('localhost:3000'));
  assert.ok(!guide.includes('TEST_GPT'));

  const pyCode = buildStandaloneAgentPy();
  assert.ok(pyCode.includes('launch_gui(here_dir())'));
  assert.ok(pyCode.includes('DEFAULT_NAMING_DICT_MD'));
  assert.ok(pyCode.includes('DEFAULT_CHAT_SUMMARY_MD'));
  assert.ok(pyCode.includes('Docs/Словарь_имен.md'));
});

test('Python Epic Unreal MCP unittest suite passes against generated ai_agent.py', () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'ue-ai-agent-py-'));
  const agentPath = path.join(tmpDir, 'ai_agent.py');
  const agentCode = buildStandaloneAgentPy();
  assert.ok(agentCode.includes('def launch_gui(base_dir: Path, on_ready=None) -> None:'));
  fs.writeFileSync(agentPath, agentCode, 'utf8');
  try {
    execFileSync('python3', ['-m', 'unittest', 'tests/test_epic_mcp.py', 'tests/test_live_windows_ue58.py'], {
      env: { ...process.env, UE_AI_AGENT_PY_PATH: agentPath },
      stdio: 'pipe',
    });
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});
