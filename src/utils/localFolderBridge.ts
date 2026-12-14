import { ALLOWED_EXTENSIONS, AllowedRoot, ProjectFileMap } from './agentEngine';

export interface DiskDirectoryBinding {
  handle: FileSystemDirectoryHandle;
  folderName: string;
}

export function supportsDirectoryPicker(): boolean {
  return typeof window !== 'undefined' && 'showDirectoryPicker' in window;
}

function isAllowedProjectFile(relPath: string): boolean {
  const parts = relPath.split('/');
  if (parts.some((p) => p.startsWith('.') || p.startsWith('_'))) {
    return false;
  }
  if (parts.length === 1) {
    return relPath === 'AGENTS.md' || relPath.toLowerCase().endsWith('.uproject');
  }
  const root = parts[0] as AllowedRoot;
  if (!(root in ALLOWED_EXTENSIONS)) {
    return false;
  }
  const lower = relPath.toLowerCase();
  return ALLOWED_EXTENSIONS[root].some((ext) => lower.endsWith(ext));
}

async function walkDirectoryHandle(
  dirHandle: FileSystemDirectoryHandle,
  prefix: string,
  out: ProjectFileMap
): Promise<void> {
  for await (const [name, handle] of (dirHandle as unknown as AsyncIterable<[string, FileSystemHandle]>)) {
    if (name.startsWith('.') || name.startsWith('_')) {
      continue;
    }
    const rel = prefix ? `${prefix}/${name}` : name;
    if (handle.kind === 'directory') {
      if (prefix === '' && !(name in ALLOWED_EXTENSIONS)) {
        continue;
      }
      await walkDirectoryHandle(handle as FileSystemDirectoryHandle, rel, out);
    } else if (handle.kind === 'file' && isAllowedProjectFile(rel)) {
      const file = await (handle as FileSystemFileHandle).getFile();
      if (file.size <= 2 * 1024 * 1024) {
        const buf = new Uint8Array(await file.arrayBuffer());
        if (!buf.includes(0)) {
          out[rel] = new TextDecoder('utf-8').decode(buf);
        }
      }
    }
  }
}

export async function pickLocalDirectoryReadWrite(): Promise<{
  binding: DiskDirectoryBinding;
  files: ProjectFileMap;
}> {
  const picker = (window as unknown as { showDirectoryPicker: (opts?: { mode?: string }) => Promise<FileSystemDirectoryHandle> }).showDirectoryPicker;
  const handle = await picker({ mode: 'readwrite' });
  const files: ProjectFileMap = {};
  await walkDirectoryHandle(handle, '', files);
  return {
    binding: { handle, folderName: handle.name },
    files,
  };
}

export async function readFilesFromFileList(fileList: FileList): Promise<{
  folderName: string;
  files: ProjectFileMap;
}> {
  const files: ProjectFileMap = {};
  let folderName = 'Локальный проект';

  for (const file of Array.from(fileList)) {
    const rawRel = (file as File & { webkitRelativePath?: string }).webkitRelativePath || file.name;
    const parts = rawRel.split('/').filter(Boolean);
    if (parts.length > 1) {
      folderName = parts[0];
      const rel = parts.slice(1).join('/');
      if (isAllowedProjectFile(rel) && file.size <= 2 * 1024 * 1024) {
        const buf = new Uint8Array(await file.arrayBuffer());
        if (!buf.includes(0)) {
          files[rel] = new TextDecoder('utf-8').decode(buf);
        }
      }
    }
  }

  return { folderName, files };
}

export async function writeFilesToDiskHandle(
  rootHandle: FileSystemDirectoryHandle,
  updates: Record<string, string | null>
): Promise<void> {
  for (const [relPath, content] of Object.entries(updates)) {
    const parts = relPath.split('/');
    let dir = rootHandle;
    for (let i = 0; i < parts.length - 1; i++) {
      dir = await dir.getDirectoryHandle(parts[i], { create: content !== null });
    }
    const fileName = parts[parts.length - 1];
    if (content === null) {
      try {
        await dir.removeEntry(fileName);
      } catch {
        // Ignore if already absent
      }
    } else {
      const fileHandle = await dir.getFileHandle(fileName, { create: true });
      const writable = await fileHandle.createWritable();
      await writable.write(content);
      await writable.close();
    }
  }
}
