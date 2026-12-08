# FP-04: Runner и адаптеры OpenCode/Codex

Дата: 2026-12-07. Статус: **принят пользователем 2026-12-07** сообщением
«хорошо, согласен» после пояснения выбора App Server.
Продуктовый код и live-запуски этим документом не выполняются.

## Основание и границы

Задача: [FP-04](https://trello.com/c/1mkW5bUk).
Правила: [START](https://trello.com/c/mtb3bBNA), применимые AGENTS.md.
Принятые основания:
[FP-01](2026-12-06-flowforge-platform-design.md) и
[FP-02](2026-12-06-flowforge-platform-contracts-design.md).
Их принятие подтверждено карточками FP-01/02; конкретный транспорт Codex ими
не утверждён. FP-17 зависит от FP-04, FP-18 — от FP-04/17: это потребители
интерфейса, а не обратные блокирующие зависимости.

Цель — подключать native исполнителей без переписывания pipeline и потери
OpenCode workflow. Роль шага, runner и модель должны разрешаться независимо,
с видимым источником значений и отказом при несовместимости.

В FP-04 входят typed Runner-контракт, OpenCode adapter, Codex adapter,
preflight/capabilities, terminal outcomes, совместимые события и offline tests.
Полноценные профили и каталог ролей остаются FP-17/05; UI approvals,
координатор, независимый review/acceptance и фоновые сервисы — отдельные задачи.
FP-04 предоставляет необходимые им интерфейсы, не реализует всю платформу.
Рабочие очереди, private prompts, auth, MCP и службы не мигрируются.

## Исходное поведение

Исследование Explorer и адресная проверка основным агентом, 2026-12-07:

- `flowforge_execution.py:78` — lease, recovery, preflight, история попытки.
- `pipeline_runner.py:362` — ordered steps, эффективные agent/model;
  `pipeline_runner.py:583` — наблюдение и сохранение native session;
  `pipeline_runner.py:732` — проверка результата и checkpoints.
- `flowforge_opencode.py:226` — subprocess, JSON events, timeout/heartbeat;
  `flowforge_opencode.py:57` — stop с TERM/KILL и уборкой процессов.
- `flowforge_models.py:19` — legacy StepConfig; `:35` — StepResult.
- [Execution service](../../execution-service.md) — API 2 хранит request/process
  claims, не вторую копию task progress и не новый scheduler.

Успех сейчас требует exit 0, отсутствия provider error, требуемого output и
проверки completion для execution. Cancel/timeout оставляют legacy task failed.
Наличие файла само по себе не доказывает успешное исполнение.

## Варианты и рекомендуемый выбор

| Вариант | Польза | Ограничение |
| --- | --- | --- |
| Только `codex exec --json` | Простой subprocess и JSONL для batch | Не подтверждён полный интерактивный цикл вопросов и approvals |
| Codex App Server через stdio | Явный протокол сессии, turns и взаимодействий | Больше состояний, нужны versioned fixtures и обработка server requests |
| Два Codex транспорта сразу | Batch и interactive доступны независимо | Дублирует поверхность проверки до появления измеренной необходимости |

Принятый выбор: общий Runner + существующий OpenCode; для Codex —
**App Server stdio**. `exec` остаётся
сравнённой альтернативой, второй production adapter сейчас не добавляется.
App Server не объявляется проверенным только на основании документации.
Если установленная версия не подтверждает обязательные возможности, Codex
недоступен для этого workflow; автоматической замены транспортом exec нет.

Публичная документация описывает JSONL и возобновление для
[exec](https://learn.chatgpt.com/docs/non-interactive-mode), а для
[App Server](https://learn.chatgpt.com/docs/app-server) — initialize,
thread/turn, interrupt, server requests и чтение effective config.
Это основание для выбора кандидата, не evidence native parity.

Локальная проверка без inference: `codex --version` → `codex-cli 0.174.0`;
`codex exec --help` → JSON, resume, profile, sandbox;
`codex app-server --help` → stdio и генерация JSON Schema.
Никакие auth/config файлы не читались, модель не запускалась.
Перед реализацией сохранить protocol fixtures/schema для этой версии;
при другой версии повторить проверку совместимости, не принимать её молча.

## Владельцы и файлы

Предлагаемые границы для последующего implementation plan:

| Файл / компонент | Ответственность |
| --- | --- |
| Новый `flowforge_runners.py` | Protocol, request/result/event/capability types, registry и выбор adapter |
| Новый `flowforge_codex.py` | App Server transport, handshake, request correlation, native events/session, cleanup |
| `flowforge_opencode.py` | OpenCode adapter поверх существующего исполнения; совместимые функции остаются |
| `flowforge_models.py`, `flowforge_workflows.py` | Совместимые optional runner/native binding fields; legacy defaults |
| `pipeline_runner.py` | Разрешение шага, вызов adapter, artifacts, checkpoints, legacy event projection |
| `flowforge_execution.py` и существующий preflight | Lease, повторный preflight перед spawn, native history и scoped evidence |
| CLI и текущие детали TUI | Доступность, причина отказа, requested/effective/observed config; без переделки меню |
| `tests/test_runners.py`, `tests/test_codex.py`, существующие regression tests | Fake runner/transport и прежний OpenCode contract |

Общие новые resource-owning интерфейсы получают явные типы и close/context
manager. Runtime dependencies не добавляются. Только основной агент принимает
архитектурные решения и финальный diff; непересекающиеся coding workstreams
при необходимости назначаются отдельно после принятия дизайна и плана.

## Runner-контракт

`Runner` предоставляет `probe/preflight`, `start`, `inspect/reconcile`.
`start` возвращает `RunnerAttempt`: поток typed events, `cancel`, `wait/result`,
`close`. Таймаут задаётся в request; adapter обязан применять его и завершать
свои процессы на всех путях выхода. Закрытие UI observer не вызывает close
владеющего worker и не означает cancel.

Request содержит scoped task/attempt/request references, workspace, step ID,
ordered artifact inputs/required outputs, native role binding, модель,
instructions/config fingerprints, permissions reference, timeout и разрешённые
native resume references. Секреты и содержимое auth не входят в request/snapshot.
Адаптер не пишет task progress, не выбирает следующий шаг и не делает retries.

Events содержат attempt/step identity, sequence, timestamp, kind и safe payload:
session, output, diagnostic, interaction_required, observation, terminal.
Native thread/turn/item IDs сохраняются с runner namespace. Доказанный terminal event
публикуется один раз; unknown — observation для reconciliation, не immutable
native terminal. Повторное получение не меняет доказанный результат. Raw provider
payload не считается безопасным для UI/логов без фильтрации.

Result: outcome `succeeded | failed | cancelled | timed_out | unknown`,
error category, exit/process evidence, session refs, artifact refs и observations.
`unknown` означает недостаточно evidence, а не разрешение на повторный spawn.
Нет transport error → success или reconnect → новый start.

Adapter success — необходимое условие. Pipeline дополнительно проверяет
required outputs, hashes и completion contract. Final chat text не подменяет
required artifact. Потеря output/terminal evidence запрещает checkpoint success.

## Совместимость и конфигурация

Legacy шаг без runner означает OpenCode, `agent` остаётся native агентом.
Step model override выигрывает, иначе используется native agent frontmatter;
глобального MODEL override нет. Legacy wrappers, StepResult tuple и импорт
RunControl сохраняются; новые поля не добавляются в позиционный tuple.

Новый шаг явно задаёт runner/native binding; нельзя интерпретировать имя
OpenCode agent как Codex профиль. До FP-05/17 Codex binding — явно выбранная
совместимая native конфигурация, без копирования OpenCode prompt/skills.
Precedence новых полей строго FP-02 §5: task step override → task override →
project profile/default → selected profile step → native role default.
Не реализовывать неполную вторую систему profile resolution внутри adapter.

Snapshot различает requested, resolved и observed model/instructions и их
источники. Для неподтверждённого observed значения показывается unknown;
resolved config не выдаётся за наблюдение того, что применил provider.
Native instructions фиксируются безопасными references/digests, без публикации
private prompt text. Неизвестный критичный fingerprint блокирует reuse checkpoint.
Изменение runner, binding, instructions, model, input или workflow инвалидирует
checkpoint с затронутого шага и downstream. Старый checkpoint нельзя считать
совместимым с новым runner без evidence.

Resume разрешён только для того же runner, scoped workspace и совместимого
snapshot/step. Между runners передаются artifacts, не session IDs.
Legacy session rules сохраняются; новые references namespaced.

## Capabilities и интерактивность

Каждая capability имеет supported/unsupported/unverified, evidence/version и
ограничения. Availability отдельно: binary/protocol/config/auth readiness и
причина отказа; отсутствие auth evidence не означает authenticated.

Проверяем отдельно streaming, cancel, timeout, inspect/reconcile, resume,
native roles/subagents, skills/tools, questions, tool approvals, usage и actual
configuration visibility. Matrix зависит от версии и конкретного binding,
не только от имени runner. Возможность в документации — unverified до fixtures
и, где необходимо, отдельно разрешённой native проверки.

Для Codex FP-04 реализует typed interaction events и обработку отказа.
Пока нет подключённого авторизованного interaction handler, workflow,
обязательно требующий вопросы/approvals, блокируется в preflight. Неожиданный
server request не получает автоматического согласия: adapter отклоняет его
допустимым protocol response и завершает попытку как interaction_unavailable;
если ответ невозможен — cleanup и unknown/failed по evidence. UI approvals
не имитируются логами; их полноценная реализация отдельна.

Нет автоматических trust changes, bypass flags, наследования подключений чата
или fallback на более широкие permissions. Native auth настраивается владельцем
в согласованном runtime окружении. Для разрешённого future live test используется
изолированное окружение согласно delegate-executor, без primary CODEX_HOME.
Сам адаптер не запускается как обход этого правила в текущей работе.

## Ошибки, cancel и recovery

| Событие | Runner / native history | Legacy projection |
| --- | --- | --- |
| Ошибка auth/config до spawn | Preflight отказ; нет работающей попытки | Configuration error, задача не становится running |
| Auth/provider error после start | failed + safe category/evidence | task failed, checkpoint не успешен |
| Cancel подтверждён завершением | cancelled; повтор cancel идемпотентен | task failed с причиной stopped |
| Истёк timeout, процессы завершены | timed_out; history reason timeout | task failed |
| Нет доказанного завершения процессов/turn | unknown, ресурс не считается свободным | failure diagnostic без разрешения replay |
| Успешный terminal, outputs валидны | succeeded, evidence и checkpoint | прежний task done; это не platform acceptance |

При Codex cancel сначала native interrupt, затем ограниченное ожидание;
при зависании — TERM/KILL и reap собственной process group. Native outcome и
cleanup фиксируются раздельно; OS lease не может пережить смерть владельца.
При гонке cancel с completion уже доказанный immutable terminal сохраняется;
получение cancel intent само по себе не делает процесс завершённым.

Reconcile ищет ту же попытку по durable identity/evidence. PID без process
identity недостаточен. Lost response возвращает существующую попытку или unknown;
никогда автоматически не повторяет accepted work. История/claims остаются у
существующих владельцев. Полный daemon reconnect и platform permit lifecycle
не объявляются реализованными FP-04; неподдержанный recovery блокируется явно.

Минимальный durable guard входит в FP-04, а не откладывается на daemon:

1. Execution до spawn записывает prepared identity и dispatch intent в extension
   native attempt history: attempt/request IDs, task/workspace, runner и snapshot
   digest. Точка dispatch с неизвестным outcome не становится retryable failure.
2. Перед spawn создаётся durable workspace dispatch guard с той же canonical
   identity для разных очередей workspace. Уточнение при подготовке плана:
   workspace lock живёт в `/tmp`, поэтому guard хранится в постоянном per-user
   coordination root, независимо от project/config/state overrides; размещать
   сохраняемый guard рядом с временным lock нельзя.
   Это coordination evidence, не второй task progress store. Guard записывается
   атомарно с fsync под Execution locks; сбой записи запрещает spawn.
3. После доказанной остановки/reap и close adapter OS lease можно освободить,
   даже если native outcome unknown. В history остаётся запрет replay той же
   задачи до доказанного reconciliation; новые явно запрошенные attempts этой
   задачи также не обходят запрет. Снятие workspace guard допустимо только после
   фиксации этого evidence. Если cleanup не доказан, guard блокирует весь
   workspace после restart, включая альтернативную очередь того же workspace.
4. Preflight под canonical locks проверяет guard и unresolved history до spawn.
   Stale recovery не стирает guard и не превращает unknown в обычный failed.
   Обычный reset/fresh-session не снимает его. Operator reconciliation добавляет
   evidence receipt; отсутствие интерфейса для этого означает явный отказ запуска,
   а не ручное удаление marker как документированный способ продолжения.

Prepared history extension и guard versioned; прежняя terminal history остаётся
читаемой. Точный schema/path и crash-window fixtures закрепляются в implementation
plan. Это узкая защита нового adapter path; глобальный pilot permit не реализуется.

## Приёмка и следующие шаги

После принятия этого документа составить отдельный implementation plan навыком
writing-plans: точные edits, migration compatibility, TDD cases и команды.
Нижеследующее — критерии плана, не отчёт о выполненной реализации.

1. Один fake-runner contract проверяет events/session/result, idempotent cancel,
   timeout, auth failure, unsupported capabilities, malformed/unknown messages,
   lost terminal, callback failure и cleanup без доступа к сети.
2. Fake Codex stdio process проверяет handshake, IDs, stream, disconnect,
   interruption, unhandled interactions и отсутствие повторного start.
3. OpenCode regression tests сохраняют legacy workflow/model/session/output
   semantics, tool failures, heartbeat и TERM/KILL cleanup.
4. Два fixture проекта с одинаковым task ID не разделяют session/evidence.
   Смена runner/model/instructions/input инвалидирует несовместимый checkpoint.
5. CLI/TUI читают availability без spawn модели, показывают unknown и безопасную
   причину отказа. Dynamic Rich text остаётся escaped.
6. `.venv/bin/python scripts/check.py` — требуемая итоговая проверка реализации.
   Offline subprocess fixtures не считаются live evidence.

Live матрица остаётся отдельной: до её согласования определить runtime directory,
auth владельца, permissions, допустимые действия/расход и сценарии native
skills/subagents/approvals. Если live scope отсутствует, FP-04 нельзя закрывать
как полностью native-verified: в отчёте остаётся точная unverified matrix.

## Проверки документа

Относительные ссылки, whitespace и code fences проверены Python stdlib — PASS.
`git diff --check` — exit 0. Для нового untracked файла также выполнен
`git diff --no-index --check /dev/null <document>`: exit 1 из-за наличия diff,
сообщений whitespace нет. Проверки повторяются после финальной редакции.

Независимый builder check выявил существенный пробел unknown/cleanup/OS lease;
основной агент добавил durable guard и разделил outcome/cleanup. Других
существенных вопросов reviewer не оставил; повторного review редакции не было.
Дизайн принят пользователем; implementation plan готовится отдельно.
Продуктовые тесты не запускались: продуктовый код
этой подготовкой не меняется. Commit, push, deployment и Trello writes
не выполнены. Документ локальный.
