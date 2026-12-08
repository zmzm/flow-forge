# FP-04 Runner Adapters Implementation Plan

> **Для исполнителей:** работать по указаниям пользователя и применимым AGENTS.md. План задаёт технические задачи и проверки, не заменяет проектный workflow. Checklist (`- [ ]`) фиксирует фактическое выполнение.

**Goal:** Ввести проверяемый Runner-интерфейс, сохранить OpenCode и реализовать Codex App Server stdio adapter с честной availability и безопасным recovery.

**Architecture:** Execution сохраняет canonical locks, admission и native history; pipeline сохраняет workflow/artifacts/checkpoints. Адаптеры владеют native process/session/events и cleanup. Новый coordination guard запрещает dispatch при недоказанном завершении, не создавая второй progress store.

**Tech Stack:** Python 3.10+, stdlib, существующие Textual/Rich, unittest, Ruff/mypy; без новых runtime dependencies. Codex protocol baseline: локальная схема `codex-cli 0.174.0`.

**Spec:** [Принятый дизайн FP-04](../specs/2026-12-07-flowforge-runner-adapters-design.md), [FP-02](../specs/2026-12-06-flowforge-platform-contracts-design.md), [FP-01](../specs/2026-12-06-flowforge-platform-design.md).

Статус на 2026-12-08. Tasks 1–7 реализованы в рабочей ветке и проверены offline.
В Task 8 остался независимый итоговый отчёт. Реальный Codex turn ожидает
native verification.
Принятие дизайна подтверждено 2026-12-07 сообщением «хорошо, согласен».

Реализация находится в существующем worktree `/home/pentagon-admin/.codex/worktrees/005a/flow-forge`, ветка `fp-04-runner-adapters`; изменения локальные, без commit/merge. Копия этого плана в основном checkout отражает статус worktree, а не наличие runtime-кода в `main`. Проверки запускаются существующим venv основного checkout по абсолютному пути; локальный venv в worktree не создавался.

## Global Constraints

- Python 3.10+; новые runtime dependencies не добавляются.
- Legacy шаг без runner означает OpenCode, `agent` остаётся native агентом.
- Legacy wrappers, StepResult tuple и импорт RunControl сохраняются.
- Runtime roots/working queues/auth/private prompts/MCP/службы не изменяются этой работой.
- Каждый effective value имеет источник; requested/resolved/observed различаются, unknown не равен нулю или подтверждённому значению.
- Source/profile/workflow/runner/binding/model/instructions/input drift инвалидирует затронутый checkpoint и downstream; сессии между runners не переносятся.
- Новый attempt не dispatch без Execution lease и durable admission; lost response не разрешает replay.
- Legacy cancellation остаётся task failed; runner outcome хранится отдельно. Native success не равен platform acceptance.
- Нет silent fallback, автоматических approvals, trust changes или sandbox bypass.
- Только offline tests/fake processes. Реальная модель, auth/network probes и native App Server inference не разрешены этим планом.
- External coding delegation — только delegate-executor; безопасность, coordination guard и финальная приёмка принадлежат основному агенту. Не более двух delegates, без рекурсии и пересечения ownership.
- Не commit/push/deploy автоматически. После каждой задачи сохранить проверяемый diff; отдельные commits возможны после явного поручения пользователя.

## Review Focus

1. Два project/config/state roots или symlink workspace ведут к одному admission guard — tests Task 3.
2. Queue write/guard write/fsync failure либо crash между ними никогда не разрешает повторный spawn — tests Task 3/6.
3. Незнакомый server request, повреждённый JSON или callback exception не оставляют процесс и не становятся success — tests Task 5.
4. Codex-only workflow не требует OpenCode binary/agent library; OpenCode defaults не превращаются в Codex binding — tests Task 4/7.
5. UI edit/reset/fresh-session не теряют runner fields и не снимают unresolved guard — tests Task 6/7.

## Перед исполнением и ownership

Оркестрация остаётся проектной: Explorer собирает нетривиальный статический
контекст, Diagnostics — runtime evidence; подходящее scoped coding делегируется
через delegate-executor, когда выгода превышает издержки. Основной агент сохраняет
архитектуру, безопасность, review и финальную приёмку. Не более двух delegates,
без рекурсии, повторного полного исследования или пересечения ownership.
Superpowers — вспомогательные приёмы подготовки и проверки, не новый scheduler,
обязательная цепочка агентов или источник дополнительных полномочий. План не
требует свежего implementer/reviewer на каждую задачу, смены моделей либо новых
согласований для уже разрешённых действий. Paths `docs/superpowers/` — место
хранения документов, а не зависимость runtime или native workflow исполнителя.

Исполнитель проверяет checkout и использует существующий
изолированный checkout или создаёт worktree, если нужна изоляция. Текущие новые
design/plan документы должны попасть в выбранный checkout без потери исходников;
они untracked, поэтому простой `git worktree add` их не перенесёт.
Зафиксировать baseline через `.venv/bin/python scripts/check.py`; если среда
без dev tools — сообщить ограничение и выполнить stdlib-only, не устанавливать
зависимости молча. При baseline failure сначала установить причину сбоя.

Рекомендуемый способ: основной агент выполняет связанные изменения последовательно,
затем независимое code review. Узкую чистую задачу (например, fixture decoder)
можно поручить внешнему executor только при выгоде и с точным ownership после
решения основного агента. План не требует запускать внешние модели.

## Карта файлов и общие типы

Новые runtime модули: `flowforge_runners.py` (контракт/registry),
`flowforge_runner_config.py` (resolution/fingerprints), `flowforge_codex.py`
(stdio adapter), `flowforge_attempts.py` (admission/history orchestration).
Последние два не импортируют CLI/TUI; storage не импортирует adapters/engine.

Изменения существующих модулей: `flowforge_models.py`, `flowforge_workflows.py`,
`flowforge_config.py`, `flowforge_opencode.py`, `pipeline_runner.py`,
`flowforge_execution.py`, `flowforge_storage.py`, `flowforge_sync.py`,
`flowforge_cli.py`, `flowforge_ui.py`. `headless_runner.py` и service меняются
только для совместимости admission/result, если вызывают обходящие его ветки.

Новые тесты: `tests/test_runners.py`, `tests/test_codex.py`,
`tests/test_runner_config.py`, `tests/test_runner_attempts.py`;
fixtures: `tests/support/runners.py`, `tests/fixtures/codex/0.174.0/`.
Существующие regression suites перечислены в задачах ниже. `scripts/check.py`
собирает Python modules динамически, явный allowlist расширять не требуется.

Общие immutable dataclasses в `flowforge_runners.py`:

- `AttemptRef(workspace: str, queue: str, task_id: str, attempt_id: str, request_id: str | None)`; workspace/queue — canonical absolute paths.
- `SessionRef(runner: str, workspace: str, native_id: str, turn_id: str | None)`.
- `Capability(state: Literal['supported', 'unsupported', 'unverified'], evidence: str, version: str | None)`.
- `RunnerReport(available: bool, reasons: tuple[str, ...], capabilities: Mapping[str, Capability], version: str | None)`; native verification scope указывается в evidence.
- `ArtifactRef(name: str, path: Path, digest: str | None, required: bool)`.
- `StepSnapshot(role: str, runner: str, native_binding: str, model: str | None, instructions_digest: str | None, config_digest: str | None, resolved_from: Mapping[str, str], digest: str)`.
- `RunnerRequest(ref: AttemptRef, step_id: str, workspace: Path, message: str, inputs: tuple[ArtifactRef, ...], outputs: tuple[ArtifactRef, ...], snapshot: StepSnapshot, permission_refs: tuple[str, ...], timeout: float | None, resume: SessionRef | None)`.
- `RunnerEvent(ref: AttemptRef, step_id: str, sequence: int, timestamp: str, kind: str, payload: Mapping[str, object])`; documented kinds из дизайна, timestamp UTC.
- `RunnerResult(outcome: Literal['succeeded','failed','cancelled','timed_out','unknown'], error_category: str | None, return_code: int | None, session: SessionRef | None, cleanup_confirmed: bool, observations: tuple[Mapping[str, object], ...])`.
- `EventSink = Callable[[RunnerEvent], None]`; artifacts валидирует pipeline, не `RunnerResult`.

Protocols:

```python
class RunnerAttempt(Protocol):
    def cancel(self) -> None: ...
    def wait(self) -> RunnerResult: ...
    def close(self) -> None: ...


class Runner(Protocol):
    def probe(self, context: RuntimeContext) -> RunnerReport: ...
    def preflight(self, request: RunnerRequest) -> RunnerReport: ...
    def start(self, request: RunnerRequest, sink: EventSink) -> RunnerAttempt: ...
    def inspect(self, ref: AttemptRef, session: SessionRef | None) -> RunnerResult: ...
```

`start` — единственная точка native dispatch, но до разрешения Task 6
вызывается только fixtures. `wait` повторяемо возвращает тот же известный terminal;
`close` идемпотентен и выполняет cleanup, cancel intent без terminal evidence
не считается cancelled. `inspect` не запускает модель и не создаёт thread/turn.

### Task 1: Контракт и fake runner

**Files:** create `flowforge_runners.py`, `tests/support/runners.py`, `tests/test_runners.py`.
**Interfaces:** общие типы выше; `get_runner(name: str, *, context: RuntimeContext | None = None) -> Runner` с lazy imports; unknown name raises ValueError. `project_legacy_event(event: RunnerEvent) -> dict[str, Any] | None` сохраняет старые event kinds, typed additions имеют `schema_version: 1`.

- [x] Написать failing tests: `test_terminal_is_stable`, `test_cancel_is_idempotent`, `test_timeout_is_not_success`, `test_unknown_never_emits_success`, `test_namespace_mismatch_rejected`, `test_registry_rejects_unknown_runner`. Assertions: repeated wait == first result; cancel twice == один cancel intent; timeout outcome == timed_out; unknown не выдаёт step_done/run_done ok; SessionRef другого runner/workspace отклонён до start.
- [x] Запустить `.venv/bin/python -m unittest tests.test_runners -v`; убедиться в ожидаемом RED из-за отсутствующего контракта, не ошибки окружения.
- [x] Реализовать dataclasses/Protocols/registry и deterministic fake с перечисленными outcomes; sink не пишет progress. Legacy event projection не добавляет неизвестный kind старым consumers, raw payload не выводится.
- [x] Повторить команду до GREEN. Diff review: нет imports engine из storage, нет network/model calls.

### Task 2: OpenCode adapter без регрессии

**Files:** modify `flowforge_opencode.py`, test `tests/test_runners.py`, `tests/test_pipeline.py`, `tests/test_tool_failures.py`.
**Interfaces:** `OpenCodeRunner` реализует Task 1; существующие `run_step`, `RunControl`, parsers и `pipeline_runner.run_opencode_step_stream` остаются совместимыми.

- [x] Написать `test_opencode_adapter_preserves_legacy_events`, `test_opencode_error_event_beats_zero_exit`, `test_opencode_cancel_reaps_group`, `test_opencode_timeout_keeps_reason`, `test_callback_error_cleans_up`. Assertions: прежние command/session/line/opencode_event payloads сохранены; error event + rc0 → failed; cancel → cancelled только после cleanup; timeout → timed_out; exception sink не оставляет subprocess.
- [x] RED: `.venv/bin/python -m unittest tests.test_runners tests.test_tool_failures -v`.
- [x] Реализовать adapter через существующий process/event core, без копии subprocess loop. Legacy wrapper использует тот же core; публичный StepResult остаётся tuple из четырёх полей. `RunControl` сохраняет API, допускает adapter cancel hook без двойного TERM.
- [x] GREEN: предыдущая команда плюс `.venv/bin/python -m unittest tests.test_pipeline -v`. Отдельно проверить heartbeat, TERM → KILL через 10 секунд и reap при exceptions.

**Фактическое выполнение Tasks 1–2 (2026-12-07):** immutable contracts и fake,
OpenCode adapter поверх общего process core; production dispatch не переключён.
Legacy `StepResult`/wrappers и raw callback сохранены; typed lane и adapter logs
фильтруются. Независимое review выявило namespace/sanitization/lifecycle gaps;
они воспроизведены и исправлены, целевой regression run — 93 tests, OK.
Итоговый `scripts/check.py` — exit 0: Ruff, format, mypy (23 modules), compilation и 280 tests, OK; Textual tests выполнены, skips отсутствуют. Whitespace checks PASS.
Registry расширен optional context, без stateful probe. Unknown cleanup/delivery
остаётся observation, native exit evidence не превращается в checkpoint success.
На момент завершения Tasks 1–2 следующим шагом была Task 3; актуальный статус ниже. Codex transport ещё не реализован.

### Task 3: Durable admission и attempt history — основной агент

**Files:** create `flowforge_attempts.py`, `tests/test_runner_attempts.py`; modify `flowforge_storage.py`.
**Interfaces:** `workspace_guard_path(context: RuntimeContext) -> Path`; `assert_dispatch_allowed(context: RuntimeContext, task_id: str, *, lease: ExecutionLocks) -> None`; `prepare_step(context: RuntimeContext, request: RunnerRequest, *, lease: ExecutionLocks) -> None`; `record_spawn(context: RuntimeContext, ref: AttemptRef, step_id: str, pid: int, process_identity: str, *, lease: ExecutionLocks) -> None`; `record_observation(context: RuntimeContext, event: RunnerEvent, *, lease: ExecutionLocks) -> None`; `finish_step(context: RuntimeContext, ref: AttemptRef, step_id: str, result: RunnerResult, *, lease: ExecutionLocks) -> None`; `finalize_attempt(context: RuntimeContext, ref: AttemptRef, outcome: str, *, lease: ExecutionLocks) -> None`. Все mutations требуют удерживаемый Execution lease; проверять открытые handles и их соответствие canonical paths context, не caller boolean.

**Storage decisions:** `flowforge_storage.upsert_runner_history(path: Path, task_id: str, attempt_id: str, record: Mapping[str, Any]) -> None` делает свежий read/merge в file_transaction. Existing `append_history` остаётся для legacy, новые attempts не дублируются в finally. Prepared record получает `runner_schema_version: 1`, scoped ref, ordered step snapshots, phase, session/process observations, cleanup, outcome и reconciliation receipts; terminal immutable. Unknown — nonterminal observation. Одна pipeline попытка имеет один attempt_id и несколько step records; каждый snapshot фиксируется до spawn своего шага. `finish_step` записывает native outcome; только `finalize_attempt` после pipeline artifact/completion checks записывает task-attempt terminal. Native success без нужного artifact не становится успешной task history.

Guard root: `Path.home() / '.local/state/flowforge/coordination/v1'`, независимо от FLOWFORGE_STATE_DIR/config/project overrides. Имя `workspace-<sha256(os.fsencode(workspace.resolve()))>.json` повторяет hash canonical workspace lock из `execution_lock_paths`. Guard не в `/tmp`: reboot не должен удалять admission evidence. Guard schema 1: workspace, task/attempt/request refs (включая queue), phase (`reserved`/`intent`), process identity/session refs, snapshot digest и history locator; без второго task status. Нераспознаваемый schema/corrupt/missing referenced history → отказ.

- [x] Написать `test_alias_roots_share_guard`, `test_two_queues_same_workspace_share_guard`, `test_prepared_crash_blocks_spawn`, `test_atomic_write_failure_prevents_spawn`, `test_cleanup_and_outcome_are_independent`, `test_history_failure_keeps_guard`, `test_terminal_history_is_not_rewritten`. Использовать temp home и state/config overrides, symlink workspace, injected fsync/replace failure; assert spawn_count == 0 после любого недоказанного crash window.
- [x] RED: `.venv/bin/python -m unittest tests.test_runner_attempts -v`.
- [x] Реализовать fail-closed protocol: guard reserved → history prepared → guard intent → spawn → process/session evidence → finish history → fsynced guard removal. Глобальная reservation до history закрывает crash window для другой очереди workspace; reserved с отсутствующей history блокирует dispatch. Intent без process evidence после crash остаётся ambiguous, PID reuse не разрешает recovery. Если guard create не удался, prepared без dispatch пометить failed только при доказанном отсутствии spawn.
- [x] Реализовать finish: cleanup unknown сохраняет workspace guard; cleanup confirmed + outcome unknown сохраняет same-task replay block в history до удаления workspace guard. Same-task block проверяется при любом новом attempt/reset/fresh-session. Guard удаляется только после durable history write; deletion fsync parent. При terminal+cleanup confirmed разрешена очистка; повторные receipts идемпотентны.
- [x] GREEN: tests Task 3 и `.venv/bin/python -m unittest tests.test_architecture tests.test_execution_completion -v`. Проверить read-only inspection не создаёт файлов. Reconciliation без достаточного evidence возвращает unknown; пользовательский интерфейс снятия guard в FP-04 не добавлять.

Same-attempt следующий шаг допускается только после доказанного terminal/cleanup
предыдущего и проверки его outputs. Между шагами workspace OS lease удерживается;
после crash до finalization отсутствие guard не обходит незавершённую prepared
history. Task 3 tests дополнить `test_closed_or_wrong_lease_is_rejected` и
`test_multi_step_attempt_has_one_history_record_and_distinct_snapshots`.

**Фактическое выполнение Task 3 (2026-12-07):** добавлены `flowforge_attempts.py`,
33 offline admission tests и fresh-read upsert history; lease проверяет открытые
canonical handles и удержание locks. Reservation guard сохраняется до prepared
history, затем запечатывается dispatch intent. Это уточнение исходного порядка
закрывает alternate-queue crash window; цена — консервативная блокировка workspace
при crash до spawn до появления достаточного reconciliation evidence.
Guard removal требует durable terminal/process/cleanup evidence; неизвестный
исход с доказанным cleanup оставляет блокировку той же задачи в history.
Повторная подготовка шага не разрешает replay; read-only admission не создаёт файлов.
Production dispatch/reset/recovery пока не подключены — это Task 6.

Независимый GLM review запускался через `delegate-executor`, read-only, с отдельной
сессией. Wrapper не вернул final/turn-completed (первый лимит 600s, продолжение с
1200s по просьбе пользователя остановлено после получения отчёта). Пользователь
передал excerpts итогового отчёта из LiteLLM; полный transport receipt отсутствует,
успешная доставка wrapper не заявляется. Полученные Critical/Important findings
воспроизведены RED→GREEN: отсутствие process evidence, alternate queue при сбое
guard, malformed terminal history/receipts, structured turn_id, смена session и
порядок output/session events. Повторный полный review не запускался.

Проверки после исправлений: targeted admission/architecture/completion — **55 tests,
OK**; `/home/pentagon-admin/Projects/flow-forge/.venv/bin/python scripts/check.py`
из worktree — **exit 0**, Ruff/format/mypy (24 sources)/compilation и **313 tests,
OK, без skips**. Textual tests выполнены. `git diff --check` PASS.
Журнал выполнения: `.superpowers/sdd/2026-12-07-flowforge-runner-adapters/progress.md`.
Live-native validation не проводилась. Следующая задача — **Task 4**.

### Task 4: Runner binding, configuration и fingerprints

**Проверки 2026-12-08.** Реализация GLM осталась в worktree после ответа
`429 Too Many Requests`. Независимое read-only review DeepSeek Pro завершилось
в продолжении той же сессии. По замечаниям исправлены выбор центральной модели
OpenCode, обработка отсутствующих fingerprints, сохранение семантики Markdown
и отказ от чтения специальных файлов. Неявный шаг OpenCode с агентом не может
поменять runner через task override. Проверка reuse для новой привязки требует
подтверждённой native evidence. Локальный suite конфигурации после исправлений
прошёл 13 тестов, итоговая интеграция проверяется отдельно.

**Files:** create `flowforge_runner_config.py`, `tests/test_runner_config.py`; modify `flowforge_models.py`, `flowforge_config.py`, `flowforge_workflows.py`; test `tests/test_projects.py`.
**Interfaces:** `resolve_step(context: RuntimeContext, task: Mapping[str, Any], step: StepConfig) -> StepSnapshot`; `fingerprint_native_inputs(paths: Sequence[Path]) -> str | None`; `required_capabilities(step: StepConfig) -> frozenset[str]`. Resolution отделён от adapter, не выбирает workflow автоматически.

Workflow shape: legacy без изменений; новые optional поля `runner`, `role`, `native_binding`, `requires`. Для OpenCode default runner=opencode, native binding — effective legacy `agent`; explicit role или step ID является ролью FlowForge. Для Codex обязательны explicit runner=codex, role и native_binding; legacy agent не используется как Codex profile. Сделать agent optional в общей typed shape, но обязательным и непустым для OpenCode. Codex step с agent/agents отклоняется как ambiguous; normalizer/writer не подставляют OpenCode defaults для Codex built-in ID. Все call sites, напрямую использующие step['agent'], переводятся на OpenCode-specific ветку.

Native Codex binding в этой задаче: `native_binding: 'runtime'` означает явно выбранное окружение, не native subagent/роль. В RuntimeContext добавить `codex: str = 'codex'`, `codex_home: Path | None = None`; selected project JSON keys `codex_bin`, `codex_home`, обычный precedence CLI configuration > selected JSON > central defaults > built-ins. При отсутствии explicit absolute codex_home adapter unavailable; process CODEX_HOME не брать автоматически и primary home не подставлять. Не создавать каталоги/конфиг/auth. Named profile routing остаётся unsupported до отдельной проверки schema/CLI; строка role не превращается в инструкции.

Для новых compatible fields один deterministic resolver принимает available layers FP-02 §5; отсутствующие будущие profile layers не выдумывает. Task `platform_policy.overrides` читается только с recognized platform schema; unsupported/unknown keys отказывают явно. Существующий task agents override применяется только OpenCode. Цепочки/профили FP-17 и permissions store этой задачей не создаются.

- [x] Написать `test_legacy_normalization_unchanged`, `test_codex_binding_is_explicit`, `test_codex_does_not_inherit_builtin_agent`, `test_workflow_roundtrip_keeps_runner_fields`, `test_resolution_precedence_has_provenance`, `test_model_instructions_binding_changes_digest`, `test_missing_instruction_evidence_forbids_reuse`, `test_codex_home_must_be_explicit_absolute`. Assertions: old steps normalize exactly as before; Codex без role/runtime fails; task step > task > project > profile > native; изменение только label не меняет digest; critical unknown не даёт checkpoint reuse.
- [x] RED: `.venv/bin/python -m unittest tests.test_runner_config -v`.
- [x] Реализовать normalization/roundtrip и resolver. Модель OpenCode берётся из step override/native frontmatter; глобальный MODEL не вводится. Codex model resolved из согласованной native config/response; до её доказательства critical fields unknown блокируют dispatch. Instruction/config references сохраняются с content digest, без private content; если полный critical instruction set неизвестен, помечать unverified и не обещать reproducibility.
- [x] GREEN: tests Task 4 и `.venv/bin/python -m unittest tests.test_projects -v`. Проверить RuntimeContext immutable, process environment не мутируется.

### Task 5: Codex App Server transport и adapter

**Проверки 2026-12-08.** Локальный Codex CLI 0.174.0 сгенерировал JSON Schema.
Совпали все 27 хешей manifest, 13 сообщений в transcripts прошли валидацию.
Проверка `--help` подтвердила запуск через `app-server --stdio`. Исправления после
ответа GLM `429` проверены offline, включая локального Python-потомка с
заблокированным stdin. Native provider, auth и полнота instruction sources
остаются unverified. Настоящий Codex turn без этих критических evidence
заблокирован preflight.

**Files:** create `flowforge_codex.py`, `tests/test_codex.py`, `tests/fixtures/codex/0.174.0/{protocol-manifest.json,success.jsonl,interrupt.jsonl,requests.jsonl}`, fake stdio helper в `tests/support/runners.py`.
**Interfaces:** `CodexRunner` реализует Task 1; constructor принимает injectable process factory. `decode_message(line: str) -> Mapping[str, Any]`, `encode_message(message: Mapping[str, Any]) -> str`, `classify_server_request(method: str) -> str`. Все реальные процессы в tests заменены fake stdio Python child или in-memory transport.

Schema evidence: 2026-12-07 выполнен `codex app-server generate-json-schema --out /tmp/flowforge-fp04-schema-6RQ3Fk`, exit 0, без модели/auth. Установка 0.174.0: ThreadStartParams имеет cwd/model/config/approvalPolicy/sandbox, но не profile; ThreadStartResponse имеет model/modelProvider/instructionSources; ConfigReadParams — cwd/includeLayers. Эти поля не дают права объявлять всю модель/инструкции фактически наблюдёнными.

- [x] Сохранить manifest версии/хешей используемых generated schemas и минимальные обезличенные fixture transcripts. Перед fixtures проверить initialize/initialized, thread/start/resume/read, turn/start/interrupt/completed и server request variants по generated schema установленной версии; при mismatch остановить adapter как protocol_unverified, не менять API догадкой. Не сохранять личный config/auth. На другой машине повторная генерация — schema tool, не inference.
- [x] Написать `test_initialize_before_thread`, `test_correlated_out_of_order_responses`, `test_session_saved_before_turn_output`, `test_unknown_notification_is_ignored_safely`, `test_malformed_json_fails_closed`, `test_partial_line_and_stderr_do_not_deadlock`, `test_auth_failure_maps_to_failed`, `test_lost_terminal_is_unknown`, `test_interrupt_escalates_and_reaps`, `test_callback_error_cleans_up`, `test_unhandled_request_never_approves`. Assertions: один thread/start и один turn/start; lost response не посылает второй; auth diagnostic не содержит secret/raw stderr; only known terminal success даёт succeeded; unsupported request не получает accept; stdout/stderr draining bounded.
- [x] RED: `.venv/bin/python -m unittest tests.test_codex -v`.
- [x] Реализовать stdio JSON-RPC transport: argv list без shell, start_new_session, bounded queues/buffers, dedicated stderr draining; environment копируется, CODEX_HOME заменяется explicit context value без изменения родителя. Одна attempt владеет одним server process. Только stdio, без daemon/remote connection, trust/sign-in/config writes.
- [x] Реализовать handshake, native config inspection и request correlation; native model response сохранять как reported evidence, observed provider model unknown без отдельного подтверждения. Не переопределять base/developer instructions пустыми строками; native конфигурация/skills/tools сохраняют управление. При неподдержанном обязательном capability — отказ до turn/start.

  Для runtime preflight разрешён отдельный bounded handshake/config-read без
  thread/start/turn/start, после которого process закрывается: он позволяет
  собрать resolved config до sealing snapshot. Static CLI/TUI availability его
  не вызывает. Повторный запуск execution server сверяет critical config перед
  thread/turn dispatch; drift запрещает выполнение под прежним snapshot.
  В tests даже этот preflight использует только fake process. Config-read не
  доказывает auth/provider readiness и не заменяет native verification.
- [x] Реализовать обработку interaction requests по pinned response schemas: command/file/permission approvals отклоняются; вопросы без handler завершают attempt с interaction_unavailable; неизвестный request получает protocol error и cleanup. Отказ не считается успешной работой. Никакого автоматического разрешения по умолчанию.
- [x] Реализовать cancel: turn/interrupt → bounded ожидание → TERM → KILL через существующий grace 10 секунд → reap. Shutdown server после каждого законченного attempt. При отсутствии native terminal outcome остаётся unknown даже после доказанного cleanup. Resume/inspect без проверенных evidence остаются unverified, никаких новых turns для inspection.
- [x] GREEN: tests Task 5 и общий fake contract Task 1 на Codex fixtures. Capability report разделяет protocol-fixture coverage и live-native verification: native roles/subagents/skills/tools/auth/usage остаются unverified там, где подтверждения нет.

### Task 6: Интеграция pipeline, execution, reset/recovery

**Проверки 2026-12-08.** Под Execution lease проверяется admission до
повторного запуска, включая fresh-session, и перед reset. Stale recovery сохраняет
строки с unresolved history и откладывается при workspace guard. Добавлены
проверки process evidence до события OpenCode session, сохранения dispatch intent
до вызова runner, проверки хеша принятого артефакта при переходе между шагами и
проекции typed history в API 2. Смешанные workflow используют typed adapters,
а production OpenCode сохраняет прежнюю команду, raw-события, формат лога и
исторические checkpoints. Оба пути запечатывают dispatch intent до создания
дочернего процесса. Для process evidence используются идентификатор загрузки Linux
и время старта дочернего процесса из `/proc`; при нехватке evidence guard остаётся.
DeepSeek Pro оставил интеграцию в worktree и завершился по тайм-ауту до отчёта.
Основной агент подключил durable intent для legacy-пути, проверил совместимость
API 2 и повторил целевые проверки. Прогон интеграционных suites прошёл 168 тестов.

**Files:** modify `pipeline_runner.py`, `flowforge_execution.py`, `flowforge_storage.py`, `flowforge_sync.py`; при необходимости admission-only edits `headless_runner.py`, `flowforge_service.py`; tests `tests/test_execution_completion.py`, `tests/test_fresh_session.py`, `tests/test_runner_attempts.py`, `tests/test_service.py`.
**Interfaces:** Execution владеет Task 3 lifecycle; pipeline принимает keyword-only runner registry/lifecycle dependency без изменения старых positional arguments. Все production calls проходят admission; direct engine callers по-прежнему обязаны иметь lease. Pipeline может создавать run ID как прежде, но prepared snapshot/history фиксируются до adapter.start; IDs не создаются независимо второй раз.

- [x] Написать `test_mixed_runner_pipeline_uses_artifacts`, проверку отсутствия cross-runner resume в `test_mixed_runner_pipeline_uses_artifacts`, `test_output_required_after_adapter_success`, `test_fingerprint_drift_invalidates_downstream`, `test_unknown_blocks_fresh_session_and_reset`, `test_recovery_does_not_clear_guard`, `test_exact_task_native_history_and_idempotency_even_after_later_cli_attempt`, `test_opencode_only_needs_opencode`, `test_codex_only_does_not_need_opencode`. Assert scoped IDs/lineage preserved, start_count == 1 при повторном request; unknown → нет успешного checkpoint.
- [x] RED: `.venv/bin/python -m unittest tests.test_runner_attempts tests.test_execution_completion tests.test_fresh_session -v`.
- [x] Изменить admission: guard checks до stale recovery; `recover_stale_running_tasks` сохраняет unresolved runner history и блокирует повтор. Повторный preflight под lease непосредственно перед spawn сверяет snapshot и permissions refs; drift — отказ, не скрытая подмена. Legacy queue edits/reset не удаляют history/guard.
- [x] Интегрировать adapter dispatch и совместимые event projections. Provider parsing OpenCode остаётся внутри adapter, общий pipeline не разбирает Codex как OpenCode JSON. Artifact/completion validation и checkpoint persistence остаются прежними владельцами. New history finalize не дублируется существующим finally append.
- [x] Обновить selected-step preflight: OpenCode agent/binary checks только для effective OpenCode steps, Codex — для своих. Не требовать неиспользуемый runner. Snapshot/mode additions не меняют watcher v1 или API 2 semantics; request/process claims не становятся native outcome.
- [x] GREEN: tests Task 6 и `.venv/bin/python -m unittest tests.test_pipeline tests.test_projects tests.test_service -v`. Убедиться, что отмена legacy → failed, typed cancelled/timeout/history reason сохранены.

### Task 7: Availability CLI/TUI и документация

**Промежуточный статус 2026-12-08.** Реализованы `flowforge runner list/show` с
прежним JSON envelope, тесты отсутствия запуска процесса и исключения пути
бинарника OpenCode из отчёта, а также документация `docs/runners.md` в worktree.
В TUI метаданные runner экранируются, picker редактирует агентов OpenCode,
редактор сохраняет существующие поля Codex и блокирует изменение его binding.
После восстановления обработки недоступного каталога общий прогон
`tests.test_runner_config tests.test_projects tests.test_project_ui` прошёл
90 тестов. Textual-тесты выполнены без пропусков.

**Files:** modify `flowforge_cli.py`, `flowforge_ui.py`, `docs/projects.md`, `docs/development.md`; create `docs/runners.md`; test `tests/test_projects.py`, `tests/test_project_ui.py`, `tests/test_runner_config.py`.
**Interfaces:** `flowforge runner list --project <id> [--json]` и `flowforge runner show <opencode|codex> --project <id> [--json]`; существующий CLI JSON envelope v1 сохраняется, внутри runner report `schema_version: 1`. Report не запускает native App Server/model, только read-only static/version evidence; неизвестное показывает unverified. `_render_details(task)` выводит effective role/runner/binding/model, provenance, availability и reason, а не полный private config.

- [x] Написать `test_runner_list_never_starts_model`, `test_runner_report_does_not_leak_secrets`, `test_task_details_escape_runner_metadata`, `test_codex_workflow_edit_preserves_fields`, `test_codex_agent_picker_does_not_assign_opencode_agent`, `test_reset_cannot_clear_unresolved_attempt`. Assert JSON envelope unchanged; missing binary не скрывает другой runner; requested/resolved/observed различимы, unknown буквально unknown.
- [x] RED: целевые вызовы unittest подтвердили отсутствие runner-команды, утечку пути из чернового отчёта, падение деталей Codex и отсутствие проверки изменений binding.
- [x] Добавить parser/dispatch и task details. Legacy editor продолжает редактировать OpenCode; новые runner fields сохраняются при title/description save. Неподдержанные изменения native Codex binding/runner в старом editor блокируются с ясным сообщением, не теряются при roundtrip. Не строить новый профильный editor до FP-17.
- [x] Документировать конфигурацию explicit isolated Codex runtime, ограничения native verification/interactive handler/resume, safe failure states и отсутствие автоматического setup auth. Не давать manual delete guard как recovery-команду; объяснить необходимость evidence reconciliation.
- [x] GREEN: команда Task 7; optional Textual tests должны реально выполниться при установленном Textual, skips указать в отчёте. Просмотр деталей/списка ничего не dispatch.

### Task 8: Финальная проверка и handoff

**Проверки 2026-12-08.** Полный `scripts/check.py` из существующего venv
прошёл Ruff, форматирование, mypy (26 модулей), компиляцию и 382 теста без
пропусков. `git diff --check` прошёл. Изменения находятся в worktree
`fp-04-runner-adapters` локально. Матрица capabilities описана в
`docs/runners.md` в worktree. Live-native Codex требует отдельного
подтверждения model, config и полного набора instructions.

Отдельные read-only review Task 4 и Task 5 завершились, их замечания проверены
и исправлены. Ранняя попытка итогового ревью истекла по тайм-ауту.
Итоговое read-only ревью через DeepSeek V4 Pro завершилось после продолжения
сессии `01a25536-2b06-7d12-a90d-d05f59c70949` с лимитом 30 минут.

После ревью исправлены обязательные требования в snapshot Codex, диагностика
готовности Codex в `doctor` и `run` и фильтрация событий OpenCode в
типизированном маршруте. Проверка исправлений в той же read-only сессии не
выявила блокирующих замечаний. Полный `scripts/check.py` после правок прошёл
Ruff, проверку форматирования, mypy, компиляцию и 387 тестов без пропусков.
Неподтверждённые гипотезы о завершении дочерних процессов требуют отдельной
проверки. Реальный запуск Codex остаётся непроверенным.

**Files:** весь итоговый diff в границах задач; текущий план и `docs/runners.md`.
**Interfaces:** reviewable local diff, фактические команды/результаты, capability evidence matrix, оставшиеся ограничения. Это не production/live acceptance.

- [x] Выполнить `.venv/bin/python scripts/check.py`: lint, format, mypy, compilation и полная unittest suite — exit 0. Если failure, сначала установить причину; после правок повторить нужные проверки и итоговый check. Отдельно `git diff --check`.
- [x] Независимый reviewer проверяет actual diff, spec coverage, safety/crash windows, legacy regressions и secrets по правилам AGENTS.md. Внешний reviewer только через delegate-executor. Основной агент проверяет обоснованность замечаний, принимает исправления и выполняет требуемые повторные проверки.
- [x] Обновить checkbox только для выполненных действий с evidence. Отчёт: файлы/diff, команды, counts/skips, matrix supported/unsupported/unverified с источниками, unknown outcomes и реальные ограничения.
- [x] Отдельно явно оставить live-native validation невыполненной: не объявлять skills/subagents/permissions/auth доказанными fixtures. Реальный launch требует конкретного scope/среды/лимитов и разрешённого механизма запуска; не запускать модель в обход delegate-executor policy.
- [x] Подготовить итоговый reviewable diff и сообщить фактическое состояние ветки. Commit/push/merge/Trello writes/deployment только по существующему явному поручению; этот план их не поручает.

## Self-review плана

- Spec coverage: контракт/events/results — Tasks 1/2/5; config/fingerprints — Task 4; admission/recovery/cleanup — Tasks 3/6; UI availability — Task 7; проверки/ограничения — Task 8. Полные FP-05/17/18, daemon и approvals UI исключены явно.
- Type consistency: RunnerRequest/RunnerResult/StepSnapshot определены один раз; legacy StepResult/RunResult/event consumers сохраняются через адаптацию, не замену tuple.
- Review Focus: пять failure classes имеют named tests в Tasks 3/4/5/6/7.
- Уточнение принятого дизайна: временный lock namespace `/tmp` нельзя использовать для durable guard. План выбирает постоянный per-user coordination root с тем же canonical hash и проверяет aliases/overrides.
- Исследование: Explorer GPT-6-Luna собрал только недостающие пути/подписи; основной агент адресно проверил storage/config границы, выбрал новые интерфейсы/schema/порядок задач и выполнил self-review. Полное повторное исследование не выполнялось.
- Выполнение начато 2026-12-07; актуальный статус отражён checklist выше. Live-native validation не выполнена.
