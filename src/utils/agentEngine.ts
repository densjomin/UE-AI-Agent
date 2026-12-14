export type AllowedRoot = 'Docs' | 'Source' | 'Config' | 'Scripts';

export const ALLOWED_EXTENSIONS: Record<AllowedRoot, string[]> = {
  Docs: ['.txt', '.md'],
  Source: ['.cpp', '.c', '.h', '.hpp', '.inl', '.cs', '.py', '.js', '.ts'],
  Config: ['.ini', '.json', '.toml'],
  Scripts: ['.py'],
};

const WINDOWS_RESERVED_RE = /^(?:CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³])$/i;
const SENSITIVE_CONTENT_RE = /BEGIN [A-Z ]*PRIVATE KEY|(?:password|secret|token|api[_-]?key)["']?\s*[:=]\s*["']?\S{8,}/i;
export const CONTEXT_FILE_LIMIT = 512 * 1024;

export type ProjectFileMap = Record<string, string>;

export interface AgentPatchChange {
  path: string;
  content: string;
}

export interface AgentPatchResponse {
  summary: string;
  planSteps: string[];
  buildRecommended: boolean;
  changes: AgentPatchChange[];
}

export interface DiffLine {
  kind: 'context' | 'add' | 'remove';
  text: string;
}

export interface AgentPreviewItem {
  path: string;
  action: 'create' | 'update' | 'unchanged';
  beforeHash: string | null;
  afterHash: string;
  diff: DiffLine[];
  newContent: string;
}

export interface AgentPatchPreview {
  task: string;
  summary: string;
  planSteps: string[];
  buildRecommended: boolean;
  items: AgentPreviewItem[];
  baseline: Record<string, string | null>;
}

export interface AgentHistoryRecord {
  id: string;
  task: string;
  summary: string;
  status: 'applied' | 'rolled_back';
  timestamp: string;
  buildRecommended: boolean;
  changes: {
    path: string;
    before: string | null;
    after: string;
    beforeHash: string | null;
    afterHash: string;
  }[];
}

export interface AgentProject {
  id: string;
  name: string;
  localPathHint: string;
  isDemo?: boolean;
  files: ProjectFileMap;
  history: AgentHistoryRecord[];
  updatedAt: string;
}

export async function sha256Hex(input: string | Uint8Array): Promise<string> {
  const bytes = typeof input === 'string' ? new TextEncoder().encode(input) : input;
  const copy = new Uint8Array(bytes.byteLength);
  copy.set(bytes);
  const digest = await globalThis.crypto.subtle.digest('SHA-256', copy.buffer);
  return Array.from(new Uint8Array(digest))
    .map((b) => b.toString(16).padStart(2, '0'))
    .join('');
}

export function validateAgentPath(rawPath: string): string {
  if (typeof rawPath !== 'string' || rawPath !== rawPath.normalize('NFC')) {
    throw new Error(`Недопустимый формат пути: ${rawPath}`);
  }
  const clean = rawPath.replace(/\\/g, '/').trim();
  if (!clean || clean.startsWith('/') || /^[a-zA-Z]:/.test(clean)) {
    throw new Error(`Абсолютные пути запрещены: ${rawPath}`);
  }
  const parts = clean.split('/');
  for (const part of parts) {
    if (
      !part ||
      part === '.' ||
      part === '..' ||
      part.toLowerCase() === '.git' ||
      part.endsWith('.') ||
      part.endsWith(' ') ||
      part.length > 120 ||
      /[<>:"\\|?*\x00-\x1f]/.test(part) ||
      WINDOWS_RESERVED_RE.test(part.split('.')[0])
    ) {
      throw new Error(`Небезопасный путь: ${rawPath}`);
    }
  }
  if (parts.length < 2) {
    throw new Error(`Файл должен находиться внутри Docs, Source, Config или Scripts: ${rawPath}`);
  }
  const root = parts[0] as AllowedRoot;
  if (!(root in ALLOWED_EXTENSIONS)) {
    throw new Error(`Папка "${parts[0]}" не разрешена: ${rawPath}`);
  }
  const filename = parts[parts.length - 1];
  const dot = filename.lastIndexOf('.');
  const ext = dot >= 0 ? filename.slice(dot).toLowerCase() : '';
  if (!ALLOWED_EXTENSIONS[root].includes(ext)) {
    throw new Error(`Недопустимое расширение "${ext || '(нет)'}": ${rawPath}`);
  }
  return parts.join('/');
}

export function filterSafeContextFiles(projectFiles: ProjectFileMap): {
  safeFiles: ProjectFileMap;
  included: string[];
  excluded: { path: string; reason: string }[];
} {
  const safeFiles: ProjectFileMap = {};
  const included: string[] = [];
  const excluded: { path: string; reason: string }[] = [];

  for (const rawPath of Object.keys(projectFiles).sort()) {
    const clean = rawPath.replace(/\\/g, '/');
    const parts = clean.split('/');
    if (parts.some((p) => p.startsWith('.') || p.startsWith('_'))) {
      excluded.push({ path: clean, reason: 'Служебная или скрытая папка/файл' });
      continue;
    }

    const isUproject = !clean.includes('/') && clean.toLowerCase().endsWith('.uproject');
    const isAgents = clean === 'AGENTS.md';
    const root = parts[0] as AllowedRoot;
    const inAllowedFolder =
      parts.length >= 2 &&
      (root === 'Docs' || root === 'Source' || root === 'Config' || root === 'Scripts') &&
      ALLOWED_EXTENSIONS[root].some((ext) => clean.toLowerCase().endsWith(ext));

    if (!isUproject && !isAgents && !inAllowedFolder) {
      excluded.push({ path: clean, reason: 'Вне Docs / Source / Config / Scripts / *.uproject' });
      continue;
    }

    const content = projectFiles[rawPath];
    if (content.includes('\0')) {
      excluded.push({ path: clean, reason: 'Бинарный файл' });
      continue;
    }
    if (new TextEncoder().encode(content).byteLength > CONTEXT_FILE_LIMIT) {
      excluded.push({ path: clean, reason: 'Файл больше 512 КиБ' });
      continue;
    }
    if (SENSITIVE_CONTENT_RE.test(content)) {
      excluded.push({ path: clean, reason: 'Обнаружены признаки секрета' });
      continue;
    }

    safeFiles[clean] = content;
    included.push(clean);
  }

  return { safeFiles, included, excluded };
}

export function computeSimpleDiff(beforeText: string | null, afterText: string): DiffLine[] {
  const beforeLines = beforeText === null ? [] : beforeText.replace(/\r\n/g, '\n').split('\n');
  const afterLines = afterText.replace(/\r\n/g, '\n').split('\n');
  if (beforeText === afterText) {
    return afterLines.slice(0, 12).map((text) => ({ kind: 'context', text }));
  }

  const result: DiffLine[] = [];
  let i = 0;
  let j = 0;
  while (i < beforeLines.length || j < afterLines.length) {
    if (i < beforeLines.length && j < afterLines.length && beforeLines[i] === afterLines[j]) {
      result.push({ kind: 'context', text: beforeLines[i] });
      i++;
      j++;
    } else {
      const lookAheadAfter = beforeLines[i] !== undefined ? afterLines.indexOf(beforeLines[i], j) : -1;
      const lookAheadBefore = afterLines[j] !== undefined ? beforeLines.indexOf(afterLines[j], i) : -1;

      if (lookAheadAfter !== -1 && (lookAheadBefore === -1 || lookAheadAfter - j <= lookAheadBefore - i)) {
        while (j < lookAheadAfter) {
          result.push({ kind: 'add', text: afterLines[j++] });
        }
      } else if (lookAheadBefore !== -1) {
        while (i < lookAheadBefore) {
          result.push({ kind: 'remove', text: beforeLines[i++] });
        }
      } else {
        if (i < beforeLines.length) {
          result.push({ kind: 'remove', text: beforeLines[i++] });
        }
        if (j < afterLines.length) {
          result.push({ kind: 'add', text: afterLines[j++] });
        }
      }
    }
  }
  return result;
}

export async function buildPatchPreview(
  task: string,
  response: AgentPatchResponse,
  currentFiles: ProjectFileMap
): Promise<AgentPatchPreview> {
  const items: AgentPreviewItem[] = [];
  const baseline: Record<string, string | null> = {};

  for (const ch of response.changes) {
    const safePath = validateAgentPath(ch.path);
    if (ch.content.includes('\0')) {
      throw new Error(`Файл ${safePath} содержит нулевые байты.`);
    }
    const oldText = safePath in currentFiles ? currentFiles[safePath] : null;
    const beforeHash = oldText !== null ? await sha256Hex(oldText) : null;
    const afterHash = await sha256Hex(ch.content);
    baseline[safePath] = beforeHash;

    items.push({
      path: safePath,
      action: oldText === null ? 'create' : oldText === ch.content ? 'unchanged' : 'update',
      beforeHash,
      afterHash,
      diff: computeSimpleDiff(oldText, ch.content),
      newContent: ch.content,
    });
  }

  return {
    task,
    summary: response.summary,
    planSteps: response.planSteps,
    buildRecommended: response.buildRecommended,
    items,
    baseline,
  };
}

export async function applyAgentPatch(
  preview: AgentPatchPreview,
  currentFiles: ProjectFileMap
): Promise<{ nextFiles: ProjectFileMap; record: AgentHistoryRecord }> {
  const nextFiles: ProjectFileMap = { ...currentFiles };
  const changes: AgentHistoryRecord['changes'] = [];

  for (const item of preview.items) {
    const curText = item.path in currentFiles ? currentFiles[item.path] : null;
    const curHash = curText !== null ? await sha256Hex(curText) : null;
    if (curHash !== preview.baseline[item.path]) {
      throw new Error(`Файл «${item.path}» изменился до применения. Повторите генерацию.`);
    }
    if (curText !== item.newContent) {
      changes.push({
        path: item.path,
        before: curText,
        after: item.newContent,
        beforeHash: curHash,
        afterHash: item.afterHash,
      });
      nextFiles[item.path] = item.newContent;
    }
  }

  const now = new Date();
  const id = `${now.toISOString().replace(/[:.]/g, '-')}-${Math.random().toString(16).slice(2, 8)}`;

  return {
    nextFiles,
    record: {
      id,
      task: preview.task,
      summary: preview.summary,
      status: 'applied',
      timestamp: now.toISOString(),
      buildRecommended: preview.buildRecommended,
      changes,
    },
  };
}

export async function rollbackAgentPatch(
  record: AgentHistoryRecord,
  currentFiles: ProjectFileMap
): Promise<{ nextFiles: ProjectFileMap; updatedRecord: AgentHistoryRecord }> {
  if (record.status !== 'applied' || record.changes.length === 0) {
    throw new Error('Нет изменений для отката.');
  }

  const nextFiles: ProjectFileMap = { ...currentFiles };
  for (const ch of record.changes) {
    const curText = ch.path in currentFiles ? currentFiles[ch.path] : null;
    const curHash = curText !== null ? await sha256Hex(curText) : null;
    if (curHash !== ch.afterHash) {
      throw new Error(`Файл «${ch.path}» был изменён вручную. Откат остановлен.`);
    }
  }

  for (const ch of record.changes) {
    if (ch.before === null) {
      delete nextFiles[ch.path];
    } else {
      nextFiles[ch.path] = ch.before;
    }
  }

  return {
    nextFiles,
    updatedRecord: { ...record, status: 'rolled_back' },
  };
}

export function createInitialAgentProjects(): AgentProject[] {
  return [
    {
      id: 'demo-ue58',
      name: 'Демо-проект UE 5.8',
      localPathHint: 'C:\\Users\\user\\Documents\\Unreal Projects\\DemoProject',
      isDemo: true,
      updatedAt: new Date().toISOString(),
      files: {
        'Docs/Архитектура.md': '# Архитектура проекта\n\nПрототип на Unreal Engine 5.8.\n',
        'Source/PlayerStats.h': '#pragma once\n\nstruct FPlayerStats\n{\n    float Health = 100.0f;\n    float Stamina = 100.0f;\n};\n',
        'Config/DefaultGame.ini': '[/Script/EngineSettings.GeneralProjectSettings]\nProjectName=DemoProject\n',
      },
      history: [],
    },
  ];
}
