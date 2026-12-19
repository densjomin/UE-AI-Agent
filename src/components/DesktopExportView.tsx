import React, { useState } from 'react';
import { CheckCircle2, Download, FolderCog, Terminal } from 'lucide-react';
import { APP_VERSION } from '../utils/appVersion';

function triggerDownload(fileName: string, bytes: Uint8Array) {
  const blobPart: BlobPart =
    bytes.buffer instanceof ArrayBuffer && bytes.byteOffset === 0 && bytes.byteLength === bytes.buffer.byteLength
      ? bytes.buffer
      : new Uint8Array(bytes);
  const blob = new Blob([blobPart], { type: 'application/zip' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = fileName;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

const ARCHIVE_FILES: { name: string; description: string }[] = [
  {
    name: 'ЗАПУСТИТЬ_АГЕНТ.cmd',
    description: 'ярлык запуска в 1 клик (Python 3.10+ в UTF-8)',
  },
  {
    name: 'ai_agent.py',
    description: `окно Windows v${APP_VERSION} с режимами Plan / Code / MCP, diff, откатом и UE 5.8`,
  },
  {
    name: 'ue_editor_bridge.py',
    description: 'живой мост v2 для открытого редактора UE 5.8 (скрипты и MCP-инструменты)',
  },
  {
    name: 'settings.json',
    description: 'конфигурация проектов, путей и режимов (заполняется в окне)',
  },
  {
    name: '.env.example',
    description: 'шаблон для ключа Gemini API и локального токена моста',
  },
  {
    name: 'ИНСТРУКЦИЯ.md',
    description: 'полное руководство пользователя и тесты проверки',
  },
];

export const DesktopExportView: React.FC = () => {
  const [isBuildingZip, setIsBuildingZip] = useState(false);
  const [downloadedFile, setDownloadedFile] = useState<string | null>(null);
  const [downloadError, setDownloadError] = useState<string | null>(null);

  const handleDownload = async () => {
    setIsBuildingZip(true);
    setDownloadError(null);
    try {
      const { buildStandaloneDesktopAgentBundle } = await import('../utils/desktopAgentBundle');
      const res = await buildStandaloneDesktopAgentBundle();
      triggerDownload(res.fileName, res.bytes);
      setDownloadedFile(res.fileName);
    } catch (err) {
      setDownloadError(err instanceof Error ? err.message : 'Не удалось собрать архив.');
    } finally {
      setIsBuildingZip(false);
    }
  };

  return (
    <div className="space-y-6">
      <section className="rounded-xl border border-slate-200 bg-white p-5 sm:p-6">
        <div className="flex items-start gap-3">
          <FolderCog className="mt-0.5 h-5 w-5 shrink-0 text-teal-700" />
          <div className="min-w-0">
            <h1 className="text-xl font-bold tracking-tight text-slate-900">
              UE AI Agent для Windows · <span className="font-mono tabular-nums">v{APP_VERSION}</span>
            </h1>
            <p className="mt-1.5 text-sm leading-relaxed text-slate-600">
              Автономная настольная программа для работы с проектами на Unreal Engine 5.8 напрямую через ваш Gemini API-ключ: чат (Plan / Code / двухканальный MCP: живой мост UE + официальный Epic Unreal MCP :8000), проверка diff перед записью, безопасный откат, сборка C++ и гибридный запуск Scripts/*.py.
            </p>
          </div>
        </div>
      </section>

      <div className="grid items-stretch gap-6 lg:grid-cols-12">
        <section className="flex min-w-0 flex-col justify-between rounded-xl border border-slate-200 bg-white p-5 sm:p-6 lg:col-span-6">
          <div className="space-y-4">
            <div>
              <h2 className="text-base font-semibold text-slate-900">Сборка и быстрый старт на ПК</h2>
              <p className="mt-1 text-xs leading-relaxed text-slate-600">
                Пути к проектам и Unreal Engine 5.8 указываются и переключаются прямо в окне программы после запуска — предварительная настройка здесь не требуется.
              </p>
            </div>

            <ol className="list-inside list-decimal space-y-2.5 border-t border-slate-100 pt-4 text-xs leading-relaxed text-slate-700">
              <li>
                Распакуйте архив в отдельную папку на диске (например,{' '}
                <span className="font-mono text-slate-900">C:\Tools\UE_AI_Agent</span>).
              </li>
              <li>
                Переименуйте <span className="font-mono text-slate-900">.env.example</span> в{' '}
                <span className="font-mono text-slate-900">.env</span> и впишите ваш ключ в{' '}
                <span className="font-mono text-slate-900">GEMINI_API_KEY</span>.
              </li>
              <li>
                Дважды нажмите <span className="font-mono text-slate-900">ЗАПУСТИТЬ_АГЕНТ.cmd</span> — в открывшемся окне выберите папку проекта <span className="font-mono text-slate-900">*.uproject</span> и при необходимости папку UE 5.8.
              </li>
            </ol>
          </div>

          <div className="mt-6 space-y-3 border-t border-slate-100 pt-4">
            <button
              type="button"
              onClick={handleDownload}
              disabled={isBuildingZip}
              aria-busy={isBuildingZip}
              className="inline-flex w-full items-center justify-center gap-2 rounded-lg bg-teal-700 px-4 py-2.5 text-sm font-medium text-white transition-colors hover:bg-teal-800 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-teal-700 disabled:bg-slate-300 whitespace-nowrap"
            >
              <Download className="h-4 w-4 shrink-0" />
              {isBuildingZip ? 'Собираю архив...' : 'Скачать UE_AI_Agent_Windows.zip'}
            </button>

            {downloadedFile && (
              <p role="status" className="flex items-center gap-2 text-xs font-medium text-teal-800">
                <CheckCircle2 className="h-4 w-4 shrink-0 text-teal-700" />
                <span>
                  Архив <span className="font-mono">{downloadedFile}</span> собран и скачан.
                </span>
              </p>
            )}

            {downloadError && (
              <p role="alert" className="text-xs font-medium text-red-700">
                {downloadError}
              </p>
            )}
          </div>
        </section>

        <section className="min-w-0 rounded-xl border border-slate-200 bg-white p-5 sm:p-6 lg:col-span-6">
          <div className="flex items-center gap-2">
            <Terminal className="h-4 w-4 shrink-0 text-teal-700" />
            <h2 className="text-base font-semibold text-slate-900">Что внутри архива</h2>
          </div>

          <ul className="mt-4 divide-y divide-slate-100 border-t border-slate-100">
            {ARCHIVE_FILES.map((file) => (
              <li key={file.name} className="py-2.5 first:pt-3 last:pb-0">
                <div className="font-mono text-xs font-medium text-slate-900">{file.name}</div>
                <div className="mt-0.5 text-xs text-slate-600">{file.description}</div>
              </li>
            ))}
          </ul>
        </section>
      </div>
    </div>
  );
};
