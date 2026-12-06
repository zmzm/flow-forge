# FP-02 — контракты задач, запусков, проверки и разрешений

Дата: 2026-12-06. Статус: **принят пользователем 2026-12-06**, продуктовая реализация отсутствует.
Владелец документа и решений: основной агент. Пользователь принял FP-02
сообщением «принимаю» после передачи финальной редакции. FP-02 завершена как
дизайн контрактов; реализация требует отдельных планов следующих задач.

Основания: [FP-01](2026-12-06-flowforge-platform-design.md),
[план FP-02](../plans/2026-12-06-flowforge-platform-contracts.md),
[API 2](../../execution-service.md), [проекты](../../projects.md),
[направление TUI](2026-12-06-flowforge-platform-tui-direction.md),
[карточка FP-02](https://trello.com/c/BBe4l49Z),
[START](https://trello.com/c/mtb3bBNA).

Документ задаёт будущие нормативные контракты. JSON ниже — примеры формы,
не существующие API и не доказательство работающей реализации. Существующие
CLI, watcher v1 и service API 2 сохраняют свои версии и смысл.
Миграции рабочих данных, transport Codex (FP-04/18), UI и scheduler сюда не входят.

## 1. Решение и альтернативы

Предлагается расширять native queue/history версионированными полями, а решения
review/approval и метаданные интеграций хранить отдельными атомарными records.
Progress остаётся в queue/history; service хранит только request/process claims.
Общий пул — read-only проекция проектов, а не изменяемая копия очередей.

Альтернативы: поместить все данные в queue — проще локальная транзакция, но смешивает
внешние события и права с native progress; новая общая БД — допускает транзакции,
но требует отдельного решения о миграции и меняет уже принятые границы.
Выбор файловых расширений — предложение автора FP-02: сохраняет текущие atomic
replace/flock и позволяет внедрять контракты постепенно. Выбор БД не сделан.

## 2. Идентичность и правила форматов

Все records имеют `schema_version` (целое), `record_id`, `revision` (целое >=1),
`created_at` и `updated_at` (UTC RFC3339). Immutable evidence records не изменяются: новое решение создаёт новую запись
решения. Approval aggregate содержит append-only decisions/consumption/revocations
под одним стабильным approval_id и CAS revision; его атомарная замена не удаляет
историю событий. Mutable record меняется через compare-and-swap
по `revision`; несовпадение возвращает conflict, без last-write-wins.
Ссылки сравниваются по всем компонентам, не по отображаемому имени/пути.
UUID — каноническая lowercase запись; digest — SHA-256 в lowercase hex, 64 символа.
`null` — неизвестно/отсутствует, не пустая строка и не успешное значение.
Неизвестные enum, отсутствующие обязательные поля, отрицательные счётчики,
недействительные ссылки и несовпадение digest делают запись непригодной для запуска.

### 2.1. Ссылки

| Shape | Обязательные поля и валидация |
| --- | --- |
| ProjectRef | `project_id`: immutable UUID регистрации; `workspace_id`: UUID канонического workspace. Путь — locator, не ID |
| TaskRef | `project_id`, `workspace_id`, `queue_id`: UUID очереди, `local_id`: непустая строка. Уникальность — полная четвёрка |
| RunRef | `task`: TaskRef, `run_id`: UUID платформенной попытки; каждый reviewer/repair имеет свой run_id |
| CardRef | `provider: "trello"`, `workspace_id`, `board_id`, `card_id`: полные provider IDs; shortLink только locator |
| ApprovalRef | `approval_id`: UUID, `scope_digest`: digest точного scope, `decision_revision`: >=1 |

Project/queue UUID назначаются при регистрации, сохраняются при перемещении пути.
Копия проекта получает новые IDs; одновременное подключение двух копий с одинаковыми
IDs блокируется doctor до явного remap. Разные регистрации одного канонического
workspace не дают обходить workspace lock или лимит исполнения.
Перерегистрация/смена binding не переносит approvals автоматически.
RunRef не меняет формат существующего native attempt ID (opaque
`timestamp_uuidhex_task`). Native history хранит однозначный binding platform run UUID
↔ native attempt ID ↔ API 2 request/execution ID; последний сохраняет существующее
детерминированное соответствие request UUID. Ни один из этих ID не подменяет другой.

```json
{
  "project_a": {
    "project_id": "11111111-1111-4111-8111-111111111111",
    "workspace_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
  },
  "task_a": {
    "project_id": "11111111-1111-4111-8111-111111111111",
    "workspace_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
    "queue_id": "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
    "local_id": "f2-d8"
  },
  "task_b": {
    "project_id": "22222222-2222-4222-8222-222222222222",
    "workspace_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
    "queue_id": "dddddddd-dddd-4ddd-8ddd-dddddddddddd",
    "local_id": "f2-d8"
  }
}
```

Эти задачи различны. Session title, request key, dependency, log lookup,
review и export используют полную ссылку. Bare `f2-d8` допустим только после
однозначного выбора проекта/очереди. Смена Trello board меняет CardRef и требует
подтверждения binding; это не создание новой задачи при доказанном переносе карточки.

### 2.2. Минимальные shapes records

Ниже — обязательные поля **payload** сверх общего envelope. Ссылки разворачиваются
по §2.1. `digest` включает тип и schema version, чтобы разные типы не совпадали.
Canonical JSON для hash: UTF-8, sorted keys, compact separators, без NaN/Infinity;
времена заранее приведены к UTC, числа лимитов — целые минимальные единицы.
Массивы с порядком (workflow) сохраняют порядок; множества refs сортируются.
Hash payload исключает собственное вычисляемое digest поле и audit timestamps;
все включённые fields перечислены соответствующим shape, неизвестные поля запрещены
до новой schema version. Envelope revision включается только для mutable refs/CAS,
а не в content hash неизменившегося input.

| Record | Payload и ограничения |
| --- | --- |
| TaskPolicy | `task`, `task_revision` >=1, `source_digest`, `scope_digest`, `criteria_digest`, `profile`, `workflow_ref`, `overrides`, `dependencies`, `paused`, `selection_actor`. Revision растёт при смысловом изменении задания; sync cursors её не меняют |
| ProfileSnapshot | `profile_id`, `profile_version`, `workflow_id`, `workflow_version`, `workflow_digest`, `steps`, `policy_digest`, `snapshot_digest`. Все версии immutable; steps непустой ordered array |
| StepSnapshot | `id`, `role`, `runner`, `agent`, `model`, `instructions_digest`, `inputs`, `outputs`, `resolved_from`. Каждый effective value имеет источник и версию; неизвестный требуемый model/config блокирует dispatch |
| RunSnapshot | `run`, `kind` = implementation/reviewer/repair, `task_revision`, `scope_digest`, `profile_snapshot`, `input_digests`, `dependency_evidence`, `base_revision`, `execution_spec_digest`, `permission_refs`, `budget`, `parent_run` (null или RunRef), `request_id`. Immutable до dispatch; sealed snapshot_digest включает все эти значения |
| ResultEvidence | `run`, `snapshot_digest`, `terminal_history_ref`, `base_revision`, `result_revision`, `diff_digest`, `artifact_digests`, `implementation_fingerprint`, `observations`. Терминальный native result, не process exit |
| Review | `review_id`, `target_run`, `reviewer_run`, `task_revision`, `implementation_fingerprint`, `criteria_digest`, `findings`, `verdict`, `evidence_refs`. Reviewer run должен отличаться от target и иметь независимую сессию |
| Approval | `approval_id`, `kind` = run/tool_action/accept_result, `subject`, `scope_digest`, `actor`, `decision`, `requested_at`, `issued_at`, `expires_at`, `events`, `evidence_refs`, `supersedes` (null или ApprovalRef). Actor имеет проверенную authority; срок проверяется до действия |
| SyncBinding | `task`, `card`, `source_revision`, `source_digest`, `last_import_event_id`, `export_intent_refs`, `ack_revision`. Не содержит authoritative task/run status |
| ExportIntent | `intent_id`, `binding_revision`, `target`, `field_patch`, `expected_remote_digest`, `evidence_refs`, `idempotency_key`, `delivery_state` |
| Observation | `run`, `metric`, `value` (number или null), `unit`, `source`, `observed_at`, `coverage`, `reason` (null или причина unknown). `source` содержит adapter/version и evidence locator |

Digest строится без цикла: сначала `execution_spec_digest` от разрешений-независимой
спецификации (task/scope, config, inputs/dependencies, capabilities/budget и request ID).
Approval scope ссылается на этот digest; `scope_digest` approval не содержит final
snapshot_digest. Затем final RunSnapshot добавляет ApprovalRefs и получает sealed
snapshot_digest. Проверка grant сравнивает execution_spec_digest и exact subject,
а не требует хеш будущего snapshot. ResultEvidence ссылается на sealed digest.

`profile` в TaskPolicy — явный ID/version выбора пользователя, не догадка по размеру
задачи. Workflow/agent/instructions/config content-addressed либо сохранены immutable
с digest; ссылка на изменяемый файл сама по себе недостаточна для воспроизводимости.
`resolved_from` для каждого поля: `{layer, ref, revision, digest}`; `layer` одно из
`task_step`, `task`, `project`, `profile`, `native_role`. Секреты и chat connections
не сериализуются; фиксируются только идентификатор разрешённого credential context
и capabilities без credential values.

## 3. Единственный владелец и хранение

| Поля | Единственный authoritative owner | Другие представления |
| --- | --- | --- |
| Source title/description/source criteria/links | Trello для Trello source; task.md для directory source | Queue хранит импортированный snapshot + hash; локальная правка через явный override |
| Local profile, workflow choice, dependencies, pause, scope/criteria overrides | `platform_policy` в native queue task row | Trello может предлагать изменение через intake, но не перезаписывает policy |
| Native status, checkpoints, outputs, sessions, attempt history | Native queue/history под Execution | Service, TUI и Trello только проецируют |
| Task platform state | Чистая функция policy + native history + decisions | Не хранится как второй authoritative status |
| Request input/key, worker claim, process PID/exit | Существующий API 2 request store | Не является task result и не владеет progress |
| RunSnapshot и terminal ResultEvidence | Расширения native attempt history | Immutable input snapshot сохраняется до spawn; evidence добавляется владельцем history |
| Review verdict/findings | Immutable review record, созданный из отдельного reviewer run | Native result reviewer должен существовать; process failure не verdict |
| Permission/acceptance decisions, revocations | Decision records с audit actor | Никакие Trello list/checkbox/комментарий не являются approval |
| Card binding, import receipt, export intent/ack | Per-project integration records | Не scheduler и не progress store |
| Usage/time/rework | Evidence observations в native history | Аналитика и общий пул вычисляются read-only |

Trello list/due/labels остаются внешними полями; их автоматическая запись возможна
только для явно настроенных mapping fields. Список Trello сам по себе не запускает
задачу и не делает её accepted. Источник критериев и их local override сохраняются
раздельно; effective criteria имеют единственный deterministic precedence:
явный local override > source snapshot. Изменение обоих создаёт conflict на intake,
не молчаливое объединение. Actor/основание каждого override обязательны.

Предлагаемое размещение: новые поля в queue rows `platform_schema_version: 1`,
`platform_policy`; extensions snapshot/evidence и binding IDs — в native history этих rows.
В project state artifact root (не в task source directories) — каталог
`platform/v1/` с `identity.json`, `reviews/<uuid>.json`, `approvals/<uuid>.json`,
`integrations/<binding-uuid>/...`. Это схема хранения FP-02 v1; API 2 request schema 2
не переименовывается и не получает platform progress. Private central agents
и prompts не копируются в tracked docs.

Authority records (approvals, binding configuration, pilot permit) принадлежат
доверенному supervisor, не worker. Передача actor string не доказывает полномочия:
команда поступает через authenticated user/operator channel, supervisor проверяет
role, записывает audit и исполняет CAS. Worker получает read-only snapshot и узкий
result channel; его OS/sandbox capability запрещает запись/замену authority records,
их parent directories и permit. Worker не получает supervisor credential.
Если adapter не обеспечивает эту границу, unattended privileged действия недоступны;
политика требует operator-mediated handoff, а не доверяет самоописанному actor.
Размещение под project state root само по себе не является security boundary.

### 3.1. Атомарные границы и конкуренция

Queue mutation: существующая короткая mutation transaction + atomic replace/fsync.
Execution: canonical workspace → queue → runs locks, в этом порядке; recovery
только с Execution lease. Глобальный pilot permit берётся до Execution, не ожидается
при удержании queue mutation lock; один порядок у CLI/TUI/service. Permit удерживает
в том числе reviewer; unknown outcome не освобождает его по одному истечению TTL.

Sidecar mutation: per-record flock, CAS revision, temp+fsync+replace+directory fsync.
Immutable records создаются create-if-absent; тот же ID/content — повтор, иной content —
conflict. Для нескольких records нет обещания общей filesystem-транзакции:
сначала durable intent/immutable evidence, затем ссылка из владельца, затем ack.
При чтении отсутствующая/невалидная ссылка означает blocked/unknown. Orphan decision
не применяется без повторной валидации binding; orphan evidence сохраняется для
reconciliation. Нельзя держать sidecar lock во время ожидания native locks/HTTP.
Grant/consume/revoke сериализуются одним per-approval lock и CAS aggregate revision.
Consumption — durable event с command/request/tool ID и execution_spec_digest;
повтор того же subject возвращает receipt, другой subject после consumption запрещён.
Revocation добавляется в тот же aggregate, включая consumed active run. На enforceable
handoff supervisor повторно проверяет latest revision, expiry/revocation и binding,
фиксирует consumption и передаёт единственное действие adapter. Если действие уже
передано до revoke, оно может завершиться; новые действия запрещены, active run
отменяется. Crash между consume и handoff — unknown, не право на второй handoff;
только доказательство no-dispatch позволяет закрыть старое решение и запросить новое.
Для acceptance CAS проверяет current target и decision в той же owner transaction;
при cross-file intent outcome неизвестен, пока reconciliation не подтвердит refs.
Итог исполнения становится виден только через native evidence. Crash между записями не создаёт права replay.

### 3.2. Миграция и rollback

1. Doctor/dry-run только читает: версии, IDs/коллизии, битые строки, ссылки,
   источник evidence, предстоящие extensions. Выдаёт diff/отчёт без изменения очереди.
2. После отдельного разрешения и quiesce получить Execution locks; подтвердить,
   что нет живого/unknown worker. Взять queue mutation lock на операции записи.
3. Backup bytes очереди/config/platform metadata + manifest hashes/schema versions;
   backup хранится вне заменяемых файлов. Не переносить credentials в backup документации.
4. Подготовить новые records, проверить ссылки и hashes, записать migration intent,
   затем atomic queue replacement; записать commit marker. После crash определить
   фазу по manifest, hashes и marker; несовпадение блокирует записи.
5. Неизвестная major/schema version или corruption — только read-only doctor,
   без запуска, восстановления строк и «исправления» путём удаления metadata.
6. Rollback под теми же locks восстанавливает совместимый формат через отдельный
   manifest, а не слепое копирование старой очереди. Сохраняет monotonic tombstones
   использованных request keys/claim IDs и superseded/revoked approvals вне rollback
   набора. Старые permissions не оживают; новый запуск требует нового решения.
   Если старый reader не понимает tombstones/schema, execution запрещено до upgrade.

Legacy `done` сохраняет прежний технический успех. При импорте:
`execution_outcome=succeeded`, `acceptance=unknown`, `platform_state=review` с причиной
`legacy_evidence_missing`; до новой проверяемой evidence и acceptance зависимость
не satisfied. Миграция не синтезирует review, approval или model usage.

## 4. Состояния и переходы

### 4.1. Общие правила команд

Каждая mutation имеет scoped `command_id`, `expected_revision`, actor/authority,
payload digest и durable receipt. Повтор того же ID/payload возвращает receipt;
тот же ID с иным payload — conflict. Отказ не меняет состояние, возвращает reason,
actual revision и недостающие evidence. Actor executor не может сам себе выдать
permission/acceptance. «Владелец» ниже означает единственного писателя; projections
пересчитываются после durable записи. Таймер не имеет права объявлять успех.

### 4.2. Task — вычисляемое состояние

Приоритет проекции: integrity/reconciliation block → running native attempt →
валидное acceptance текущей revision и dependency evidence → blocked prerequisites → review результата →
ready → pending. Конкретная причина возвращается рядом со state. Безопасность:
при изменении scope во время run проекция остаётся running с `scope_changed`; новые
опасные действия запрещены, завершение старого run не принимает новую revision.
Acceptance current только если captured dependency TaskRefs/revisions/result digests
всё ещё валидны; downstream проверка рекурсивно применяет это правило. Изменённый
upstream инвалидирует applicability dependent acceptance, даже если локальный diff
не изменился; блокировка не скрывается приоритетом done.
Paused scheduling отображается отдельным флагом; ready не равен разрешению dispatch.

| Переход | Actor; preconditions | Mutation owner / durable evidence | Отказ; повтор |
| --- | --- | --- | --- |
| absent → pending | Coordinator intake; источник валиден и binding уникален | Queue transaction + intake receipt и TaskPolicy | duplicate binding возвращает ту же TaskRef; hash conflict блокирует intake |
| pending/blocked → ready | Coordinator/operator; приняты scope/criteria/profile, зависимости accepted, preflight valid | Policy/evidence owners; readiness вычисляется | missing/cycle/unavailable capability → blocked; повтор пересчитывает |
| ready → running | Coordinator dispatch; не paused, свежая revision, разрешение, budget, permit/locks | API 2 durable claim + Execution native start/snapshot | conflict/expired approval → без spawn; тот же request только lookup |
| running → review | Execution; технический success и evidence, либо legacy success без evidence | Terminal native history | нет terminal evidence → unknown/blocked; повтор не создаёт run |
| running → blocked | Execution/operator; failed/cancelled/unknown outcome | Native terminal history либо reconciliation evidence | process exit без history не успех; повтор lookup |
| review → done | User/уполномоченный acceptor; независимый passed review точного результата и acceptance | Approval owner; projection проверяет все digests | stale/expired/revoked → review; повтор возвращает решение |
| review/blocked → ready | User/coordinator; разрешён repair/retry, лимиты и зависимости проверены | Новая policy/command receipt, затем новый request при dispatch | тот же request key не retry; превышен repair limit → blocked |
| done/review/ready → pending/blocked | Source/operator меняет scope/profile/criteria/dependencies | Policy revision + audit; старые decisions исторические | изменение не применено при CAS conflict; повтор receipt |
| done → review | Обнаружен drift diff/artifact либо отозвана acceptance | Evidence/decision owner; прежняя acceptance не совпадает | нельзя сохранить done вручную; повтор projection |

Dependency: точная TaskRef + требуемые task revision/criteria (либо `latest_accepted`
с разрешением при каждом dispatch). Satisfied только от валидного acceptance,
не native done. Missing, inaccessible и cycle — blocked с цепочкой ссылок; циклы
проверяются по всем подключённым проектам, отсутствие доступа не считается успехом.
Изменение upstream результата инвалидирует dependent input fingerprints и требует
повторной проверки до запуска; работающий dependent получает `inputs_changed`.

User decision по результату различает `accept`, `return_with_reason`, `reject`.
Return требует reason/findings, сохраняется decision owner, task blocked до явно
разрешённой repair попытки (лимит сохраняется). Reject также требует reason, закрывает
текущий result без acceptance и блокирует automatic retry; дальнейшая работа требует
нового явного scope/решения пользователя. Это не execution failure и не удаление
истории. Повтор command возвращает тот же decision.

Manual override не устанавливает done/ready напрямую. Пользователь может изменить
scope/dependency/profile, pause, принять/отклонить результат или дать новое разрешение;
каждое решение сохраняет actor/reason/revision и проходит те же guards.

### 4.3. Run — одна native попытка

Run state проецируется из native history, claim и liveness evidence; API 2 process
state хранится отдельно. `succeeded` — технический результат, не Task done.

| Переход | Actor; guard | Owner / evidence | Отказ; повтор |
| --- | --- | --- | --- |
| absent → prepared | Coordinator запрашивает, Execution с lease записывает; validated snapshot/request | Native history extension, связанная с request UUID | existing request возвращает тот же run_id |
| prepared → running | Execution; durable claim, разрешения, pilot permit, canonical locks | Native start/session + snapshot до spawn | stale preflight → failed без spawn; повтор запроса не dispatch |
| prepared → cancelled | User; доказано отсутствие dispatch | Native terminal history + cancellation command | при dispatch race — cancel running protocol |
| running → succeeded | Execution; step exit 0, нет error event, все outputs/hash проверены | Native terminal result + ResultEvidence | отсутствие evidence → unknown; повтор тот же terminal |
| running → failed | Execution; error/timeout/exception | Native failure stage/log/checkpoints | timeout не review verdict; повтор lookup |
| running → cancelling → cancelled | User/authorized coordinator; cancel scope валиден | Cancel intent, terminate/reap evidence и native terminal | живой процесс остаётся cancelling; повтор только проверяет/эскалирует existing cancellation |
| prepared/running/cancelling → unknown | Reconciler; dispatch/terminal outcome нельзя доказать | Reconciliation reason/evidence locator | не создавать replacement run и не отпускать permit |
| unknown → running/terminal | Execution/operator; найден тот же живой worker или terminal history | Native evidence, reconciliation receipt | PID один без identity/start-time недостаточен; недоказанное остаётся unknown |

Terminal run immutable. Retry/repair создаёт новый RunRef с `parent_run`, новым
command/request key и повторной авторизацией. Resume проверенных checkpoint внутри
новой попытки сохраняет прежнюю lineage/session правила, не меняет terminal историю.
Unknown не является terminal failure и не даёт разрешения повторить выполнение.

Pause scheduling запрещает следующие dispatch; текущий subprocess продолжает работу.
Cancel относится к конкретному RunRef, завершает группу процессов с escalation/reap
по существующему Execution/OpenCode протоколу. Detach закрывает observer/клиент,
не посылает cancel и не освобождает permit. Потеря клиента не меняет права запуска.

### 4.4. Review и Approval — отдельные сущности

| Review transition | Actor / guard / owner / evidence | Отказ и повтор |
| --- | --- | --- |
| absent → requested → running | Coordinator; immutable target evidence; review record ссылается на отдельный reviewer RunRef | тот же review command использует тот же reviewer run |
| running → passed / changes_requested | Independent reviewer; reviewer native success + structured findings + target hashes | error/timeout → inconclusive, не passed; record immutable |
| running → inconclusive | Execution/reconciler; failure/unknown reviewer | блокирует acceptance; новый review требует нового запроса |
| passed/changes_requested → stale (projection) | Изменился target fingerprint/criteria/revision | старый record сохранён; новое review, не редактирование verdict |

| Approval transition | Actor / guard / owner / evidence | Отказ и повтор |
| --- | --- | --- |
| absent → requested | Coordinator; exact typed scope, snapshot/target и authority class | durable request решения; повтор ID возвращает его |
| requested → granted / denied | User/authorized approver; authenticated actor и неизменный scope | decision record; executor не разрешён; conflict требует нового запроса |
| granted → consumed | Dispatcher; exact request/tool action, не истёк и не отозван | CAS consumption receipt привязан к одному command/request |
| granted → expired / revoked / stale | Clock / approver / changed scope; decision projection или revocation record | запрещает новое действие; не стирает факт уже выполненного действия |
| consumed → historical | Завершено действие либо сменился scope | receipt остаётся, повтор команды только lookup; новое действие требует нового разрешения |

Принятые TTL (предложены автором и приняты пользователем): run permission 24 часа от granted до dispatch,
опасный tool action 10 минут от granted, result acceptance request 7 суток
от requested до решения. `requested_at` обязательно для acceptance request;
`issued_at` — время grant/decision, а не новый старт его исходного срока.
Проверка — `now < expires_at`; на равенстве permission истёк. Clock rollback/неуверенное
время блокирует использование и требует доверенного времени. Выданное разрешение
не прерывает автоматически начатый run по TTL, но новые side effects требуют
действующих прав. Отзыв активного run запрещает новые действия и инициирует cancel;
не обещает отменить уже совершённый эффект.

Acceptance после решения не имеет календарного TTL: действует только на exact
result/revision/review и до revoke; срок 7 суток относится к возможности принять
предложенный результат. Approval record `kind=accept_result` использует expires_at
для срока решения, а не срока жизни принятого доказательства. Это различие обязательно
в UI и в validator; expired request нельзя превратить в accepted задним числом.

## 5. Snapshots, профили и инвалидирование

Профили: legacy — существующие steps; small-fix — quick-fix → независимый review;
standard — grounded → execution → review; full — concept → grounded → execution →
review; repair — конкретный прежний результат/findings → новая работа → новый review.
Profile шаги — роли FlowForge. Native subagents внутри шага остаются под его adapter,
не превращаются в новые platform roles и не подменяют независимый reviewer run.

Resolution для new-mode compatible fields:
explicit task step override > task override > project profile/default > selected
profile step value > native role default. Выбор profile/task workflow сначала
фиксирует ordered steps и допустимые input/output contracts; step override не может
обойти обязательный independent review. Explicit compatible step model выигрывает;
без него native agent frontmatter остаётся источником модели. Legacy steps.json
model/native agent semantics неизменны, глобального MODEL override не вводится.
Incompatible runner/agent/model/profile capability — preflight error, без fallback
на другой model или молчаливого отключения проверки. Codex остаётся unverified/
unavailable для неподтверждённых комбинаций до FP-04/18.

Каждый input/output: `{name, kind, locator, digest, required}`; первый input берётся
из source, последующие — из declared предыдущих outputs, review — из immutable
result bundle/diff/criteria. Built-in legacy filenames и step_message сохраняются;
new profiles задают contracts явно, custom step IDs проходят прежнюю валидацию.
RunSnapshot закрепляет эффективные значения и источник каждого, включая task/profile/
workflow revisions, native config и instructions. Проверка повторяется под Execution
lease непосредственно перед spawn; mismatch означает отказ, не новый snapshot
под старым approval.

| Изменение | Инвалидирование |
| --- | --- |
| Profile/version, workflow order/contracts, effective runner/agent/model/instructions | Checkpoint изменённого шага и всех downstream; если mapping не доказан, всей цепочки |
| Source/input digest | С первого потребителя input и downstream |
| Criteria/scope/permissions | Новая task revision и проверка прав; review/acceptance stale; reuse вычислений только при доказанно одинаковых input/snapshot |
| Diff/artifact/base revision после review | Implementation fingerprint новый; review и acceptance stale, новый reviewer run |
| Только label отображения/sync cursor | Не инвалидирует вычисления, audit metadata меняется |

`implementation_fingerprint` включает TaskRef/revision, snapshot, base/result revision,
полный diff (включая untracked deliverables), digests outputs и criteria. Перед review,
acceptance и export Done fingerprint проверяется заново под защитой от mutation;
если workspace нельзя заморозить, используется immutable result bundle с ограничением
applicability ниже; последующее применение bundle отдельно проверяет соответствие
workspace. Один лишь HEAD не доказательство.

Пример: R1 → review V1 passed для F1 → пользователь меняет diff (F2).
V1 остаётся историей, platform task снова review; accept(F1) отвергается `stale_result`.
Ручной drift F2 сам по себе не ResultEvidence R1. Нужен новый явно разрешённый
implementation/repair run R2, который валидирует inputs и создаёт собственный
immutable terminal evidence F2 (repair расходует allowance). После этого V2 проверяет
R2/F2; только acceptance(R2,F2,V2,current task revision) может дать done.
Старый ResultEvidence не заменяется и не редактируется.

Владелец native history под Execution lease устанавливает current result RunRef
монотонным CAS generation только после terminal evidence; active/unknown новый run
блокирует приёмку старого. Accept/export проверяют current RunRef, generation,
dependency fingerprints и immutable bundle. Workspace drift сверяется заново:
если workspace нельзя защитить от изменения на время проверки/decision handoff,
приёмка применима лишь к exact immutable bundle, а соответствие текущему workspace
остаётся unverified и Done/export workspace запрещён. Новая current generation
требует нового review/acceptance. Legacy done без bundle эту цепочку не удовлетворяет.

## 6. Полномочия и ограничения

| Actor | Разрешено | Необходимое основание |
| --- | --- | --- |
| Coordinator | Intake, readiness, предложить profile, запросить run/review/repair, export разрешённых полей | Policy и permissions, никаких самостоятельных расширений scope |
| Executor | Действия конкретного immutable run, checkpoint/results, запрос опасного tool action | Bound run permission и adapter/tool capabilities |
| Independent reviewer | Read exact result, findings/verdict в отдельной сессии | Review scope; не меняет проверяемый diff и не принимает его за пользователя |
| User/authorized acceptor | Scope/profile/criteria, run permission, dangerous action, acceptance/revoke | Явная authority и exact subject; audit actor обязательный |
| Reconciler | Read/сопоставить evidence, recovery через Execution, заблокировать неизвестное | Никаких новых run permissions или слепого replay |

Run permission scope включает TaskRef/revision, execution_spec_digest, workspace, разрешённые
roots/actions/network capabilities, budget/time policy, credential context и request ID.
Tool permission дополнительно включает `tool_request_id`, tool+normalized arguments
hash, affected targets и precondition digests. Решение для другого файла/команды/
аккаунта/модели не подходит. Изменение scope/instructions/model/input требует новой
проверки permission и при необходимости нового решения; старый grant не «расширяется».
Разрешение пользователя здесь не передаёт chat credentials/connections subprocess.
Dangerous action без native возможности enforce/pause считается unavailable:
adapter не может заявить гарантии, которые transport не предоставляет.

В пилоте один активный native run глобально по подключённым проектам; reviewer
занимает тот же permit. Native subagents считаются частью этого run, доступны только
в его policy/budget; это не разрешение на второй platform run. Human acceptance не
удерживает permit. Unknown worker/outcome удерживает reservation до доказанного
reconciliation. Distributed/multiple-host scheduler требует нового дизайна.

Не более **двух repair attempts на task revision**, включая начатые repair с failure,
cancel или unknown; первоначальный implementation и reviewer runs не расходуют этот
счётчик, но расходуют бюджет/время. Reviewer failure не считается repair и не даёт
бесконечных повторов: число review retries и общий лимит runs явно заданы budget
policy; отсутствуют → автоматический retry запрещён. Новая revision создаётся по
смысловому изменению, а не для сброса лимита; перенос repair allowances требует
явного нового user decision и audit. Retry технической ошибки также требует нового
request, исчерпание policy → blocked с причиной. Coordinator не сбрасывает счётчики.

Run budget содержит max wall time, max runs/review retries, repair ceiling=2,
monetary/token caps (null если не измеряются), unknown_usage_policy и источник
измерения. Numeric time/spend defaults здесь не угадываются: до dispatch они должны
быть заданы пользователем/проектом в snapshot. Legacy timeout=3600 и TERM→KILL через
10 секунд сохраняются как существующее поведение legacy, не новая глобальная policy.

Observation examples: wall time measured по monotonic clock и native timestamps;
provider tokens/cost — только при наличии adapter evidence; rework count — native
repair lineage, не оценка модели. Missing observation имеет value=null,
coverage=unknown и reason, а не 0. Частичная usage не выдаётся за total; reviewer
и native subagent usage включаются только при доказанном покрытии, без double count.
Unknown usage по умолчанию блокирует новые автоматические платные dispatch/retry.
Пользователь может отдельно разрешить bounded run с unknown spend, явным time/run
cap и предупреждением об отсутствии hard monetary guarantee. Если обязательный
hard spend cap нельзя enforce, permission отклоняется `budget_unenforceable`.
Сравнение расходов на accepted task использует весь lineage, помечает неполноту
и не исключает неудачные попытки/проверки из знаменателя затрат.

## 7. Idempotency, crash windows и reconciliation

`event_id` внешнего события = provider + workspace/board/card + provider action ID;
если provider не даёт ID, poll observation key = binding + previous applied binding
generation + newly observed remote field digest. CAS generation делает retry той же
observation no-op, но A→B→A — новое событие, а не поглощённый старый digest.
При remote digest без изменений poll — no-op без нового event. Полную невидимую
между polls историю восстановить нельзя; polling обещает current state, не все events. `command_id` — логическое действие, `request_id` —
API 2 durable operation, `run_id` — native attempt. Они связаны явно, не заменяют друг
друга. Dedupe receipts хранят payload hash, TaskRef и result locator. Tombstones не
удаляются, пока событие/ключ может быть повторно доставлен; архив не освобождает ключ.

Platform intake не вводит второй scheduler. Ordinary eligible execution использует
существующий API 2 accept/claim и Execution. API 2 принимает только todo/failed:
reviewer/repair технически done task нельзя протолкнуть сбросом native status.
Для них нужен будущий versioned auxiliary attempt operation, до реализации capability
такие requests отклоняются как unsupported. Его обязательный payload: kind
(reviewer/repair), TaskRef, expected task revision, target RunRef/fingerprint,
parent RunRef, execution_spec_digest и request key. Claim semantics те же; native
Execution владеет отдельной attempt entry того же task history. Reviewer оставляет
исходный технический result/status и checkpoints прежнего implementation нетронутыми;
repair создаёт новый implementation result, сохраняя прежнюю history. Проекция всегда
различает kind и выбирает implementation, не reviewer output, как current result.
Это будущая версия контракта, а не новый смысл существующего API 2 endpoint.

Порядок dispatch: service может spawn request worker после durable request; worker
сначала durable claim, затем pilot permit, canonical Execution locks, native prepared
snapshot, preflight/permission handoff и только затем model subprocess. Worker process
не является native model run; prepared history пишет только Execution под lease.
Нормализация request key/payload и UUID→execution ID
сохраняют текущий API 2 contract; platform snapshot binding добавляется в будущей
совместимой версии, а не меняет payload hash прежних принятых requests задним числом.

| Crash window | Durable point / evidence после restart | Допустимо | Запрещено |
| --- | --- | --- | --- |
| Intake до receipt/queue | Binding/event intent до mutation; queue содержит unique source binding | Под lock найти existing TaskRef, завершить receipt или создать единственную task | Вторая task из-за потерянного receipt |
| После durable API request, до ответа | Request key + normalized payload + UUID | Lookup той же operation | Новый key при lost response |
| Claim до spawn | API 2 process claim + native prepared snapshot | Проверить worker identity, native locks/history; недоказанное → unknown | Вторая claim/dispatch accepted work |
| Spawn до session/result записи | Claim + worker evidence, возможно native log/session | Найти живого orphan worker; присоединить read-only observer | Считать dead по одному stale timestamp и replay |
| Native result до process exit | Terminal native history с request_id | Проецировать result независимо от process report | Перезапуск из-за потерянного process exit |
| Process exit до terminal history | Process state известен, native result отсутствует | failed/unknown projection по existing contract, operator reconciliation | Process exit=0 → succeeded/accepted |
| Result до review/acceptance | Immutable native evidence, решения отсутствуют | review, запросить решение после проверки fingerprint | Синтезировать accepted |
| Export intent до HTTP | Intent с exact fields/target/revision/idempotency | Reconcile target, затем conditional write если доказано безопасно | Новый native run ради экспорта |
| HTTP outcome неизвестен, ack отсутствует | Intent + remote current state/action evidence | Прочитать и сопоставить effect; ack найденного результата | Слепой повтор комментария/неидемпотентной записи |

Lost response пример: POST(K,P) принят как request R, ответ пропал.
Повтор POST(K,P) возвращает R; POST(K,P2) → payload conflict. GET missing или
недоступный store не означает, что R не был принят. Даже при proven no-spawn
старый claimed request не replay: operator завершает reconciliation с evidence,
новая попытка требует нового ID и разрешения после исключения живого worker.

Живой orphan worker: существующий claim/request сохраняется, locks не обходятся;
новый observer не новый executor. Dead worker + stale running row: только Execution
под canonical locks помечает stale row failed по существующему протоколу.
Это само по себе не terminal
result принятого request: API 2 не выводит его из task row. Будущее typed audit
`interrupted/unknown` сохраняет request/run binding и известные факты recovery,
не синтезирует model failure/success; исход остаётся unknown без terminal evidence.
Acceptance не появляется. Lock conflict → busy, без удаления lockfile. Corrupt queue/
claim store → read-only blocked, backup/doctor/operator; нельзя «лечить» созданием
нового store. Permit теряется/владелец неизвестен → stop dispatch до audit native
process identity (PID+start identity+request), locks и terminal history всех projects.

### 7.1. Trello revisions и export

Remote revision token = latest relevant action ID плюс hash импортируемых полей.
Timestamp один недостаточен. Out-of-order событие сверяется с текущим remote state;
source snapshot обновляется через CAS TaskPolicy revision, receipt фиксируется даже
для no-op. Изменение remote source при local override показывает conflict и оба
значения; для нового dispatch нужен принятый effective scope, не last-write-wins.

Export intent содержит expected digest только полей, которыми владеет mapping;
перед записью читаются current fields. Изменившиеся remote fields → sync conflict,
не overwrite. Если provider не поддерживает atomic conditional update, остаётся race
между read/write: unattended overwrite конфликтных полей запрещён, требуется
operator reconciliation; нельзя обещать CAS Trello поверх read-then-write.
Для идемпотентного set-field после неизвестного HTTP outcome readback того же desired
значения позволяет ack; другое значение/неясная revision → conflict/unknown.

Автоматические комментарии в MVP не используются как обязательная доставка:
если нет provider idempotency key, неизвестный результат comment POST оставляет
intent unknown до обнаружения единственного matching marker/action или ручного
решения. Повтор не создаёт второй comment. Done export содержит ссылки на exact
review/acceptance; при изменившемся fingerprint intent stale. Повтор export никогда
не запускает исполнение и не меняет native result. Недоступность Trello сохраняет
локальную evidence/acceptance, показывает pending sync, а не повторяет задачу.

## 8. Матрица будущих offline contract tests

Это критерии следующих implementation plans, **не выполненные тесты FP-02**.
Каждый test использует fake adapters/clock/filesystem и не обращается к live services.

| ID | Input / fault | Expected projection/evidence | Запрещённый эффект |
| --- | --- | --- | --- |
| C01 | Два проекта, local_id=f2-d8 | Разные TaskRef/RunRef, scoped logs/dependencies | Correlation по bare ID |
| C02 | Повтор intake event после crash до receipt | Одна task, один binding, receipt восстановлен | Вторая task |
| C03 | POST accepted, lost response, повтор key/payload | Тот же request/run, один dispatch | Второй worker |
| C04 | Тот же key, другой payload; затем GET missing | Conflict; reconciliation required | Replay с новым key |
| C05 | Review passed F1, diff/artifact стал F2 | Stale; R2 создаёт новый evidence, затем V2 и новое acceptance | Done/export по V1 или ручному drift без R2 |
| C06 | Legacy done без evidence | Technical success, review/legacy_evidence_missing | Dependency satisfied/accepted |
| C07 | Usage отсутствует или partial | null/unknown, automatic paid dispatch blocked | Нулевой расход и обход cap |
| C08 | Live orphan + stale heartbeat | Running/unknown, permit reserved | Новый native run |
| C09 | Dead worker, stale row, lock занят | Busy; после lease recovery→failed | Recovery без Execution locks |
| C10 | Exit=0 без native terminal history | Unknown/неуспех по API 2 projection | Success по process status |
| C11 | Profile/instructions/model изменены | Stale snapshot/permissions/checkpoints с первого affected step | Dispatch старого approval |
| C12 | Expired/revoked tool permission, args hash иной | Denied, no side effect | Действие под чужим grant |
| C13 | Два repair начаты, один unknown | Repair ceiling reached, blocked | Третий repair/сброс через retry |
| C14 | Reviewer timeout + free human acceptance wait | Inconclusive, permit освобождён только после native terminal | Автоматический passed |
| C15 | Unknown worker в другом project | Global pilot dispatch blocked | Второй run, включая reviewer |
| C16 | Dependency missing/cyclic/legacy done | Blocked с reason и chain | Ready по Trello list |
| C17 | Export HTTP committed, response lost | Readback/ack либо unknown; native result тот же | Второй comment/native replay |
| C18 | Remote source changed + local override | Conflict, CAS revision mismatch | Молчаливое объединение |
| C19 | Migration crash до/после queue replace | Manifest-based reconciliation, нет запуска до consistency | Частичная миграция как ready |
| C20 | Rollback старых permissions/claims | Tombstones сохранены, grants не ожили | Повтор consumed request |
| C21 | Unknown schema/corrupt store | Read-only doctor/blocked | Перезапись старым reader |
| C22 | Pause, cancel, detach отдельно | Pause only scheduling; cancel same run; detach observer only | Cancel при закрытии UI |
| C23 | CAS race acceptance vs changed diff | Exact immutable bundle accepted или stale rejection | Acceptance изменяемого target |
| C24 | Native subagent usage overlap, reviewer cost unknown | Coverage partial/unknown, lineage preserved | Double count/ложный total |
| C25 | Approval digest construction | Spec digest → scope grant → sealed snapshot; все hashes воспроизводимы | Циклическое вычисление hash |
| C26 | Consume/revoke race и crash до handoff | Один CAS порядок, unknown handoff без replay, active cancel при revoke | Второе действие по consumed grant |
| C27 | Auxiliary review technically done task | Unsupported до capability; затем отдельный kind в native history | Сброс исходного task status или подмена implementation result |
| C28 | Worker пытается изменить authority parent/store | Sandbox/OS denied, supervisor identity проверена | Самовыдача approval/permit |
| C29 | Poll A→B→A и повтор последней observation | Обе смены применены, retry no-op по generation | Потеря возврата A по старому digest |
| C30 | Upstream accepted result изменился после dependent acceptance | Dependent acceptance stale/blocked recursively | Downstream ready по устаревшему done |
| C31 | Return-with-reason / reject пользователя | Durable разные decisions, blocked; repair только после разрешения | Auto-repair после reject |
| C32 | Stale recovery меняет task row failed без request history | Request outcome unknown, audit interrupted | Выдуманный terminal model result |

## 9. Приёмка и границы следующего шага

Принятые пользователем решения, предложенные автором: файловые extensions/sidecars с CAS,
immutable evidence и fail-closed cross-file reconciliation; TTL 24h/10m/7d с
бессрочной exact-result acceptance до revoke; unknown usage блокирует automatic
paid work; неатомарный Trello write не выдаётся за conditional CAS.
Цена этих решений: больше явных blocked/operator reconciliation состояний,
повторные approvals при изменениях и ограничения автоматического экспорта.

Для следующих задач нужны отдельные планы и реализация schemas/validators, atomic
protocols/migration tooling, UI/CLI transitions и всех C01–C32. Не определены этим
документом: Codex transport/capability matrix, конкретные project time/spend limits,
Trello field mapping и distributed coordination. Первые два блокируют dispatch
соответствующих неподтверждённых конфигураций; это не повод угадывать defaults.

FP-02 принята пользователем 2026-12-06. Приёмка покрывает контракты этого
документа, включая TTL и ограничения. Deployment, изменение рабочих очередей/служб
и платные live runs требуют отдельного согласованного scope.

## 10. Проверка документа — 2026-12-06

Независимый reviewer проверил draft против FP-01/плана и границ API 2. Найденные
существенные пробелы исправлены автором: цикл digest, provenance F2, authority и
consume/revoke race, вспомогательная операция review, binding native IDs, unknown
после stale recovery, poll A→B→A и dependency acceptance. После исправлений выполнена
проверка автором; повторное независимое review финальной редакции не проводилось.

Фактические проверки:

- Python stdlib `json`/`re`/`pathlib`: 5 относительных Markdown-ссылок существуют,
  JSON-пример парсится, C01–C32 присутствуют по одному, обязательные разделы найдены.
- `git diff --check`: exit 0.
- `git diff --no-index --check /dev/null docs/superpowers/specs/2026-12-06-flowforge-platform-contracts-design.md`:
  exit 1, вывода об ошибках whitespace нет; 1 означает наличие нового diff.

Это проверка текста и согласованности, не runtime validation контрактов. Unit/live
тесты, миграции и продуктовый код в FP-02 не выполнялись. Документ передан локальным файлом; commit/push не выполнены.
При передаче документа Trello ещё не обновлялся; после приёмки пользователь отдельно
поручил обновить связанные карточки и отметить FP-02 готовой. Пользовательские изменения в
AGENTS.md, README.md, docs/projects.md, pipeline_runner.py, tests/test_execution_completion.py
и остальные существовавшие docs/superpowers сохранены.
