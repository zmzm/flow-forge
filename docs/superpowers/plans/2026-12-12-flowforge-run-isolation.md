# FP-07 — изолированное выполнение и трассировка результата

План реализации от 2026-12-12. Пользователь разрешил офлайн-реализацию после передачи scope и критериев.
Шаги ниже можно выполнять последовательно с помощью executing-plans. Проверки с конкретным
регрессионным риском входят в соответствующие этапы. TDD применим выборочно, например к
потере записи результата или ошибке в проверке границ изоляции.

**Цель** — связать TaskRef, RunRef, native attempt, сессии, рабочую копию, журналы и точное
доказательство результата. После отмены или таймаута пользователь видит, подтверждена ли
остановка и можно ли достоверно определить исход.

**Архитектура** — Execution сохраняет владение попыткой и записью истории; pipeline исполняет
существующий workflow с отдельно переданными путями запуска. Изолированная Git-копия и
ограничения дочернего процесса защищают разные ресурсы. API 2 продолжает вести claims и
проецировать native history.

**Стек** — Python 3.10+, стандартная библиотека, Git, существующие Runner и Execution.
Для офлайн-пилота предлагается локальный Linux Bubblewrap, обнаруживаемый при preflight.

Основания — [FP-07](https://trello.com/c/6pYykfDk), [START](https://trello.com/c/mtb3bBNA),
[FP-01](../specs/2026-12-06-flowforge-platform-design.md),
[FP-02](../specs/2026-12-06-flowforge-platform-contracts-design.md), [API 2](../../execution-service.md).

## Зависимости и границы

- [FP-04](https://trello.com/c/1mkW5bUk) и [FP-05](https://trello.com/c/8MPtLfmJ) закрыты в
  Trello. На базе `f27ef49` присутствуют merge FP-04 `b121abe` и итог FP-05 `e638016`.
  FP-06 входит через merge `f27ef49`. Сохраняется общий запрет legacy-запуска Trello-задач,
  которым нужна платформенная авторизация.
- Существующие CLI, TUI, watcher v1 и API 2 сохраняют совместимость. Общий пул читает
  native history. Статус API-процесса и положение карточки Trello сохраняют собственный смысл.
- Scope пилота — два зарегистрированных временных проекта, локальный Git, фиктивные
  runner-процессы и офлайн-проверки. Подключение реального OpenCode/Codex требует отдельного
  разрешения и проверки изоляции, capabilities и конфигурации. Codex App Server имеет
  офлайн-покрытие FP-04. Два реальных runner-процесса здесь не запускаются.
- Одна активная изолированная попытка глобально на хосте. Сначала pilot permit, затем
  существующие workspace → queue → runs locks исходного проекта. Подтверждённая попытка
  освобождает reservation, при неизвестном исходе он сохраняется для reconciliation.
  Permit хранится в одном supervisor state root пилота для всех его проектов.
- Пилот оставляет результат в отдельной копии и сохраняет bundle для FP-08. Автоматические
  merge, push, deploy и публикация исключаются политикой запуска. FP-08 владеет review и
  приёмкой, FP-07 готовит доказательство с точным fingerprint.
- Артефакты и журналы остаются локальными. В history входят ссылки и digest требуемых
  файлов; закрытые prompts, значения credentials и пользовательское окружение не
  экспортируются. Рабочие очереди и настройки служб остаются вне пилота.

## Опасные случаи для проверки

| Случай | Ожидаемое поведение | Этап |
| --- | --- | --- |
| Одинаковый local ID в двух проектах, разные исходные файлы и рабочие копии | События, cancel, журналы и файлы относятся только к полному RunRef | 1, 4 |
| Репозиторий грязный, base revision изменилась или путь вышел из разрешённых roots | Отказ до запуска с причиной и сохранением пользовательских файлов | 1 |
| Отмена до старта, при живом процессе или при игнорировании TERM | Сигнал относится к заданному запуску; отмена подтверждается после cleanup | 2 |
| Процесс завершился с кодом 0, однако bundle или native terminal record отсутствует | Исход unknown, повторная отправка делает lookup прежнего request | 2, 3 |
| Untracked и binary deliverables, частичная запись bundle или изменение результата | Полный проверяемый diff либо unknown; старый fingerprint не переписывается | 3 |

## 1. Владение попыткой и отдельная рабочая копия

**Файлы** — новый `flowforge_run_workspace.py`, изменения в `flowforge_execution.py`,
`flowforge_attempts.py`, `pipeline_runner.py` и `flowforge_runners.py`. Проверки в
`tests/test_run_workspace.py` и существующих `tests/test_runner_attempts.py`.

**Интерфейс** — `IsolatedRunSpec` содержит ожидаемый TaskRef и task revision, UUID запроса,
зафиксированный Git base commit, approved scope/criteria digests, требуемые inputs с
digest, сведения о runner и общий wall-time limit. Внутренний вызов
`Execution.run_task(..., isolated: IsolatedRunSpec | None = None)` применяет его после
допуска. `prepare_run_workspace(context, run, spec) -> RunWorkspace` возвращает host paths
копии, входов, staging outputs и фиксированные sandbox locators. Поля RunWorkspace
содержат полный RunRef, base commit и ref локальной ветки. Очередь и пути для lease
берутся из исходного RuntimeContext.

- [ ] Сверить scope, полную ссылку, revision, inputs и base under lease. Переиспользовать
  FP-05 платформенный UUID и существующий native attempt ID. Зафиксировать связь
  TaskRef ↔ RunRef ↔ native attempt ↔ request_id до любой передачи runner. API-2 ID
  остаётся `execution-<request_id>`. Durable pilot reservation указывает на эту
  попытку и содержит identity владельца, без копии прогресса.
- [ ] Создать приватную рабочую копию по пути из доверенного project state и run UUID.
  Git-объекты и refs лежат в собственной копии репозитория без shared object store.
  Выбрать точный commit и локальную ветку `flowforge/run/<run_uuid>`, исключить remotes
  и hooks, не переносить из исходного checkout uncommitted файлы. Грязная копия, изменившийся
  base, submodule или неподдерживаемый тип ввода дают явный preflight error. Никаких
  reset/clean в исходном репозитории.
- [ ] Развести canonical workspace `AttemptRef` и runtime cwd. Для isolated выставить cwd
  в копию и привязать SessionRef к ней. Сохранить входной документ как проверенную копию.
  Передать runner только declared staging paths для артефактов. Журнал ведёт supervisor
  вне доступных на запись mounts. Проверять
  тип и digest входов перед передачей. Для v1 новый isolated run начинает с новой
  сессии и своими outputs. Не использовать legacy checkpoints из других копий.
- [ ] Проверить чистую копию, отказ при изменении HEAD, симлинк и path traversal, а также
  соответствие записанных идентификаторов. Команда
  `python -m unittest tests.test_run_workspace tests.test_runner_attempts`.

## 2. Границы дочернего процесса, отмена и восстановление

**Файлы** — новый `flowforge_run_sandbox.py`, изменения в `flowforge_execution.py`,
`flowforge_runners.py`, `flowforge_attempts.py` и по необходимости в адаптере
OpenCode. Использовать существующие runner lifecycle, `RunControl` и process identity.
Проверки в `tests/test_run_sandbox.py`, `tests/test_runners.py` и
`tests/test_runner_attempts.py`.

**Интерфейс** — `build_sandbox_command(workspace, argv) -> tuple[str, ...]` задаёт
фиксированный mount layout. Trusted launcher запускает команду, предоставляя
существующему RunnerAttempt cancel/wait/close и наблюдения о PID, identity и cleanup.
Вызовов из пользовательских команд API 2 с новым разрешением здесь не добавляется.
Внутренний cancel работает через RunControl, связанный с конкретным RunRef.

- [ ] Поддержать только подтверждённый офлайн-режим. В отдельном PID и network namespace
  размонтировать доступ к исходным checkout, очередям, supervisor state и host home.
  Дать запись только в private checkout, staging outputs и ephemeral scratch; входы
  и метаданные Git монтировать read-only отдельными mounts. Установить минимальное
  окружение и исключить наследование
  credentials и привилегированных FD. При отсутствии backend/capability завершать preflight
  с конкретной причиной. При завершении проверять identity и reaping launcher и его
  namespace init. Если гибель всего дерева не подтверждена, фиксировать unknown.
- [ ] Сохранить intent перед spawn. Связать cancel с полным RunRef и сохранить его
  в native history перед отправкой сигнала. До spawn отмена требует доказуемого
  отсутствия dispatch; после spawn — остановки дерева и reaping. Проверять monotonic
  deadline для всей попытки, передавать runner оставшийся бюджет с учётом лимита
  шага, регистрировать `timed_out` отдельно от пользовательского `cancelled`.
- [ ] При crash перепроверять native record, process identity и привязку guard. Если данных
  недостаточно, показать `unknown`, хранить reservation и копию. Доказанное завершение
  процесса само по себе не доказывает результат. Повторный request читает прежнюю
  попытку. Reconciler освобождает reservation только после доказанного terminal
  исхода или подтверждённого отсутствия dispatch; без запуска модели.
- [ ] Проверить cancel до старта, игнорирование TERM родителем и отдельной сессией
  потомка, истечение общего времени между шагами, смерть supervisor и конфликт
  reservation на втором проекте. Команда
  `python -m unittest tests.test_run_sandbox tests.test_runners tests.test_runner_attempts`.

## 3. Неизменяемый результат, diff, проверки и журнал

**Файлы** — новый `flowforge_run_evidence.py`, изменения в `flowforge_attempts.py`,
`pipeline_runner.py`, `flowforge_requests.py` и в read-only проекции пула при
необходимости. Проверки в `tests/test_run_evidence.py`, `tests/test_service.py` и
`tests/test_pool_projection.py`.

**Интерфейс** — `seal_result(workspace, snapshot, terminal, checks) -> ResultEvidence`.
Сохраняет manifest и файлы bundle под state path попытки. `verify_result(evidence,
expected_run) -> bool` проверяет scope и digest байтов для проекции и будущего FP-08.
Схема расширения истории включает `run_snapshot` и `result_evidence`; форма и
canonical hashing по FP-02 §2.2 и §5. Поля расширения доступны в native projection,
старые записи продолжают читаться.

- [ ] Supervisor после подтверждённого cleanup формирует result tree и полный binary
  diff относительно base с учётом правок, удалений и untracked deliverables. Использовать
  отдельный Git index и доверенный Git metadata root. Отключить внешние Git diff, filters
  и hooks; проверить файловые типы и пути до чтения. Supervisor создаёт локальный result
  commit в ветке попытки, при пустом diff result revision равна base. Явно отклонять
  неподдерживаемые типы или превышение лимита вместо частичного доказательства.
  Данные Git, outputs, логи и структурированные наблюдения о проверках связать
  с RunRef. Проверка — argv, исход, exit code или unknown, duration и digest журнала
  из источника, который наблюдал её выполнение. Самоотчёт runner остаётся наблюдением
  с указанием источника. Supervisor запускает объявленные checks в том же sandbox
  и под общим deadline, а их результаты связывает с итоговыми байтами. Меняющая
  результат проверка делает прежнее наблюдение неприменимым. Для непроведённой
  проверки указывать явный статус.
- [ ] Сохранить immutable bundle атомарно в доверенном state, затем сослаться на него из
  native history под Execution lease. Fingerprint включает RunSnapshot digest, TaskRef и
  revision, criteria, base/result commit, полный diff и digests артефактов. Изменяемая
  ветка служит locator. Если bundle записан, а history нет, recovery сверяет exact scope,
  hashes и terminal evidence. Недостающая или расходящаяся запись даёт `unknown`.
- [ ] Привязать verified evidence к существующему `finalize_attempt` до публикации успеха,
  очистки guard и освобождения reservation. Различать `succeeded`, `failed`,
  `cancelled`, `timed_out` и `unknown` в native projection. Если технический успех
  пока недоказуем, изолированная попытка не выставляет очереди `done`. В API 2 прежние
  ключи и ID сохраняются; запрос и process exit не заменяют native evidence.
- [ ] Проверить binary/untracked diff, tampered bundle, сбой между сохранением bundle
  и истории, устаревший fingerprint и доступность старого API результата. Команда
  `python -m unittest tests.test_run_evidence tests.test_service tests.test_pool_projection`.

## 4. Приёмочная проверка двух проектов

**Файлы** — `tests/test_run_isolation.py` и `docs/execution-service.md`.

- [ ] Запустить один workflow на двух временных Git-репозиториях с одинаковым local ID,
  по очереди через Execution и тот же изолирующий launcher. Fixture пишет checkout и
  артефакт, пытается обратиться к соседнему проекту и проверяет отказ. Сверить hashes
  обоих исходных деревьев, refs и файлов состояния. Допустимая мутация очереди —
  только относящаяся к своему запуску. Проверить, что журнал и сессия каждого
  проекта связаны с его RunRef, а повтор request не запускает fixture заново.
- [ ] Проверить, что cancelled/timed_out фиксируются после исчезновения процессов
  fixture, а недоказанный итог остаётся unknown без повторной попытки. Проверить,
  что FP-06 legacy admission продолжает блокировать Trello-задачу.
- [ ] Запустить проектный `python scripts/check.py` из существующей dev venv и
  `git diff --check`. Сохранить команды, фактическое число тестов, результаты,
  проверенные границы sandbox, ограничения native adapters и итоговый diff в отчёте
  FP-07. При отсутствии namespace backend отдельно зафиксировать, что проверка
  границ процесса осталась непроведённой.

## Проверка базы при подготовке

Worktree `fp-07-run-isolation` создан от `origin/main` на `f27ef49`.
Непривилегированный smoke test Bubblewrap 0.12.0 с отдельными namespaces и
`/usr/bin/true` вернул код 0. Это проверка наличия backend; границы записи и cleanup проверяются на этапе 4.

Отдельный host probe подтвердил, что namespace со своим mount layout даёт запись в
приватную копию, скрывает source path и защищает `.git` от записи. Для проверки cleanup
потомок успел вызвать `setsid`, а оба процесса игнорировали TERM. Сигнал внешнему
launcher оставил zombie namespace init. Сигнал через pidfd процессу namespace init,
обнаруженному через `--info-fd`, позволил launcher собрать его статус. Эти probes
проверяют механизм на хосте. Интеграционные тесты должны отдельно подтвердить
соответствующее поведение FlowForge.

Базовая команда `/home/pentagon-admin/Projects/flow-forge/.venv/bin/python scripts/check.py`
в новом worktree завершилась с кодом 0. Ruff, проверка форматирования, mypy и компиляция
прошли. Выполнены 478 тестов unittest, итог OK.

## Результат реализации

Ветка `fp-07-run-isolation` от `f27ef49`. Внутренний вход
`Execution.run_isolated` использует зарегистрированный проект и выбранные шаги
существующего workflow. Для каждого шага запускается фиксированный локальный
fixture, а проверенные файлы передаются следующему шагу. Native history и
request projections переиспользуются. Публичный dispatch через API 2, CLI и TUI
остаётся за пределами этого пилота.

Два временных Git-проекта прошли проверки с одинаковым local ID. Проверены
взаимная изоляция каталогов, уникальные RunRef, выбор точного локального коммита,
diff с новым бинарным файлом, изменения evidence, повтор request после потерянной
записи результата, отмена до spawn, отмена после `setsid`, таймаут, ошибка
namespace handshake, грязный исходный репозиторий и блокировка legacy Trello.
При ранних диагностических сбоях три fixture namespace потребовали ручной
остановки. Они были идентифицированы и остановлены. Регрессионный тест проверяет
завершение при закрытии управляющего stdin до handoff.

Команда `python -m unittest tests.test_run_isolation` прошла 8 тестов.
Полная команда `python scripts/check.py` из dev venv прошла Ruff, проверку
форматирования, mypy, компиляцию и 486 тестов. `git diff --check` прошла.

Ограничения пилота. Таймаут ограничивает работу fixture-адаптера и переходы
между шагами. Подготовка Git и сбор bundle выполняются supervisor с собственными
ограничениями. Проверки в bundle фиксируют управляемые процессы fixture;
отдельные команды проверки пользовательского репозитория и live-модели
требуют отдельного scope. Восстановление сверяет terminal history либо
полный bundle и записанные cleanup evidence. При недостающей истории до
первого dispatch intent остаётся ручная сверка. Реальная остановка оператора
подтверждается для Linux Bubblewrap и pidfd. Рабочие очереди и deploy
не использовались.

GLM подготовил часть заготовок и исчерпал лимит исполнения. Основной агент
завершил реализацию, провёл проверку границ и регрессий. Отдельная сессия
read-only ревью GLM исчерпала лимит и не вернула заключение. DeepSeek не запускался.
