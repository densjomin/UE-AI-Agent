# Журнал разработки и изменений (CHANGELOG)

Все заметные изменения, новые функции, улучшения безопасности и исправления ошибок в **UE AI Agent** фиксируются в этом файле.

Формат версий соответствует [Semantic Versioning](https://semver.org/lang/ru/): `MAJOR.MINOR.PATCH` (например, `1.0.0`).

---

## [В разработке / Идеи]

- *(Сюда записывайте запланированные доработки и идеи для следующих версий, прежде чем выпустить новый релиз.)*
- [ ] Шаблоны пользовательских документов и правил проекта (`templates/`).
- [ ] **Гибридный веб-поиск в чате (`ai_agent.py`):**
  - Сохранить текущее бесплатное локальное чтение ссылок из сообщения (URL) силами Python.
  - Добавить поддержку бесплатного ежемесячного Search API **Tavily** (ключ `TAVILY_API_KEY` в `.env`, через стандартный `urllib`) и опциональный `google_search` grounding для Paid Tier.
- [ ] **Встроенная база знаний разработчика UE 5.8 (Вариант 1 — компиляция в код `ai_agent.py`, Read-Only + SQLite FTS5 в RAM):**
  - **Исходники для разработчика (`knowledge/`):** хранение выверенных технических карточек в Markdown (структура с метаданными: тема, теги RU/EN, версия UE 5.8, источник; разбиение по заголовкам без разрыва блоков кода).
  - **Компиляция при сборке (`scripts/build_kb` → `src/utils/embeddedKnowledgeBase.ts` → `desktopAgentBundle.ts`):** валидация лимитов/дубликатов/секретов (`SENSITIVE_RE`), генерация токенов для `CamelCase` и `snake_case`, сжатие (`zlib` + Base64) и вшитие констант `BUILTIN_UE58_CORE` и `EMBEDDED_KB_B64` прямо в `ai_agent.py` (по аналогии с `UE_BRIDGE_PY_B64`).
  - **Поиск и подача в рантайме (`ai_agent.py`, без `pip install`, Python 3.10+):** распаковка индекса в SQLite `:memory:` с таблицей `kb_fts` (`FTS5` / BM25) при запуске, галочка «Справочник UE 5.8 (встроенный)» (вкл. по умолчанию, сохранение в `settings.json`), автоматическая выборка топ-3–5 карточек в `Plan`/`Code` (в рамках бюджета токенов) и read-only инструмент `kb_search` / `kb_read` в режиме `MCP`.
  - **Приоритет без блокировки знаний модели:** в системном промпте карточки задаются как уточняющий эталон для UE 5.8 (защита от устаревших API) в дополнение к файлам проекта и общим знаниям Gemini.

### План развития гибридного режима MCP (из технического разбора `v1.2.2`–`v1.2.3`)

**База, уже реализованная в `v1.2.0`–`v1.2.3` (первый контур MCP):**
- [x] Трёхрежимный переключатель `Plan (без кода)` | `Code (diff)` | `MCP (редактор)`, политики `confirm_writes` / `auto_scene` (`mcp_max_steps = 15`, до `30`), кнопка **«Стоп»**, индикатор `bridge_status_var` (`мост v2.4 :порт`) и авто-обновление ревизии моста.
- [x] Цикл Gemini Function Calling (`request_gemini_mcp_loop` поверх `v1beta`) с сохранением `thoughtSignature`/`thought`, передачей скриншотов как `inlineData`, паузой при `429` (`Retry-After`) и 4 песочными инструментами (`project_list_files`, `project_read_file`, `project_propose_patch`, `project_enable_geometry_plugin`).
- [x] Живой мост `ue_editor_bridge.py` (`v2.4`, `127.0.0.1`, `Bearer UE_BRIDGE_TOKEN`, очередь главного потока `register_slate_post_tick_callback`, транзакции `ScopedEditorTransaction`, выключенный по умолчанию `ue_execute_python`), маршруты `GET /tools` / `POST /call-tool` и 14 инструментов `ue_*`.
- [x] *Проверка и доработка текущего контура (`v1.2.3`, `BRIDGE_REVISION = 4`):* на живом UE 5.8 проверены `ue_capture_viewport`, `ue_pcg_run`, `ue_anim_inspect_sequence` и `ue_sequencer_manage`; исправлены чтение `AnimSequence` через `unreal.AnimationLibrary`, обязательный аргумент `pcg_comp.cleanup(remove_components)` и строковый `Guid` биндингов Sequencer. *(На будущее: удержание компактного контекста в длинных цепочках `turn_contents`.)*

#### Логический этап 5. На будущее — опциональный C++ Editor Plugin (`UEAIAgentGraphTools`)
- [ ] После живой проверки в UE 5.8 оценить реальные возможности `editor_toolset.toolsets.blueprint.BlueprintTools` и `ObjectTools`; если их не хватит для создания `K2Node_CallFunction` / `K2Node_Event` и соединения пинов `UEdGraphPin::MakeLinkTo`, добавить отдельный опциональный C++-плагин (`UnrealEd`, `BlueprintGraph`, `GraphEditor`).

---

## [Готово после 1.3.1 — к следующему релизу]

### Добавлено и улучшено
- **Переключатель каналов MCP в UI (две галочки: `[✓] Канал 1: Мост UE` и `[✓] Канал 2: Epic MCP`):**
  - Включена и выключается прямо из окна `ai_agent.py` любая из 4 комбинаций каналов (оба, только Канал 1, только Канал 2 или оба выключены — с локальными `project_*` и `ue_get_output_log`) с сохранением в `settings.json` (`mcp_channel_bridge` и `epic_mcp_enabled`).
  - Объявления (`functionDeclarations`) отключённого канала не отправляются в Gemini API (экономия входных токенов на каждом шаге и меньше путаницы инструментов), отключение честно отражается в системном промпте и индикаторе статуса, а при снятой галочке Канала 2 порт `:8000` не опрашивается.
- **Живой мост UE 5.8 `v2.5` (`ue_editor_bridge.py`, `BRIDGE_REVISION = 5`):**
  - Ожидание записи скриншота вьюпорта на диск в `ue_capture_viewport` (`_wait_and_collect_screenshot`) увеличено с `8` до **`30` секунд** по умолчанию, добавлен опциональный параметр `timeout_sec` (`5..120` сек) и автоматическая очистка временных снимков `vp_*.png` старше 5 минут в `_AIAgent/screenshots/`.
- **Тесты и живая проверка на Windows + UE 5.8:**
  - Добавлен файл `tests/test_live_windows_ue58.py` для проверки реального графического окна Tkinter (`820×620`, без обрезания и наложений, 4 комбинации галочек, сохранение в `settings.json`, отсутствие опроса `:8000`) и реального открытого редактора UE 5.8 (`--live-ue`, опционально `--with-gemini`), а также расширен `tests/test_epic_mcp.py` (10 тестов).
  - Пройдена полная серия из 5 живых проверок на Windows 10/11 + UE 5.8 (UI без наложений при `820×620`, работа только Канала 1, только Канала 2, обоих выключенных с локальным `ue_get_output_log` + `project_list_files` после перезапуска и одновременный вызов `ue_capture_viewport` 1024×576 + `epic_mcp_read_skill` 15 навыков при обоих включённых каналах).
  - Актуализированы `README.md`, встроенная `ИНСТРУКЦИЯ.md` (`Мост v2.5`, 30 сек для скриншота, Тест 11) и `CHANGELOG.md`.

### Исправлено
- **Установка зависимостей через `npm`:** удалена устаревшая `devDependency` `esbuild ^0.25.0` (конфликтовавшая с Vite 8), добавлены `packageManager` и `engines` (`node >=22`), скрипт `clean` исправлен на `rm -rf dist`, `bun.lock` заменён на `package-lock.json`.
- **Скрипты тестов и CI:** добавлены `npm test`, `npm run test:py` и `npm run check` в `package.json`, живой `tests/test_live_windows_ue58.py` исключён из обычного прогона в `desktopAgentBundle.test.ts`, настроен `.github/workflows/ci.yml` (Node 22 + Python 3.12 + `pyflakes`).
- **Очистка репозитория и метаданных:** удалена неиспользуемая папка `public/assets/aistudio/` (~1.9 МБ) и лишний плагин `copy-unbundled-src-assets` из `vite.config.ts`, обновлены `name` и `description` в `metadata.json`.
- **Вынос Python в `src/python/` и Vitest:** исходники `ai_agent.py`, `ue_editor_bridge.py` и `init_unreal.py` вынесены из TS-строк в `src/python/*.py` с подключением через `?raw`; в `src/python/ai_agent.py` вместо сгенерированного Base64 используются заглушки `__UE_BRIDGE_PY_B64__` и `__INIT_UNREAL_PY_B64__` (подставляются при сборке в `buildStandaloneAgentPy()`, при запуске из исходников выдаётся понятная ошибка), TS-тесты переведены на `vitest`.
- **Стабильность тестов, `pyflakes` и `bandit` в CI:** в `SseHandler.do_POST` (`tests/test_epic_mcp.py`) добавлено чтение `Content-Length` байт перед ответом (устранена гонка `ConnectionResetError`) и проверка повтора при `ConnectionResetError` на повторно используемом соединении; удалены неиспользуемые `import sys`, `nonlocal use_transaction` и переименован `attrs` → `_attrs`; в `.github/workflows/ci.yml` добавлены установка `pyflakes`/`bandit` и информационный прогон `bandit` (до T8).
- **Единый источник версии (T5):** `src/utils/appVersion.ts` теперь читает версию напрямую из `package.json` (в `tsconfig.json` включён `"resolveJsonModule": true`), в `src/python/ai_agent.py` убрана вторая копия номера версии (`APP_VERSION = "__APP_VERSION__"` с фолбэком `"dev"` при прямом запуске из исходников), `buildStandaloneAgentPy()` подставляет версию из `package.json` при сборке архива, а в `src/utils/desktopAgentBundle.test.ts` и `tests/test_epic_mcp.py` добавлены тесты на отсутствие версии в шаблоне и совпадение версий в архиве (`settings.json`, `ai_agent.py`, `ИНСТРУКЦИЯ.md`) с `package.json`.
- **Защита от ZIP-бомб и небезопасного XML в `.docx`/`.xlsx` (T6):** добавлены `read_zip_member_limited()` (лимит `MAX_OFFICE_XML_BYTES = 20 МиБ` на запись, общий бюджет `MAX_OFFICE_TOTAL_BYTES = 50 МиБ` на документ и потоковое чтение не более `max_bytes + 1` байт) и `_parse_safe_office_xml()` (отклонение `<!DOCTYPE` и `<!ENTITY` до `ET.fromstring` с сообщением «Небезопасный XML в документе»); все вызовы `zf.read` в `extract_docx_text`, `extract_xlsx_text` и `extract_zip_text` переведены на ограниченное чтение, добавлены тесты в `tests/test_epic_mcp.py`.
- **Ключ Gemini API в заголовке и маскирование ошибок (T7):** во всех запросах к Gemini (`request_gemini_chat`, `request_gemini_mcp_loop`, `request_chat_summary`) параметр `?key=...` убран из URL и перенесён в заголовок `x-goog-api-key` (с сохранением `alt=sse`); добавлена функция `mask_api_key()` (`AIza…` → `AIza***`, маскирование `key=` и `x-goog-api-key`) для всех HTTP-, сетевых и UI-ошибок и тесты в `tests/test_epic_mcp.py`.
- **Инфраструктура логирования без правки `except` (T8-A):** в `src/python/ai_agent.py` добавлена stdlib-подсистема `logging` (`setup_logging()`, логгер `ue_ai_agent`, `RotatingFileHandler` 1 МиБ × 3 в `<проект>/_AIAgent/Логи/agent.log` или рядом с `settings.json`, фолбэк в `%TEMP%`/`NullHandler` и безопасная ротация при блокировке на Windows, уровень `UE_AI_AGENT_LOG_LEVEL=DEBUG`), фильтр/форматтер `MaskingFilter`/`_MaskingFormatter` (маскирование ключей, токенов, домашнего пути `~` и трейсбеков), `request_id` на `contextvars` с пробросом через `contextvars.copy_context().run` и заголовком `X-Request-Id` в мост, `log_once()` и замеры длительности этапов (`perf_counter`, `usageMetadata`), плюс unit-тесты в `tests/test_epic_mcp.py`.
- **Разбор молчаливых `except` в `ai_agent.py` и блокирующий `bandit` в CI (T8-B):** разобраны все 18 мест `B110`/`B112` в `src/python/ai_agent.py` без изменения потока управления (уборка через `contextlib.suppress` с комментарием, необязательные функции и циклы с `logger.debug`/`warning`/`error`, ошибки сохранения чата/настроек с показом в `status_var`), в `.github/workflows/ci.yml` проверка `bandit -t B110,B112 src/python/ai_agent.py` сделана блокирующей, добавлены AST-тест и тесты категорий A/B/C/D с `assertLogs` в `tests/test_epic_mcp.py`.
- **Доработка аудита исключений `ai_agent.py` (T8-B2/T8-B3):** во всех узких обработчиках `json.loads` (`parse_json_reply`, `_parse_mcp_sse_payload`, тело ошибки и результат `EpicMcpClient`, `_read_sse_response_until_target`, `_read_gemini_sse_response`, `arguments_json`) добавлен перехват `RecursionError` при глубокой вложенности JSON; все 19 `contextlib.suppress(Exception)` заменены на конкретные типы или `try/except` с логированием (`on_progress`, `on_step`, `read_skill("")`, `get_tool_meta`, `json.loads`, предупреждение при сбое обновления локального `ue_editor_bridge.py`); `extract_zip_text`/`extract_docx_text`/`extract_xlsx_text` безопасно пропускают и диагностируют повреждённые (`zlib.error`/`EOFError`) и зашифрованные (`RuntimeError`) записи ZIP; убраны лишние `exc_info=True` на ожидаемых запасных путях (`parse_json_reply_fallback` и др.); расширен AST-тест и добавлен тест на JSON вложенностью 200 000 уровней.
- **Логирование и аудит `except` в мосте UE 5.8 и автостартёре (T8-C, `BRIDGE_REVISION = 7`):** в `src/python/ue_editor_bridge.py` добавлены `_log`/`_log_once` через `unreal.log*` с префиксом `[UE AI Agent]` и выводом в `stderr` вне редактора (без модуля `logging` и файлового лога в процессе UE), передача токена как `extra_secret` в `_mask_bridge_secrets`, логирование `X-Request-Id`, имени инструмента, длительности и результата с сохранением совместимости при отсутствии заголовка, защита `on_slate_post_tick` от падений и разбор всех 4 мест `B110`; ревизия моста повышена с `6` до `7` (правило: **любое изменение `ue_editor_bridge.py` требует повышения `BRIDGE_REVISION`**, иначе встроенный установщик не обновит файл и упадёт тест `test_bridge_revision_hash_guard`); в `src/python/init_unreal.py` убран `B110` через `contextlib.suppress(OSError)`; в `.github/workflows/ci.yml` проверка `bandit -t B110,B112 src/python/*.py` сделана блокирующей для всех Python-исходников; добавлены unit-тесты в `tests/test_epic_mcp.py`.
- **Защита от DNS-rebinding при чтении URL (T9):** в `src/python/ai_agent.py` добавлено однократное разрешение и проверка всех IP (`_resolve_public_http_target`) с подключением напрямую к проверенному IP через `_PinnedHTTPConnection`/`_PinnedHTTPSConnection` и `_PinnedHTTPHandler`/`_PinnedHTTPSHandler` (сохраняя исходные `Host` и TLS SNI и отключая обход через `ProxyHandler({})`), а также пробросом проверки и закреплённых адресов на каждом редиректе в `_SafeRedirectHandler`; добавлены тесты на DNS-rebinding (повторный запрос и редирект), блокировку редиректов на `127.0.0.1`/`169.254.169.254`/`10.x`/`[::1]` и работу обычной публичной HTTP/HTTPS ссылки в `tests/test_epic_mcp.py`.

---

## [1.3.1] — 2026-12-17

### Улучшено
- **Авто-фолбэк в `epic_mcp_describe_toolset` (`EpicMcpClient.describe_toolset`):**
  - При случайной передаче имени конкретного метода вида `A.B.Method` (например, `PCGToolset.PCGToolset.CreateGraph` или `ToolsetRegistry.AgentSkillToolset.GetSkills`) вместо имени toolset'а `A.B` (а также `A.Method` вместо `A`), клиент автоматически пробует описать родительский toolset (`rsplit(".", 1)[0]`) в рамках того же вызова без лишнего шага ошибки в цикле агента.
  - Валидные имена toolset'ов (`A.B`) по-прежнему описываются с первой попытки без лишних запросов; при провале обоих вариантов возвращается объединённое сообщение об ошибке с пометкой `fallback_tried`.
  - При успешном авто-фолбэке все инструменты родительского toolset'а кэшируются (`_described_tools`, `_toolset_of_tool`, `_known_toolsets`) для последующих вызовов `epic_mcp_call_tool` и проверки безопасности `classify_epic_mcp_tool_safety`, а в ответ добавляются поля `fallback_from`, `resolved_toolset` и `note`.
  - Поддержаны одиночные и списочные запросы через запятую (включая массивную схему `toolsets`/`tools`/`names`), JSON-RPC ошибки параметров и резервный режим `direct_tools`.
- **Тесты и документация:**
  - В `tests/test_epic_mcp.py` добавлен тест `test_describe_toolset_auto_fallback_to_parent` (проверка `A.B.Method → A.B`, прямого `A.B`, списка через запятую, несуществующего `Unknown.Group.Method`, режима `direct_tools` и сквозного цикла `request_gemini_mcp_loop`).
  - Проведена живая проверка из 4 шагов на реальном UE 5.8 (`127.0.0.1:8000/mcp`): фолбэк `ToolsetRegistry.AgentSkillToolset.GetSkills → ToolsetRegistry.AgentSkillToolset`, пакетный запрос с `PCGToolset.PCGToolset.DummyMethod`, проверка кэша безопасности и вызов `ListSkills`, а также сквозной прогон в окне `ai_agent.py` с Gemini (`[1/15] epic_mcp_describe_toolset → OK` за один шаг).
  - Обновлены `README.md`, встроенная `ИНСТРУКЦИЯ.md` и версия `1.3.1` в `package.json` и `desktopAgentBundle.ts`.

---

## [1.3.0] — 2026-12-16

Реализован второй канал MCP — интеграция с официальным встроенным **Epic Unreal MCP** (`http://127.0.0.1:8000/mcp`) по Логическим этапам 1–4.

### Добавлено
- **Настройки и двухканальный индикатор (`ai_agent.py`, `settings.json`):**
  - Через `.setdefault` добавлены поля `"epic_mcp_enabled": true` и `"epic_mcp_url": "http://127.0.0.1:8000/mcp"` с проверкой строго локального адреса (`127.0.0.1` / `localhost` / `::1`).
  - Индикатор `bridge_status_var` (`format_dual_channel_status`) отображает оба канала одновременно: `UE 5.8: открыт (Мост v2.4 :порт | Epic MCP :8000)` / `Epic MCP выкл` / `Epic MCP нет :8000`, используя лёгкий `probe_epic_mcp_status()` (таймаут `0.7` сек раз в `4.5` сек без тяжёлого `initialize` на каждом опросе).
  - При первом обнаружении активного `:8000` в чат записывается однократная системная памятка о том, что встроенный `Unreal MCP` в UE 5.8 не защищён токеном и должен использоваться строго локально на `127.0.0.1`.
- **Транспортный клиент `EpicMcpClient` (Streamable HTTP поверх `urllib.request`):**
  - Полный жизненный цикл сессии MCP (`protocolVersion: "2025-11-25"`): `initialize` → сохранение `Mcp-Session-Id` → `notifications/initialized` (`202`) → `tools/list` (пагинация `nextCursor` и кэширование) → `tools/call`.
  - Поддержка ответов `application/json` и `text/event-stream` (многострочные SSE-чанки `data: ...`) и автоматическое пересоздание сессии при перезапуске UE (`HTTP 400/404/410` или ошибка устаревшей сессии).
- **4 мета-инструмента, безопасность и маршрутизация (`request_gemini_mcp_loop`):**
  - Компактные обёртки `epic_mcp_list_toolsets`, `epic_mcp_describe_toolset`, `epic_mcp_call_tool` (с поддержкой `ProgrammaticToolset` и пробросом `type: "image"` как `inlineData`) и `epic_mcp_read_skill` (`ToolsetRegistry.AgentSkillToolset`), работающие как с режимом мета-инструментов UE 5.8 (`list_toolsets`/`describe_toolset`/`call_tool` со схемой `toolset_name` + `tool_name` + `arguments` и массивом `skillPaths` в `GetSkills`), так и с прямым `tools/list`.
  - Классификация безопасности `classify_epic_mcp_tool_safety` для `confirm_writes` / `auto_scene`: мета-инструменты чтения разрешены без запроса, в `epic_mcp_call_tool` автоматически пропускаются инструменты с `annotations.readOnlyHint == True` и безопасными глаголами чтения как в `snake_case` (`get_`, `list_`, `find_`, `search_`, `inspect_`, `read_`, `describe_`, `query_`, `check_`, `snapshot`), так и в `PascalCase` UE 5.8 (`ListSkills`, `GetSkills`, `GetAssetDiscoveryInfo`, `FindNiagaraScripts` и др.), а также `SemanticSearchToolset` и `LogsToolset.get_*`; все остальные вызовы (включая `ProgrammaticToolset`) при `confirm_writes` запрашивают подтверждение пользователя.
  - Зафиксирована маршрутизация в системном промпте (геометрия/сплайны/скриншоты/кастомный Python → `ue_*`, без кликов UI через `SlateInspectorToolset`; графы `PCG`/`Niagara`/`Material`/`UMG`/`ControlRig`/`Blueprint`, `Sequencer` и `SemanticSearch` → `epic_mcp_*`; код/конфиги/доки → `project_propose_patch`) и грациозная деградация при отключённом `:8000` или закрытом UE.
- **Тесты и документация:**
  - Добавлен набор Python unit-тестов (`tests/test_epic_mcp.py`, `unittest`, 8 тестов) с мок-серверами Epic MCP (включая точную схему UE 5.8 `toolset_name`/`tool_name`/`skillPaths`, JSON + SSE + `nextCursor` + сброс сессии) и Gemini `v1beta` (`confirm_writes` / `auto_scene`), интегрированный в прогон `src/utils/desktopAgentBundle.test.ts`.
  - Обновлены `README.md`, `ИНСТРУКЦИЯ.md` и `CHANGELOG.md` разделом о включении плагинов UE 5.8 (`Unreal MCP`, `Toolset Registry`, `All Toolsets`) и Тестом 10 проверки обоих каналов. Проведена живая проверка всех этапов на реальном UE 5.8 (9 toolset'ов, 15 навыков `AgentSkillToolset`, чтение `Skill_PCGGraphGeneration`, отмена/подтверждение `PCGToolset.PCGToolset.CreateGraph`, совместный запуск с `ue_get_level_actors`/`ue_capture_viewport`, работа при закрытом UE и авто-восстановление `Mcp-Session-Id` после перезапуска редактора).

---

## [1.2.3] — 2026-12-16

### Исправлено (по итогам живой проверки моста в UE 5.8, `BRIDGE_REVISION = 4`)
- **Анимации UE 5.8 (`ue_anim_inspect_sequence` и `ue_get_asset_details`):**
  - В UE 5.8 свойство `data_model` у `AnimSequence` возвращает `None`, а `notifies` закрыто для `get_editor_property` (`is protected`).
  - Извлечение `num_frames`, `num_keys`, `fps`, `bone_tracks` и `notifies` переведено на штатный `unreal.AnimationLibrary` (`get_num_frames`, `get_num_keys`, `get_animation_track_names`, `get_animation_notify_events`, `get_animation_notify_event_names`, `get_anim_notify_event_trigger_time`, `get_anim_notify_event_duration`) с резервным чтением `data_model_interface` / расчётом `fps` и независимыми блоками, чтобы сбой одного поля не скрывал остальные.
- **PCG в UE 5.8 (`ue_pcg_run`):**
  - В UE 5.8 вызов `pcg_comp.cleanup()` без параметров падает с `TypeError: cleanup() required argument 'remove_components' (pos 1) not found`.
  - В `action="cleanup"` и в `action="generate"` при `cleanup_first=true` теперь передаётся `bool(args.get("remove_components", False))` (добавлено и в схему `ue_pcg_run`).
- **Sequencer (`ue_sequencer_manage`):**
  - Добавлен хелпер `_guid_to_str`: идентификаторы `bindings` теперь выводятся читаемой строкой (`to_string()` / `SystemLibrary.conv_guid_to_string()` / hex `a,b,c,d`) вместо `<Struct 'Guid' ...>`.

---

## [1.2.2] — 2026-12-15

### Исправлено
- **GeometryScript в UE 5.8 (`ue_geometry_create_mesh` / `BRIDGE_REVISION = 3`):**
  - В Python API Unreal Engine 5.8 отсутствует `unreal.StaticMeshFactory`. Создание нового `StaticMesh` из `DynamicMesh` переведено на штатный `unreal.GeometryScript_NewAssetUtils.create_new_static_mesh_asset_from_mesh` (с `GeometryScriptCreateNewStaticMeshAssetOptions`, нормалями, тангентами и коллизией), а перезапись существующего `StaticMesh` по-прежнему использует `copy_mesh_to_static_mesh`.

---

## [1.2.1] — 2026-12-15

### Исправлено
- **Работа со сплайнами в UE 5.8 (`ue_spline_create_or_update`):**
  - В Python API Unreal Engine 5.8 у `unreal.Actor` отсутствует метод `add_component_by_class`. Создание `SplineComponent`, `SplineMeshComponent` и очистка старых сегментов переведены на штатный `unreal.SubobjectDataSubsystem` (`k2_gather_subobject_data_for_instance`, `add_new_subobject`, `k2_delete_subobject_from_instance`) и `SubobjectDataBlueprintFunctionLibrary`.
- **Авто-проверка ревизии моста при установке (`install_ue_bridge` / `BRIDGE_REVISION = 2`):**
  - Кнопка **«Установить мост UE»** теперь сравнивает `(BRIDGE_PROTOCOL_VERSION, BRIDGE_REVISION)` между файлом `ue_editor_bridge.py` на диске и встроенным в `ai_agent.py`, всегда выбирая более новую версию и обновляя устаревшую копию рядом с `ai_agent.py`.
  - В `/health` и `bridge_state.json` добавлено поле `revision`, чтобы статус окна явно подсказывал о необходимости перезапуска UE при наличии обновления моста.

---

## [1.2.0] — 2026-12-15

Добавлен агентный режим **`MCP (редактор)`** с поддержкой Gemini Function Calling (`v1beta`) и расширенным мостом UE 5.8 v2.

### Добавлено
- **Трёхрежимный переключатель и панель управления MCP (`ai_agent.py`):**
  - Переключатель режимов **`Plan (без кода)`**, **`Code (diff)`** и **`MCP (редактор)`**.
  - Селектор политики безопасности MCP: **`Подтверждать правки`** (чтение без запроса, запись с подтверждением) и **`Авто в сцене (Ctrl+Z)`** (до `15` шагов с undo-транзакциями, при этом C++-правки всё равно проходят через diff и **«Применить»**).
  - Кнопка **«Стоп»** для отмены цикла агента и отображение текущих шагов в статусе и блоке *«Шаги MCP-агента»*.
  - Новые поля настроек `mcp_policy` и `mcp_max_steps` в `settings.json`.
- **Агентный цикл Gemini Function Calling (`request_gemini_mcp_loop`):**
  - Корректное сохранение сырых `parts` ответа модели (включая `thoughtSignature`) между ходами `v1beta`.
  - Поддержка параллельных `functionCall`, передачи скриншотов вьюпорта как `inlineData` и отмены/паузы при `429 RESOURCE_EXHAUSTED`.
  - Локальные песочные инструменты проекта: `project_list_files`, `project_read_file`, `project_propose_patch` (подготовка diff с резервным копированием) и `project_enable_geometry_plugin` (включение `GeometryScripting` в `*.uproject` с подтверждением).
- **Живой мост редактора UE 5.8 v2 (`ue_editor_bridge.py`, `BRIDGE_PROTOCOL_VERSION = 2`):**
  - Маршруты `GET /tools` и `POST /call-tool` (по `127.0.0.1` + `Bearer UE_BRIDGE_TOKEN`).
  - 14 инструментов редактора: инспекция и зрение (`ue_get_level_actors`, `ue_get_selected_actors`, `ue_find_assets`, `ue_get_asset_details`, `ue_capture_viewport`, `ue_get_output_log`), сцена (`ue_spawn_actor`, `ue_modify_actors`, `ue_delete_actors`), сплайны (`ue_spline_create_or_update`), процедурная геометрия `GeometryScript` с запеканием в `StaticMesh` (`ue_geometry_create_mesh`), `PCG` (`ue_pcg_run`), анимация и `Sequencer` (`ue_anim_inspect_sequence`, `ue_sequencer_manage`).
  - Все операции выполняются строго в главном потоке редактора через `_TASK_QUEUE` + `register_slate_post_tick_callback()`, а изменяющие инструменты оборачиваются в `unreal.ScopedEditorTransaction` (`Ctrl + Z`).

---

## [1.1.2] — 2026-12-14

### Исправлено
- **Опция «Оставить UE открытым» при автономном запуске `Scripts/*.py`:**
  - Флаг `-ExecutePythonScript=` в Unreal Engine 5.8 всегда закрывает редактор сразу после выполнения скрипта. Теперь при включённой галочке **«Оставить UE открытым»** `execute_script_offline` запускает `UnrealEditor.exe` с `-ExecCmds=py exec(...)` и переменной окружения `UE_AI_AGENT_OFFLINE_WRAPPER` (без запятых/точек с запятой и без пробелов в пути), благодаря чему скрипт выполняется, отчёт возвращается в чат, а окно UE 5.8 остаётся открытым.

### Изменено
- Убраны компоненты браузерной версии (веб-чат, браузерный файловый менеджер, панель проектов и предварительная форма `settings.json`); оставлена только автономная программа для Windows и чистый упаковщик архива `UE_AI_Agent_Windows.zip`.

---

## [1.1.1] — 2026-12-14

### Исправлено
- **Запуск `UnrealEditor.exe -ExecutePythonScript=...` на Windows:**
  - Путь к временному скрипту-обёртке (`_AIAgent/runner/run_*.py`) и внутренние пути `SCRIPT_PATH`/`RESULT_PATH` в `run_*.py` теперь нормализуются в формат POSIX через `.resolve().as_posix()` (прямые слеши `/`). Это устраняет ошибку UE 5.8 `Could not load Python file '..._AIAgent<CR>unner<CR>un_....py'`, возникавшую из-за интерпретации обратных слешей `\r` как символа возврата каретки (`<CR>`).

---

## [1.1.0] — 2026-12-14

Добавлен гибридный автозапуск Python-скриптов (`Scripts/*.py`) и живой мост с открытым редактором Unreal Engine 5.8.

### Добавлено
- **Живой мост редактора UE 5.8 (`ue_editor_bridge.py` + `Content/Python/init_unreal.py`):**
  - Локальный HTTP-сервер внутри открытого Unreal Editor строго на `127.0.0.1` со свободным портом и публикацией состояния в `<проект>/_AIAgent/bridge_state.json`.
  - Очередь задач на базе `queue.SimpleQueue` и выполнение строго в главном потоке редактора через `unreal.register_slate_post_tick_callback()` с защитой от повторного входа (`_TICK_STATE["in_step"]`) и транзакциями `unreal.ScopedEditorTransaction` для отмены по `Ctrl + Z`.
  - Кнопка **«Установить мост UE»** для безопасной установки/подключения в проект (с аккуратным дополнением существующего `init_unreal.py` и проверкой/включением `PythonScriptPlugin` в `*.uproject` с резервной копией).
- **Гибридный запуск `Scripts/*.py` из окна `ai_agent.py`:**
  - Автоматический выбор пути: если редактор открыт и мост отвечает — мгновенный запуск в живом редакторе; если редактор закрыт — запуск `UnrealEditor.exe <*.uproject> -ExecutePythonScript=<wrapper>` под единым замком `build.lock` (без `-nullrhi`, с опцией **«Оставить UE открытым»**).
  - Выпадающий список **«Скрипт UE»**, кнопка **«Выполнить в UE 5.8»**, галочка **«Автозапуск Scripts/*.py после применения»** (выключена по умолчанию; при наличии правок C++ сначала выполняется сборка `Source/`, затем скрипт) и живой индикатор статуса UE 5.8.
  - Перехват `stdout`/`stderr`/`traceback`, сохранение логов в `_AIAgent/Логи/`, автоматический отчёт в чат и кнопка меню **`+` → «Приложить последний лог UE 5.8 (Saved/Logs)»**.

### Безопасность
- Раздельные секреты: добавлен отдельный локальный токен `UE_BRIDGE_TOKEN` в `.env` (рядом с программой, без хранения секретов внутри папки UE-проекта).
- Произвольное выполнение Python-кода (`ue_execute_python`) выключено по умолчанию (`false` / HTTP `403`).
- Проверка песочницы на обеих сторонах (блокировка `..`, абсолютных путей, симлинков и скриптов вне `Scripts/*.py`).

---

## [1.0.0] — 2026-12-13

Первый публичный стабильный релиз **UE AI Agent** для Windows и Unreal Engine 5.8.

### Добавлено
- **Автономная программа для Windows (`ai_agent.py` + `ЗАПУСТИТЬ_АГЕНТ.cmd`):**
  - Единый интерфейс чата с переключателем режимов **`Plan (без кода)`** и **`Code (код и правки)`**.
  - Поддержка нескольких проектов UE 5.8 через единый конфиг `settings.json` с переключением активного проекта и раздельной историей переписки (`_AIAgent/chat_history.json`).
  - Встроенный просмотр построчных изменений (**diff**), подтверждение кнопкой **«Применить»**, сброс патча и безопасный **«Откат»** по SHA-256 контрольным суммам и резервным копиям (`_AIAgent/Резервные копии/`).
  - Сборка проектов C++ Unreal Engine 5.8 с автоматическим поиском встроенного `.NET 10`, проверкой закрытого `UnrealEditor.exe`, координацией через `build.lock` и сохранением логов (`_AIAgent/Логи/`).
- **Вложения и работа с буфером обмена:**
  - Кнопка **`+`**, перетаскивание файлов (**Drag-and-Drop**) и вставка скриншотов из буфера обмена по **`Ctrl + V`**.
  - Поддержка изображений (`.png`, `.jpg`, `.webp`, `.gif`), `PDF`, документов Word (`.docx`), таблиц Excel (`.xlsx`, `.csv`, `.tsv`), текстовых/кодовых файлов и **`.zip`-архивов** (распаковка безопасных текстовых файлов в память без записи на диск).
  - Русскоязычное контекстное меню ПКМ и горячие клавиши `Ctrl+C / V / X / A` вне зависимости от русской или английской раскладки клавиатуры.
- **Мышление модели (Gemini 4):**
  - Переключатель **«Мышление модели»** и выбор уровня усилий (`Низкий`, `Средний (рекомендуется)`, `Высокий`, `Максимальный`) с безопасным отображением настроек на `thinkingConfig.thinkingLevel`.
- **Память, умный «Новый чат» и снимки контекста:**
  - Умный диалог **«Новый чат»** с возможностью автоматически сжать итоги диалога в `Docs/Выжимка_чата.md` и обновить снимок проекта.
  - Кнопка **«Снимок для чата»** (и фоновое обновление после правок/отката) для сборки архива `_AIAgent/ДЛЯ_НОВОГО_ЧАТА.zip` с `AGENTS.md`, `00_ПРОВЕРЬ_ПЕРЕД_ОТПРАВКОЙ.txt` и безопасными файлами проекта, а также предложением открыть папку в Проводнике Windows.
- **Бесплатное чтение ссылок силами Python:**
  - Переключатель **«Читать ссылки из сообщения (URL)»** для локальной загрузки до 3 `http(s)://`-ссылок из сообщения, очистки HTML от скриптов/навигации стандартной библиотекой Python и показа кликабельных источников под ответом (без использования платного поиска Gemini API).
- **Документация и версионирование:**
  - Единая версия `v1.0.0` в `package.json`, окне программы, настройках, снимке контекста и упаковщике архива.
  - Подробная инструкция для пользователей в корневом `README.md` и внутри скачиваемого `UE_AI_Agent_Windows.zip` (`ИНСТРУКЦИЯ.md`), включая 7 тестовых заданий для проверки всех функций.

### Безопасность
- Жёсткая песочница по корню активного проекта: блокировка `..`, абсолютных путей, симлинков и Windows junction/reparse points, закрытие `.git`, запрет удаления файлов/папок и перемещения `.uasset`/`.umap`.
- Автоматическая фильтрация секретов (`.env`, `.pem`, `.key`, приватных ключей) из контекста, вложений и снимков проекта.
- Защита локальной сети (SSRF) при чтении URL силами Python: блокировка `localhost`, частных/локальных IP-диапазонов и повторная проверка адресов при HTTP-редиректах.
- Стабильная обработка Windows Drag-and-Drop (`queue.SimpleQueue`, 64-bit Win32 API сигнатуры, отложенный перехват после запуска окна) и фильтрация не-BMP символов (`clean_for_tk`) для защиты Tkinter от сбоев.

---

## Как обновлять версию и вести этот документ дальше

### 1. Когда какую цифру менять (`MAJOR.MINOR.PATCH`)
- **`1.0.1` (`PATCH`)** — исправили ошибку или поправили опечатку в тексте, ничего крупного не добавляли.
- **`1.1.0` (`MINOR`)** — добавили новую удобную функцию (например, кнопку или новый формат файлов), ничего не ломая.
- **`2.0.0` (`MAJOR`)** — крупная переработка архитектуры или несовместимое изменение настроек.

### 2. Куда вписывать новый номер версии
При выпуске новой версии достаточно обновить номер в **четырёх местах**:
1. В `package.json` → поле `"version": "1.3.1"`.
2. В `src/utils/desktopAgentBundle.ts` → константа `export const APP_VERSION = '1.3.1';` (она сама обновит заголовок окна Python-программы, `settings.json`, `ИНСТРУКЦИЯ.md` внутри архива и заголовок упаковщика Windows-архива).
3. В заголовке `README.md` (`v1.3.1`).
4. В этом файле `CHANGELOG.md` — перенести пункты из `[В разработке / Идеи]` под новый заголовок `## [1.x.x] — ГГГГ-ММ-ДД`.

---

## Как впервые выложить проект на GitHub и сделать релиз `v1.0.0`

1. **Скачайте проект и подготовьте готовый архив для Windows:**
   - Нажмите кнопку **`Скачать UE_AI_Agent_Windows.zip`** в упаковщике Windows-версии (по умолчанию в `settings.json` уже заданы нейтральные пустые значения без ваших личных путей, чтобы архив можно было сразу публиковать).
2. **Проверьте, что личные файлы не попадут в репозиторий:**
   - В файле `.gitignore` уже исключены `.env`, `settings.json`, `build.lock`, `_AIAgent/`, `node_modules/` и `UE_AI_Agent_Windows.zip` — ваш личный API-ключ и пути ПК не загрузятся на GitHub.
3. **Создайте новый пустой репозиторий на GitHub:**
   - На https://github.com нажмите **New repository**, введите имя (например, `ue-ai-agent`), выберите Public/Private и **НЕ ставьте галочки** добавления `README`, `.gitignore` или `License` (они уже есть в проекте).
4. **Загрузите файлы (через Git в папке проекта):**
   ```bat
   git init
   git add .
   git commit -m "Release v1.0.0: UE AI Agent for Unreal Engine 5.8"
   git branch -M main
   git remote add origin https://github.com/ВАШ_ЛОГИН/ue-ai-agent.git
   git push -u origin main
   ```
5. **Опубликуйте первый релиз с архивом для пользователей:**
   - На странице репозитория справа нажмите **Releases → Create a new release**.
   - В поле *Tag* выберите/введите **`v1.0.0`**, в *Release title* напишите **`UE AI Agent v1.0.0`**.
   - В описание можно скопировать изменения из блока `[1.0.0]` этого файла.
   - Перетащите скачанный **`UE_AI_Agent_Windows.zip`** в зону прикрепления файлов внизу и нажмите **Publish release**.
