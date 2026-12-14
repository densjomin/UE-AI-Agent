import React, { useMemo, useState } from 'react';
import {
  AlertCircle,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  RotateCcw,
  Send,
  ShieldCheck,
  Sparkles,
  Wrench,
} from 'lucide-react';
import {
  AgentPatchPreview,
  AgentProject,
  filterSafeContextFiles,
} from '../utils/agentEngine';

interface AgentWorkspaceViewProps {
  project: AgentProject;
  isDiskConnected: boolean;
  isLoading: boolean;
  pendingPreview: AgentPatchPreview | null;
  aiError: string | null;
  lastSuccess: string | null;
  promptHistory: string[];
  onSubmitTask: (task: string, allowBuild: boolean) => Promise<void>;
  onApplyPreview: () => Promise<void>;
  onCancelPreview: () => void;
  onRollbackLast: () => Promise<void>;
}

const QUICK_TASKS = [
  'Добавь поле MaxHealth = 100.0f в PlayerStats.h и обнови документацию',
  'Создай краткий чек-лист настройки проекта UE 5.8 в Docs/Checklist.md',
  'Напиши безопасный Python-скрипт проверки имён ассетов в Scripts/check_assets.py',
];

export const AgentWorkspaceView: React.FC<AgentWorkspaceViewProps> = ({
  project,
  isDiskConnected,
  isLoading,
  pendingPreview,
  aiError,
  lastSuccess,
  promptHistory,
  onSubmitTask,
  onApplyPreview,
  onCancelPreview,
  onRollbackLast,
}) => {
  const [taskInput, setTaskInput] = useState('');
  const [allowBuild, setAllowBuild] = useState(false);
  const [showContextDetails, setShowContextDetails] = useState(false);

  const safeContext = useMemo(() => filterSafeContextFiles(project.files), [project.files]);
  const latestApplied = project.history.find((h) => h.status === 'applied' && h.changes.length > 0);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const trimmed = taskInput.trim();
    if (!trimmed || isLoading) {
      return;
    }
    await onSubmitTask(trimmed, allowBuild);
  };

  return (
    <div className="space-y-6">
      <div className="rounded-xl border border-slate-200 bg-white p-5 sm:p-6">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div className="min-w-0">
            <h1 className="text-xl font-bold tracking-tight text-slate-900">
              Агент и чат — {project.name}
            </h1>
            <p className="mt-1 text-sm text-slate-600">
              Прямая отправка безопасного контекста в Gemini API, проверка построчного diff и откат в один клик.
            </p>
          </div>
          {latestApplied && (
            <button
              type="button"
              onClick={onRollbackLast}
              className="inline-flex items-center gap-2 rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs font-medium text-slate-700 transition-colors hover:bg-slate-50 whitespace-nowrap shrink-0"
            >
              <RotateCcw className="h-3.5 w-3.5" />
              Откатить последнюю правку
            </button>
          )}
        </div>
      </div>

      <div className="grid gap-6 lg:grid-cols-12">
        <section className="min-w-0 space-y-4 lg:col-span-5">
          <form onSubmit={handleSubmit} className="rounded-xl border border-slate-200 bg-white p-5 space-y-4">
            <div>
              <label htmlFor="agent-task-input" className="block text-sm font-semibold text-slate-900">
                Задача для проекта
              </label>
              <p className="mt-0.5 text-xs text-slate-500">
                Опишите, что нужно создать или изменить в Docs, Source, Config или Scripts.
              </p>
              <textarea
                id="agent-task-input"
                rows={4}
                value={taskInput}
                onChange={(e) => setTaskInput(e.target.value)}
                placeholder="Например: добавь структуру параметров выносливости в Source/PlayerStats.h и опиши её в Docs/Архитектура.md"
                className="mt-2.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2.5 text-sm text-slate-900 placeholder:text-slate-400 focus:border-teal-700 focus:outline-none"
              />
            </div>

            <div className="space-y-1.5">
              <div className="text-xs font-medium text-slate-500">Примеры задач:</div>
              <div className="flex flex-col gap-1.5">
                {QUICK_TASKS.map((example) => (
                  <button
                    key={example}
                    type="button"
                    onClick={() => setTaskInput(example)}
                    className="rounded-lg border border-slate-200 bg-slate-50 px-3 py-2 text-left text-xs text-slate-700 transition-colors hover:border-slate-300 hover:bg-slate-100"
                  >
                    {example}
                  </button>
                ))}
              </div>
            </div>

            <label className="flex items-start gap-2.5 text-xs text-slate-700">
              <input
                type="checkbox"
                checked={allowBuild}
                onChange={(e) => setAllowBuild(e.target.checked)}
                className="mt-0.5 h-4 w-4 rounded border-slate-300 text-teal-700 focus:ring-teal-700"
              />
              <span>Разрешить рекомендацию сборки Unreal Engine 5.8 после применения патча</span>
            </label>

            <button
              type="submit"
              disabled={isLoading || !taskInput.trim()}
              className="inline-flex w-full items-center justify-center gap-2 rounded-lg bg-teal-700 px-4 py-2.5 text-sm font-medium text-white transition-colors hover:bg-teal-800 disabled:cursor-not-allowed disabled:bg-slate-300"
            >
              <Send className="h-4 w-4" />
              {isLoading ? 'Генерирую правки...' : 'Спросить AI'}
            </button>
          </form>

          <div className="rounded-xl border border-slate-200 bg-white p-4">
            <button
              type="button"
              onClick={() => setShowContextDetails((v) => !v)}
              className="flex w-full items-center justify-between gap-2 text-left"
            >
              <div className="flex items-center gap-2 min-w-0">
                <ShieldCheck className="h-4 w-4 text-teal-700 shrink-0" />
                <span className="truncate text-xs font-semibold text-slate-900">
                  Безопасный контекст: {safeContext.included.length} файлов
                </span>
              </div>
              {showContextDetails ? (
                <ChevronUp className="h-4 w-4 text-slate-500 shrink-0" />
              ) : (
                <ChevronDown className="h-4 w-4 text-slate-500 shrink-0" />
              )}
            </button>
            <p className="mt-1 text-xs text-slate-500 font-mono tabular-nums">
              {isDiskConnected ? 'Папка с ПК подключена напрямую' : 'Профиль в браузере'} · исключено фильтром: {safeContext.excluded.length}
            </p>

            {showContextDetails && (
              <div className="mt-3 space-y-2 border-t border-slate-100 pt-3 text-xs">
                <div>
                  <div className="font-medium text-slate-700">Будут отправлены:</div>
                  <ul className="mt-1 space-y-0.5 font-mono text-slate-600">
                    {safeContext.included.length === 0 ? (
                      <li>Нет текстовых файлов</li>
                    ) : (
                      safeContext.included.map((filePath) => (
                        <li key={filePath} className="truncate">
                          {filePath}
                        </li>
                      ))
                    )}
                  </ul>
                </div>
                {safeContext.excluded.length > 0 && (
                  <div>
                    <div className="font-medium text-slate-700">Исключены из-за безопасности:</div>
                    <ul className="mt-1 space-y-0.5 font-mono text-rose-700">
                      {safeContext.excluded.map((ex) => (
                        <li key={ex.path} className="truncate">
                          {ex.path} — {ex.reason}
                        </li>
                      ))}
                    </ul>
                  </div>
                )}
              </div>
            )}
          </div>

          {promptHistory.length > 0 && (
            <div className="rounded-xl border border-slate-200 bg-white p-4">
              <div className="text-xs font-semibold text-slate-900">Недавние запросы сеанса</div>
              <ul className="mt-2 space-y-1.5">
                {promptHistory.map((item, idx) => (
                  <li key={`${idx}-${item}`}>
                    <button
                      type="button"
                      onClick={() => setTaskInput(item)}
                      className="w-full truncate rounded-md bg-slate-50 px-2.5 py-1.5 text-left text-xs text-slate-700 hover:bg-slate-100"
                    >
                      {item}
                    </button>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </section>

        <section className="min-w-0 space-y-4 lg:col-span-7">
          {aiError && (
            <div role="alert" className="rounded-xl border border-rose-200 bg-rose-50 p-4 text-sm text-rose-900">
              <div className="flex items-start gap-2.5">
                <AlertCircle className="mt-0.5 h-4 w-4 text-rose-700 shrink-0" />
                <div className="min-w-0">
                  <div className="font-semibold">Ошибка запроса к Gemini API</div>
                  <p className="mt-1 break-words text-xs text-rose-800">{aiError}</p>
                </div>
              </div>
            </div>
          )}

          {lastSuccess && (
            <div className="rounded-xl border border-emerald-200 bg-emerald-50 p-4 text-sm text-emerald-900">
              <div className="flex items-start gap-2.5">
                <CheckCircle2 className="mt-0.5 h-4 w-4 text-emerald-700 shrink-0" />
                <p className="min-w-0 break-words text-xs font-medium">{lastSuccess}</p>
              </div>
            </div>
          )}

          {pendingPreview ? (
            <div className="rounded-xl border border-slate-200 bg-white p-5 space-y-4">
              <div className="flex flex-wrap items-start justify-between gap-3 border-b border-slate-100 pb-4">
                <div className="min-w-0">
                  <h2 className="text-base font-bold text-slate-900">Предпросмотр правок перед записью</h2>
                  <p className="mt-1 text-sm text-slate-700">{pendingPreview.summary}</p>
                </div>
                <div className="flex flex-wrap gap-2 shrink-0">
                  <button
                    type="button"
                    onClick={onCancelPreview}
                    className="rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
                  >
                    Отменить
                  </button>
                  <button
                    type="button"
                    onClick={onApplyPreview}
                    className="rounded-lg bg-teal-700 px-3.5 py-2 text-xs font-medium text-white hover:bg-teal-800"
                  >
                    Применить в проект
                  </button>
                </div>
              </div>

              {pendingPreview.planSteps.length > 0 && (
                <div>
                  <div className="text-xs font-semibold text-slate-700">План изменений:</div>
                  <ol className="mt-1.5 list-inside list-decimal space-y-1 text-xs text-slate-600">
                    {pendingPreview.planSteps.map((step, i) => (
                      <li key={i}>{step}</li>
                    ))}
                  </ol>
                </div>
              )}

              {pendingPreview.buildRecommended && (
                <div className="flex items-start gap-2 rounded-lg border border-amber-200 bg-amber-50 p-3 text-xs text-amber-900">
                  <Wrench className="mt-0.5 h-4 w-4 text-amber-700 shrink-0" />
                  <span>
                    После применения рекомендуется собрать C++ проект в Unreal Engine 5.8 (или через десктоп-агент на Windows).
                  </span>
                </div>
              )}

              <div className="space-y-3">
                {pendingPreview.items.length === 0 ? (
                  <p className="text-xs text-slate-500">Модель не предложила изменений файлов.</p>
                ) : (
                  pendingPreview.items.map((item) => (
                    <div key={item.path} className="overflow-hidden rounded-lg border border-slate-200">
                      <div className="flex items-center justify-between gap-2 border-b border-slate-200 bg-slate-50 px-3 py-2">
                        <span className="truncate font-mono text-xs font-semibold text-slate-900">{item.path}</span>
                        <span className="text-xs font-medium text-slate-600 shrink-0">
                          {item.action === 'create'
                            ? 'Новый файл'
                            : item.action === 'update'
                            ? 'Изменён'
                            : 'Без изменений'}
                        </span>
                      </div>
                      <pre className="max-h-80 overflow-x-auto overflow-y-auto bg-white py-2 font-mono text-xs leading-relaxed">
                        <div className="min-w-full w-max">
                          {item.diff.map((line, idx) => (
                            <div
                              key={idx}
                              className={`px-3 ${
                                line.kind === 'add'
                                  ? 'bg-emerald-50 text-emerald-900'
                                  : line.kind === 'remove'
                                  ? 'bg-rose-50 text-rose-900'
                                  : 'text-slate-600'
                              }`}
                            >
                              <span className="mr-2 inline-block w-3 select-none opacity-60">
                                {line.kind === 'add' ? '+' : line.kind === 'remove' ? '-' : ' '}
                              </span>
                              {line.text}
                            </div>
                          ))}
                        </div>
                      </pre>
                    </div>
                  ))
                )}
              </div>
            </div>
          ) : (
            <div className="rounded-xl border border-slate-200 bg-white p-6">
              <div className="flex items-start gap-3">
                <Sparkles className="mt-0.5 h-5 w-5 text-teal-700 shrink-0" />
                <div className="min-w-0 space-y-2">
                  <h2 className="text-base font-semibold text-slate-900">Ожидание задачи для проекта</h2>
                  <p className="text-sm text-slate-600">
                    Когда вы отправите задачу слева, сервер передаст в Gemini API только отфильтрованные файлы из{' '}
                    <span className="font-mono text-xs text-slate-800">Docs</span>,{' '}
                    <span className="font-mono text-xs text-slate-800">Source</span>,{' '}
                    <span className="font-mono text-xs text-slate-800">Config</span> и{' '}
                    <span className="font-mono text-xs text-slate-800">Scripts</span>.
                  </p>
                  <p className="text-xs text-slate-500">
                    Все предложенные правки сначала появятся здесь в виде построчного diff — ничего не записывается на диск без вашего подтверждения.
                  </p>
                </div>
              </div>
            </div>
          )}
        </section>
      </div>
    </div>
  );
};
