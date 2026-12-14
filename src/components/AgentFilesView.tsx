import React, { useEffect, useState } from 'react';
import { FilePlus2, FileText, History, RotateCcw, Save } from 'lucide-react';
import { AgentProject, validateAgentPath } from '../utils/agentEngine';

interface AgentFilesViewProps {
  project: AgentProject;
  onAddOrUpdateFile: (path: string, content: string) => Promise<void>;
  onRollbackEntry: (entryId: string) => Promise<void>;
}

export const AgentFilesView: React.FC<AgentFilesViewProps> = ({
  project,
  onAddOrUpdateFile,
  onRollbackEntry,
}) => {
  const filePaths = Object.keys(project.files).sort();
  const [selectedPath, setSelectedPath] = useState<string>(filePaths[0] || '');
  const [editorText, setEditorText] = useState<string>(
    filePaths[0] ? project.files[filePaths[0]] : ''
  );
  const [newFilePath, setNewFilePath] = useState('');
  const [fileError, setFileError] = useState<string | null>(null);

  useEffect(() => {
    if (!selectedPath || !(selectedPath in project.files)) {
      const first = Object.keys(project.files).sort()[0] || '';
      setSelectedPath(first);
      setEditorText(first ? project.files[first] : '');
    } else {
      setEditorText(project.files[selectedPath]);
    }
  }, [project.id, project.files, selectedPath]);

  const handleSelectFile = (filePath: string) => {
    setFileError(null);
    setSelectedPath(filePath);
    setEditorText(project.files[filePath] ?? '');
  };

  const handleCreateFile = async (e: React.FormEvent) => {
    e.preventDefault();
    setFileError(null);
    try {
      const cleanPath = validateAgentPath(newFilePath);
      if (cleanPath in project.files) {
        setSelectedPath(cleanPath);
        setEditorText(project.files[cleanPath]);
        setNewFilePath('');
        return;
      }
      const starter = cleanPath.endsWith('.md')
        ? `# ${cleanPath.split('/').pop()}\n\n`
        : '';
      await onAddOrUpdateFile(cleanPath, starter);
      setSelectedPath(cleanPath);
      setEditorText(starter);
      setNewFilePath('');
    } catch (err) {
      setFileError(err instanceof Error ? err.message : 'Недопустимый путь файла.');
    }
  };

  const handleSaveCurrent = async () => {
    if (!selectedPath) {
      return;
    }
    setFileError(null);
    await onAddOrUpdateFile(selectedPath, editorText);
  };

  return (
    <div className="space-y-6">
      <div className="grid gap-6 lg:grid-cols-12">
        <section className="min-w-0 space-y-4 rounded-xl border border-slate-200 bg-white p-4 lg:col-span-5">
          <div className="flex items-center gap-2">
            <FileText className="h-4 w-4 text-teal-700 shrink-0" />
            <h2 className="text-sm font-semibold text-slate-900">Файлы проекта ({filePaths.length})</h2>
          </div>

          <form onSubmit={handleCreateFile} className="space-y-2 border-b border-slate-100 pb-3">
            <div className="flex gap-2">
              <input
                type="text"
                value={newFilePath}
                onChange={(e) => setNewFilePath(e.target.value)}
                placeholder="Docs/Заметки.md"
                aria-label="Путь нового файла"
                className="min-w-0 flex-1 rounded-lg border border-slate-300 px-2.5 py-1.5 font-mono text-xs focus:border-teal-700 focus:outline-none"
              />
              <button
                type="submit"
                className="inline-flex items-center gap-1.5 rounded-lg bg-slate-900 px-3 py-1.5 text-xs font-medium text-white hover:bg-slate-800 whitespace-nowrap shrink-0"
              >
                <FilePlus2 className="h-3.5 w-3.5" />
                Создать
              </button>
            </div>
            {fileError && <p className="text-xs text-rose-700">{fileError}</p>}
          </form>

          <ul className="max-h-80 space-y-1 overflow-y-auto">
            {filePaths.map((filePath) => (
              <li key={filePath}>
                <button
                  type="button"
                  onClick={() => handleSelectFile(filePath)}
                  className={`w-full truncate rounded-lg px-2.5 py-1.5 text-left font-mono text-xs transition-colors ${
                    selectedPath === filePath
                      ? 'bg-teal-50 font-semibold text-teal-900'
                      : 'text-slate-700 hover:bg-slate-50'
                  }`}
                >
                  {filePath}
                </button>
              </li>
            ))}
          </ul>
        </section>

        <section className="min-w-0 space-y-3 rounded-xl border border-slate-200 bg-white p-4 lg:col-span-7">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="min-w-0 truncate font-mono text-xs font-semibold text-slate-900">
              {selectedPath || 'Выберите или создайте файл'}
            </div>
            {selectedPath && (
              <button
                type="button"
                onClick={handleSaveCurrent}
                className="inline-flex items-center gap-1.5 rounded-lg bg-teal-700 px-3 py-1.5 text-xs font-medium text-white hover:bg-teal-800 whitespace-nowrap shrink-0"
              >
                <Save className="h-3.5 w-3.5" />
                Сохранить файл
              </button>
            )}
          </div>

          <textarea
            aria-label="Содержимое файла"
            rows={14}
            disabled={!selectedPath}
            value={editorText}
            onChange={(e) => setEditorText(e.target.value)}
            className="w-full rounded-lg border border-slate-300 bg-slate-50 p-3 font-mono text-xs text-slate-900 focus:border-teal-700 focus:bg-white focus:outline-none disabled:opacity-60"
          />
        </section>
      </div>

      <section className="rounded-xl border border-slate-200 bg-white p-5">
        <div className="flex items-center gap-2">
          <History className="h-4 w-4 text-teal-700 shrink-0" />
          <h2 className="text-sm font-semibold text-slate-900">
            Журнал применённых правок ({project.history.length})
          </h2>
        </div>

        {project.history.length === 0 ? (
          <p className="mt-2 text-xs text-slate-500">
            Применённые через Gemini API изменения появятся здесь с возможностью безопасного отката.
          </p>
        ) : (
          <ul className="mt-3 divide-y divide-slate-100">
            {project.history.map((entry) => (
              <li key={entry.id} className="flex flex-wrap items-center justify-between gap-3 py-3">
                <div className="min-w-0">
                  <div className="truncate text-sm font-medium text-slate-900">{entry.summary}</div>
                  <div className="mt-0.5 font-mono text-xs text-slate-500 tabular-nums">
                    {new Date(entry.timestamp).toLocaleString('ru-RU')} · файлов: {entry.changes.length} ·{' '}
                    {entry.status === 'applied' ? 'Применён' : 'Откачен'}
                  </div>
                </div>
                {entry.status === 'applied' && entry.changes.length > 0 && (
                  <button
                    type="button"
                    onClick={() => onRollbackEntry(entry.id)}
                    className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50 shrink-0"
                  >
                    <RotateCcw className="h-3.5 w-3.5" />
                    Откатить
                  </button>
                )}
              </li>
            ))}
          </ul>
        )}
      </section>
    </div>
  );
};
