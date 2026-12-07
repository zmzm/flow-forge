# FP-03 Project Navigation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [x]`) syntax for tracking. Primary agent owns implementation; Explorer supplies read-only evidence. Do not start implementation before user review of this plan.

**Goal:** Добавить клавиатурный маршрут главное меню → Projects → задачи проекта → назад, сохранив изоляцию проектов и совместимый запуск существующего TUI.

**Architecture:** Сохранить Python/Textual и immutable RuntimeContext. Существующий TasksUI становится оболочкой App; текущий экран задач переносится в ProjectTasksScreen, а меню и список проектов добавляются как соседние Screen. Навигационное состояние принадлежит UI, очередь и история остаются native источниками истины.

**Tech Stack:** Python 3.10+, существующие Textual/Rich, stdlib unittest и Textual Pilot; без новых runtime dependencies.

**Spec:** [FP-01](../specs/2026-12-06-flowforge-platform-design.md), [FP-02](../specs/2026-12-06-flowforge-platform-contracts-design.md), [TUI direction](../specs/2026-12-06-flowforge-platform-tui-direction.md).

**Status:** Пользователь подтвердил план 2026-12-06. Реализация завершена на ветке `fp03-project-navigation`: после независимого review и исправлений полный quality check и 241 тест прошли. Итоговые исправления проверены автором тестами; повторного независимого review не было. Принятие плана не означает приёмку результата FP-03.

## Scope, dependencies and decisions

- [FP-03](https://trello.com/c/7cbGLE4p): просмотр зарегистрированных проектов, переход к существующим задачам, возврат, ошибки и изоляция. [START](https://trello.com/c/mtb3bBNA) требует отдельного плана, принятого scope и конкретного дизайна перед реализацией.
- FP-01 и FP-02 приняты и завершены как документы, что проверено по Trello 2026-12-06. Их продуктовая реализация не предполагается существующей.
- [FP-10](https://trello.com/c/njpPbtzq) запланирована и зависит от FP-03. В рамках этого плана один владелец изменений — основной агент. Перед реализацией проверить, что другой исполнитель не начал менять общие UI-файлы. FP-10 получает оболочку после FP-03, без параллельного редактирования тех же файлов.
- Выбранный подход: оболочка Textual с project-bound Screen. Последовательный выход из одного App и запуск другого усложняет сохранение состояния и не даёт общего каркаса FP-10. Замена UI-стека не нужна и не согласована.
- Новый явный вход: `flowforge ui` открывает главное меню без legacy env, в том числе при пустом реестре. `flowforge ui --project ID` / `--project-config PATH` открывают задачи сразу. Старый `python3 tasks-ui.py` сохраняет legacy startup; его существующие selectors/overrides сохраняются. Bare `flowforge` сохраняет текущую argparse usage/error.
- В меню доступны Projects и выход/помощь. Tasks, Agents, Runs, Approvals, Integrations видны как недоступные разделы будущих задач с пояснением; Enter не имитирует реализованную возможность. Регистрация новых проектов остаётся в существующем CLI.
- FP-03 не реализует service-owned execution, detach, новые approvals, профили или общий scheduler. Экран задач продолжает использовать существующий Execution. Уход с него во время UI-owned run запрещён с видимой причиной; Q сохраняет stop-and-wait и явно объясняет это. Это ограничение промежуточного совместимого экрана, а не реализация принятого будущего platform detach. Последний остаётся в lifecycle/service работе FP-07.
- Новый вход без selectors не принимает project-specific overrides: ошибка usage вместо применения одного override ко всем проектам. При selector сохраняется существующий precedence. Для `flowforge ui` не вводить JSON-режим; существующие JSON-команды и их envelope не менять.

## Global Constraints

- «Выбор пункта только открывает экран; запуск — отдельное действие» — FP-03.
- «При возврате сохранять выбранный проект, фильтр, позицию и выделение» — TUI direction.
- Принятый keymap: ↑/↓ выбор, Enter открыть, Esc назад/закрыть выбор, Q выход, ? помощь. Printable keys внутри input не перехватываются навигацией.
- Project/task identity включает scope проекта; одинаковые local task IDs не объединяются.
- Immutable RuntimeContext не заменяется у существующего task screen или runner. Не менять process environment или compatibility globals при переключении.
- Native queue/history — владелец progress. Ни загрузка списка, ни открытие экрана не выполняют sync, reset, stale recovery, claim или запуск.
- Не обещать online/healthy по чтению конфигурации. Показывать конкретный результат чтения и unknown там, где evidence нет.
- Все dynamic Rich strings escaped. Секреты и приватные agent prompts не включать в UI diagnostics.
- Только offline fixtures/fake execution в этой задаче; без production data changes, deployment и платных live-запусков.
- Существовавшие изменения AGENTS.md, README.md, docs/projects.md, pipeline_runner.py, tests/test_execution_completion.py и docs/superpowers сохраняются. Перед будущим исполнением создать изолированное рабочее дерево с нужными локальными design artifacts, не потеряв их из-за отсутствия commit.

## Review Focus

1. Два проекта с одинаковым task ID: selected task, logs, events и действия остаются в исходном scope; проверка в Task 2/4.
2. Повреждённая конфигурация, missing path, PermissionError и повреждённая очередь одного проекта: соседние проекты остаются видимыми; Task 1/4.
3. Активный UI-owned run и позднее событие после запроса выхода: переход не переносит контекст, Q ждёт финализации; Task 2/4.
4. Пустой реестр со stale legacy env, необязательный Textual и CLI --help: меню не требует legacy context, help не импортирует UI; Task 3/4.
5. Длинные Unicode/Rich-like имена, resize и исчезнувший выбранный проект: стабильный ID, читаемые детали и безопасный fallback; Task 1/4.

## File ownership and current evidence

| File | FP-03 responsibility | Handoff to FP-10 |
| --- | --- | --- |
| `flowforge_cli.py` | Новый ui subcommand, early interactive dispatch, общий UI launcher | Сохранить существующий JSON envelope остальных команд |
| `flowforge_ui.py` | TasksUI App shell, извлечение ProjectTasksScreen, routing и lifecycle guard | Добавление разделов через shell, не второй App/scheduler |
| `flowforge_navigation.py` (new) | Read-only overview models/loader и scope key | Переиспользовать project identity, не хранить progress |
| `flowforge_navigation_ui.py` (new) | MainMenuScreen, ProjectsScreen, help/empty/error/loading | Расширять menu registry, не копировать маршруты |
| `tests/test_navigation.py` (new) | Read-only loader, scope и частичные ошибки | Основа fixtures для разделов |
| `tests/test_ui_cli.py` (new) | CLI startup matrix и lazy imports | Стабильность входов |
| `tests/test_project_ui.py` | Pilot navigation, lifecycle, project isolation | Сохранить проверки FP-03 при развитии экранов |
| `docs/projects.md`, `README.md` | Команды, клавиши и фактические ограничения | Дополнять только после реализации разделов |

Текущая основа по Explorer: `list_projects(root=None)` возвращает sorted `{id, config_file}` (flowforge_config.py:352); `resolve_context(project=None, project_config=None, overrides=None, root=None)` возвращает RuntimeContext и без selectors использует legacy context (:181). `ui_main` сразу запускает TasksUI (flowforge_cli.py:346); main сейчас всегда формирует JSON envelope (:313). TasksUI — App, не Screen (flowforge_ui.py:455), с context/run/selection state (:535), compose (:561) и stop-on-quit (:664). Поэтому вставка второго TasksUI в screen stack недопустима. Ссылки на строки — ориентиры исходного рабочего дерева, перед изменениями сверять символы.

## Task 1: Read-only project overview with isolated errors

**Files:** Create `flowforge_navigation.py`, `tests/test_navigation.py`. Reuse `tests/support/projects.py`; do not change config/storage contracts.

**Interfaces:**
- Consume existing `list_projects(root)` and `resolve_context(project_config=..., root=root)`; reuse storage queue parsing without mutation/recovery.
- Produce frozen `ProjectScope(config_file: Path | None, workspace: Path, tasks_file: Path, runs_dir: Path)` with canonical paths; `project_scope(context: RuntimeContext) -> ProjectScope`.
- Produce frozen `ProjectOverview(project_id: str, config_file: Path, context: RuntimeContext | None, task_count: int | None, error: str | None)`; unknown task count is None, never a false zero.
- Produce frozen `ProjectListing(projects: tuple[ProjectOverview, ...], error: str | None)` and `load_project_overview(root: Path | None = None) -> ProjectListing`.

- [x] Write `test_overview_isolates_bad_project`: valid A + invalid JSON B + valid C yield three sorted rows, A/C contexts and counts correct, B error visible with no context. Add missing workspace/source, malformed queue and mocked PermissionError variants; forbid write/sync/recovery calls.
- [x] Write `test_empty_and_unreadable_registry`: empty is projects=(), error=None; registry permission error is listing.error, distinct from empty. `test_unknown_count_is_not_zero` asserts inaccessible queue count is None; actual empty queue is zero. A directory-backed unsynced project remains visible with an explicit unsynced/unavailable queue state; never auto-sync or create artifacts.
- [x] Write `test_scope_distinguishes_same_local_ids` and escaping fixture names including Unicode and `[red]`; model holds raw text, rendering owns escaping. Scope distinguishes different queues/runs even with the same project label, canonical aliases resolve consistently.
- [x] Run `.venv/bin/python -m unittest tests.test_navigation -v`; expected RED on new behavior, not fixture setup failure.
- [x] Implement the typed models and loader; read each config independently, inspect actual workspace/source/queue read access, catch expected per-project errors. Missing runs directory alone does not mean an unusable project: no run history yet is legitimate. Avoid writable preflight and process/global mutation. Listing-level discovery failure is represented separately.
- [x] Run the same command; require PASS. Review diff and commit only this task's files when implementation commits are in scope.

## Task 2: Extract a context-bound task screen without changing execution

**Files:** Modify `flowforge_ui.py`, `tests/test_project_ui.py`.

**Interfaces:**
- Produce `ProjectTasksScreen(context: RuntimeContext)` retaining current task widgets, filters, selection, events, thread, cancellation and lease ownership.
- Preserve `TasksUI(context: RuntimeContext | None = None)` constructor behavior for callers: same initial task screen, legacy context fallback, same public App.run/run_test.
- Add `ProjectTasksScreen.navigation_block_reason() -> str | None` and `request_quit() -> None`; existing worker calls must marshal back to the owning screen, never a globally selected project.

- [x] Preserve existing exit/run-lock tests as regression evidence. Adapt test access to the extracted screen where necessary, retaining original behavioral assertions. Add a fake runner emitting a late event after stop; assert lease finalization once and no early App exit.
- [x] Add `test_task_screen_context_is_immutable_during_run` and `test_back_is_blocked_until_run_finalizes`; a navigation request must not stop, restart or rebind execution. Explicit Q requests stop, explains stop-and-wait and exits only after finalization.
- [x] Run `.venv/bin/python -m unittest tests.test_project_ui -v` and establish RED for new behavior.
- [x] Move existing task view responsibilities into ProjectTasksScreen; App retains shell/global exit dispatch. Resolve widget queries against the owning screen, so duplicate widget IDs in different cached screens do not cross scopes. Preserve edit modals, event dict payloads, markup escaping and explicit run action.
- [x] Route q/escape through the current modal/screen context; modal Esc closes the modal and input printable keys remain local. Do not introduce detached daemon execution or change engine/service code.
- [x] Run the same UI tests; require actual Pilot execution with Textual installed, not skipped tests. Review diff and commit only scoped files when appropriate.

## Task 3: Add an explicit interactive CLI entry without changing old launchers

**Files:** Modify `flowforge_cli.py`; create `tests/test_ui_cli.py`. Keep `flowforge` and `tasks-ui.py` thin launchers.

**Interfaces:**
- Extend `TasksUI(context=None, *, menu: bool = False)`; menu=True does not resolve legacy context.
- Add `_launch_ui(args: argparse.Namespace, *, menu: bool) -> int` to share context override handling and lazy UI import.
- Preserve `ui_main(argv=None) -> int` as legacy launcher. New ui subparser routes through `_launch_ui` before JSON dispatch/envelope handling in `main`.

- [x] Add startup matrix tests with mocked App.run: `flowforge ui` → menu=True/context=None; explicit selectors → menu=False/selected context; tasks-ui no args → legacy direct; legacy overrides → original precedence. Assert stale PROJECT_DIR/TASKS_FILE cannot affect new menu or selected project. No env mutation.
- [x] Assert `ui --help` works without Textual import and without project env; invalid explicit project returns code 2 with stderr diagnostic; `ui --json` is rejected by argparse. Assert unselected ui plus project-specific override is rejected, and other commands' JSON version/shape and bare CLI behavior remain unchanged.
- [x] Run `.venv/bin/python -m unittest tests.test_ui_cli -v`; establish RED on new entry behavior.
- [x] Register ui + existing selection options, validate mode, and branch before dispatch. Reuse shared error handling where suitable; no successful UI exit JSON printed over the restored terminal. Keep existing command default routing and help lazy.
- [x] Run `.venv/bin/python -m unittest tests.test_ui_cli tests.test_projects -v`; require PASS, then review and commit scoped files.

## Task 4: Menu, Projects and keyboard-only acceptance

**Files:** Create `flowforge_navigation_ui.py`; modify `flowforge_ui.py`, `tests/test_project_ui.py`, README.md and docs/projects.md.

**Interfaces:**
- Produce `MainMenuScreen(on_projects: Callable[[], None])` and `ProjectsScreen(on_open: Callable[[RuntimeContext], None])`; UI module consumes the overview loader, never imports TasksUI (avoid import cycle).
- TasksUI owns `open_projects() -> None`, `open_project(context: RuntimeContext) -> None`, `navigate_back() -> None`; cached `ProjectTasksScreen` objects keyed by ProjectScope. Returning reuses view state; opening a changed config re-resolves context and invalidates obsolete idle cached view rather than rebinding it.
- ProjectsScreen stores selected stable project ID and scroll; task screens retain their filter, selection and scroll. Missing selected object falls back safely, with an explanation and no implicit action. Refresh is explicit and help lists it.

- [x] Add Pilot tests for menu → Projects → A tasks → back → B tasks → back → A, all by keyboard. A/B have identical local task IDs and distinct task titles/logs; assert selection/filter/scroll restoration, correct details/events, and correct RuntimeContext for an explicit mocked run action. Opening and returning make zero execution calls and zero writes.
- [x] Add loading/empty/error tests: show loading during worker-backed read, individual error row keeps siblings selectable, registry error offers retry, empty state explains existing project-add CLI. A stale asynchronous refresh result cannot overwrite a newer screen/listing. Revalidate selected configuration before opening; removed or newly unreadable project stays an actionable error.
- [x] Add Pilot acceptance at 80×24 and 60×18, resize, long Unicode and Rich-like names, full path details, help, arrow/Enter/Esc and input key focus. No clipped navigation controls; long paths available in scrollable details. Assert unavailable sections explain their state and never dispatch work.
- [x] Run `.venv/bin/python -m unittest tests.test_navigation tests.test_ui_cli tests.test_project_ui -v`; establish RED on missing shell behavior.
- [x] Implement sibling menu/projects screens and App routing. Worker-backed overview reads expose loading, expected errors and retry; marshal results to the UI thread, discard obsolete results. Screen navigation never calls engine/preflight mutation. Guard every route away from an active UI-owned run, including menu/back/project shortcut. Header shows active project and path, footer shows context keymap and actual stop-on-Q behavior.
- [x] Document exact new/legacy startup matrix, unavailable sections and lifecycle limitation. Preserve pre-existing README/docs edits. State explicitly that FP-03 does not deliver platform detach or all FP-10 screens.
- [x] Run focused tests, then `.venv/bin/python scripts/check.py`; require lint/format/types/compile and full suite PASS. If tools unavailable, report the limitation; stdlib-only does not replace required Pilot acceptance. Run `git diff --check`.
- [x] Review requirements against evidence and hand off shell/file ownership to FP-10. Report diff/commit, commands, actual results and uncovered limitations. Mark FP-03 complete only after implemented acceptance, not after this plan. Commit only scoped files; no blanket git add in this dirty tree.

## Acceptance evidence and current limitations

| FP-03 requirement | Planned evidence |
| --- | --- |
| Compact menu, keyboard-only round trip | Task 4 Pilot navigation and resizing |
| Two projects, no queue/log/selected-task mixing | Task 1 scope + Task 2/4 fake-runner isolation |
| Bad project does not hide others | Task 1 row errors + Task 4 retry/rendering |
| Legacy selected-project launch compatible | Task 2 regressions + Task 3 startup matrix |
| Selection, filter and scroll restored | Task 4 cached screen return assertions |
| Explicit run, no work triggered by navigation | Task 1 mutation prohibition + Task 4 dispatch spies |
| FP-10 reuses shell | Owned modules/interfaces above; FP-10 itself deferred |

Planning baseline: this document originally changed only the plan; the user subsequently approved implementation. Execution evidence is recorded below. Trello has not been changed by this implementation; no commit/push or deployment is implied.

## Plan self-review

Checked coverage against FP-03, START and the accepted design inputs: startup compatibility, project isolation, errors, keyboard navigation, state restoration, resizing, execution boundaries and FP-10 ownership each map to tasks above. Future service detach remains explicitly deferred; it must not be presented as complete. Interfaces are proposed consistently across tasks. The user approved this intermediate scope and CLI/lifecycle decisions before implementation.


## Execution evidence — 2026-12-06

- User approved this plan before implementation. Product changes are uncommitted on `fp03-project-navigation`; no merge, push, deployment, paid/live external execution or Trello writes.
- `.venv/bin/python scripts/check.py` — exit 0: Ruff lint, format verification, mypy, compilation and **241 tests PASS**, including **21 Textual Pilot tests**, no skips. Final log: `/tmp/fp03-final-check.log`.
- `git diff --check` — exit 0. `git apply --reverse --check /tmp/fp03-implementation.patch` — exit 0; this patch contains only FP-03 changes relative to the original dirty baseline.
- Startup: `.venv/bin/python flowforge ui`; explicit `--project` / `--project-config` opens tasks directly; old tasks-ui startup retained. Navigation is read-only until an explicit edit/run action.
- Explorer (GPT-6-Luna) gathered initial static context. Main agent implemented, reproduced failures, fixed and validated. Fresh reviewer (GPT-6.2-Astra) found seven Important issues and one Minor; the seven fixes below were verified RED→GREEN and by the final suite. Targeted reproduction followed review to verify evidence, not duplicate broad research.

| Review finding | Fix and evidence |
| --- | --- |
| Task identity invisible at 60×18 | Compact layout reserves a data row and selected ID; test asserts actual compositor text, not just widget height |
| Same-turn late open reverses Back | `_open_checked` requires its Projects screen to remain active; same-event-loop-turn regression |
| Unknown home path aborts sibling discovery | Expected RuntimeError isolated per project, during recheck and direct CLI startup |
| Unreadable workflow/catalog crashes task view | Project-local configuration error remains visible; navigation survives |
| Duplicate IDs permit ambiguous edits | Read-only queue validation before registered actions; fresh validation under existing mutation transaction before editor save |
| Obsolete screens remain mounted/cached | Retire by config identity, pop before uninstall, remove inactive widget; direct and changed-scope tests |
| Direct project two returns to first row | Seed selection using originating config path; Back then Enter returns to two |

Deferred Minor: the help modal does not handle Q; close help with Esc, then Q invokes the shell's stop-and-wait. This does not affect execution ownership or data integrity.

Execution decisions and limits:

- Native worktree creation succeeded, but sandbox denied its writes. Work continued in the original checkout on a new feature branch. This provides branch isolation only. The unused host-managed worktree was preserved; no files were deleted.
- Pre-existing user engine/test/AGENTS changes were verified byte-for-byte unchanged against the copied baseline; README/docs edits were preserved while updating the relevant navigation descriptions.
- No commits were made to avoid including pre-existing changes. The standard review-package helper rejects an empty commit range; the reviewer received an implementation-only patch plus baseline originals and actual sources instead.
- Registered editor validates inside the existing short mutation transaction using storage helpers, without changing storage APIs; the legacy editor path stays compatible. Cost: a small duplicated update assembly.
- Detach/reconnection remains FP-07, unavailable sections remain FP-10, and live/deployment readiness was not tested. No background-survival or full-platform claim is made.
- Test execution required sandbox escalation: a local socket baseline test and asyncio thread-pool shutdown were blocked/stalled inside sandbox. Unrestricted offline tests passed; no product workaround or security-boundary change was added.
- Integration remains the user's choice. Keep this plan's ledger/logs until the uncommitted work is committed or handed off; no scratch cleanup can replace missing git history.


## Publication — 2026-12-06

User explicitly requested push/PR after implementation. Created commit `db5043d6e495c1e9bd87038165e4ba39ee04c476` on `fp03-project-navigation`, pushed to origin, and opened [PR #2](https://github.com/zmzm/flow-forge/pull/2) against main. PR is open, non-draft, not merged; GitHub reports mergeable. CI push/PR runs were in progress at handoff.

The published commit contains exactly nine FP-03 code/test/product-documentation files. Existing user changes to AGENTS.md, pipeline_runner.py, tests/test_execution_completion.py and local planning/spec files were excluded. Published docs use the public Trello UX reference; working-tree local spec links are retained outside the commit.

The full quality runner passed on a clean commit-only snapshot: **240 tests, including 21 Pilot cases**, Ruff lint/format, mypy and compilation. All 76 committed files were byte-compared with that tested snapshot. The earlier 241-test result included a pre-existing, uncommitted user test and is not the published snapshot's count. Snapshot verification log: `/tmp/fp03-pr-check.log`.

An Explorer (GPT-6-Luna) checked only publication dependencies/doc boundaries; primary agent assembled the isolated snapshot, staged, validated, committed, pushed and created the PR. This narrow additional investigation separated existing user changes from publishable FP-03 scope. No merge or deployment was performed.
