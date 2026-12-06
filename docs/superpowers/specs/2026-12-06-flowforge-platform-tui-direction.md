# FlowForge platform: terminal interface direction

Status: the user selected a Mole-inspired interface direction on 2026-12-06.
This document records requirements for the planned platform. The screens below
are not implemented features. Detailed architecture and implementation planning
remain under FP-01 and FP-02.

## Intent and existing behavior

Develop FlowForge into a CLI/TUI workspace for projects, tasks, agent workflows,
runs, approvals and integrations. Preserve the useful OpenCode pipeline and its
native agent definitions, permissions, artifacts and recovery behavior. Add
selectable workflow profiles and economical delegation as part of the first
version; the interface must make their effective settings visible.

The current Textual interface opens one selected project's task table, details
and event feed. Its documented `q` action stops and finalizes an active run before
quitting. A platform menu, global views and a different exit policy must not be
presented as current behavior.

## Reference and approach

Reference: [tw93/Mole](https://github.com/tw93/Mole), specifically its terminal
interface, not the separate native desktop application. Adopt a compact main
menu, highlighted selection, keyboard navigation, contextual help and progressive
disclosure through dedicated screens.

The selected approach is a menu-led interface. A permanently dense dashboard is
not the default layout; a concise activity summary may accompany the main menu.
Direct CLI commands remain another interface to the same core operations.

Mole's implementation language and libraries are not requirements for FlowForge.
Reuse the existing Python/Textual UI where practical. Any framework replacement
needs a separate rationale in the detailed design.

## Navigation

Illustrative main menu; final labels and styling remain design decisions:

```text
FlowForge

> Projects       Projects and their state
  Tasks          Task pool across projects
  Agents         Native agents and execution profiles
  Runs           Active attempts and results
  Approvals      Decisions waiting for the user
  Integrations   Connection state and configuration

Up/Down: select   Enter: open   ?: help   Q: exit
```

The main project path is:

```text
Main menu -> Projects -> Project -> Tasks -> Task -> Actions / Run / Result
```

Global task and run lists identify their project. Details link related tasks,
runs, review evidence and decisions. Each screen keeps the current project and
location visible. Returning restores selection, scroll and filters when the
underlying object still exists; otherwise explain the change and choose a safe
fallback.

Opening a screen or changing selection never starts execution or accepts work.
Run, pause, cancel, retry and accept are distinct actions with explicit outcomes.

## Keyboard and screen behavior

Proposed keymap: arrows select, Enter opens, Escape goes back, `?` opens help,
and `q` requests exit. Final keybindings, text-input handling and confirmation
rules must be settled in FP-01. Contextual hints must remain available, and every
main flow must work without a mouse.

Specify loading, empty, unavailable and error states with useful next actions.
Keep lists compact; reveal long names, paths, logs and settings in details. Test
resizing and a small terminal, with 80x24 as an initial proposed acceptance size.
Selection and status must remain understandable without color alone.

Navigating away, returning to the main menu and quitting are different from
cancelling a run. FP-02/FP-07 must explicitly define process ownership, persistence
and exit behavior; the UI explains whether work will stop or continue before exit.
Do not silently change the current stop-on-quit behavior or promise detached runs
before their lifecycle is implemented and verified.

## Workflow and agent visibility

Show the selected workflow profile and its source: project default or task
override. Show its steps, native agents, effective models and override precedence.
Keep workflow steps distinct from native subagents created within a step.

Proposed profiles are small-fix, standard, full and repair; their exact contracts
belong to FP-17. Selecting a profile is separate from launching work. Changing a
profile must not silently alter an active attempt or reuse incompatible results.

Expose available token/usage, elapsed time and review/rework observations with
their source; unavailable measurements are unknown, not zero. Evaluate savings
per accepted task, retaining the necessary independent review. Apply the
economical delegation policy from FP-18 without duplicating orchestration already
owned by OpenCode or Codex.

## Task mapping and acceptance

- FP-01: design the screen hierarchy, keymap, empty/error states and exit contract.
- FP-02/FP-07: define lifecycle semantics used by navigation and run actions.
- FP-03: implement the menu shell and project navigation, preserving current
  project isolation and compatibility entry points.
- FP-10: implement task, agent, run, approval and integration screens using that
  shell and shared core operations.
- FP-17: expose workflow profile selection, inheritance and effective settings.
- FP-12: verify the resulting experience end to end, rather than accepting a
  static sketch as a working UI.

Acceptance includes a keyboard-only walkthrough: menu -> project -> task ->
profile -> authorized run -> status/result -> review/acceptance -> back. Also
verify two-project isolation, navigation state restoration, empty/error states,
long labels, terminal resizing, and leaving/reopening the UI during work according
to the implemented exit contract. Navigation must not cause duplicate runs or
unintended acceptance.

## Planning references

- [FlowForge — Agent Platform board](https://trello.com/b/zYlLxIj2/flowforge-agent-platform)
- [UX direction](https://trello.com/c/lyhdJktm)
- [FP-01: platform design](https://trello.com/c/z2zPCfiA)
- [FP-03: menu and project navigation](https://trello.com/c/7cbGLE4p)
- [FP-10: section screens](https://trello.com/c/njpPbtzq)
- [FP-12: pilot acceptance](https://trello.com/c/luMHXTbg)
- [FP-17: workflow profiles](https://trello.com/c/ZRikwESY)
- [FP-18: economical delegation](https://trello.com/c/mRvaS8bs)
