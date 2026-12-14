import assert from 'node:assert/strict';
import test from 'node:test';
import JSZip from 'jszip';
import {
  applyAgentPatch,
  buildPatchPreview,
  createInitialAgentProjects,
  filterSafeContextFiles,
  rollbackAgentPatch,
  validateAgentPath,
} from './agentEngine.ts';
import {
  APP_VERSION,
  buildStandaloneDesktopAgentBundle,
  buildStandaloneAgentPy,
} from './desktopAgentBundle.ts';
import { buildInitUnrealPy, buildUeEditorBridgePy } from './ueBridgeBundle.ts';

test('validateAgentPath accepts valid relative paths inside allowed folders', () => {
  assert.equal(validateAgentPath('Docs/Arch.md'), 'Docs/Arch.md');
  assert.equal(validateAgentPath('Source\\Core\\PlayerStats.h'), 'Source/Core/PlayerStats.h');
  assert.equal(validateAgentPath('Config/DefaultGame.ini'), 'Config/DefaultGame.ini');
  assert.equal(validateAgentPath('Scripts/import_assets.py'), 'Scripts/import_assets.py');
});

test('validateAgentPath blocks traversal, absolute paths, .git, reserved names, and disallowed extensions', () => {
  assert.throws(() => validateAgentPath('../secret.txt'));
  assert.throws(() => validateAgentPath('/Docs/test.md'));
  assert.throws(() => validateAgentPath('C:\\Docs\\test.md'));
  assert.throws(() => validateAgentPath('.git/config'));
  assert.throws(() => validateAgentPath('Source/CON.cpp'));
  assert.throws(() => validateAgentPath('Docs/Folder /read.txt'));
  assert.throws(() => validateAgentPath('Source/payload.exe'));
  assert.throws(() => validateAgentPath('RootOnly.txt'));
});

test('filterSafeContextFiles filters out hidden files, binaries, and secrets', () => {
  const result = filterSafeContextFiles({
    'Docs/Архитектура.md': '# Doc\n',
    'Source/Hero.h': '#pragma once\n',
    'Config/DefaultGame.ini': '[Game]\n',
    'Scripts/helper.py': 'print("ok")\n',
    'AGENTS.md': '# Rules\n',
    'MyGame.uproject': '{"FileVersion": 3}',
    '.env': 'GEMINI_API_KEY=AIzaSySecretValue12345',
    '.git/HEAD': 'ref: refs/heads/main',
    '_AIAgent/state.json': '{}',
    'Source/leaked.h': 'const char* api_key = "1234567890abcdef";',
    'Source/binary.h': 'abc\0def',
    'Content/Hero.uasset': 'binary',
  });

  assert.deepEqual(result.included, [
    'AGENTS.md',
    'Config/DefaultGame.ini',
    'Docs/Архитектура.md',
    'MyGame.uproject',
    'Scripts/helper.py',
    'Source/Hero.h',
  ]);
  assert.equal(result.excluded.length, 6);
});

test('buildPatchPreview, applyAgentPatch, and rollbackAgentPatch preserve integrity', async () => {
  const demo = createInitialAgentProjects()[0];
  const preview = await buildPatchPreview(
    'Добавить параметр MaxHealth',
    {
      summary: 'Добавлено поле MaxHealth и заметка в Docs',
      planSteps: ['Обновить PlayerStats.h', 'Создать Docs/Stamina.md'],
      buildRecommended: true,
      changes: [
        {
          path: 'Source/PlayerStats.h',
          content: '#pragma once\n\nstruct FPlayerStats\n{\n    float Health = 100.0f;\n    float MaxHealth = 100.0f;\n    float Stamina = 100.0f;\n};\n',
        },
        {
          path: 'Docs/Stamina.md',
          content: '# Выносливость\n\nБазовая документация.\n',
        },
      ],
    },
    demo.files
  );

  assert.equal(preview.items[0].action, 'update');
  assert.equal(preview.items[1].action, 'create');
  assert.ok(preview.items[0].diff.some((d) => d.kind === 'add' && d.text.includes('MaxHealth')));

  const { nextFiles, record } = await applyAgentPatch(preview, demo.files);
  assert.ok(nextFiles['Source/PlayerStats.h'].includes('MaxHealth'));
  assert.equal(nextFiles['Docs/Stamina.md'], '# Выносливость\n\nБазовая документация.\n');

  const rolled = await rollbackAgentPatch(record, nextFiles);
  assert.equal(rolled.nextFiles['Source/PlayerStats.h'], demo.files['Source/PlayerStats.h']);
  assert.equal(rolled.nextFiles['Docs/Stamina.md'], undefined);
  assert.equal(rolled.updatedRecord.status, 'rolled_back');

  const tamperedFiles = { ...nextFiles, 'Source/PlayerStats.h': '// edited manually\n' };
  await assert.rejects(() => rollbackAgentPatch(record, tamperedFiles));
});

test('buildStandaloneDesktopAgentBundle generates clean multi-project Windows archive with v1.1.2 hybrid bridge', async () => {
  assert.equal(APP_VERSION, '1.1.2');

  const bundle = await buildStandaloneDesktopAgentBundle({
    projectName: 'SampleUE58',
    projectPath: 'D:\\UnrealProjects\\SampleUE58',
    enginePath: 'C:\\Program Files\\Epic Games\\UE_5.8',
    model: 'gemini-4-hydrogen',
  });

  assert.equal(bundle.fileName, 'UE_AI_Agent_Windows.zip');
  assert.deepEqual(bundle.includedFiles, [
    'ЗАПУСТИТЬ_АГЕНТ.cmd',
    'ai_agent.py',
    'ue_editor_bridge.py',
    'settings.json',
    '.env.example',
    'ИНСТРУКЦИЯ.md',
  ]);

  const zip = await JSZip.loadAsync(bundle.bytes);
  const settings = JSON.parse(await zip.file('settings.json')!.async('string'));
  assert.equal(settings.version, APP_VERSION);
  assert.equal(settings.active_project, 'SampleUE58');
  assert.equal(settings.projects.SampleUE58, 'D:\\UnrealProjects\\SampleUE58');
  assert.equal(settings.engine, 'C:\\Program Files\\Epic Games\\UE_5.8');
  assert.equal(settings.model, 'gemini-4-hydrogen');
  assert.equal(settings.thinking_enabled, true);
  assert.equal(settings.thinking_effort, 'MEDIUM');
  assert.equal(settings.url_read_enabled, true);
  assert.equal(settings.auto_run_scripts, false);
  assert.equal(settings.ue_execute_python, false);
  assert.equal(settings.keep_ue_open_after_script, false);

  const guideMd = await zip.file('ИНСТРУКЦИЯ.md')!.async('string');
  assert.ok(guideMd.includes(`v${APP_VERSION}`));
  assert.ok(guideMd.includes('Add python.exe to PATH'));
  assert.ok(guideMd.includes('C:\\Tools\\UE_AI_Agent'));
  assert.ok(guideMd.includes('C:\\Program Files\\Epic Games\\UE_5.8'));
  assert.ok(guideMd.includes('ue_editor_bridge.py'));
  assert.ok(guideMd.includes('\r\n'));

  const pyCode = buildStandaloneAgentPy();
  assert.ok(pyCode.includes(`APP_VERSION = "${APP_VERSION}"`));
  assert.ok(pyCode.includes('build.lock'));
  assert.ok(pyCode.includes('.git'));
  assert.ok(pyCode.includes('load_gemini_key'));
  assert.ok(pyCode.includes('request_gemini_chat'));
  assert.ok(pyCode.includes('resolve_thinking_config'));
  assert.ok(pyCode.includes('thinkingLevel'));
  assert.ok(pyCode.includes('extract_urls_from_text'));
  assert.ok(pyCode.includes('validate_public_http_url'));
  assert.ok(pyCode.includes('extract_html_text'));
  assert.ok(pyCode.includes('fetch_url_page'));
  assert.ok(pyCode.includes('fetch_urls_context'));
  assert.ok(pyCode.includes('parse_json_reply'));
  assert.equal(pyCode.includes('googleSearch'), false);
  assert.equal(pyCode.includes('urlContext'), false);
  assert.ok(pyCode.includes('filter_changes_for_mode'));
  assert.ok(pyCode.includes('load_chat_history'));
  assert.ok(pyCode.includes('save_chat_history'));
  assert.ok(pyCode.includes('find_ue_dotnet'));
  assert.ok(pyCode.includes('DOTNET_ROOT'));
  assert.ok(pyCode.includes('attach_clipboard_support'));
  assert.ok(pyCode.includes('Копировать'));
  assert.ok(pyCode.includes('Вставить'));
  assert.ok(pyCode.includes('parse_attachment'));
  assert.ok(pyCode.includes('extract_docx_text'));
  assert.ok(pyCode.includes('extract_xlsx_text'));
  assert.ok(pyCode.includes('grab_clipboard_image'));
  assert.ok(pyCode.includes('enable_windows_drag_drop'));
  assert.ok(pyCode.includes('WM_DROPFILES'));
  assert.ok(pyCode.includes('inlineData'));
  assert.ok(pyCode.includes('create_chat_snapshot'));
  assert.ok(pyCode.includes('request_chat_summary'));
  assert.ok(pyCode.includes('extract_zip_text'));
  assert.ok(pyCode.includes('ДЛЯ_НОВОГО_ЧАТА.zip'));
  assert.ok(pyCode.includes('ensure_ue_bridge_token'));
  assert.ok(pyCode.includes('install_ue_bridge'));
  assert.ok(pyCode.includes('execute_script_via_bridge'));
  assert.ok(pyCode.includes('execute_script_offline'));
  assert.ok(pyCode.includes('wrapper_posix = wrapper_path.resolve().as_posix()'));
  assert.ok(pyCode.includes('-ExecutePythonScript={wrapper_posix}'));
  assert.ok(pyCode.includes('UE_AI_AGENT_OFFLINE_WRAPPER'));
  assert.ok(pyCode.includes('-ExecCmds=py exec('));
  assert.ok(pyCode.includes('script_posix = script_path.resolve().as_posix()'));
  assert.ok(pyCode.includes('result_posix = result_path.resolve().as_posix()'));
  assert.ok(pyCode.includes('run_ue_script_hybrid'));
  assert.ok(pyCode.includes('check_python_plugin_enabled'));
  assert.ok(pyCode.includes('collect_ue_log_tail'));
  assert.equal(pyCode.includes('TEST_GPT'), false);
  assert.equal(pyCode.includes('densj'), false);

  const bridgePy = await zip.file('ue_editor_bridge.py')!.async('string');
  assert.equal(bridgePy, buildUeEditorBridgePy());
  assert.ok(bridgePy.includes('127.0.0.1'));
  assert.ok(bridgePy.includes('UE_BRIDGE_TOKEN'));
  assert.ok(bridgePy.includes('SimpleQueue'));
  assert.ok(bridgePy.includes('register_slate_post_tick_callback'));
  assert.ok(bridgePy.includes('ScopedEditorTransaction'));
  assert.ok(bridgePy.includes('is_execute_python_enabled'));
  assert.ok(bridgePy.includes('validate_bridge_script_path'));

  const initUnrealPy = buildInitUnrealPy();
  assert.ok(initUnrealPy.includes('ue_editor_bridge'));
  assert.ok(initUnrealPy.includes('start_bridge'));

  const envExample = await zip.file('.env.example')!.async('string');
  assert.ok(envExample.includes('GEMINI_API_KEY='));
  assert.ok(envExample.includes('UE_BRIDGE_TOKEN='));
});
