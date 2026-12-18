#!/usr/bin/env python3
"""
Tasks terminal UI.
- Top: tasks table + task details
- Bottom: live run header + events feed
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any, cast

from rich.markup import escape
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.coordinate import Coordinate
from textual.geometry import Size
from textual.screen import ModalScreen, Screen
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Input,
    OptionList,
    RichLog,
    Static,
    TextArea,
)

import flowforge_profile_selection as profiles
import pipeline_runner as runner
from flowforge_attempts import validated_runner_records
from flowforge_cli import ui_main as main
from flowforge_config import RuntimeContext
from flowforge_execution import Execution, preflight
from flowforge_models import StepConfig
from flowforge_navigation import ProjectScope, project_scope
from flowforge_navigation_ui import DetailReader, NavigationHelp, ProjectsScreen, SectionScreen
from flowforge_pool_identity import IdentityConflict, read_valid_identity
from flowforge_runner_config import resolve_step
from flowforge_runners import RunnerReport, get_runner
from flowforge_sections import (
    _validate_attempt,
    load_attention,
    load_project_section,
    load_run_details,
    load_saved_log,
    prepare_accept,
)
from flowforge_theme import (
    COLOR_DIM,
    COLOR_ERROR,
    COLOR_FOCUS,
    COLOR_INFO,
    COLOR_MUTED,
    COLOR_SUCCESS,
    COLOR_WARNING,
    theme_for_terminal,
)

FILTERS = ["all", "todo", "running", "failed", "done"]
EVENT_TEXT_LIMIT = 2_000
TOOL_PREVIEW_LIMIT = 400
HIDDEN_TOOL_FIELDS = {
    "content",
    "text",
    "patch",
    "oldString",
    "newString",
    "old_string",
    "new_string",
}


def _event_text(value: Any, limit: int = EVENT_TEXT_LIMIT) -> str:
    if isinstance(value, str):
        text = value.strip()
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, indent=2, default=str)
        except Exception:
            text = str(value)
    if len(text) <= limit:
        return text
    omitted = len(text) - limit
    return f"{text[:limit]}\n… [{omitted} characters omitted; full event is in the run log]"


def _opencode_error_text(event: dict[str, Any]) -> str:
    error = event.get("error")
    if not isinstance(error, dict):
        return _event_text(error or event)
    data = error.get("data")
    data = data if isinstance(data, dict) else {}
    name = str(error.get("name") or "OpenCode error")
    message = str(data.get("message") or error.get("message") or "").strip()
    reference = str(data.get("ref") or error.get("ref") or "").strip()
    text = f"{name}: {message}" if message else name
    if reference:
        text += f"\nreference: {reference}"
    extra = {key: value for key, value in data.items() if key not in {"message", "ref"}}
    if extra:
        text += "\n" + _event_text(extra)
    return text


def _compact_tool_value(value: Any) -> Any:
    """Remove large payloads while retaining useful tool-call context."""
    if isinstance(value, dict):
        compact: dict[str, Any] = {}
        for key, item in value.items():
            if key in HIDDEN_TOOL_FIELDS:
                size = len(item) if isinstance(item, (str, list, dict)) else None
                compact[key] = f"<{size} chars/items omitted>" if size is not None else "<omitted>"
            else:
                compact[key] = _compact_tool_value(item)
        return compact
    if isinstance(value, list):
        preview = [_compact_tool_value(item) for item in value[:5]]
        if len(value) > 5:
            preview.append(f"<{len(value) - 5} more items>")
        return preview
    if isinstance(value, str) and len(value) > TOOL_PREVIEW_LIMIT:
        return f"{value[:TOOL_PREVIEW_LIMIT]}… <{len(value) - TOOL_PREVIEW_LIMIT} chars omitted>"
    return value


def _tool_preview(value: Any) -> str:
    compact = _compact_tool_value(value)
    text = _event_text(compact, TOOL_PREVIEW_LIMIT)
    return " ".join(line.strip() for line in text.splitlines() if line.strip())


def _token_summary(tokens: Any) -> str:
    if not isinstance(tokens, dict):
        return _tool_preview(tokens)
    parts = []
    for key in ("total", "input", "output", "reasoning"):
        if key in tokens:
            parts.append(f"{key}={tokens[key]}")
    cache = tokens.get("cache")
    if isinstance(cache, dict) and cache.get("read"):
        parts.append(f"cache_read={cache['read']}")
    return " ".join(parts)


def steps_config_text(step_configs: list[StepConfig]) -> str:
    return json.dumps({"steps": step_configs}, ensure_ascii=False, indent=2)


def read_tasks(path: Path) -> list[dict[str, Any]]:
    try:
        return runner.read_tasks_jsonl(path)
    except FileNotFoundError:
        return []


def fmt_agents(task: dict[str, Any], context=None) -> str:
    if context and not context.legacy:
        try:
            profile = profiles.selected_profile_id(context, task)
        except (OSError, ValueError):
            return "Invalid profile"
        if profile != "legacy":
            return f"{profile} (offline)"
    step_configs = context.steps(task) if context else runner.read_step_configs()
    agents = runner.task_agents(task, step_configs)
    return ", ".join(agents.get(step["id"], "Codex") for step in step_configs)


def _workspace_label(value: object) -> str:
    return "".join(char if char.isprintable() else " " for char in str(value))


def status_color(status: str) -> str:
    s = status.lower()
    if s == "done":
        return COLOR_SUCCESS
    if s == "failed":
        return COLOR_ERROR
    if s == "running":
        return COLOR_INFO
    if s in {"blocked", "review"}:
        return COLOR_WARNING
    return COLOR_MUTED


class EditTaskScreen(ModalScreen[dict[str, Any] | None]):
    CSS = """
    EditTaskScreen {
        align: center middle;
    }

    #dialog {
        width: 92;
        height: 18;
        border: round #31577a;
        background: #0d1622;
        padding: 1 2;
    }

    #dialog_title {
        height: 1;
        color: #94d3ff;
        text-style: bold;
        margin-bottom: 1;
    }

    .label {
        height: 1;
        color: #a8bfdb;
    }

    .inp {
        height: 3;
        width: 1fr;
    }

    #actions {
        height: 3;
        margin-top: 1;
    }

    #hint {
        height: 3;
        color: #8ea3bc;
        margin-top: 1;
    }
    """

    BINDINGS = [
        ("escape", "cancel", "Cancel"),
        ("ctrl+s", "save", "Save"),
    ]

    def __init__(self, task: dict[str, Any], context=None) -> None:
        super().__init__()
        self.context = context
        self.task_data = task
        self._workflow_value = str(task.get("workflow") or "")
        self.step_configs = context.steps(task) if context else runner.read_step_configs()

    def compose(self) -> ComposeResult:
        agents = runner.task_agents(self.task_data, self.step_configs)
        agent_values = list(agents.values())
        step_order = ", ".join(agents) or "No OpenCode steps"
        run_steps = runner.task_run_step_ids(self.task_data) or []

        yield Vertical(
            Static(f"EDIT TASK: {self.task_data.get('id', '-')}", id="dialog_title", markup=False),
            Static("Workflow (empty = project default)", classes="label"),
            Input(value=str(self.task_data.get("workflow") or ""), id="workflow", classes="inp"),
            Static("OpenCode agents (comma-separated, in step order)", classes="label"),
            Input(value=", ".join(agent_values), id="agents", classes="inp", disabled=not agents),
            Static("Run steps (comma-separated, empty = all/auto-resume)", classes="label"),
            Input(value=", ".join(run_steps), id="run_steps", classes="inp"),
            Horizontal(
                Button("Save", id="save", variant="success"),
                Button("Cancel", id="cancel"),
                id="actions",
            ),
            Static(
                f"Order: {step_order}\n{self._catalog_hint()}\nEsc cancel | Ctrl+S save",
                id="hint",
                markup=False,
            ),
            id="dialog",
        )

    def _catalog_hint(self) -> str:
        if self.context is None:
            return "Any OpenCode agent may be selected."
        from flowforge_agents import catalog

        try:
            return "Catalog: " + ", ".join(
                item["id"] for item in catalog(self.context) if not item["issues"]
            )
        except (OSError, ValueError, RuntimeError) as exc:
            return "Catalog unavailable: " + escape(str(exc))

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id != "workflow" or not self.is_mounted or self.context is None:
            return
        if event.value.strip() == self._workflow_value:
            return
        try:
            task = {**self.task_data, "workflow": event.value.strip() or None}
            self._workflow_value = event.value.strip()
            self.step_configs = self.context.steps(task)
            agents = runner.task_agents({}, self.step_configs)
            picker = self.query_one("#agents", Input)
            picker.value = ", ".join(agents.values())
            picker.disabled = not agents
            self.query_one("#run_steps", Input).value = ""
            self.query_one("#hint", Static).update(
                "Order: " + (", ".join(agents) or "No OpenCode steps") + "\n" + self._catalog_hint()
            )
        except (OSError, ValueError, RuntimeError) as exc:
            self.notify(str(exc), severity="error")

    def action_cancel(self) -> None:
        self.dismiss(None)

    def action_save(self) -> None:
        self._save()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel":
            self.dismiss(None)
            return
        if event.button.id == "save":
            self._save()

    def _save(self) -> None:
        workflow = self.query_one("#workflow", Input).value.strip()
        try:
            if self.context:
                self.step_configs = self.context.steps(
                    {**self.task_data, "workflow": workflow or None}
                )
        except (OSError, ValueError, RuntimeError) as exc:
            self.notify(str(exc), severity="error")
            return
        raw_agents = self.query_one("#agents", Input).value
        agent_values = [item.strip() for item in raw_agents.split(",") if item.strip()]
        agent_steps = runner.task_agents({}, self.step_configs)
        if len(agent_values) != len(agent_steps):
            self.notify(
                f"Expected {len(agent_steps)} OpenCode agents, got {len(agent_values)}",
                severity="error",
            )
            return
        raw_run_steps = self.query_one("#run_steps", Input).value
        run_steps = [item.strip() for item in raw_run_steps.split(",") if item.strip()]
        allowed_steps = {step["id"] for step in self.step_configs}
        unknown_steps = [step_id for step_id in run_steps if step_id not in allowed_steps]
        if len(run_steps) != len(set(run_steps)):
            self.notify("Duplicate run steps", severity="error")
            return
        if unknown_steps:
            self.notify(f"Unknown run steps: {', '.join(unknown_steps)}", severity="error")
            return
        result: dict[str, Any] = {
            "id": str(self.task_data.get("id", "")),
            "workflow": workflow,
            "agents": dict(zip(agent_steps, agent_values, strict=True)),
            "run_steps": run_steps,
        }
        if not all(result["agents"].values()):
            self.notify("Agent values cannot be empty", severity="error")
            return
        try:
            if self.context and not self.context.legacy:
                from flowforge_agents import validate_agents

                validate_agents(self.context, result["agents"].values())
        except (OSError, ValueError, RuntimeError) as exc:
            self.notify(str(exc), severity="error")
            return
        self.dismiss(result)


class EditStepsConfigScreen(ModalScreen[list[StepConfig] | None]):
    CSS = """
    EditStepsConfigScreen {
        align: center middle;
    }

    #dialog {
        width: 110;
        height: 34;
        border: round #31577a;
        background: #0d1622;
        padding: 1 2;
    }

    #dialog_title {
        height: 1;
        color: #94d3ff;
        text-style: bold;
        margin-bottom: 1;
    }

    #steps_editor {
        height: 22;
        border: tall #1b3349;
        background: #07101a;
    }

    #actions {
        height: 3;
        margin-top: 1;
    }

    #hint {
        height: 3;
        color: #8ea3bc;
        margin-top: 1;
    }
    """

    BINDINGS = [
        ("escape", "cancel", "Cancel"),
        ("ctrl+s", "save", "Save"),
        ("ctrl+n", "add_step", "Add Step"),
    ]

    def __init__(self, context=None) -> None:
        super().__init__()
        self.context = context
        self.step_configs = context.steps() if context else runner.read_step_configs()

    def compose(self) -> ComposeResult:
        yield Vertical(
            Static("EDIT STEPS CONFIG", id="dialog_title"),
            TextArea(
                steps_config_text(self.step_configs),
                language="json",
                id="steps_editor",
                show_line_numbers=True,
            ),
            Horizontal(
                Button("Add Step", id="add_step", variant="primary"),
                Button("Save", id="save", variant="success"),
                Button("Cancel", id="cancel"),
                id="actions",
            ),
            Static(
                "Edit this project’s default workflow. Required: id, label, agent. Optional: model, agents.\n"
                "New step ids use generic sequential execution and write <step-id>.md.\n"
                "Esc cancel | Ctrl+S save | Ctrl+N add step",
                id="hint",
            ),
            id="dialog",
        )

    def action_cancel(self) -> None:
        self.dismiss(None)

    def action_save(self) -> None:
        self._save()

    def action_add_step(self) -> None:
        self._add_step_template()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel":
            self.dismiss(None)
            return
        if event.button.id == "save":
            self._save()
            return
        if event.button.id == "add_step":
            self._add_step_template()

    def _read_editor_doc(self) -> dict[str, Any]:
        text = self.query_one("#steps_editor", TextArea).text
        raw = json.loads(text)
        if isinstance(raw, list):
            return {"steps": raw}
        if isinstance(raw, dict):
            return raw
        raise ValueError("steps config must be a JSON object or list")

    def _save(self) -> None:
        try:
            raw = self._read_editor_doc()
            configs = runner.normalize_step_configs(raw.get("steps"), "steps editor")
            if self._codex_bindings(configs) != self._codex_bindings(self.step_configs):
                raise ValueError("Use flowforge workflow save to change Codex runner bindings")
            if self.context and not self.context.legacy:
                from flowforge_agents import validate_agents

                validate_agents(
                    self.context,
                    [
                        step["agent"]
                        for step in configs
                        if str(step.get("runner") or "opencode") == "opencode"
                    ],
                )
        except Exception as exc:
            self.notify(str(exc), severity="error")
            return
        self.dismiss(configs)

    @staticmethod
    def _codex_bindings(steps: list[StepConfig]) -> dict[str, tuple[str | None, str | None]]:
        return {
            step["id"]: (step.get("role"), step.get("native_binding"))
            for step in steps
            if step.get("runner") == "codex"
        }

    def _add_step_template(self) -> None:
        try:
            raw = self._read_editor_doc()
            steps = raw.get("steps")
            if not isinstance(steps, list):
                raise ValueError("steps must be a list")
        except Exception as exc:
            self.notify(str(exc), severity="error")
            return

        existing = {str(step.get("id", "")).strip() for step in steps if isinstance(step, dict)}
        next_id = "new_step"
        counter = 2
        while next_id in existing:
            next_id = f"new_step_{counter}"
            counter += 1
        steps.append({"id": next_id, "label": "New step", "agent": "new-agent", "model": ""})
        editor = self.query_one("#steps_editor", TextArea)
        editor.text = json.dumps({"steps": steps}, ensure_ascii=False, indent=2)


def _profile_bindings(profile: dict[str, Any]) -> list[str]:
    return [
        f"{step['id']}: {step['role']} · {step['runner'] or '-'} / {step['agent'] or '-'}"
        f" · model: {step['model'] or 'unknown'}"
        for step in profile["steps"]
    ]


class ProfileScreen(ModalScreen[RuntimeContext | None]):
    DEFAULT_CSS = """
    ProfileScreen { align: center middle; background: $background 80%; }
    ProfileScreen #profile_dialog { width: 94%; max-width: 100; height: 90%;
        border: round $accent; padding: 0 1; background: $surface; }
    ProfileScreen OptionList { height: auto; max-height: 50%; }
    ProfileScreen #profile_error { color: $error; }
    """
    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, context: RuntimeContext, task: dict[str, Any] | None) -> None:
        super().__init__()
        self.context = context
        self.profile_task = task
        current = profiles.describe_profile(context, task)
        self.default = current["project_default"] or "legacy"
        self.override = current["task_override"]
        self.choices: list[str | None] = list(profiles.PROFILE_NAMES)
        if task is not None:
            self.choices.insert(0, None)

    def compose(self) -> ComposeResult:
        heading = f"Project {self.context.project_id} · default: {self.default}"
        if self.profile_task is not None:
            heading += f"\nTask {self.profile_task['id']} · override: {self.override or 'inherit'}"
        with Vertical(id="profile_dialog"):
            yield Static(heading, markup=False)
            yield OptionList(*(Text(name or f"Inherit ({self.default})") for name in self.choices))
            yield Static("↑/↓ preview · Enter save without running · Esc cancel")
            yield Static("", id="profile_error", markup=False)
            with VerticalScroll():
                yield Static("", id="profile_preview", markup=False)

    def on_mount(self) -> None:
        options = self.query_one(OptionList)
        options.highlighted = self.choices.index(
            self.override if self.profile_task is not None else self.default
        )
        options.focus()

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        self.query_one("#profile_error", Static).update("")
        try:
            preview = profiles.describe_profile(
                self.context, self.profile_task, selection=self.choices[event.option_index]
            )
            chain = " → ".join(step["id"] for step in preview["steps"])
            lines = [f"{preview['name']} ({preview['source']}): {chain}"]
            if preview["name"] != "legacy":
                lines.append("Offline fixture only · configured templates below, not live agents")
            lines.extend(_profile_bindings(preview))
            text = "\n".join(lines)
        except (OSError, ValueError, RuntimeError) as exc:
            text = f"Preview unavailable: {exc}"
        self.query_one("#profile_preview", Static).update(text)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        selection = self.choices[event.option_index]
        try:
            if self.profile_task is None:
                assert selection is not None
                context = profiles.set_project_profile(self.context, selection)
            else:
                profiles.set_task_profile(
                    self.context, self.profile_task["id"], selection, expected_profile=self.override
                )
                context = self.context
        except (OSError, ValueError, RuntimeError) as exc:
            self.query_one("#profile_error", Static).update(str(exc))
            return
        self.dismiss(context)

    def action_cancel(self) -> None:
        self.dismiss(None)


class TaskSearchScreen(ModalScreen[str | None]):
    DEFAULT_CSS = """
    TaskSearchScreen { align: center middle; background: $background 80%; }
    TaskSearchScreen Vertical {
        width: 90%; max-width: 62; height: auto;
        border: round $primary; background: $surface; padding: 1;
    }
    """
    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, value: str) -> None:
        super().__init__()
        self.value = value

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static("Filter tasks by title or ID · Enter applies · empty clears")
            yield Input(value=self.value, placeholder="Title or task ID", id="task_search")

    def on_mount(self) -> None:
        self.query_one(Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip())

    def action_cancel(self) -> None:
        self.dismiss(None)


class WorkspaceDetails(Static):
    """Style the existing overview without changing the evidence it reports."""

    def __init__(self) -> None:
        super().__init__("Select a task", id="details")
        self._sections: tuple[str, ...] = ()
        self._layout_key: tuple[int, bool] | None = None

    def show_message(self, message: str) -> None:
        self._sections = ()
        self._layout_key = None
        self.update(message)

    def set_sections(self, *sections: str) -> None:
        self._sections = sections
        self._layout_key = None
        self._compose_overview()

    def on_resize(self) -> None:
        self._compose_overview()

    def _compose_overview(self) -> None:
        if not self._sections:
            return
        panel = self.parent
        if not isinstance(panel, VerticalScroll):
            return
        width = max(panel.scrollable_content_region.width - 1, 1)
        roomy = self.screen.has_class("roomy-workspace")
        key = (width, roomy)
        if self._layout_key == key:
            return
        self._layout_key = key
        theme = self.app.current_theme
        divider = theme.variables["plum-divider"]
        muted = theme.variables["plum-muted"]
        rule = f"[{divider}]{'─' * width}[/]"
        tab_rule = (
            f"[{theme.primary}]{'━' * min(10, width)}[/][{divider}]{'─' * max(width - 10, 0)}[/]"
        )
        tabs = f"[b {theme.primary}]Overview[/]    [{muted}]h History   l Logs[/]"
        spacer = "\n\n" if roomy else "\n"
        heading, *sections = self._sections
        content = heading.rstrip() + spacer + tabs + "\n" + tab_rule
        for index, section in enumerate(sections):
            content += spacer + section.rstrip()
            if index != len(sections) - 1:
                content += "\n" + rule
        self.update(content)


class WorkspaceTaskTable(DataTable[Text]):
    """Fit the single task column without touching rows or cursor on resize."""

    def on_resize(self, event: events.Resize) -> None:
        self.fit_task_column()

    def fit_task_column(self) -> None:
        padding = self.cell_padding * 2
        viewport_width = self.scrollable_content_region.width
        if not self.columns or viewport_width <= padding:
            return
        column = next(iter(self.columns.values()))
        width = viewport_width - padding
        if column.width != width:
            column.width = width
            self.virtual_size = Size(viewport_width, self.virtual_size.height)
            self.notify_style_update()


class ProjectTasksScreen(Screen):
    DEFAULT_CSS = """
    ProjectTasksScreen {
        layout: vertical;
        background: $surface;
        color: $foreground;
    }
    #project_path {
        height: 2; padding: 0 1; background: $panel;
        border-bottom: solid $plum-divider;
    }
    #toolbar {
        height: 2; margin: 0 1; color: $plum-muted; background: $surface;
        border-top: solid $plum-divider;
    }
    #main { height: 1fr; margin: 0 1; min-height: 7; }
    #table_panel {
        width: 1fr; min-width: 24;
        border: round $plum-divider; margin-right: 1; padding: 0 1;
        background: $background;
    }
    #table_panel:focus-within { border: round $primary; }
    #task_count { height: 1; color: $plum-muted; }
    #task_filter_hint { height: 1; color: $accent; }
    ProjectTasksScreen.roomy-workspace #main { margin: 1 2; }
    ProjectTasksScreen.roomy-workspace #table_panel { padding: 1 1; }
    ProjectTasksScreen.roomy-workspace #details_panel { padding: 1 2; }
    ProjectTasksScreen.tight-desktop #main { margin: 1 2 0 2; }
    ProjectTasksScreen.tight-desktop #table_panel { padding: 1 1 0 1; }
    ProjectTasksScreen.tight-desktop #details_panel { padding: 1 2 0 2; }
    ProjectTasksScreen.roomy-workspace #task_filter_hint {
        height: 3; margin: 1 0; padding: 0 1; background: $surface;
        border: round $plum-divider;
    }
    #tasks_table {
        height: 1fr; background: $background; overflow-x: hidden; scrollbar-gutter: stable;
    }
    #tasks_table, #details_panel {
        scrollbar-background: $background;
        scrollbar-color: $plum-divider;
        scrollbar-size-vertical: 1;
    }
    #tasks_table > .datatable--cursor { background: $plum-selection; text-style: bold; }
    #tasks_table:focus > .datatable--cursor {
        background: $plum-selection; color: $foreground; text-style: bold;
    }
    #details_panel {
        width: 2fr; border: round $plum-divider;
        padding: 0 1; background: $background;
    }
    #details_panel:focus { border: round $primary; }
    #details { height: auto; }
    #events_panel {
        height: 1; margin: 0 1; opacity: 0%; background: $background;
    }
    #events_header { display: none; height: 1; color: $plum-muted; }
    #events_feed { height: 1fr; background: $background; }
    ProjectTasksScreen.show-logs #events_panel {
        height: 1fr; min-height: 4; max-height: 12;
        opacity: 100%; border: round $plum-divider;
    }
    ProjectTasksScreen.show-logs #events_header { display: block; }
    #status { height: 1; margin: 0 1; color: $plum-muted; }
    ProjectTasksScreen.compact #main { layout: vertical; }
    ProjectTasksScreen.compact #table_panel { width: 1fr; height: 1fr; min-height: 4; margin: 0; }
    ProjectTasksScreen.compact #toolbar { height: 1; border: none; }
    ProjectTasksScreen.compact #details_panel { width: 1fr; height: 4; }
    ProjectTasksScreen.compact.full-overview #table_panel { display: none; }
    ProjectTasksScreen.compact.full-overview #details_panel { height: 1fr; }
    ProjectTasksScreen.compact.show-logs #events_panel { height: 5; min-height: 4; }
    ProjectTasksScreen.compact.show-logs #events_header { display: none; }
    """

    BINDINGS = [
        ("q", "quit", "Quit (stop/wait)"),
        ("escape", "back", "Back"),
        ("u", "refresh", "Refresh"),
        ("f", "cycle_filter", "Status"),
        ("slash", "search_tasks", "Search"),
        ("r", "run_selected", "Run"),
        ("s", "stop_run", "Stop"),
        ("e", "edit_selected", "Edit"),
        ("g", "edit_steps_config", "Config"),
        ("w", "project_profile", "Project profile"),
        ("h", "task_runs", "Task runs"),
        ("i", "project_integrations", "Project settings"),
        ("p", "task_profile", "Task profile"),
        ("c", "clear_events", "Clear Feed"),
        ("l", "toggle_logs", "Logs"),
        Binding("a", "saved_log", "Saved log", show=False),
    ]

    def __init__(self, context: RuntimeContext) -> None:
        super().__init__()
        self.context = context
        self.tasks: list[dict[str, Any]] = []
        self.visible_tasks: list[dict[str, Any]] = []
        self.filter_index = 0
        self.task_query = ""
        self.selected_index: int | None = None
        self._marked_task_index: int | None = None
        self.read_error: str | None = None
        self.configuration_error: str | None = None
        self.selection_notice: str | None = None

        self.runner_active = False
        self.running_task_id: str | None = None
        self.run_control: runner.RunControl | None = None
        self.run_lock: Execution | None = None
        self.quit_after_run = False
        self.current_model = "per-agent"
        self._archive_reader = DetailReader()
        self.current_agent = "-"
        self.current_step = "-"
        self.current_session = "-"

        self.status_text = "Ready"
        self.spinner_frames = ["|", "/", "-", "\\"]
        self.spinner_index = 0

    def compose(self) -> ComposeResult:
        yield Static(
            f"[{COLOR_FOCUS}]■[/] [b]FlowForge[/b] / Projects / {escape(self.context.project_id)}",
            id="project_path",
        )
        with Horizontal(id="main"):
            with Vertical(id="table_panel"):
                yield Static("", id="task_count")
                yield Static("", id="task_filter_hint")
                yield WorkspaceTaskTable(
                    id="tasks_table", show_header=False, cursor_foreground_priority="renderable"
                )
            with VerticalScroll(id="details_panel"):
                yield WorkspaceDetails()

        with Vertical(id="events_panel"):
            yield Static("", id="events_header")
            yield RichLog(id="events_feed", highlight=True, wrap=True)

        yield Static("", id="status")
        yield Static("", id="toolbar")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one(WorkspaceTaskTable)
        table.cursor_type = "row"
        table.add_column("Task", width=1)
        table.call_after_refresh(table.fit_task_column)
        self.query_one("#events_feed", RichLog).can_focus = False
        self._update_events_header()
        self.set_interval(0.15, self._tick_spinner)
        self._load_and_render()
        self._set_status("Ready")

    def on_resize(self, event) -> None:
        self.set_class(event.size.width < 90, "compact")
        roomy = event.size.width >= 90 and event.size.height >= 29
        changed = roomy != self.has_class("roomy-workspace")
        self.set_class(roomy, "roomy-workspace")
        self.set_class(roomy and event.size.height <= 32, "tight-desktop")
        self._render_workspace_keys()
        if changed:
            self._render_task_cells()
            self.query_one(WorkspaceDetails)._compose_overview()

    def _render_task_cells(self) -> None:
        table = self.query_one("#tasks_table", DataTable)
        if not table.columns:
            return
        scroll = table.scroll_y
        table.clear()
        for index, task in enumerate(self.visible_tasks):
            table.add_row(
                self._task_cell(task, selected=index == self.selected_index),
                height=4 if self.has_class("roomy-workspace") else 2,
            )
        if self.selected_index is not None:
            table.move_cursor(row=self.selected_index)
            table.scroll_to(y=scroll, animate=False)

    def _focus_workspace(self) -> None:
        if self.has_class("show-logs"):
            self.query_one("#events_feed", RichLog).focus()
        elif self.has_class("full-overview"):
            self.query_one("#details_panel", VerticalScroll).focus()
        else:
            self.query_one("#tasks_table", DataTable).focus()

    def on_screen_resume(self) -> None:
        self.app.sub_title = self.context.project_id
        self._load_and_render()
        self._set_status("Ready")
        self._focus_workspace()

    def action_refresh(self) -> None:
        self._load_and_render()
        self._set_status("Refreshed")

    def action_cycle_filter(self) -> None:
        self.filter_index = (self.filter_index + 1) % len(FILTERS)
        self._load_and_render()
        self._set_status(f"Filter: {FILTERS[self.filter_index]}")

    def action_search_tasks(self) -> None:
        self.app.push_screen(TaskSearchScreen(self.task_query), self._apply_task_search)

    def _apply_task_search(self, value: str | None) -> None:
        if value is not None:
            self.task_query = value
            self._load_and_render()
            self._set_status("Tasks filtered" if value else "Text filter cleared")

    def action_clear_events(self) -> None:
        self.query_one("#events_feed", RichLog).clear()
        self._set_status("Events feed cleared")

    def action_run_selected(self) -> None:
        if self.runner_active:
            self._set_status("Runner is already active")
            return

        task = self._selected_task()
        if not task:
            self._set_status("No task selected")
            return

        task_id = str(task.get("id", ""))
        if not task_id:
            self._set_status("Selected task has no id")
            return

        try:
            if profiles.selected_profile_id(self.context, task) != "legacy":
                self._set_status(
                    "Profile requires the isolated offline pilot; live Run unavailable"
                )
                return
            step_configs = self.context.steps(task)
            runner.task_agents(task, step_configs)
        except (OSError, ValueError, RuntimeError) as exc:
            self._set_status(str(exc))
            return

        self._start_task_run(task_id)

    def _start_task_run(self, task_id: str) -> None:
        if self.runner_active:
            self._set_status("Runner is already active")
            return

        lock = Execution.open(self.context)
        if lock is None:
            self._set_status("Another FlowForge process is active; finish it before running here")
            return
        try:
            report = preflight(self.context, task_id, comprehensive=False)
            if not report["ok"]:
                lock.close()
                self._set_status("; ".join(report["issues"]))
                return
            lock.recover()
        except (OSError, ValueError, RuntimeError) as exc:
            lock.close()
            self._set_status(str(exc))
            return
        self.run_lock = lock

        self.add_class("show-logs")
        self.query_one("#events_feed", RichLog).can_focus = True
        self.runner_active = True
        self.running_task_id = task_id
        self.run_control = runner.RunControl()
        self.current_agent = "-"
        self.current_step = "-"
        self.current_session = "-"
        self._update_events_header()
        self._push_event("[cyan]RUN[/cyan] starting " + escape(task_id), markup=True)
        self._set_status(f"Running {task_id}")

        t = threading.Thread(target=self._run_task_thread, args=(task_id,), daemon=True)
        t.start()

    def action_stop_run(self) -> None:
        if not self.runner_active:
            self._set_status("No active run")
            return
        if self.run_control:
            self.run_control.request_stop()
            self._push_event("[red]STOP[/red] requested by user", markup=True)
            self._set_status("Stopping run...")

    def navigation_block_reason(self) -> str | None:
        return (
            "Run active; stop it and wait before changing projects" if self.runner_active else None
        )

    def action_task_runs(self) -> None:
        task = self._selected_task()
        if not task:
            self._set_status("No task selected")
            return
        cast("TasksUI", self.app).open_project_section(self, "Runs", task["id"])

    def action_project_integrations(self) -> None:
        cast("TasksUI", self.app).open_project_section(self, "Integrations")

    def action_saved_log(self) -> None:
        if not self.has_class("show-logs"):
            return
        task = self._selected_task()
        if self.context.legacy or not task or self.read_error:
            self._set_status("Open a registered project and select a readable task for saved logs.")
            return
        task_id = task["id"]
        if not self._archive_reader.open(
            self, "Saved log", lambda: load_saved_log(self.context, task_id)
        ):
            self._set_status("Previous archive read still pending; try again once it finishes.")

    def action_toggle_logs(self) -> None:
        self.toggle_class("show-logs")
        self.query_one("#events_feed", RichLog).can_focus = self.has_class("show-logs")
        if self.has_class("show-logs"):
            self.query_one("#events_feed", RichLog).focus()
            self._set_status("Live event feed · a opens selected task’s saved log · Esc closes")
        else:
            self._focus_workspace()
            self._set_status("Overview")

    def action_back(self) -> None:
        if self.runner_active:
            cast("TasksUI", self.app).navigate_back()
            return
        if self.has_class("show-logs") or self.has_class("full-overview"):
            self.remove_class("show-logs" if self.has_class("show-logs") else "full-overview")
            self.query_one("#events_feed", RichLog).can_focus = False
            self._focus_workspace()
            return
        cast("TasksUI", self.app).navigate_back()

    def action_quit(self) -> None:
        self.request_quit()

    def request_quit(self) -> None:
        if self.runner_active:
            self.quit_after_run = True
            self.action_stop_run()
            self._set_status("Stopping run before quitting...")
        else:
            self.app.exit()

    def action_edit_selected(self) -> None:
        task = self._selected_task()
        if not task:
            self._set_status("No task selected")
            return
        try:
            step_configs = self.context.steps(task)
            runner.task_agents(task, step_configs)
        except (OSError, ValueError, RuntimeError) as exc:
            self._set_status(str(exc))
            return
        self.app.push_screen(EditTaskScreen(task, self.context), self._on_edit_done)

    def action_project_profile(self) -> None:
        self._choose_profile(None)

    def action_task_profile(self) -> None:
        task = self._selected_task()
        if task is None:
            self._set_status("No task selected")
            return
        self._choose_profile(task)

    def _choose_profile(self, task: dict[str, Any] | None) -> None:
        if self.context.legacy:
            self._set_status("Profiles require a registered project")
            return
        if self.runner_active:
            self._set_status("Run active; wait before changing profiles")
            return
        try:
            self.app.push_screen(ProfileScreen(self.context, task), self._on_profile_done)
        except (OSError, ValueError, RuntimeError) as exc:
            self._set_status(str(exc))

    def _on_profile_done(self, context: RuntimeContext | None) -> None:
        if context is not None:
            self.context = context
            self._load_and_render()
            self._set_status("Profile saved; no run started")

    def action_edit_steps_config(self) -> None:
        if self.runner_active:
            self._set_status("Run active; wait before editing workflow configuration")
            return
        try:
            self.app.push_screen(EditStepsConfigScreen(self.context), self._on_steps_config_done)
        except (OSError, ValueError, RuntimeError) as exc:
            self._set_status(str(exc))

    def _on_steps_config_done(self, result: list[StepConfig] | None) -> None:
        if not result:
            self._set_status("Config edit canceled")
            return
        from flowforge_config import save_project_steps

        self.context = save_project_steps(self.context, result)
        self._load_and_render()
        self._set_status("Saved steps config")

    def _on_edit_done(self, result: dict[str, Any] | None) -> None:
        if not result:
            self._set_status("Edit canceled")
            return

        try:
            if not self.context.legacy:
                from flowforge_agents import validate_agents

                validate_agents(self.context, result["agents"].values())
            self._save_edit_result(result)
        except (OSError, ValueError, RuntimeError) as exc:
            self._set_status(str(exc))

    def _save_edit_result(self, result: dict[str, Any]) -> None:

        task_id = str(result.get("id", ""))
        if not task_id:
            self._set_status("Edited task has no id")
            return

        from flowforge_storage import update_task

        updates = {"agents": result["agents"]}
        remove = ["steps", "step_labels"]
        for key in ("run_steps", "workflow"):
            if result.get(key):
                updates[key] = result[key]
            else:
                remove.append(key)
        if self.context.legacy:
            update_task(self.context.tasks_file, task_id, updates, remove)
        else:
            from flowforge_storage import (
                file_transaction,
                find_task_index,
                read_tasks_jsonl,
                validate_queue,
                write_tasks_jsonl,
            )

            # Recheck under the mutation lock: the queue may have changed while editing.
            with file_transaction(self.context.tasks_file):
                rows = read_tasks_jsonl(self.context.tasks_file)
                validate_queue(rows)
                index = find_task_index(rows, task_id)
                if index is None:
                    raise ValueError(f"Task no longer exists: {task_id}")
                rows[index].update(updates)
                for key in remove:
                    rows[index].pop(key, None)
                write_tasks_jsonl(self.context.tasks_file, rows)
        self._load_and_render()
        self._set_status(f"Saved: {task_id}")

    def _run_task_thread(self, task_id: str) -> None:
        try:
            if self.run_lock is None:
                raise RuntimeError("No execution lease for the task")
            result = self.run_lock.run_task(
                task_id=task_id,
                callback=self._event_from_runner,
                control=self.run_control,
            )
        except Exception as exc:
            result = runner.RunResult(False, task_id, None, None, f"Runner error: {exc}")
        finally:
            if self.run_lock:
                self.run_lock.close()
                self.run_lock = None

        def finalize() -> None:
            self.runner_active = False
            self.running_task_id = None
            self.run_control = None
            self._load_and_render()
            if result.ok:
                self._set_status(f"Done: {task_id}")
            else:
                self._set_status(f"Failed: {task_id}")
            self._push_event(
                f"[bold {'green' if result.ok else 'red'}]{escape(result.message)}[/]", markup=True
            )
            if self.quit_after_run:
                self.app.exit()

        self.app.call_from_thread(finalize)

    def _event_from_runner(self, event: dict[str, Any]) -> None:
        self.app.call_from_thread(self._handle_runner_event_ui, event)

    def _handle_runner_event_ui(self, event: dict[str, Any]) -> None:
        kind = event.get("kind")
        if kind == "run_start":
            self.current_model = str(event.get("model") or "default")
            self.current_step = "0/" + str(event.get("steps_total", "?"))
            self._update_events_header()
            self._push_event(
                f"[dim]mode: {escape(str(event.get('run_mode', 'full')))}[/dim]", markup=True
            )
            self._push_event(
                f"[dim]log: {escape(str(event.get('log_path', '-')))}[/dim]", markup=True
            )
            return

        if kind == "session":
            self.current_session = str(event.get("session_id") or "-")
            self._update_events_header()
            return

        if kind == "step_start":
            index = int(event.get("index", 0)) + 1
            total = int(event.get("total", 0))
            self.current_step = f"{index}/{total}"
            self.current_agent = str(event.get("agent") or "-")
            self.current_model = str(event.get("model") or "OpenCode default")
            model_source = str(event.get("model_source") or "OpenCode")
            self._update_events_header()
            self._push_event(
                f"[green]STEP[/green] {escape(str(event.get('label', '-')))} [dim]({self.current_step})[/dim]",
                markup=True,
            )
            self._push_event(
                f"[dim]model: {escape(self.current_model)} (source: {escape(model_source)})[/dim]",
                markup=True,
            )
            return

        if kind == "step_done":
            self._push_event(
                f"[green]OK[/green] {escape(str(event.get('label', '-')))} -> {escape(str(event.get('output_file', '-')))}",
                markup=True,
            )
            return

        if kind == "command":
            self._push_event(f"[dim]{escape(str(event.get('text', '')))}[/dim]", markup=True)
            return

        if kind == "line":
            self._push_event(escape(str(event.get("text", ""))), markup=True)
            return

        if kind == "error":
            self._push_event(f"[red]{escape(str(event.get('text', 'error')))}[/red]", markup=True)
            return

        if kind == "opencode_event":
            ev = event.get("event") or {}
            if not isinstance(ev, dict):
                return
            ev_type = str(ev.get("type") or "event")
            if ev_type == "step_start":
                self._push_event("[green]- step start -[/green]", markup=True)
            elif ev_type == "step_finish":
                part = ev.get("part") or {}
                reason = str(part.get("reason") or "unknown")
                tokens = part.get("tokens")
                suffix = f" | {_token_summary(tokens)}" if tokens else ""
                self._push_event(
                    f"[green]- step finish -[/green] [dim]reason: {escape(reason)}{escape(suffix)}[/dim]",
                    markup=True,
                )
            elif ev_type == "text":
                part = ev.get("part") or {}
                txt = str(part.get("text") or "").strip()
                if txt:
                    self._push_event(f"[blue]LLM[/blue]\n{escape(_event_text(txt))}", markup=True)
            elif ev_type == "tool_use":
                part = ev.get("part") or {}
                tool = str(part.get("tool") or "tool")
                state = part.get("state") or {}
                st = str(state.get("status") or "unknown")
                self._push_event(
                    f"[yellow]TOOL[/yellow] {escape(tool)} [dim]({escape(st)})[/dim]", markup=True
                )
                tool_input = state.get("input")
                if tool_input not in (None, {}, []):
                    self._push_event(
                        f"[dim]↳ {escape(_tool_preview(tool_input))}[/dim]", markup=True
                    )
                out = state.get("output")
                if out not in (None, "", {}, []):
                    self._push_event(f"[dim]↰ {escape(_tool_preview(out))}[/dim]", markup=True)
                tool_error = state.get("error")
                if tool_error:
                    self._push_event(
                        f"[red]tool error:\n{escape(_event_text(tool_error))}[/red]", markup=True
                    )
            elif ev_type == "error":
                self._push_event(
                    f"[bold red]OPENCODE ERROR[/bold red]\n{escape(_opencode_error_text(ev))}",
                    markup=True,
                )
            else:
                self._push_event(
                    f"[magenta]{escape(ev_type)}[/magenta] [dim]{escape(_tool_preview(ev))}[/dim]",
                    markup=True,
                )
            return

        if kind == "run_done":
            ok = bool(event.get("ok"))
            self._push_event(
                "[bold green]DONE[/bold green]" if ok else "[bold red]FAILED[/bold red]",
                markup=True,
            )
            return

    def _push_event(self, text: str, *, markup: bool = False) -> None:
        feed = self.query_one("#events_feed", RichLog)
        if markup:
            feed.write(Text.from_markup(text))
        else:
            feed.write(text)

    def _update_events_header(self) -> None:
        hdr = (
            f"model [#9fe870]{escape(self.current_model)}[/#9fe870]  "
            f"agent [#79d7ff]{escape(self.current_agent)}[/#79d7ff]  "
            f"step [#ffc887]{escape(self.current_step)}[/#ffc887]  "
            f"session [#ff87d0]{escape(self.current_session)}[/#ff87d0]"
        )
        self.query_one("#events_header", Static).update(hdr)

    def _load_and_render(self) -> None:
        table = self.query_one("#tasks_table", DataTable)
        old_index = table.cursor_row
        old_scroll = table.scroll_y
        selected_id = (
            self.visible_tasks[old_index].get("id")
            if 0 <= old_index < len(self.visible_tasks)
            else None
        )
        self.read_error = None
        self.configuration_error = None
        self.selection_notice = None
        try:
            self.tasks = (
                read_tasks(self.context.tasks_file)
                if self.context.legacy
                else runner.read_tasks_jsonl(self.context.tasks_file)
            )
            if not self.context.legacy:
                from flowforge_storage import validate_queue

                validate_queue(self.tasks)
        except (OSError, ValueError, RuntimeError) as exc:
            self.tasks = []
            self.read_error = f"Queue error: {exc}"
        status_filter = FILTERS[self.filter_index]
        if status_filter == "all":
            self.visible_tasks = list(self.tasks)
        else:
            self.visible_tasks = [
                t for t in self.tasks if str(t.get("status", "todo")) == status_filter
            ]

        query = self.task_query.casefold()
        if query:
            self.visible_tasks = [
                task
                for task in self.visible_tasks
                if any(query in str(task.get(key, "")).casefold() for key in ("id", "title"))
            ]

        table.clear()
        self._marked_task_index = None
        for task in self.visible_tasks:
            try:
                fmt_agents(task, self.context)
            except (OSError, ValueError, RuntimeError) as exc:
                self.configuration_error = f"Configuration error: {exc}"
            table.add_row(
                self._task_cell(task), height=4 if self.has_class("roomy-workspace") else 2
            )

        if self.visible_tasks:
            idx = next(
                (i for i, task in enumerate(self.visible_tasks) if task.get("id") == selected_id),
                min(max(old_index, 0), len(self.visible_tasks) - 1),
            )
            if selected_id is not None and self.visible_tasks[idx].get("id") != selected_id:
                self.selection_notice = "Previous task unavailable in this view; selection changed."
            table.move_cursor(row=idx, column=0)
            if idx == old_index:
                table.scroll_to(y=old_scroll, animate=False)
            self._select_row(idx)
        else:
            self.selected_index = None
            self.query_one(WorkspaceDetails).show_message(
                escape(self.read_error or "No tasks in current filter")
            )

        label = f"/ {_workspace_label(self.task_query)}" if query else "/ Filter tasks"
        self.query_one("#task_count", Static).update(
            f"[b]TASKS[/b]  {len(self.visible_tasks)} / {len(self.tasks)} · f {status_filter}"
        )
        self.query_one("#task_filter_hint", Static).update(f"[{COLOR_FOCUS}]{escape(label)}[/]")
        self._render_workspace_keys()

    def _render_workspace_keys(self) -> None:
        theme = self.app.current_theme
        key = f"[bold {theme.primary}]"
        if self.has_class("compact"):
            keys = f"{key}↑↓[/] Select  {key}Enter[/] Open  {key}Esc[/] Back"
            if not self.context.legacy:
                keys += f"  {key}h[/] History"
        else:
            keys = (
                f"{key}Tab[/] Switch pane  {key}↑↓[/] Select  {key}Enter[/] Open  "
                f"{key}Esc[/] Back  {key}?[/] Help"
            )
            if not self.context.legacy:
                keys += f"  {key}h[/] History  {key}i[/] Settings"
        self.query_one("#toolbar", Static).update(keys)

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        self._select_row(event.cursor_row)
        if self._selected_task() is not None:
            if not self.runner_active:
                self.remove_class("show-logs")
                self.query_one("#events_feed", RichLog).can_focus = False
            self.add_class("full-overview")
            self.query_one("#details_panel", VerticalScroll).focus()

    def _task_cell(self, task: dict[str, Any], *, selected: bool = False) -> Text:
        task_id = _workspace_label(task.get("id", "-"))
        status = _workspace_label(task.get("status", "unknown"))
        title = _workspace_label(task.get("title") or task_id)
        cell = Text(overflow="ellipsis", no_wrap=True)
        if self.has_class("roomy-workspace"):
            glyph = {"done": "+", "failed": "×", "running": "!", "blocked": "!"}.get(status, "·")
            theme = self.app.current_theme
            cell.append("  " + task_id, style=f"bold {theme.primary}")
            cell.append("\n" + ("› " if selected else "  ") + title)
            cell.append(f"\n  {glyph} {status.upper()}", style=f"bold {status_color(status)}")
            if not selected:
                cell.append("\n  " + "─" * 24, style=theme.variables["plum-divider"])
            return cell
        cell.append("› " if selected else "  ", style=f"bold {COLOR_FOCUS}")
        cell.append(status.upper(), style=f"bold {status_color(status)}")
        cell.append(" · " + task_id, style=COLOR_FOCUS)
        cell.append("\n  " + title)
        return cell

    def _select_row(self, row_index: int) -> None:
        if row_index < 0 or row_index >= len(self.visible_tasks):
            return
        previous = self._marked_task_index
        table = self.query_one("#tasks_table", DataTable)
        if previous != row_index:
            if previous is not None and 0 <= previous < len(self.visible_tasks):
                table.update_cell_at(
                    Coordinate(previous, 0), self._task_cell(self.visible_tasks[previous])
                )
            table.update_cell_at(
                Coordinate(row_index, 0),
                self._task_cell(self.visible_tasks[row_index], selected=True),
            )
            self._marked_task_index = row_index
        self.selected_index = row_index
        self._render_details(self.visible_tasks[row_index])

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.cursor_row == self.query_one("#tasks_table", DataTable).cursor_row:
            self._select_row(event.cursor_row)

    def on_data_table_cell_highlighted(self, event: DataTable.CellHighlighted) -> None:
        row_index = event.coordinate.row
        if row_index < 0 or row_index >= len(self.visible_tasks):
            return
        self._select_row(row_index)

    def _selected_task(self) -> dict[str, Any] | None:
        table = self.query_one("#tasks_table", DataTable)
        cursor_row = table.cursor_row
        if cursor_row is not None and cursor_row >= 0:
            self.selected_index = cursor_row
        if self.selected_index is None:
            return None
        if self.selected_index < 0 or self.selected_index >= len(self.visible_tasks):
            return None
        return self.visible_tasks[self.selected_index]

    def _render_details(self, task: dict[str, Any]) -> None:
        raw_status = _workspace_label(task.get("status", "unknown"))
        st_color = status_color(raw_status)

        outputs = task.get("outputs", {})
        outputs_lines: list[str] = []
        if isinstance(outputs, dict) and outputs:
            for key, value in outputs.items():
                outputs_lines.append(
                    f"[{COLOR_INFO}]{escape(str(key))}[/{COLOR_INFO}]: [{COLOR_SUCCESS}]{escape(str(value))}[/{COLOR_SUCCESS}]"
                )
        else:
            outputs_lines.append("[dim]-[/dim]")

        agents_lines: list[str] = []
        profile_summary = "Legacy workflow configuration\n"
        agents_heading = "AGENTS"
        try:
            step_configs = self.context.steps(task)
            if not self.context.legacy:
                profile = profiles.describe_profile(self.context, task)
                chain = " → ".join(step["id"] for step in profile["steps"])
                profile_summary = escape(
                    f"Effective: {profile['name']} ({profile['source']})\n"
                    f"Project: {profile['project_default'] or 'legacy'} · Override: {profile['task_override'] or 'inherit'}\n"
                    f"{chain}\n"
                )
                if profile["name"] != "legacy":
                    agents_heading = "CONFIGURED TEMPLATES (offline fixture only)"
                    agents_lines.extend(escape(line) for line in _profile_bindings(profile))
                    step_configs = []
            run_steps = runner.task_run_step_ids(task)
            run_step_set = set(run_steps or [])
            reports: dict[str, RunnerReport] = {}
            entries = None
            if any(step.get("runner", "opencode") == "opencode" for step in step_configs):
                from flowforge_agents import catalog

                entries = {item["id"]: item for item in catalog(self.context)}
            for step in step_configs:
                key = step["id"]
                snapshot = resolve_step(self.context, task, step, agent_catalog=entries)
                name = snapshot.runner
                if name not in reports:
                    reports[name] = get_runner(name, context=self.context).probe(self.context)
                report = reports[name]
                availability = "available" if report.available else "; ".join(report.reasons)
                source = snapshot.resolved_from.get("model", "unknown")
                model = snapshot.model or "unknown"
                if name == "codex":
                    model_detail = f"requested {step.get('model') or model}, resolved unknown"
                else:
                    model_detail = f"resolved {model} ({source})"
                active_marker = (
                    "" if run_steps is None or key in run_step_set else " [dim](skipped)[/dim]"
                )
                agents_lines.append(
                    f"[{COLOR_INFO}]{escape(step['label'])}[/{COLOR_INFO}] "
                    f"[dim]({escape(key)})[/dim]: "
                    f"[{COLOR_WARNING}]{escape(name)} / {escape(snapshot.native_binding)}[/{COLOR_WARNING}]"
                    f"\n[dim]{escape(snapshot.role)} · {escape(availability)} · "
                    f"model {escape(model_detail)}, observed unknown[/dim]{active_marker}"
                )
        except (OSError, ValueError, RuntimeError) as exc:
            self.configuration_error = f"Configuration error: {exc}"
            agents_lines.append(f"[red]{escape(str(exc))}[/red]")

        attempt = "Not recorded"
        result = "No verified result shown here; see History for scoped evidence."
        try:
            records = validated_runner_records(self.context, [task])
            if records:
                task_id, entry = records[-1]
                binding = (
                    read_valid_identity(self.context)
                    if "run_snapshot" in entry or "platform_run_ref" in entry
                    else None
                )
                _validate_attempt(task_id, entry, binding)
                phase = entry["phase"]
                recorded = entry.get("outcome") if phase == "terminal" else phase
                attempt = escape(
                    f"{_workspace_label(entry['ref']['attempt_id'])} · recorded {recorded}"
                )
        except (
            OSError,
            ValueError,
            RuntimeError,
            TypeError,
            KeyError,
            AttributeError,
            IdentityConflict,
        ):
            attempt = "Unavailable: invalid or mismatched native history."
        heading = escape(_workspace_label(task.get("title") or task.get("id", "Unknown task")))
        task_id = escape(_workspace_label(task.get("id", "-")))
        self.query_one(WorkspaceDetails).set_sections(
            f"[bold {COLOR_FOCUS}]{task_id} / TASK DETAIL[/]\n"
            f"[bold]{heading}[/bold]  [{st_color}]Queue: {escape(raw_status.upper())}[/]",
            f"[bold {COLOR_MUTED}]WORKFLOW[/]\n{profile_summary}",
            f"[bold {COLOR_MUTED}]LATEST RECORDED ATTEMPT[/]\n{attempt}\n"
            f"[{COLOR_DIM}]Live state and usage not checked.[/]",
            f"[bold {COLOR_MUTED}]RESULT[/]\n{result}",
            f"[bold {COLOR_MUTED}]{agents_heading}[/]\n" + "\n".join(agents_lines),
            f"[{COLOR_MUTED}]Task file:[/] {escape(str(task.get('task_file', '-')))}\n"
            f"[{COLOR_MUTED}]Session:[/] {escape(str(task.get('session_id', '-')))}\n"
            f"[{COLOR_MUTED}]Last log reference:[/] {escape(str(task.get('last_run_log', '-')))}",
            f"[bold {COLOR_MUTED}]OUTPUT REFERENCES[/]\n" + "\n".join(outputs_lines),
        )

    def _set_status(self, msg: str) -> None:
        prefix = self.read_error or self.configuration_error or self.selection_notice
        self.status_text = f"{prefix} · {msg}" if prefix else msg
        self.query_one("#status", Static).update(escape(self.status_text))

    def _tick_spinner(self) -> None:
        if not self.runner_active or not self.running_task_id:
            return
        frame = self.spinner_frames[self.spinner_index]
        self.spinner_index = (self.spinner_index + 1) % len(self.spinner_frames)
        self.query_one("#status", Static).update(f"{escape(self.status_text)}  {frame}")


class TasksUI(App[None]):
    """Navigation shell; project screens retain their own context, state and lease."""

    TITLE = "FlowForge"
    BINDINGS = [("escape", "back", "Back"), ("q", "quit", "Quit"), ("?", "help", "Help")]

    def __init__(self, context: RuntimeContext | None = None, *, menu: bool = False) -> None:
        # Setting native ANSI here makes Textual use its actual NoColor filter,
        # not RGB monochrome, when an operator requests NO_COLOR.
        super().__init__(ansi_color=True if "NO_COLOR" in os.environ else None)
        theme = theme_for_terminal(self.console.color_system, no_color=self.no_color)
        self.register_theme(theme)
        self.theme = theme.name
        if context is None and not menu:
            from flowforge_config import legacy_context

            context = legacy_context()
        self._screen_serial = 0
        self.initial_context = context
        self.task_screens: dict[ProjectScope, ProjectTasksScreen] = {}
        self.sections: dict[tuple[ProjectScope | None, str, str | None], SectionScreen] = {}
        self.projects_screen = ProjectsScreen(self.open_project, self.open_attention)

    def on_mount(self) -> None:
        self.install_screen(self.projects_screen, "projects")
        if self.initial_context is None:
            self.open_projects()
        else:
            self.open_project(self.initial_context)

    def _navigation_blocked(self) -> bool:
        for screen in self.task_screens.values():
            reason = screen.navigation_block_reason()
            if reason:
                screen._set_status(reason)
                return True
        return False

    def _show_section(
        self, key: tuple[ProjectScope | None, str, str | None], section: SectionScreen
    ) -> None:
        screen = self.sections.get(key)
        if screen is None:
            if len(self.sections) >= 12:
                discard = next(
                    (
                        (key, cached)
                        for key, cached in self.sections.items()
                        if not cached.read_pending
                    ),
                    None,
                )
                if discard is None:
                    if isinstance(self.screen, ProjectTasksScreen):
                        self.screen._set_status("Local reads still pending; try again shortly")
                    return
                old_key, old = discard
                del self.sections[old_key]
                self.uninstall_screen(old)
                if old.is_mounted:
                    old.remove()
            self.sections[key] = screen = section
            self._screen_serial += 1
            self.install_screen(screen, f"section-{self._screen_serial}")
        mounted = screen.is_mounted
        self.push_screen(screen)
        if mounted:
            screen.action_refresh()

    def open_attention(self) -> None:
        if self.screen is self.projects_screen and not self._navigation_blocked():
            self._show_section(
                (None, "Attention", None), SectionScreen("Attention", load_attention)
            )

    def open_project_section(
        self, screen: ProjectTasksScreen, section: str, task_id: str | None = None
    ) -> None:
        if self.screen is not screen or self._navigation_blocked():
            return
        context = screen.context
        if context.legacy:
            screen._set_status("Open a registered project to use this view")
            return
        if screen.read_error and section == "Runs":
            screen._set_status("Task queue unavailable")
            return
        title = "Task runs" if section == "Runs" else "Settings and integrations"
        scope = project_scope(context)
        self._show_section(
            (scope, section, task_id),
            SectionScreen(
                title,
                lambda: load_project_section(section, context, task_id),
                location=f"{context.project_id} / ",
                load_archive=(lambda item: load_saved_log(context, task_id, item))
                if section == "Runs" and task_id is not None
                else None,
                check_acceptance=(lambda item: prepare_accept(context, item))
                if section == "Runs" and task_id is not None
                else None,
                load_detail=(lambda item: load_run_details(context, item))
                if section == "Runs"
                else None,
            ),
        )

    def open_projects(self) -> None:
        if self._navigation_blocked() or isinstance(self.screen, ModalScreen):
            return
        if isinstance(self.screen, ProjectTasksScreen):
            self.projects_screen.select_project(self.screen.context.config_file)
            self.pop_screen()
        if self.screen is not self.projects_screen:
            self.push_screen(self.projects_screen)
        self.sub_title = "Projects"

    def open_project(self, context: RuntimeContext) -> None:
        if self._navigation_blocked() or isinstance(self.screen, ModalScreen):
            return
        scope = project_scope(context)
        for key, old in list(self.task_screens.items()):
            same_config = scope.config_file is not None and key.config_file == scope.config_file
            if (key == scope or same_config) and old.context != context:
                # Retire by logical config identity, even when its queue/runs paths changed.
                was_current = self.screen is old
                if was_current:
                    self.pop_screen()
                self.uninstall_screen(old)
                if not was_current and old.is_mounted:
                    old.remove()
                del self.task_screens[key]
        screen = self.task_screens.get(scope)
        if screen is None:
            screen = ProjectTasksScreen(context)
            self._screen_serial += 1
            self.install_screen(screen, f"project-{self._screen_serial}")
            self.task_screens[scope] = screen
        if self.screen is screen:
            return
        if isinstance(self.screen, ProjectTasksScreen):
            self.projects_screen.select_project(self.screen.context.config_file)
            self.pop_screen()
        self.push_screen(screen)
        self.sub_title = context.project_id

    def navigate_back(self) -> None:
        if self._navigation_blocked():
            return
        if isinstance(self.screen, ModalScreen):
            return
        if isinstance(self.screen, ProjectTasksScreen):
            self.projects_screen.select_project(self.screen.context.config_file)
            self.pop_screen()
            was_projects = self.screen is self.projects_screen
            self.open_projects()
            if was_projects:
                self.projects_screen.refresh_attention()
        elif isinstance(self.screen, SectionScreen):
            self.pop_screen()
        elif self.screen is self.projects_screen:
            self.projects_screen.cancel_open()

    async def action_back(self) -> None:
        self.navigate_back()

    def action_help(self) -> None:
        if not isinstance(self.screen, ModalScreen):
            self.push_screen(NavigationHelp())

    async def action_quit(self) -> None:
        active = next(
            (screen for screen in self.task_screens.values() if screen.runner_active), None
        )
        if active is not None:
            active.request_quit()
        else:
            self.exit()


if __name__ == "__main__":
    raise SystemExit(main())
