# FP-02 Platform Contracts Preparation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [x]`) syntax for tracking.

**Статус:** выполнен как документационный план; контракты FP-02 приняты
пользователем 2026-12-06 («принимаю»).
Результат: [контракты FP-02](../specs/2026-12-06-flowforge-platform-contracts-design.md).
Проверки и ограничения — §10 результата; C01–C32 — будущие тесты, не выполненная реализация.

**Goal:** Подготовить проверяемые контракты FP-02 до реализации платформенных функций.

**Architecture:** Сохранить очередь и native history владельцами execution progress,
а API 2 — владельцем request/process claims. Зафиксировать новые platform contracts
поверх этих границ, отдельно от legacy поведения.

**Tech Stack:** Markdown, JSON-примеры, существующие Python API; без нового runtime-кода.

**Spec:** [Принятый дизайн FP-01](../specs/2026-12-06-flowforge-platform-design.md).

## Global Constraints

- «Не создавать общую изменяемую копию всех очередей.»
- «Нельзя хранить один status одновременно в нескольких authoritative файлах.»
- «Legacy `done` означает прежний технический успех и не превращается при импорте в доказанную платформенную приёмку.»
- «Chat credentials/connections не передаются процессу.»
- «До подтверждения матрицы UI показывает Codex как unverified/unavailable для соответствующих профилей.»
- Работа этого плана — документы FP-02. Код, миграции рабочих данных и live-запуски сюда не входят.

## Review Focus

- Одинаковые local task IDs в разных проектах должны оставаться различимыми во всех ссылках.
- Потерянный ответ после принятия запроса не должен разрешать повторное исполнение.
- Новый diff после review должен инвалидировать приёмку прежнего результата.
- Legacy done без evidence не должен разблокировать платформенную зависимость как accepted.
- Unknown usage не должен трактоваться как нулевой расход или обход лимита.

## Scope and ownership

Этот план покрывает следующий дизайн-шаг [FP-02](https://trello.com/c/BBe4l49Z).
FP-03–18 потребуют отдельных implementation plans после принятия контрактов;
в частности, транспорт Codex остаётся задачей FP-04/18.

Основной агент владеет решениями и документом. Explorer привлекается только для
конкретного пробела в имеющихся свидетельствах; повтор всего discovery не нужен.
Отдельный reviewer проверяет согласованность готовых контрактов.

Создать `docs/superpowers/specs/2026-12-06-flowforge-platform-contracts-design.md`.
Источники: принятый FP-01, `docs/execution-service.md`, `docs/projects.md`,
`flowforge_models.py`, `flowforge_requests.py`, `flowforge_execution.py` и
`flowforge_storage.py`. Читать код адресно для выбранного контракта, не менять его.

### Task 1: Идентичность, владельцы и хранение

**Files:** Create: contracts design document above.

**Interfaces:** Consumes: FP-01 §3/9. Produces: документированные JSON shapes
ProjectRef, TaskRef, RunRef, ProfileSnapshot, ApprovalRef и таблицу field ownership.
Это имена контрактов документа, не преждевременные Python API.

- [x] Зафиксировать scoped идентичность и ссылки task/run/card; добавить два проекта с одинаковым local ID и показать отсутствие коллизии.
- [x] Назначить единственного владельца каждому полю: source, local task policy, execution progress, process claim, review, approval, sync metadata.
- [x] Выбрать расширение records/sidecars и версии схем с обоснованием атомарных границ; не дублировать progress из native queue/history.
- [x] Описать dry-run миграции, backup, read-only неизвестных версий и rollback без восстановления старых approvals/claim keys для повторного запуска.
- [x] Проверить пример legacy done без evidence: он сохраняется в истории, но не становится accepted и не удовлетворяет платформенной зависимости.

### Task 2: Переходы, snapshots и полномочия

**Files:** Modify: contracts design document, разделы state/permissions.

**Interfaces:** Consumes: Task 1 references/ownership. Produces: таблицы переходов
Task/Run/Review/Approval и versioned execution snapshot с invariants.

- [x] Для каждого перехода указать actor, preconditions, mutation owner, durable evidence, отказ и повтор команды.
- [x] Развести pause scheduling, cancel attempt и detach observer; определить dependency readiness и политику отсутствующих/циклических зависимостей.
- [x] Зафиксировать profile/step/role/runner/model precedence и snapshot fingerprints; отделить native step sessions от отдельного reviewer run.
- [x] Определить scope run-разрешения, срок действия approval, tool request binding и приёмку exact result; зафиксировать, какие изменения требуют нового решения.
- [x] Разобрать пример: review passed → diff изменился → прежняя приёмка недействительна → новый review перед Done.
- [x] Задать time/repair/budget boundaries и поведение unknown usage: измеримый hard cap нельзя обещать при отсутствии измерителя.
- [x] Сверить предел двух repair attempts и один активный native run пилота с FP-01; описать учёт reviewer и неизвестного исхода.

### Task 3: Crash windows, sync и проверка контрактов

**Files:** Modify: contracts design document, разделы recovery/examples/acceptance.

**Interfaces:** Consumes: Task 1/2 contracts. Produces: idempotency/reconciliation
таблица, примеры ошибок и матрица будущих offline contract tests.

- [x] Для intake → durable request → claim → dispatch → native result → export intent → external acknowledgment указать точку записи и evidence после падения.
- [x] Разобрать lost POST response и повтор ключа: lookup существующей операции, payload conflict, никакого разрешения слепого replay.
- [x] Разобрать живой orphan worker, неизвестный исход, stale row, lock conflict и corrupt store; указать, какие решения принадлежат Execution, какие — operator reconciliation.
- [x] Определить Trello revision conflict и повтор экспорта после неизвестного HTTP-исхода без повторного native run/комментария.
- [x] Для каждого примера записать future offline test input, expected projection и запрещённый побочный эффект; live-тесты не выполнять.
- [x] Провести независимую проверку готового документа на совместимость API 2, единственного владельца progress и все пять Review Focus сценариев.
- [x] Проверить относительные Markdown-ссылки и `git diff --check`; для нового документа использовать также `git diff --no-index --check /dev/null <path>` (код 1 допустим при наличии diff без ошибок whitespace).
- [x] Передать конкретный документ пользователю на приёмку; отметить явно оставшиеся вопросы. Не начинать продуктовую реализацию до принятия FP-02.

## Self-review of this plan

Покрытие: §3/9 FP-01 → Task 1; §4/5/6 → Task 2; recovery и sync §4/7 → Task 3.
Все пять Review Focus сценариев назначены задачам. Продуктовые функции остальных
FP-карточек намеренно требуют собственных планов после этих контрактов.
Unit tests для изменения Markdown не требуются; примеры контрактов не объявляются
доказательством работающей реализации. Существующие пользовательские изменения
в рабочем дереве не включать в посторонний коммит.
