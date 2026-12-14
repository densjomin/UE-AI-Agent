import "dotenv/config";
import express from "express";
import type { Request, Response } from "express";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { GoogleGenAI, Type } from "@google/genai";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const PORT = Number(process.env.PORT || 3000);

const ALLOWED_ROOTS = new Set(["Docs", "Source", "Config", "Scripts"]);
const ALLOWED_EXT: Record<string, string[]> = {
  Docs: [".txt", ".md"],
  Source: [".cpp", ".c", ".h", ".hpp", ".inl", ".cs", ".py", ".js", ".ts"],
  Config: [".ini", ".json", ".toml"],
  Scripts: [".py"],
};
const RESERVED_WIN = /^(?:CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³])$/i;
const SENSITIVE_RE = /BEGIN [A-Z ]*PRIVATE KEY|(?:password|secret|token|api[_-]?key)["']?\s*[:=]\s*["']?\S{8,}/i;

function sanitizeTargetPath(rawPath: string): string {
  const clean = rawPath.replace(/\\/g, "/").trim();
  if (!clean || clean.startsWith("/") || /^[a-zA-Z]:/.test(clean)) {
    throw new Error(`Недопустимый абсолютный путь: ${rawPath}`);
  }
  const parts = clean.split("/");
  for (const part of parts) {
    if (
      !part ||
      part === "." ||
      part === ".." ||
      part.toLowerCase() === ".git" ||
      part.endsWith(".") ||
      part.endsWith(" ") ||
      part.length > 120 ||
      /[<>:"\\|?*\x00-\x1f]/.test(part) ||
      RESERVED_WIN.test(part.split(".")[0])
    ) {
      throw new Error(`Небезопасный путь: ${rawPath}`);
    }
  }
  if (parts.length < 2 || !ALLOWED_ROOTS.has(parts[0])) {
    throw new Error(`Файл должен находиться в Docs, Source, Config или Scripts: ${rawPath}`);
  }
  const filename = parts[parts.length - 1];
  const dot = filename.lastIndexOf(".");
  const ext = dot >= 0 ? filename.slice(dot).toLowerCase() : "";
  if (!ALLOWED_EXT[parts[0]].includes(ext)) {
    throw new Error(`Недопустимое расширение файла: ${rawPath}`);
  }
  return parts.join("/");
}

interface PatchRequestBody {
  projectName?: string;
  task?: string;
  allowBuild?: boolean;
  files?: Record<string, string>;
}

const app = express();
app.use(express.json({ limit: "4mb" }));

app.post("/api/ai/patch", async (req: Request, res: Response) => {
  const apiKey = process.env.GEMINI_API_KEY;
  if (!apiKey) {
    res.status(503).json({
      error: "Серверный ключ GEMINI_API_KEY не настроен. Проверьте Secrets или переменные окружения.",
    });
    return;
  }

  const body = (req.body || {}) as PatchRequestBody;
  const projectName = typeof body.projectName === "string" ? body.projectName.trim() : "Project";
  const task = typeof body.task === "string" ? body.task.trim() : "";
  const allowBuild = Boolean(body.allowBuild);
  const incomingFiles = body.files && typeof body.files === "object" ? body.files : {};

  if (!task) {
    res.status(400).json({ error: "Опишите задачу перед отправкой." });
    return;
  }

  const safeContextEntries: string[] = [];
  for (const [rawPath, content] of Object.entries(incomingFiles)) {
    if (typeof content !== "string" || content.includes("\0") || SENSITIVE_RE.test(content)) {
      continue;
    }
    const clean = rawPath.replace(/\\/g, "/");
    if (clean.split("/").some((p) => p.startsWith(".") || p.startsWith("_"))) {
      continue;
    }
    safeContextEntries.push(`=== FILE: ${clean} ===\n${content.slice(0, 24000)}`);
  }

  const systemInstruction = [
    "Ты — старший разработчик Unreal Engine 5.8 и инженер по инструментам.",
    "Отвечай строго в формате JSON по заданной схеме.",
    "Предлагай только минимальные, точные и безопасные изменения файлов проекта.",
    "Все пути в changes должны начинаться строго с Docs/, Source/, Config/ или Scripts/.",
    "Никогда не используй '..', абсолютные пути, '.git' или удаление файлов.",
    "Для каждого изменяемого или нового файла возвращай ПОЛНОЕ итоговое содержимое UTF-8 в поле content.",
    "Пояснения summary и planSteps пиши на русском языке.",
  ].join("\n");

  const userPrompt = [
    `Проект: ${projectName}`,
    `Сборка UE 5.8 разрешена пользователем: ${allowBuild ? "Да" : "Нет"}`,
    `Задача пользователя: ${task}`,
    "",
    safeContextEntries.length > 0
      ? `Текущие безопасные файлы проекта:\n\n${safeContextEntries.join("\n\n")}`
      : "В проекте пока нет текстовых файлов.",
  ].join("\n");

  try {
    const ai = new GoogleGenAI({
      apiKey,
      httpOptions: {
        headers: {
          "User-Agent": "aistudio-build",
        },
      },
    });

    const response = await ai.models.generateContent({
      model: "gemini-4-hydrogen",
      contents: userPrompt,
      config: {
        systemInstruction,
        responseMimeType: "application/json",
        responseSchema: {
          type: Type.OBJECT,
          properties: {
            summary: {
              type: Type.STRING,
              description: "Краткое резюме предложенного решения на русском языке.",
            },
            planSteps: {
              type: Type.ARRAY,
              items: { type: Type.STRING },
              description: "Список из 1–5 коротких шагов, что будет сделано.",
            },
            buildRecommended: {
              type: Type.BOOLEAN,
              description: "Нужно ли собирать C++ в Unreal Engine 5.8 после применения патча.",
            },
            changes: {
              type: Type.ARRAY,
              items: {
                type: Type.OBJECT,
                properties: {
                  path: {
                    type: Type.STRING,
                    description: "Относительный путь внутри Docs/, Source/, Config/ или Scripts/.",
                  },
                  content: {
                    type: Type.STRING,
                    description: "Полное итоговое содержимое файла.",
                  },
                },
                required: ["path", "content"],
              },
              description: "Список создаваемых или обновляемых файлов.",
            },
          },
          required: ["summary", "planSteps", "buildRecommended", "changes"],
        },
      },
    });

    const rawText = (response.text ?? "").trim();
    if (!rawText) {
      res.status(502).json({ error: "Модель вернула пустой ответ." });
      return;
    }

    const parsed = JSON.parse(rawText) as {
      summary?: string;
      planSteps?: string[];
      buildRecommended?: boolean;
      changes?: { path: string; content: string }[];
    };

    const validatedChanges: { path: string; content: string }[] = [];
    for (const item of parsed.changes || []) {
      const safePath = sanitizeTargetPath(item.path);
      if (typeof item.content !== "string" || item.content.includes("\0")) {
        throw new Error(`Некорректное содержимое файла ${safePath}`);
      }
      validatedChanges.push({ path: safePath, content: item.content });
    }

    res.json({
      summary: parsed.summary || "Патч сформирован.",
      planSteps: Array.isArray(parsed.planSteps) ? parsed.planSteps : [],
      buildRecommended: Boolean(parsed.buildRecommended) && allowBuild,
      changes: validatedChanges,
    });
  } catch (err) {
    const message = err instanceof Error ? err.message : "Ошибка обращения к Gemini API.";
    res.status(500).json({ error: message });
  }
});

async function startServer() {
  if (process.env.NODE_ENV !== "production") {
    const { createServer: createViteServer } = await import("vite");
    const vite = await createViteServer({
      server: { middlewareMode: true },
      appType: "spa",
    });
    app.use(vite.middlewares);
  } else {
    const distDir = path.resolve(__dirname, "dist");
    app.use(express.static(distDir));
    app.get("*", (_req: Request, res: Response) => {
      res.sendFile(path.join(distDir, "index.html"));
    });
  }

  app.listen(PORT, "0.0.0.0", () => {
    console.log(`UE AI Agent server running on http://0.0.0.0:${PORT}`);
  });
}

startServer();
