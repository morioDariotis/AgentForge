# Architecture v0.1 (proposed)

## Цель и границы
AF — control plane, не новый coding agent. Отделяем намерение (версионированный план), выполнение (adapter), доказательства (gate engine) и решение о приёмке (orchestrator/human). Никакое сообщение модели не является PASS. Windows 11 first, Linux вторично. Python 3.12+, uv, PySide6 (GUI), Pydantic (контракты), SQLite (локальное состояние), subprocess async (адаптеры), Git CLI. GUI не содержит business rules. CLI и desktop вызывают application service. Сначала один write worker на repo, параллелизм позже.

## Implemented foundation

AF00 exposes UI-independent portable plan validation and repository onboarding. The CLI calls these Python interfaces directly. [Foundation interfaces](FOUNDATION.md) document current behavior. The modules below describe the target architecture.

## Целевые модули
- domain: Project, Milestone, Task, GateSpec, AgentProfile, Chain, Attempt, Evidence, Proposal; immutable DTO и state machine.
- storage: SQLite migrations, transactional event log, snapshots, repository registry в app data (не в git), artifacts directory.
- git: discover/init, worktree manager, checkpoint, diff, remote sync. Отдельная branch на run. Никаких изменений исходного dirty checkout.
- gates: доверенные команды, проверки файлов/diff, ручная приёмка, evidence binding.
- adapters: fake, OpenCode, Codex; architect adapters отдельно: Ollama chat, manual bridge, Codex read-only, ChatGPT sign-in, API opt-in.
- scheduler: ready queue, limits, retries, escalation, recovery, cancellation, pause. Scheduler не редактирует план автоматически.
- context: минимальный пакет задачи, хеши, provenance, redaction, ограничение токенов; retrieval позже.
- app: use cases, GUI event bridge, log streaming.

## Единая интеграция
В каждом repo только `.agentforge/project.toml` и `plan.json` обязательны; `AGENTS.md` — совместимая инструкция, не обязательная для чужого проекта и никогда не перезаписывается. Подробные specs в существующей docs/ или milestones/. Profiles и policies могут храниться в локальном app config; credentials только OS vault или provider's own auth. `.agentforge/runtime/` исключить из git или хранить вне repo. Project UUID/канонический путь предотвращают коллизии; portable ID сам по себе не является доверенным.

Temporary review patches belong in `.agentforge/runtime/reviews/`. Versioned evidence reports belong in `docs/reports/`.

The current GitHub review workflow is manual. Accepted checkpoints live on `master`, and proposed changes live on isolated `review/<task-id>` branches. An independent reviewer evaluates the exact candidate and its gate evidence. The orchestrator records the acceptance decision before a fast-forward-only integration. AgentForge itself provides no automation for these steps. [Runtime acceptance and review contracts](CONTRACTS.md#candidate-and-acceptance)

## UI концепция
Левая панель: registry repo + branch/dirty/connection; центр: milestones accordion и DAG, отдельные progress indicators execution и decomposition; справа: выбранная задача, scope, gates, attempts, diff, evidence. Нижняя панель: живой лог, pause/cancel. Вкладка Agents: drag/reorder chain, retries, timeout, model discovery, consent, budget. Вкладка Architect: чат с context preview и provider/model, proposal diff, approve/reject, revision history. Git: fetch/status, pull ff-only, push выбранной branch с preview/confirm. UI не просит повторять известный контекст, собирает его из файлов и evidence.

## Рекурсия
Установленный runner закреплён на проверенной версии вне управляемого worktree. Разрабатываем новую версию в другом worktree, не изменяя запущенный runner. Сначала fake fixtures, затем ограниченный реальный пилот на AF05. Независимый gate и человек принимают новый runner; upgrade только после остановки старого процесса и проверки миграций/rollback. Plan/policy/gates для AF защищены от самовольной модификации, даже если AF управляет собой. Никакой рекурсивной бесконечной генерации задач.
