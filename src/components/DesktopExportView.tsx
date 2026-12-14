import React, { useEffect, useState } from 'react';
import { Download, FolderCog, Terminal } from 'lucide-react';
import { AgentProject } from '../utils/agentEngine';
import { APP_VERSION, buildStandaloneDesktopAgentBundle } from '../utils/desktopAgentBundle';

interface DesktopExportViewProps {
  project: AgentProject;
  onBundleDownloaded: (fileName: string) => void;
}

function triggerDownload(fileName: string, bytes: Uint8Array) {
  const copy = new Uint8Array(bytes.byteLength);
  copy.set(bytes);
  const blob = new Blob([copy.buffer], { type: 'application/zip' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = fileName;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

export const DesktopExportView: React.FC<DesktopExportViewProps> = ({
  project,
  onBundleDownloaded,
}) => {
  const [projectName, setProjectName] = useState(project.name);
  const [projectPath, setProjectPath] = useState(project.localPathHint || 'D:\\Unreal Projects\\MyGame');
  const [enginePath, setEnginePath] = useState('C:\\Program Files\\Epic Games\\UE_5.8');
  const [isBuildingZip, setIsBuildingZip] = useState(false);

  useEffect(() => {
    setProjectName(project.name);
    setProjectPath(project.localPathHint || 'D:\\Unreal Projects\\MyGame');
  }, [project.id, project.name, project.localPathHint]);

  const handleDownload = async (e: React.FormEvent) => {
    e.preventDefault();
    setIsBuildingZip(true);
    try {
      const res = await buildStandaloneDesktopAgentBundle({
        projectName,
        projectPath,
        enginePath,
        model: 'gemini-4-hydrogen',
      });
      triggerDownload(res.fileName, res.bytes);
      onBundleDownloaded(res.fileName);
    } finally {
      setIsBuildingZip(false);
    }
  };

  return (
    <div className="space-y-6">
      <div className="rounded-xl border border-slate-200 bg-white p-5 sm:p-6">
        <div className="flex items-start gap-3">
          <FolderCog className="mt-0.5 h-5 w-5 text-teal-700 shrink-0" />
          <div className="min-w-0">
            <h1 className="text-xl font-bold tracking-tight text-slate-900">
              Отдельная программа для Windows · v{APP_VERSION}
            </h1>
            <p className="mt-1 text-sm text-slate-600">
              Скачайте готовый автономный архив с Python-окном для вашего ПК. Он работает напрямую с Gemini API и Unreal Engine 5.8 без браузера.
            </p>
          </div>
        </div>
      </div>

      <div className="grid gap-6 lg:grid-cols-12">
        <form
          onSubmit={handleDownload}
          className="min-w-0 space-y-4 rounded-xl border border-slate-200 bg-white p-5 lg:col-span-7"
        >
          <h2 className="text-base font-semibold text-slate-900">Начальная конфигурация (settings.json)</h2>

          <div>
            <label htmlFor="win-project-name" className="block text-xs font-medium text-slate-700">
              Название активного проекта
            </label>
            <input
              id="win-project-name"
              type="text"
              value={projectName}
              onChange={(e) => setProjectName(e.target.value)}
              placeholder="MyUE58Game"
              className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900 focus:border-teal-700 focus:outline-none"
            />
          </div>

          <div>
            <label htmlFor="win-project-path" className="block text-xs font-medium text-slate-700">
              Папка проекта на ПК
            </label>
            <input
              id="win-project-path"
              type="text"
              value={projectPath}
              onChange={(e) => setProjectPath(e.target.value)}
              placeholder="D:\Unreal Projects\MyGame"
              className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-xs text-slate-900 focus:border-teal-700 focus:outline-none"
            />
          </div>

          <div>
            <label htmlFor="win-engine-path" className="block text-xs font-medium text-slate-700">
              Папка Unreal Engine 5.8 (необязательно — для сборки C++)
            </label>
            <input
              id="win-engine-path"
              type="text"
              value={enginePath}
              onChange={(e) => setEnginePath(e.target.value)}
              placeholder="C:\Program Files\Epic Games\UE_5.8"
              className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-xs text-slate-900 focus:border-teal-700 focus:outline-none"
            />
          </div>

          <button
            type="submit"
            disabled={isBuildingZip}
            className="inline-flex w-full items-center justify-center gap-2 rounded-lg bg-teal-700 px-4 py-2.5 text-sm font-medium text-white transition-colors hover:bg-teal-800 disabled:bg-slate-300"
          >
            <Download className="h-4 w-4" />
            {isBuildingZip ? 'Собираю архив...' : 'Скачать UE_AI_Agent_Windows.zip'}
          </button>
        </form>

        <section className="min-w-0 space-y-4 rounded-xl border border-slate-200 bg-white p-5 lg:col-span-5">
          <div className="flex items-center gap-2">
            <Terminal className="h-4 w-4 text-teal-700 shrink-0" />
            <h2 className="text-base font-semibold text-slate-900">Что внутри архива и как запустить</h2>
          </div>

          <ul className="space-y-1.5 font-mono text-xs text-slate-700">
            <li>ЗАПУСТИТЬ_АГЕНТ.cmd — ярлык запуска в 1 клик</li>
            <li>ai_agent.py — окно Windows v{APP_VERSION} с чатом, diff и UE 5.8</li>
            <li>ue_editor_bridge.py — живой мост для открытого редактора UE 5.8</li>
            <li>settings.json — список проектов, пути и режимы запуска</li>
            <li>.env.example — шаблон файла для ключа API и токена моста</li>
            <li>ИНСТРУКЦИЯ.md — подробное руководство и тесты</li>
          </ul>

          <ol className="list-inside list-decimal space-y-2 border-t border-slate-100 pt-3 text-xs leading-relaxed text-slate-600">
            <li>Распакуйте ZIP в отдельную папку на ПК (например, <span className="font-mono text-slate-800">C:\Tools\UE_AI_Agent</span>).</li>
            <li>Переименуйте <span className="font-mono text-slate-800">.env.example</span> в <span className="font-mono text-slate-800">.env</span> и пропишите ключ в переменную <span className="font-mono text-slate-800">GEMINI_API_KEY</span>.</li>
            <li>Дважды нажмите <span className="font-mono text-slate-800">ЗАПУСТИТЬ_АГЕНТ.cmd</span> — в открывшемся окне можно переключать проекты, запускать сборку C++ через <span className="font-mono text-slate-800">build.lock</span> и выполнять <span className="font-mono text-slate-800">Scripts/*.py</span> в UE 5.8 (напрямую или через живой мост).</li>
          </ol>
        </section>
      </div>
    </div>
  );
};
