# AgentForge — bootstrap v0.0.0

Локальная система оркестрации разработки с независимой приёмкой, эскалацией и управляемой декомпозицией. Первый проект под управлением AF — сам AgentForge. Начальный архив — не готовый runner: CLI пока только читает и проверяет план.

## Windows / PowerShell

Распаковать в новую папку (например C:\projects\AgentForge), перейти туда. Потребуются Git и uv. Инициализировать Git только если папка ещё не репозиторий.

```powershell
uv python install 3.12
uv sync --extra dev
uv run af doctor
uv run af validate
uv run af plan
uv run pytest -q
git init
git add .
git commit -m "Bootstrap AgentForge AF00-AF04"
```

Если git уже инициализирован, не выполнять повторно `git init`; сначала проверить статус. Установка зависимостей потребует доступа к сети. Опциональные extras `gui` и `core` предназначены для следующих этапов. `uv.lock` создаётся при первом sync; зафиксировать после проверки. GitHub remote подключать отдельно после создания/выбора репозитория и проверки прав; bootstrap не инициирует сетевые действия.

Открыть папку в VS Code/Codex. Передать `prompts/START_AF00.md` в новый coding-сеанс. После AF00 прислать отчёт/commit SHA; не запускать весь roadmap одним промптом.

## Карта
- `milestones/AF00.md` … `AF04.md`: задачи и критерии приёмки.
- `.agentforge/project.toml`, `plan.json`: минимальная переносимая интеграция.
- `.agentforge/agents.example.toml`: пример цепочки, не активная конфигурация.
- `docs/ARCHITECTURE.md`, `CONTRACTS.md`, `SECURITY.md`, `ARCHITECT_INTEGRATION.md`, `ROADMAP.md`: проектные решения.
- `prompts/`: стартовый и повторяемый шаблон агента.
- `src/`, `tests/`: исполняемый read-only seed.

По умолчанию все задачи PLANNED, сеть для агентов запрещена, paid API/remote writes выключены. Выбор папки не является выдачей OS-прав; согласие определяет рабочую область, а sandbox обеспечивает ограничения. Реальные backend, GUI, GitHub sync и scheduler ещё не реализованы.
