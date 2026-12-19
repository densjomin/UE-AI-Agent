import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { test } from 'vitest';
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
  assert.ok(!guide.includes('localhost:3000'));
  assert.ok(!guide.includes('TEST_GPT'));

  const pyCode = buildStandaloneAgentPy();
  assert.ok(pyCode.includes('launch_gui(here_dir())'));
});

test('Python Epic Unreal MCP unittest suite passes against generated ai_agent.py', () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'ue-ai-agent-py-'));
  const agentPath = path.join(tmpDir, 'ai_agent.py');
  const agentCode = buildStandaloneAgentPy();
  assert.ok(agentCode.includes('def launch_gui(base_dir: Path, on_ready=None) -> None:'));
  fs.writeFileSync(agentPath, agentCode, 'utf8');
  try {
    execFileSync('python3', ['-m', 'unittest', 'tests/test_epic_mcp.py'], {
      env: { ...process.env, UE_AI_AGENT_PY_PATH: agentPath },
      stdio: 'pipe',
    });
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
}, 60_000);

test('Built archive substitutes placeholders cleanly, decodes to bridge/init scripts, and matches source template', async () => {
  const srcAgentPy = fs.readFileSync(path.resolve(process.cwd(), 'src/python/ai_agent.py'), 'utf8');
  const srcBridgePy = fs.readFileSync(path.resolve(process.cwd(), 'src/python/ue_editor_bridge.py'), 'utf8');
  const srcInitPy = fs.readFileSync(path.resolve(process.cwd(), 'src/python/init_unreal.py'), 'utf8');

  // Source template keeps placeholders and must not store hardcoded version or large generated Base64 lines.
  assert.ok(srcAgentPy.includes('APP_VERSION = "__APP_VERSION__"'));
  assert.ok(!/APP_VERSION\s*=.*\d+\.\d+\.\d+/.test(srcAgentPy));
  assert.ok(srcAgentPy.includes('UE_BRIDGE_PY_B64 = "__UE_BRIDGE_PY_B64__"'));
  assert.ok(srcAgentPy.includes('INIT_UNREAL_PY_B64 = "__INIT_UNREAL_PY_B64__"'));
  for (const [label, content] of [
    ['ai_agent.py', srcAgentPy],
    ['ue_editor_bridge.py', srcBridgePy],
    ['init_unreal.py', srcInitPy],
  ] as const) {
    const maxLineLen = Math.max(...content.split(/\r?\n/).map((line) => line.length));
    assert.ok(maxLineLen <= 2000, `Unexpected generated/long line (${maxLineLen} chars) in src/python/${label}`);
  }

  assert.equal(buildUeEditorBridgePy(), srcBridgePy);
  assert.equal(buildInitUnrealPy(), srcInitPy);

  const bundle = await buildStandaloneDesktopAgentBundle();
  const zip = await JSZip.loadAsync(bundle.bytes);
  const zipAgentPy = await zip.file('ai_agent.py')!.async('string');
  const zipBridgePy = await zip.file('ue_editor_bridge.py')!.async('string');

  // Archived files match build*Py() outputs.
  assert.equal(zipAgentPy, buildStandaloneAgentPy());
  assert.equal(zipBridgePy, buildUeEditorBridgePy());

  // 1. No unsubstituted __APP_VERSION__ or __..._B64__ placeholders remain in archived ai_agent.py.
  assert.ok(!/__APP_VERSION__|__[A-Z0-9_]+_B64__/.test(zipAgentPy), 'Unsubstituted placeholder found in archived ai_agent.py');

  // 2. Decoded constants in archived ai_agent.py equal ue_editor_bridge.py and init_unreal.py.
  const bridgeB64Match = zipAgentPy.match(/^UE_BRIDGE_PY_B64 = "([^"]+)"/m);
  const initB64Match = zipAgentPy.match(/^INIT_UNREAL_PY_B64 = "([^"]+)"/m);
  assert.ok(bridgeB64Match, 'UE_BRIDGE_PY_B64 constant must exist in archived ai_agent.py');
  assert.ok(initB64Match, 'INIT_UNREAL_PY_B64 constant must exist in archived ai_agent.py');
  assert.equal(Buffer.from(bridgeB64Match[1], 'base64').toString('utf8'), zipBridgePy);
  assert.equal(Buffer.from(initB64Match[1], 'base64').toString('utf8'), srcInitPy);

  // 3. Archived ai_agent.py equals src/python/ai_agent.py with only the version and script placeholders substituted.
  const expectedFromTemplate = srcAgentPy
    .replace('APP_VERSION = "__APP_VERSION__"', `APP_VERSION = "${APP_VERSION}"`)
    .replace('UE_BRIDGE_PY_B64 = "__UE_BRIDGE_PY_B64__"', `UE_BRIDGE_PY_B64 = "${bridgeB64Match[1]}"`)
    .replace('INIT_UNREAL_PY_B64 = "__INIT_UNREAL_PY_B64__"', `INIT_UNREAL_PY_B64 = "${initB64Match[1]}"`);
  assert.equal(zipAgentPy, expectedFromTemplate);
});

test('Archived settings.json, ai_agent.py, and ИНСТРУКЦИЯ.md versions match package.json and source ai_agent.py has no semver', async () => {
  const pkg = JSON.parse(fs.readFileSync(path.resolve(process.cwd(), 'package.json'), 'utf8')) as {
    version: string;
  };
  assert.ok(pkg.version, 'package.json must define version');
  assert.equal(APP_VERSION, pkg.version);

  const srcAgentPy = fs.readFileSync(path.resolve(process.cwd(), 'src/python/ai_agent.py'), 'utf8');
  assert.ok(
    !/APP_VERSION\s*=.*\d+\.\d+\.\d+/.test(srcAgentPy),
    'src/python/ai_agent.py must not hardcode a semver in APP_VERSION assignment'
  );
  assert.ok(srcAgentPy.includes('APP_VERSION = "__APP_VERSION__"'));

  const bundle = await buildStandaloneDesktopAgentBundle();
  const zip = await JSZip.loadAsync(bundle.bytes);

  const settings = JSON.parse(await zip.file('settings.json')!.async('string')) as { version: string };
  assert.equal(settings.version, pkg.version);

  const agentPy = await zip.file('ai_agent.py')!.async('string');
  const pyVersionMatch = agentPy.match(/^APP_VERSION = "([^"]+)"/m);
  assert.ok(pyVersionMatch, 'APP_VERSION must be present in archived ai_agent.py');
  assert.equal(pyVersionMatch[1], pkg.version);

  const guideMd = await zip.file('ИНСТРУКЦИЯ.md')!.async('string');
  assert.ok(
    guideMd.startsWith(`# UE AI Agent v${pkg.version} `),
    `Expected ИНСТРУКЦИЯ.md heading to contain v${pkg.version}`
  );
});


