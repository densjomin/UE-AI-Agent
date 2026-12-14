import React, { useEffect, useRef, useState } from 'react';
import { Download, FolderOpen, Plus } from 'lucide-react';
import {
  AgentPatchPreview,
  AgentPatchResponse,
  AgentProject,
  applyAgentPatch,
  buildPatchPreview,
  createInitialAgentProjects,
  filterSafeContextFiles,
  rollbackAgentPatch,
} from './utils/agentEngine';
import {
  DiskDirectoryBinding,
  pickLocalDirectoryReadWrite,
  readFilesFromFileList,
  supportsDirectoryPicker,
  writeFilesToDiskHandle,
} from './utils/localFolderBridge';
import { AgentWorkspaceView } from './components/AgentWorkspaceView';
import { DesktopExportView } from './components/DesktopExportView';
import { AgentFilesView } from './components/AgentFilesView';

type ActiveTab = 'agent' | 'windows' | 'files';

const STORAGE_KEY = 'ue_ai_agent_projects_v1';
const ACTIVE_PROJECT_KEY = 'ue_ai_agent_active_v1';

function pluralizeRu(count: number, one: string, few: string, many: string): string {
  const mod100 = count % 100;
  const mod10 = count % 10;
  if (mod100 >= 11 && mod100 <= 19) return `${count} ${many}`;
  if (mod10 === 1) return `${count} ${one}`;
  if (mod10 >= 2 && mod10 <= 4) return `${count} ${few}`;
  return `${count} ${many}`;
}

function loadInitialProjects(): AgentProject[] {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (raw) {
      const parsed = JSON.parse(raw) as AgentProject[];
      if (Array.isArray(parsed) && parsed.length > 0) {
        return parsed;
      }
    }
  } catch {
    // Fallback to starter project
  }
  return createInitialAgentProjects();
}

export default function App() {
  const [projects, setProjects] = useState<AgentProject[]>(loadInitialProjects);
  const [activeProjectId, setActiveProjectId] = useState<string>(() => {
    const saved = localStorage.getItem(ACTIVE_PROJECT_KEY);
    return saved || loadInitialProjects()[0].id;
  });
  const [activeTab, setActiveTab] = useState<ActiveTab>('agent');

  const [isLoading, setIsLoading] = useState(false);
  const [pendingPreview, setPendingPreview] = useState<AgentPatchPreview | null>(null);
  const [aiError, setAiError] = useState<string | null>(null);
  const [lastSuccess, setLastSuccess] = useState<string | null>(null);
  const [promptHistory, setPromptHistory] = useState<string[]>([]);

  const [showNewProjectForm, setShowNewProjectForm] = useState(false);
  const [newProjectName, setNewProjectName] = useState('');
  const [newProjectPathHint, setNewProjectPathHint] = useState('D:\\Unreal Projects\\MyGame');

  const [diskBindings, setDiskBindings] = useState<Record<string, DiskDirectoryBinding>>({});
  const fallbackDirInputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(projects));
    } catch {
      // Ignore storage quota errors
    }
  }, [projects]);

  useEffect(() => {
    localStorage.setItem(ACTIVE_PROJECT_KEY, activeProjectId);
  }, [activeProjectId]);

  const activeProject = projects.find((p) => p.id === activeProjectId) || projects[0];
  const activeDiskBinding = diskBindings[activeProject.id];

  const updateProject = (projectId: string, updater: (prev: AgentProject) => AgentProject) => {
    setProjects((prev) => prev.map((p) => (p.id === projectId ? updater(p) : p)));
  };

  const handleConnectFolder = async () => {
    setAiError(null);
    if (supportsDirectoryPicker()) {
      try {
        const { binding, files } = await pickLocalDirectoryReadWrite();
        const id = `disk-${Date.now()}`;
        const created: AgentProject = {
          id,
          name: binding.folderName,
          localPathHint: `D:\\Unreal Projects\\${binding.folderName}`,
          files,
          history: [],
          updatedAt: new Date().toISOString(),
        };
        setProjects((prev) => [created, ...prev]);
        setDiskBindings((prev) => ({ ...prev, [id]: binding }));
        setActiveProjectId(id);
        setPendingPreview(null);
        setLastSuccess(`Папка «${binding.folderName}» подключена с прямым доступом к файлам.`);
        return;
      } catch (err) {
        if (err instanceof DOMException && err.name === 'AbortError') {
          return;
        }
      }
    }
    fallbackDirInputRef.current?.click();
  };

  const handleFallbackDirectorySelected = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const fileList = e.target.files;
    if (!fileList || fileList.length === 0) {
      return;
    }
    const { folderName, files } = await readFilesFromFileList(fileList);
    const id = `local-${Date.now()}`;
    const created: AgentProject = {
      id,
      name: folderName,
      localPathHint: `D:\\Unreal Projects\\${folderName}`,
      files,
      history: [],
      updatedAt: new Date().toISOString(),
    };
    setProjects((prev) => [created, ...prev]);
    setActiveProjectId(id);
    setPendingPreview(null);
    setLastSuccess(`Загружена папка «${folderName}» (${Object.keys(files).length} файлов).`);
    e.target.value = '';
  };

  const handleCreateProjectProfile = (e: React.FormEvent) => {
    e.preventDefault();
    const cleanName = newProjectName.trim();
    if (!cleanName) {
      return;
    }
    const id = `proj-${Date.now()}`;
    const created: AgentProject = {
      id,
      name: cleanName,
      localPathHint: newProjectPathHint.trim() || `D:\\Unreal Projects\\${cleanName}`,
      files: {
        'Docs/Архитектура.md': `# ${cleanName}\n\nПрофиль проекта Unreal Engine 5.8.\n`,
      },
      history: [],
      updatedAt: new Date().toISOString(),
    };
    setProjects((prev) => [created, ...prev]);
    setActiveProjectId(id);
    setNewProjectName('');
    setShowNewProjectForm(false);
    setPendingPreview(null);
    setAiError(null);
    setLastSuccess(`Создан профиль проекта «${cleanName}».`);
  };

  const handleSubmitTask = async (task: string, allowBuild: boolean) => {
    setAiError(null);
    setLastSuccess(null);
    setIsLoading(true);
    setPromptHistory((prev) => [task, ...prev.filter((p) => p !== task)].slice(0, 6));

    try {
      const { safeFiles } = filterSafeContextFiles(activeProject.files);
      const res = await fetch('/api/ai/patch', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          projectName: activeProject.name,
          task,
          allowBuild,
          files: safeFiles,
        }),
      });
      const payload = (await res.json()) as AgentPatchResponse & { error?: string };
      if (!res.ok) {
        throw new Error(payload.error || `Ошибка сервера (${res.status}).`);
      }
      const preview = await buildPatchPreview(task, payload, activeProject.files);
      setPendingPreview(preview);
    } catch (err) {
      setAiError(err instanceof Error ? err.message : 'Не удалось получить ответ от Gemini API.');
    } finally {
      setIsLoading(false);
    }
  };

  const handleApplyPreview = async () => {
    if (!pendingPreview) {
      return;
    }
    setAiError(null);
    try {
      const { nextFiles, record } = await applyAgentPatch(pendingPreview, activeProject.files);
      if (activeDiskBinding) {
        const diskUpdates: Record<string, string | null> = {};
        for (const ch of record.changes) {
          diskUpdates[ch.path] = ch.after;
        }
        await writeFilesToDiskHandle(activeDiskBinding.handle, diskUpdates);
      }
      updateProject(activeProject.id, (prev) => ({
        ...prev,
        files: nextFiles,
        history: [record, ...prev.history],
        updatedAt: new Date().toISOString(),
      }));
      setPendingPreview(null);
      setLastSuccess(`Изменения применены (${record.changes.length} файлов).`);
    } catch (err) {
      setAiError(err instanceof Error ? err.message : 'Не удалось применить изменения.');
    }
  };

  const handleRollbackEntry = async (entryId: string) => {
    setAiError(null);
    setLastSuccess(null);
    const entry = activeProject.history.find((h) => h.id === entryId);
    if (!entry) {
      return;
    }
    try {
      const { nextFiles, updatedRecord } = await rollbackAgentPatch(entry, activeProject.files);
      if (activeDiskBinding) {
        const diskUpdates: Record<string, string | null> = {};
        for (const ch of entry.changes) {
          diskUpdates[ch.path] = ch.before;
        }
        await writeFilesToDiskHandle(activeDiskBinding.handle, diskUpdates);
      }
      updateProject(activeProject.id, (prev) => ({
        ...prev,
        files: nextFiles,
        history: prev.history.map((h) => (h.id === entryId ? updatedRecord : h)),
        updatedAt: new Date().toISOString(),
      }));
      setLastSuccess('Изменения безопасно откачены к предыдущему состоянию.');
    } catch (err) {
      setAiError(err instanceof Error ? err.message : 'Не удалось откатить изменения.');
    }
  };

  const handleRollbackLatest = async () => {
    const latest = activeProject.history.find((h) => h.status === 'applied' && h.changes.length > 0);
    if (latest) {
      await handleRollbackEntry(latest.id);
    }
  };

  const handleAddOrUpdateFile = async (filePath: string, content: string) => {
    if (activeDiskBinding) {
      await writeFilesToDiskHandle(activeDiskBinding.handle, { [filePath]: content });
    }
    updateProject(activeProject.id, (prev) => ({
      ...prev,
      files: { ...prev.files, [filePath]: content },
      updatedAt: new Date().toISOString(),
    }));
    setLastSuccess(`Файл ${filePath} сохранён в проект.`);
  };

  const navItems: { id: ActiveTab; label: string }[] = [
    { id: 'agent', label: 'Агент и чат' },
    { id: 'windows', label: 'Для Windows' },
    { id: 'files', label: 'Файлы' },
  ];

  return (
    <div className="min-h-screen bg-slate-50 text-slate-900">
      <header className="border-b border-slate-200 bg-white">
        <div className="mx-auto flex max-w-[1440px] items-center justify-between gap-8 px-4 py-3.5 sm:px-6">
          <a
            href="#agent"
            onClick={(e) => {
              e.preventDefault();
              setActiveTab('agent');
            }}
            className="text-base font-bold tracking-tight text-slate-900 whitespace-nowrap shrink-0"
          >
            UE AI Agent
          </a>

          <nav aria-label="Основная навигация" className="hidden items-center gap-6 md:flex">
            {navItems.map((item) => (
              <button
                key={item.id}
                type="button"
                onClick={() => setActiveTab(item.id)}
                className={`border-b-2 py-1 text-sm font-medium transition-colors whitespace-nowrap shrink-0 ${
                  activeTab === item.id
                    ? 'border-teal-700 text-slate-900'
                    : 'border-transparent text-slate-600 hover:text-slate-900'
                }`}
              >
                {item.label}
              </button>
            ))}
          </nav>

          <div className="shrink-0">
            <button
              type="button"
              onClick={() => setActiveTab('windows')}
              className="inline-flex items-center gap-2 rounded-lg bg-teal-700 px-3.5 py-2 text-xs font-medium text-white transition-colors hover:bg-teal-800 whitespace-nowrap shrink-0"
            >
              <Download className="h-3.5 w-3.5" />
              Скачать для Windows
            </button>
          </div>
        </div>

        <nav aria-label="Мобильная навигация" className="flex gap-5 overflow-x-auto border-t border-slate-100 px-4 py-2 md:hidden">
          {navItems.map((item) => (
            <button
              key={item.id}
              type="button"
              onClick={() => setActiveTab(item.id)}
              className={`text-xs font-medium whitespace-nowrap shrink-0 ${
                activeTab === item.id ? 'font-semibold text-teal-800' : 'text-slate-600'
              }`}
            >
              {item.label}
            </button>
          ))}
        </nav>
      </header>

      <div className="mx-auto grid max-w-[1440px] gap-6 px-4 py-6 sm:px-6 lg:grid-cols-12">
        <aside className="min-w-0 space-y-4 lg:col-span-3">
          <div className="rounded-xl border border-slate-200 bg-white p-4">
            <div className="flex items-center justify-between gap-2">
              <h2 className="text-xs font-semibold text-slate-500">Проекты</h2>
              <button
                type="button"
                onClick={() => setShowNewProjectForm((v) => !v)}
                className="inline-flex items-center gap-1 text-xs font-medium text-teal-700 hover:text-teal-800 whitespace-nowrap shrink-0"
              >
                <Plus className="h-3.5 w-3.5" />
                Новый
              </button>
            </div>

            {showNewProjectForm && (
              <form onSubmit={handleCreateProjectProfile} className="mt-3 space-y-2 border-t border-slate-100 pt-3">
                <input
                  type="text"
                  value={newProjectName}
                  onChange={(e) => setNewProjectName(e.target.value)}
                  placeholder="Название проекта"
                  aria-label="Название нового проекта"
                  className="w-full rounded-lg border border-slate-300 px-2.5 py-1.5 text-xs focus:border-teal-700 focus:outline-none"
                />
                <input
                  type="text"
                  value={newProjectPathHint}
                  onChange={(e) => setNewProjectPathHint(e.target.value)}
                  placeholder="Путь на ПК (для Windows)"
                  aria-label="Путь к проекту на ПК"
                  className="w-full rounded-lg border border-slate-300 px-2.5 py-1.5 font-mono text-xs focus:border-teal-700 focus:outline-none"
                />
                <button
                  type="submit"
                  className="w-full rounded-lg bg-slate-900 px-3 py-1.5 text-xs font-medium text-white hover:bg-slate-800"
                >
                  Добавить проект
                </button>
              </form>
            )}

            <ul className="mt-3 space-y-1.5">
              {projects.map((proj) => {
                const isActive = proj.id === activeProject.id;
                return (
                  <li key={proj.id}>
                    <button
                      type="button"
                      onClick={() => {
                        setActiveProjectId(proj.id);
                        setPendingPreview(null);
                        setAiError(null);
                      }}
                      className={`w-full rounded-lg px-3 py-2 text-left transition-colors ${
                        isActive ? 'bg-teal-50 text-teal-900' : 'text-slate-700 hover:bg-slate-50'
                      }`}
                    >
                      <div className="truncate text-sm font-medium">{proj.name}</div>
                      <div className="mt-0.5 truncate font-mono text-xs text-slate-500 tabular-nums">
                        {pluralizeRu(Object.keys(proj.files).length, 'файл', 'файла', 'файлов')} ·{' '}
                        {pluralizeRu(proj.history.length, 'правка', 'правки', 'правок')}
                      </div>
                    </button>
                  </li>
                );
              })}
            </ul>

            <div className="mt-4 border-t border-slate-100 pt-3">
              <input
                ref={fallbackDirInputRef}
                type="file"
                webkitdirectory="true"
                multiple
                className="hidden"
                tabIndex={-1}
                aria-hidden="true"
                onChange={handleFallbackDirectorySelected}
              />
              <button
                type="button"
                onClick={handleConnectFolder}
                className="inline-flex w-full items-center justify-center gap-2 rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs font-medium text-slate-800 transition-colors hover:bg-slate-50 whitespace-nowrap"
              >
                <FolderOpen className="h-4 w-4 text-slate-600" />
                Подключить папку с ПК
              </button>
            </div>
          </div>
        </aside>

        <main className="min-w-0 lg:col-span-9">
          {activeTab === 'agent' && (
            <AgentWorkspaceView
              project={activeProject}
              isDiskConnected={Boolean(activeDiskBinding)}
              isLoading={isLoading}
              pendingPreview={pendingPreview}
              aiError={aiError}
              lastSuccess={lastSuccess}
              promptHistory={promptHistory}
              onSubmitTask={handleSubmitTask}
              onApplyPreview={handleApplyPreview}
              onCancelPreview={() => setPendingPreview(null)}
              onRollbackLast={handleRollbackLatest}
            />
          )}

          {activeTab === 'windows' && (
            <DesktopExportView
              project={activeProject}
              onBundleDownloaded={(fileName) => {
                setAiError(null);
                setLastSuccess(`Архив ${fileName} скачан.`);
              }}
            />
          )}

          {activeTab === 'files' && (
            <AgentFilesView
              project={activeProject}
              onAddOrUpdateFile={handleAddOrUpdateFile}
              onRollbackEntry={handleRollbackEntry}
            />
          )}
        </main>
      </div>
    </div>
  );
}
