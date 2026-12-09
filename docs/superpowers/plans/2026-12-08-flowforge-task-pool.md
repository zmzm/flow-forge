# FP-05 — план реализации общего пула задач

> **Для исполнителя.** Использовать `subagent-driven-development` с `delegate-executor`
> либо `executing-plans` по согласованному способу исполнения. Шаги отмечаются после
> проверки. Основной агент сохраняет архитектурные решения и приёмку.

**Цель.** Дать FlowForge общий список проектных задач и запусков с устойчивыми
ссылками и вычисляемым состоянием зависимостей.

**Архитектура.** Проектные очереди и native history владеют прогрессом.
Платформенная политика живёт в строке задачи. Общий список читает снимки
отдельных очередей. Для приёмки используется интерфейс проверки evidence FP-02.

**Стек.** Python 3.10+, standard library, существующие JSONL, atomic replace,
flock, argparse, unittest.

**Дизайн.** [Согласованный FP-05](../specs/2026-12-08-flowforge-task-pool-design.md),
[контракты FP-02](../specs/2026-12-06-flowforge-platform-contracts-design.md),
[карточка FP-05](https://trello.com/c/8MPtLfmJ). Единственная прямая зависимость,
FP-02, принята. База ветки `b121abe` включает FP-04.

## Общие ограничения

- Канонический порядок execution locks `workspace → queue → runs`. Мутации реестра
  и очереди берут платформенную блокировку реестра перед короткой блокировкой
  очереди и после уже требуемых execution locks. Запрос пула не берёт execution
  locks и не инициирует recovery.
- API 2 оставляет claims в своём хранилище. Watcher schema 1, API 2 request schema 2,
  пути логов и прежние native IDs сохраняются. Новые поля принадлежат native queue
  и history. Прежние строки вне платформенного режима сохраняют поведение.
- Импорт и rollback выполняются в изолированных fixtures при разработке.
  Исходные данные, production, Trello-интеграции, deployment, live runner вызовы,
  выбор профилей, scheduler и пользовательская приёмка находятся вне реализации.
- Ветки и коммиты в этой работе локальные. Исполнитель не пушит и не делегирует.
  Для независимой проверки основной агент запускает отдельную read-only сессию
  через `delegate-executor` по актуальному селектору. При исчерпании лимита GLM
  использовать DeepSeek, сохранив статус и причину переключения.
- Ни одна точка входа не вычисляет успешную приёмку из native `done`, exit code,
  имени файла или сообщения исполнителя.
- Команды ниже выполняются в worktree; `$FP05_PY` указывает на
  `/home/pentagon-admin/Projects/flow-forge/.venv/bin/python`. В чистой среде
  можно использовать локальную `.venv/bin/python` с dev-зависимостями репозитория.

## На что обратить внимание при проверке

- Разные регистрации указывают на один канонический workspace и на ту же очередь
  через symlink. Единственный владелец виден в пуле, вторая регистрация даёт
  `binding_conflict` (этап 1).
- Останов процесса сразу после записи identity или очереди. Повтор использует
  выделенные UUID, а изменение очереди вне manifest даёт отказ без перезаписи
  (этап 2).
- Синхронизация поменяла источник после приёмки. Новая ревизия видна в evidence,
  а downstream перестал удовлетворять зависимости при том же содержимом своего diff
  (этапы 2 и 4).
- В выборке виден один проект, а блокирующий цикл проходит через скрытый проект.
  Фильтр не меняет блокировку и её цепочку (этап 4).
- Прямой запуск через API 2 или legacy launcher и batch с зависимой задачей в начале
  очереди. Прямой вызов не запускает адаптер, batch может выполнить следующую
  допустимую задачу (этап 3).

### Task 1. Ссылки и реестр идентичности

**Файлы.** Новый `flowforge_pool_models.py` для immutable records и строгого
разбора. Новый `flowforge_pool_identity.py` для реестра. Использовать
`flowforge_config.py` только для чтения регистрации и разрешения локаторов.
Новые тесты `tests/test_pool_identity.py`.

**Интерфейсы.** `TaskRef(project_id: UUID, workspace_id: UUID, queue_id: UUID,
local_id: str)`, `RunRef(task: TaskRef, run_id: UUID)`. Оба имеют `from_json`
и `to_json` со схемой FP-02. `Dependency(target: TaskRef, selector:
DependencySelector)`. В selector режим `exact` требует целую ревизию от 1 и
digest критериев, `latest_accepted` не содержит фиктивной ревизии или digest.
`IdentityBinding.task_ref(local_id: str) -> TaskRef`.
`read_identity(context: RuntimeContext) -> IdentityBinding | None` — без записи.
`plan_binding(context: RuntimeContext, bindings: Sequence[IdentityBinding]) -> IdentityBinding`
— возвращает существующую запись либо новую запись в памяти для применения под
блокировкой на этапе 2. `IdentityConflict` несёт машиночитаемую причину.

- [ ] Добавить тесты `test_same_local_id_across_projects_distinct`,
  `test_shared_workspace_and_aliased_queue_has_one_owner` и
  `test_invalid_reference_and_copied_uuid_fail_closed`. Проверить round-trip
  Unicode local ID, одинаковый workspace UUID для разных очередей общего workspace,
  `binding_conflict` для alias одной очереди и отсутствие записи при чтении.
- [ ] Запустить `"$FP05_PY" -m unittest tests.test_pool_identity` и зафиксировать
  красный результат из-за отсутствующих интерфейсов.
- [ ] Реализовать модели и загрузку bindings. UUID сериализуются канонической
  lowercase строкой, digest — lowercase SHA-256, local ID остаётся строкой как
  в очереди. Использовать канонические существующие workspace/queue локаторы.
  Хранить `identity.json` в `platform/v1/` проектного state root по FP-02.
  Сверять ownership по зарегистрированным проектам под одной registry lock
  в общем state root при записи. Использовать `flowforge_config.list_projects`
  и `resolve_context` с тем же конфигурационным root. Не добавлять запись
  в resolve_context. Учитывать заявленные UUID из незавершённых manifests
  как зарезервированные. Существующее имя регистрации остаётся строкой.
- [ ] Повторить целевой тест, проверить отсутствие записи при read-only и
  закоммитить модели, реестр и тесты локально.

### Task 2. Импорт, восстановление и редакция политики

**Файлы.** Новый `flowforge_pool_migration.py` для import/recovery/rebind,
`flowforge_storage.py` для queue mutation и CAS, `flowforge_sync.py` для сохранения
политики и ревизии источника, `tests/test_pool_migration.py` и
`tests/test_projects.py`.

**Интерфейсы.** `inspect_import(context: RuntimeContext) -> ImportReport`.
`apply_import(context: RuntimeContext, *, actor: str) -> ImportReport`.
`recover_import(context: RuntimeContext, *, action: Literal["resume", "rollback"],
actor: str) -> ImportReport`. `rebind_identity(context: RuntimeContext, *,
expected: IdentityBinding, actor: str, reason: str) -> IdentityBinding` сохраняет
UUID при явно подтверждённом переносе. `update_task_policy(context: RuntimeContext,
task: TaskRef, expected_revision: int, patch: TaskPolicyPatch, *, actor: str,
reason: str) -> TaskPolicy` применяет типизированный patch без перезаписи progress.
`require_queue_writable(queue_path: Path) -> None` проверяет durable fence.
`ImportReport` содержит проект, состояние, числа строк и попыток, причину и
идентификатор manifest при фактической записи. Начальные policy имеют ревизию 1,
пустые зависимости и отсутствующие данные профиля/приёмки.

- [ ] Добавить тесты `test_dry_run_and_repeat_import`,
  `test_recovery_after_each_durable_phase`, `test_changed_bytes_prevent_recovery`,
  `test_busy_lease_and_unknown_version_leave_queue_untouched`,
  `test_rebind_preserves_ids_and_rejects_mismatched_destination`,
  `test_policy_cas_preserves_concurrent_native_progress` и
  `test_sync_preserves_policy_and_invalidates_changed_source`. Проверить recovery
  после intent, identity и queue replace, rollback с сохранением UUID reservation,
  исчезновение и повторное появление directory task, native done и историю без ID.
- [ ] Запустить `"$FP05_PY" -m unittest tests.test_pool_migration tests.test_projects`
  и зафиксировать красный результат.
- [ ] Реализовать dry-run без создания файлов. Фактический импорт под locks читает
  очередь повторно, сохраняет backup bytes и manifest в project state, затем
  публикует queue-adjacent fence с полным каноническим локатором manifest. Этот
  fence доступен вызовам, знающим только очередь. Он существует до durable
  commit/rollback marker и очищается после валидации. Отсутствие manifest или
  несовпадение хешей при наличии fence блокирует запись. До fence очередь и
  identity не меняются. Точный порядок identity → queue → подтверждённый commit
  marker закреплён в дизайне. Использовать существующие atomic write и lock
  механизмы. Recovery выбирает фазу только по hashes и marker. Rollback
  восстанавливает bytes совместимой версии; использованные UUID и decisions
  остаются в независимых записях. После обычных записей в очередь старый manifest
  не даёт разрешения перезаписать новые данные.
- [ ] Импортировать все строки, включая отсутствующие в источнике. Для истории с
  валидным уникальным native attempt ID подготовить platform UUID в manifest
  до первой записи данных. Не превращать синтетический output или native done
  в RunRef либо acceptance. Повтор использует уже записанные bindings.
- [ ] Добавить CAS политики и расширить sync. Смысловое изменение source hash
  или policy увеличивает ревизию; повтор sync без такого изменения сохраняет
  её. Новая задача в участвующей очереди получает базовую политику. Сохранять
  локальные ID, checkpoints и данные native progress.
- [ ] Повторить целевой тест. Закоммитить изменение без пользовательской команды
  применения импорта. Команда появится после общего admission и проверки writers.

### Task 3. Native run binding и защита путей записи/старта

**Файлы.** `flowforge_execution.py`, `flowforge_attempts.py`,
`pipeline_runner.py`, `headless_runner.py`, `flowforge_service.py`,
`flowforge_storage.py`, `flowforge_sync.py`, `flowforge_ui.py`.
Проверки в `tests/test_execution_completion.py`, `tests/test_service.py`,
`tests/test_headless.py`, `tests/test_project_ui.py` и
`tests/test_pool_migration.py`.

**Интерфейсы.** `require_legacy_admission(queue_path: Path, task: Mapping[str, Any])
-> None` в слое FP-05 после чтения текущей строки. При несовместимой политике,
fence или непустых зависимостях выдаёт конфигурационный отказ до native attempt и
runner spawn. Native attempt расширяется optional `platform_run_id` при записи
и чтении. `RunRef` собирается из TaskRef и этого поля. API 2 продолжает связывать
попытку по текущему request/execution ID.

- [ ] Добавить проверки `test_pool_dependency_guard_blocks_cli_tui_and_api2_spawn`,
  `test_batch_skips_platform_dependencies_and_runs_next_legacy_task`,
  `test_import_fence_blocks_supported_writers` и
  `test_platform_run_binding_persists_before_spawn_and_through_terminal`.
  Через sync/reset и редактор задач проверить сохранение policy и отказ записи
  при fence. Мок адаптера не получает вызов для блокировки. API 2 отказ виден до durable
  claim, насколько позволяет preflight; повторная проверка в Execution устраняет
  гонку. Повторное чтение native history даёт тот же RunRef. Тесты должны
  подтверждать отсутствие второго dispatch.
- [ ] Запустить целевые тесты командой
  `"$FP05_PY" -m unittest tests.test_execution_completion tests.test_service tests.test_headless tests.test_project_ui tests.test_pool_migration`
  и зафиксировать красный результат.
- [ ] Проверять fence и совместимую policy под имеющейся защитой чтения/записи.
  В admission повторять проверку под execution lease до stale recovery и native
  spawn. Не брать lease другой очереди из уже удерживаемой lease. Batch
  пропускает отдельные строки с зависимостями и пробует следующую допустимую
  строку с сохранением month gate. Integrity fence или битая политика блокируют
  запись, вместо того чтобы молча пропускать повреждение. Проверить вызовы
  `Execution.run_task`, preflight API 2 с повторной проверкой в worker и выбор
  `find_next_todo` в batch. Проверка записи должна покрывать
  `update_task`, `append_history`, `upsert_runner_history`,
  `_persist_task_update`, `recover_stale_running_tasks`, `sync`,
  `_reset_task` и прямую транзакцию редактора в `flowforge_ui`.
  Общая точка записи применяет guard независимо от текущего способа вызова.
- [ ] Сохранять platform UUID в initial history record, который native admission
  в `pipeline_runner.py` подготавливает до запуска OpenCode или Codex. Typed history
  сохраняет поле при `prepare_step`, `finish_step` и `finalize_attempt`.
  Compatibility history, которую `Execution.run_task` дописывает в отсутствие
  typed record, получает тот же UUID, если для попытки уже есть binding.
  Не назначать новый UUID при rewrite, terminal updates или stale recovery. Для
  unmanaged rows поле отсутствует. Старые native attempt IDs, команды, session
  title, логи и API 2 receipts остаются совместимы.
- [ ] Повторить целевой набор и закоммитить после проверки существующих путей.

### Task 4. Проекция зависимостей и evidence

**Файлы.** Новый `flowforge_pool.py`, `tests/test_pool_projection.py`.

**Интерфейсы.** `AcceptanceSource.lookup(task: TaskRef, selector: DependencySelector)
-> AcceptanceLookup`. Для `accepted` тип содержит RunRef, task revision,
criteria digest, evidence digest, decision reference и dependency evidence.
`PoolSnapshot` содержит по одной версии строк на очередь, привязки и явные
ошибки чтения. `project_pool(snapshot: PoolSnapshot, acceptance: AcceptanceSource)
-> PoolResult` возвращает вычисленные задачи, run refs и список ошибок проектов.
`filter_pool(result: PoolResult, *, project: str | None, state: PoolState | None)
-> PoolResult` применяется после полного вычисления.

- [ ] Добавить `test_cycle_and_downstream_chain_across_projects_after_filter`,
  `test_missing_unavailable_self_edge_distinct`,
  `test_exact_evidence_satisfies_only_matching_target`,
  `test_latest_acceptance_drift_revocation_and_transitive_invalidation`,
  `test_legacy_done_has_review_without_satisfying_dependency` и
  `test_long_chain_does_not_depend_on_python_recursion_limit`. Для готового
  fixture при валидной приёмке зависимость исчезает из причин блокировки, а
  при изменении ревизии или evidence upstream возвращается. Терминальный native
  результат сам по себе даёт `review / legacy_evidence_missing`.
- [ ] Запустить `"$FP05_PY" -m unittest tests.test_pool_projection` и зафиксировать
  красный результат.
- [ ] Собрать полный граф по scoped refs, фиксировать missing, unavailable,
  unsupported schema, self-edge и циклы с путём. Для одного снимка сортировать
  обход и причины детерминированно. Использовать обход без зависимости от
  Python recursion limit. Memoize в пределах одного snapshot для evidence и
  состояния, учитывая полный selector. Устаревшие или отозванные решения
  обесценивают downstream. Использовать приоритет состояний из FP-02 §4.2.
  Незавершённый импорт и некорректная запись имеют приоритет целостности.
  Принятые scope/criteria/profile и проверяемый preflight обязательны для Ready.
  Для отсутствующего сигнала условий возвращать pending с причиной, а для
  нерешённых зависимостей — blocked. Production-источник приёмки пока возвращает
  unaccepted. Положительные и ошибочные ветки покрывают типизированные fixtures.
- [ ] Повторить целевой набор и закоммитить проекцию и тесты.

### Task 5. CLI и проверка совместимости

**Файлы.** `flowforge_cli.py`, `docs/projects.md`, `pyproject.toml` при
необходимости включить модули в проверки, `tests/test_pool_cli.py`.

**Интерфейсы.** Использовать структуру `flowforge pool list [--project NAME]
[--state STATE] [--json]`. В JSON значение `pool_schema_version` равно 1.
Элементы `tasks` содержат TaskRef, registration name, state, причины и RunRefs.
`project_errors` содержит имя проекта и стабильный reason code. Успешный список
с частичными проблемами возвращает 0 с явно указанными `project_errors`.
Ошибка входных параметров, сохранения или чтения самого реестра возвращает 2.
Явные команды `pool import --project NAME` (только dry-run), `pool import
--project NAME --apply --actor ACTOR`, `pool recover --project NAME --action
{resume,rollback} --actor ACTOR`, `pool rebind --project NAME --previous-workspace
PATH --previous-queue PATH --actor ACTOR --reason REASON`. Rebind сверяет
предыдущие локаторы и блокирует конфликт владения новой очередью.

- [x] Добавить `test_list_reads_all_projects_without_writes`,
  `test_list_reports_partial_errors_and_filters_after_projection` и
  `test_explicit_import_recover_and_rebind_use_same_owner_api`. Проверить вывод
  JSON, коды возврата и прохождение через обычное CLI. Импорт без `--apply`
  оставляет байты и набор файлов прежними.
- [x] Запустить `"$FP05_PY" -m unittest tests.test_pool_cli` и зафиксировать
  красный результат.
- [x] Встроить CLI в существующие parser и обработчик JSON. При чтении использовать
  зарегистрированные проекты и snapshot каждой queue через storage API.
  Документировать ограничения частичных чтений, FP-08 и no-dispatch для
  dependency-managed задач через legacy путь.
- [x] Повторить целевой тест. Запустить `"$FP05_PY" scripts/check.py` и сохранить
  exit code, число тестов и результаты Ruff, форматирования, mypy и компиляции.
  Прогнать CLI smoke на двух временных проектах с одинаковыми локальными ID.
- [x] Закоммитить CLI и документацию, проверить diff всего feature branch и
  передать на независимую read-only проверку. Закрытие FP-05 требует приложить
  коммиты, команды и фактические результаты, а также ограничения.

## Покрытие и готовность

Идентификаторы и изоляция — этапы 1 и 3. Сохранность, CAS и импорт — этапы 2 и 3.
Условия Ready и граф — этап 4. CLI и legacy регрессии — этап 5.
Offline критерии FP-02 C01, C05, C06, C16 и C19 проверяются на границах FP-05.
Полный цикл best-effort projection, повторного запуска и ручной приёмки с UI
проверяется позднее в FP-07/08/09.

Базовая проверка worktree 8 декабря 2026 года — `scripts/check.py` завершился
с кодом 0, 387 тестов прошли.

## Результаты реализации

- Ссылки и идентичность — `f0c01a5`, `aa61512`, `191d997`.
- Импорт, восстановление и политика — `7a3f1e1`, `169a350`, `ec9f8c8`.
- Привязка попыток и защита запуска — `69223c4`, `6e41a84`.
- Проекция пула — `54a7cee`, `d7101c3`, `71406fc`.
- CLI и обработка ошибок — `40c7817`, `e638016`.

Проверка `"$FP05_PY" scripts/check.py` на `e638016` завершилась с кодом 0.
Прошли Ruff, проверка форматирования, mypy, компиляция и 452 теста. Целевой
набор `"$FP05_PY" -m unittest tests.test_pool_cli tests.test_pool_migration`
прошёл 28 тестов. Smoke через `flowforge` подтвердил разные `TaskRef` у двух
временных проектов с одинаковым локальным ID. Dry-run импорта и чтение пула
сохранили байты и набор файлов. Эксплуатационные очереди не мигрировались.
Независимое read-only ревью приняло CLI и интеграцию ветки на `e638016`.

В FP-05 production-источник приёмки возвращает `unaccepted` до подключения
владельца решений в FP-08. Платформенный допуск зависимых задач к запуску
запланирован в FP-07/09. Просмотр нескольких очередей выполняется по отдельным
снимкам каждой очереди.
