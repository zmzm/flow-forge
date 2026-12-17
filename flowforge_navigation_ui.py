"""Menu and project screens. Execution remains owned by the project task screen."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from rich.markup import escape
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Center, Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.timer import Timer
from textual.widgets import DataTable, Footer, Header, Input, Static

from flowforge_config import RuntimeContext, resolve_context
from flowforge_navigation import (
    ProjectListing,
    ProjectOverview,
    inspect_project,
    load_project_overview,
)
from flowforge_sections import Item, Section, load_attention
from flowforge_theme import COLOR_ERROR, COLOR_FOCUS, COLOR_INFO, COLOR_SUCCESS, COLOR_WARNING

SECTION_READ_TIMEOUT = 10.0


class NavigationHelp(ModalScreen[None]):
    DEFAULT_CSS = """
    NavigationHelp { align: center middle; background: $background 80%; }
    NavigationHelp VerticalScroll { width: 90%; height: auto; max-height: 90%;
        border: round $plum-divider; padding: 1 2; background: $surface; }
    """
    BINDINGS = [("escape", "close", "Close help")]

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Static(
                "[b]FlowForge navigation[/b]\n\n"
                "↑/↓ select · Enter open · Esc back · ? help\n"
                "Projects: / filter · u refresh/retry · d project paths and queue details.\n"
                "Projects: a opens recorded attention items when shown.\n"
                "Task views: h recorded runs · i settings and integration · Enter details.\n"
                "Project tasks: f filter · u refresh · e edit · g workflow · r run · s stop\n"
                "Profiles: w project default · p task override · Enter save · Esc cancel\n\n"
                "Opening a screen never starts work.\n"
                "Q exits. An active UI-owned run is stopped first; exit waits for finalization.\n"
                "Project switching is blocked while that run is active.\n"
                "Background detach is not available."
            )
        yield Footer()

    def action_close(self) -> None:
        self.dismiss(None)


class SectionDetails(ModalScreen[None]):
    DEFAULT_CSS = """
    SectionDetails { align: center middle; background: $background 80%; }
    SectionDetails VerticalScroll { width: 94%; max-height: 90%; height: auto;
        border: round $plum-divider; padding: 1; background: $surface; }
    """
    BINDINGS = [("escape", "close", "Back")]

    def __init__(self, section: str, details: str) -> None:
        super().__init__()
        self.section = section
        self.details = details

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            heading = Text(f"{self.section} / Details", style=f"bold {COLOR_FOCUS}")
            yield Static(heading.append(" · Esc back\n\n").append(self.details))
        yield Footer()

    def on_mount(self) -> None:
        self.query_one(VerticalScroll).focus()

    def action_close(self) -> None:
        self.dismiss(None)


class SectionScreen(Screen):
    """A retained snapshot and cursor per menu section, never an execution owner."""

    DEFAULT_CSS = """
    SectionScreen { background: $background; color: $text; }
    #section_heading { height: 2; margin: 0 1; }
    #section_table { height: 1fr; min-height: 3; margin: 0 1; }
    #section_preview { height: 5; margin: 0 1; padding: 0 1; border: round $plum-divider; }
    #section_status { height: auto; max-height: 3; margin: 0 1; }
    """
    BINDINGS = [("u", "refresh", "Refresh/retry")]

    def __init__(self, section: str, load: Callable[[], Section], location: str = "") -> None:
        super().__init__()
        self.section = section
        self.load = load
        self.location = location
        self.snapshot = Section((), "")
        self.loading = False
        self._generation = 0
        self._read_timeout: Timer | None = None
        self._read_pending = False

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(
            Text(f"FlowForge / {self.location}{self.section} · Read-only"), id="section_heading"
        )
        yield DataTable(id="section_table", cursor_type="row")
        yield Static("", id="section_preview")
        yield Static("Loading…", id="section_status")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        table.add_column("Project", width=14)
        table.add_column(
            {"Task runs": "Attempt", "Settings and integrations": "Settings"}.get(
                self.section, "Task"
            ),
            width=20,
        )
        table.add_column("Recorded" if self.section == "Task runs" else "Status")

        self.action_refresh()

    def on_resize(self, event: events.Resize) -> None:
        compact = event.size.width < 60 or event.size.height < 18
        self.query_one("#section_preview", Static).display = not compact
        hint = " · Resize to 60×18" if compact else ""
        self.query_one("#section_heading", Static).update(
            Text(f"FlowForge / {self.location}{self.section} · Read-only{hint}")
        )

    def on_screen_resume(self) -> None:
        self.app.sub_title = self.section
        self.query_one(DataTable).focus()

    @property
    def read_pending(self) -> bool:
        return self._read_pending

    def action_refresh(self) -> None:
        if self._read_pending:
            if not self.loading:
                self.query_one("#section_status", Static).update(
                    "Previous read still pending. Press u again when local access returns."
                )
            return
        self._read_pending = True
        self.loading = True
        self._generation += 1
        self.query_one("#section_status", Static).update("Loading…")
        generation = self._generation
        if self._read_timeout is not None:
            self._read_timeout.stop()
        self._read_timeout = self.set_timer(
            SECTION_READ_TIMEOUT, lambda: self._read_timed_out(generation)
        )
        self.run_worker(lambda: self._read(generation), thread=True)

    def _read_timed_out(self, generation: int) -> None:
        if self.loading and generation == self._generation:
            self._apply(
                generation,
                Section((), "Read timed out. Check local project access; u retries."),
            )
            # A late result must not replace the timeout or a newer snapshot.
            self._generation += 1

    def _read(self, generation: int) -> None:
        try:
            snapshot = self.load()
        except Exception:
            # A malformed registry must not crash the app or expose raw exception data.
            snapshot = Section((), "Unavailable. Check local configuration; u retries.")
        self.app.call_from_thread(self._read_finished, generation, snapshot)

    def _read_finished(self, generation: int, snapshot: Section) -> None:
        self._read_pending = False
        self._apply(generation, snapshot)

    def _apply(self, generation: int, snapshot: Section) -> None:
        if generation != self._generation or not self.is_mounted:
            return
        if self._read_timeout is not None:
            self._read_timeout.stop()
            self._read_timeout = None
        table = self.query_one(DataTable)
        old = self._current()
        scroll = table.scroll_y
        self.snapshot = snapshot
        self.loading = False
        table.clear()
        selected = None
        for index, item in enumerate(snapshot.items):
            table.add_row(Text(item.project), Text(item.subject), Text(item.status))
            if old and item.key == old.key:
                selected = index
        table.move_cursor(row=selected or 0)
        if selected is not None:
            table.scroll_to(y=scroll, animate=False)
        self._preview()
        status = snapshot.message
        if old and selected is None:
            status = "Selection disappeared. " + status
        self.query_one("#section_status", Static).update(Text(status))

    def _current(self) -> Item | None:
        index = self.query_one(DataTable).cursor_row
        return self.snapshot.items[index] if 0 <= index < len(self.snapshot.items) else None

    def _preview(self) -> None:
        item = self._current()
        self.query_one("#section_preview", Static).update(
            Text(item.details if item else self.snapshot.message)
        )

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        self._preview()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        item = self._current()
        if item and self.is_active and not self.loading:
            self.app.push_screen(SectionDetails(self.section, item.details))


class ProjectFilter(Input):
    """Printable keys are input; Escape returns to the list without clearing it."""

    BINDINGS = [
        Binding("escape,down,up", "return_to_projects", "Back to list"),
    ]

    def action_return_to_projects(self) -> None:
        self.screen.query_one("#projects_table", DataTable).focus()


# Fixed-grid terminals cannot select a larger point size for one label.
# Six pixel rows packed into half blocks give the hero a genuine size hierarchy.
_PROJECTS_GLYPHS = (
    ("1110", "1001", "1001", "1110", "1000", "1000"),  # P
    ("000", "000", "101", "110", "100", "100"),  # r
    ("000", "000", "111", "101", "101", "111"),  # o
    ("001", "000", "001", "001", "001", "110"),  # j
    ("0000", "0000", "0110", "1111", "1000", "0111"),  # e
    ("000", "000", "111", "100", "100", "111"),  # c
    ("010", "010", "111", "010", "010", "011"),  # t
    ("0000", "0000", "0111", "0110", "0011", "1110"),  # s
)
_HALF_BLOCKS = {"00": " ", "10": "▀", "01": "▄", "11": "█"}
_PROJECTS_HERO = "\n".join(
    " ".join(
        "".join(
            _HALF_BLOCKS[top + bottom] for top, bottom in zip(glyph[i], glyph[i + 1], strict=True)
        )
        for glyph in _PROJECTS_GLYPHS
    ).rstrip()
    for i in range(0, 6, 2)
)
_PROJECT_COLUMN_WIDTH = 28
_TASK_COUNT_WIDTH = 7
_QUEUE_COLUMN_WIDTH = 17


class ProjectsScreen(Screen):
    DEFAULT_CSS = """
    ProjectsScreen { background: $surface; color: $text; }
    #projects_bar {
        background: $panel; color: $text; height: 2; padding: 0 2;
        border-bottom: solid $plum-divider;
    }
    #projects_breadcrumb { width: 1fr; }
    #project_center { height: 1fr; min-height: 0; padding: 0 1; align: center middle; }
    #project_switcher { width: 100%; max-width: 58; height: auto; max-height: 100%; }
    #projects_eyebrow { height: 1; color: $accent; text-style: bold; }
    #projects_heading { height: 3; color: $text; }
    #projects_intro { height: 1; color: $plum-muted; margin: 0 0 1 0; }
    #projects_filter { height: 3; margin: 0 0 1 0; color: $text;
        background: $background; border: round $plum-divider; }
    #projects_filter:focus { border: round $accent; }
    #projects_filter > .input--placeholder { color: $plum-muted; }
    #projects_table { height: auto; min-height: 3; max-height: 5; background: $surface; }
    #projects_table > .datatable--header { background: $surface; color: $plum-muted; }
    #projects_table > .datatable--cursor { background: $plum-selection; color: $text; text-style: bold; }
    #projects_table:focus > .datatable--cursor { background: $plum-selection; color: $text; }
    #projects_rule { height: 1; border-top: solid $plum-divider; }
    #project_details_panel { height: 1; }
    #project_details { height: auto; color: $plum-muted; }
    #projects_attention { height: auto; max-height: 2; padding: 0 1; margin: 1 0 0 0;
        background: $panel; color: $warning; }
    #projects_status { height: auto; min-height: 1; max-height: 2; color: $plum-muted; }
    #projects_keys {
        height: 2; padding: 0 2; border-top: solid $plum-divider;
        background: $surface; color: $plum-muted; text-wrap: nowrap;
    }
    ProjectsScreen.-spaced #projects_eyebrow { margin-bottom: 1; }
    ProjectsScreen.-spaced #projects_intro { margin: 1 0 1 0; }
    ProjectsScreen.-spaced #projects_table { max-height: 10; }
    ProjectsScreen.-spaced #projects_rule { display: none; }
    ProjectsScreen.-spaced #projects_attention { padding: 1; max-height: 4; }
    ProjectsScreen.-small #projects_eyebrow,
    ProjectsScreen.-small #projects_intro { display: none; }
    ProjectsScreen.-small #projects_heading { height: 1; }
    ProjectsScreen.-small #projects_filter { margin-bottom: 0; }
    ProjectsScreen.-small #projects_table { max-height: 5; }
    ProjectsScreen.-small #projects_attention { margin-top: 0; }
    ProjectsScreen.-small #projects_keys { padding: 0 1; }
    """
    BINDINGS = [
        ("slash", "filter", "Filter"),
        ("u", "refresh", "Refresh/retry"),
        ("d", "project_details", "Project details"),
        Binding("a", "attention", "Attention", show=False),
    ]

    def __init__(
        self, on_open: Callable[[RuntimeContext], None], on_attention: Callable[[], None]
    ) -> None:
        super().__init__()
        self.on_open = on_open
        self.on_attention = on_attention
        self.attention = Section((), "")
        self._attention_pending = False
        self.listing = ProjectListing(())
        self.loading = False
        self._generation = 0
        self._selection: str | None = None
        self._visible: tuple[ProjectOverview, ...] = ()
        self._fallback: str | None = None
        self._marked: str | None = None
        self._detail_text = ""
        self._preferred_config: Path | None = None
        self._refresh_on_resume = False
        self._opening = False
        self._spaced_rows = False

    def compose(self) -> ComposeResult:
        with Horizontal(id="projects_bar"):
            yield Static(
                f"[{COLOR_FOCUS}]■[/] [b]FlowForge[/b] / Projects", id="projects_breadcrumb"
            )
        with Center(id="project_center"), Vertical(id="project_switcher"):
            yield Static("PROJECT SWITCHER", id="projects_eyebrow")
            yield Static(Text(_PROJECTS_HERO), id="projects_heading")
            yield Static("Find a project and open its task queue.", id="projects_intro")
            yield ProjectFilter(placeholder="/  Type to filter projects…", id="projects_filter")
            yield DataTable(
                id="projects_table", cursor_type="row", cursor_foreground_priority="renderable"
            )
            yield Static("", id="projects_rule")
            with VerticalScroll(id="project_details_panel"):
                yield Static("Loading projects…", id="project_details")
            yield Static("Loading projects…", id="projects_status")
            yield Static("", id="projects_attention")
        yield Static("", id="projects_keys")

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        table.add_column("PROJECT", key="project", width=_PROJECT_COLUMN_WIDTH)
        table.add_column("TASKS", width=_TASK_COUNT_WIDTH)
        table.add_column("QUEUE", width=_QUEUE_COLUMN_WIDTH)
        table.focus()
        self.query_one("#projects_attention", Static).display = False
        self.action_refresh()

    def _render_keys(self) -> None:
        small = self.has_class("-small")
        actions = [("↑↓", "Select"), ("/", "Filter"), ("Enter", "Open"), ("d", "Info")]
        if not small and (self.attention.items or self.attention.incomplete):
            actions.append(("a", "Attention"))
        actions.extend((("?", "Help"), ("q", "Quit")))
        keys = Text("  " if not small else " ").join(
            Text().append(key, style=f"bold {COLOR_FOCUS}").append(" " + label)
            for key, label in actions
        )
        self.query_one("#projects_keys", Static).update(keys)

    def on_resize(self, event: events.Resize) -> None:
        small = event.size.height < 24 or event.size.width < 58
        spaced = event.size.height >= 28 and not small
        self.set_class(small, "-small")
        self.set_class(spaced, "-spaced")
        self.query_one("#projects_heading", Static).update(
            Text("Projects", style="bold") if small else Text(_PROJECTS_HERO)
        )
        self._render_keys()
        if spaced != self._spaced_rows:
            self._spaced_rows = spaced
            self._render_listing()

    def set_loading(self, loading: bool) -> None:
        # We render local status ourselves. Textual's Screen loading overlay steals
        # key events (including Esc needed to cancel an in-flight project open).
        pass

    def action_filter(self) -> None:
        self.cancel_open()
        self.query_one(ProjectFilter).focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "projects_filter":
            self.cancel_open()
            self._render_listing(keep_scroll=False)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "projects_filter":
            self.query_one(DataTable).focus()

    def action_project_details(self) -> None:
        if self._detail_text and not self.loading:
            self.app.push_screen(SectionDetails("Projects", self._detail_text))

    def action_refresh(self) -> None:
        self._opening = False
        self._generation += 1
        self.loading = True
        self.query_one("#projects_status", Static).update("Loading projects…")
        generation = self._generation
        self.run_worker(lambda: self._read_listing(generation), thread=True)

        self.refresh_attention()

    def refresh_attention(self) -> None:
        if not self._attention_pending:
            self._attention_pending = True
            self.run_worker(self._read_attention, thread=True)

    def action_attention(self) -> None:
        if (self.attention.items or self.attention.incomplete) and self.is_active:
            self.on_attention()

    def cancel_open(self) -> None:
        if self.loading and self._opening:
            self.action_refresh()

    def _read_attention(self) -> None:
        try:
            summary = load_attention()
        except Exception:
            summary = Section((), "Could not check attention.", incomplete=True)
        self.app.call_from_thread(self._apply_attention, summary)

    def _apply_attention(self, summary: Section) -> None:
        self._attention_pending = False
        self.attention = summary
        widgets = self.query("#projects_attention").results(Static)
        widget = next(iter(widgets), None)
        if widget is None:
            return
        widget.display = bool(summary.items) or summary.incomplete
        self._render_keys()
        decisions = sum(item.status == "Decision pending" for item in summary.items)
        active = sum(item.status == "active" for item in summary.items)
        failed = len(summary.items) - decisions - active
        if summary.incomplete and not summary.items:
            widget.update("a Attention: could not check · u retry")
            return
        title = "Attention (partial)" if summary.incomplete else "ATTENTION"
        parts = [
            Text(text, style=style)
            for count, text, style in (
                (
                    decisions,
                    f"{decisions} decision{'s' if decisions != 1 else ''} pending",
                    COLOR_WARNING,
                ),
                (active, f"{active} active records", COLOR_INFO),
                (failed, f"{failed} failed attempt{'s' if failed != 1 else ''}", COLOR_ERROR),
            )
            if count
        ]
        widget.update(
            Text("a ", style=f"bold {COLOR_FOCUS}")
            .append(f"{title}  ", style="bold")
            .append_text(Text("  ·  ").join(parts))
        )

    def _read_listing(self, generation: int) -> None:
        listing = load_project_overview()
        self.app.call_from_thread(self._apply_listing, generation, listing)

    def _apply_listing(self, generation: int, listing: ProjectListing) -> None:
        if generation != self._generation:
            return
        table = next(iter(self.query(DataTable)), None)
        if table is None:
            return
        self.loading = False
        self.listing = listing
        selected = self._selection
        disappeared = bool(selected and all(row.project_id != selected for row in listing.projects))
        if disappeared:
            self._selection = None
        self._select_preferred()
        self._render_listing(disappeared=disappeared)

    @staticmethod
    def _queue_label(row: ProjectOverview) -> Text:
        if row.task_count is not None:
            return Text("+ Readable", style=COLOR_SUCCESS)
        if row.context is None:
            return Text("x Bad config", style=COLOR_ERROR)
        if (row.error or "").startswith("Queue not synchronized"):
            return Text("! Not synced", style=COLOR_WARNING)
        return Text("x Unavailable", style=COLOR_ERROR)

    def _project_cell(self, value: Text, width: int) -> Text:
        if self._spaced_rows:
            divider = self.app.current_theme.variables["plum-divider"]
            value.append("\n").append("─" * width, style=divider)
        return value

    def _project_label(self, project: str, selected: bool) -> Text:
        label = Text(("› " if selected else "  ") + project, no_wrap=True, overflow="ellipsis")
        if selected:
            label.stylize(COLOR_FOCUS, 0, 1)
        return self._project_cell(label, _PROJECT_COLUMN_WIDTH)

    def _render_listing(self, *, disappeared: bool = False, keep_scroll: bool = True) -> None:
        table = self.query_one(DataTable)
        query = self.query_one(ProjectFilter).value.strip().casefold()
        scroll = table.scroll_y
        visible = tuple(row for row in self.listing.projects if query in row.project_id.casefold())
        selected = self._selection
        match = next((i for i, row in enumerate(visible) if row.project_id == selected), None)
        index = 0 if match is None else match
        self._visible = visible
        self._fallback = visible[index].project_id if visible and match is None else None
        if selected is None and visible:
            self._selection = visible[index].project_id
        table.clear()
        self._marked = visible[index].project_id if visible else None
        for i, row in enumerate(visible):
            table.add_row(
                self._project_label(row.project_id, i == index),
                self._project_cell(
                    Text(str(row.task_count) if row.task_count is not None else "unknown"),
                    _TASK_COUNT_WIDTH,
                ),
                self._project_cell(self._queue_label(row), _QUEUE_COLUMN_WIDTH),
                key=row.project_id,
                height=2 if self._spaced_rows else 1,
            )
        table.move_cursor(row=index)
        if keep_scroll and match is not None:
            table.scroll_to(y=scroll, animate=False)
        self._show_details(index)
        status = self.listing.error or (
            "No registered projects. Use flowforge project add; u retries."
            if not self.listing.projects
            else "No projects match this filter. Press / to change it."
            if not visible
            else ""
        )
        if disappeared:
            status = "Selected project disappeared. " + status
        if not self.loading:
            self.query_one("#projects_status", Static).update(Text(status))

    def select_project(self, config_file: Path | None) -> None:
        """Seed Back from a direct project launch without guessing a registered ID."""
        self._preferred_config = config_file.resolve() if config_file else None
        if self.is_mounted and not self.loading and self._select_preferred():
            self._render_listing()

    def _select_preferred(self) -> bool:
        if self._preferred_config is None:
            return False
        for row in self.listing.projects:
            if row.config_file.resolve() == self._preferred_config:
                self._selection = row.project_id
                self._preferred_config = None
                return True
        return False

    def _show_details(self, index: int) -> None:
        self._detail_text = ""
        if not self.listing.projects:
            text = self.listing.error or "No registered projects. Use flowforge project add --help."
        elif not self._visible:
            text = ""
        elif 0 <= index < len(self._visible):
            row = self._visible[index]
            context = row.context
            self._detail_text = f"Project: {row.project_id}\nConfig: {row.config_file}\n"
            if context:
                self._detail_text += (
                    f"Workspace: {context.workspace}\nQueue: {context.tasks_file}\n"
                    f"Runs: {context.runs_dir}\n"
                )
            text = row.error or "Queue readable. Runtime/integration health has not been checked."
            self._detail_text += text
            text = f"d Details · {row.error}" if row.error else ""
        else:
            text = ""
        self.query_one("#project_details", Static).update(Text(text))
        self.query_one("#project_details_panel", VerticalScroll).display = bool(text)

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        index = event.cursor_row
        if 0 <= index < len(self._visible):
            table = self.query_one(DataTable)
            project = self._visible[index].project_id
            # Rebuilds can queue a highlight for a now-obsolete row.
            if project != event.row_key.value or index != table.cursor_row:
                return
            if project != self._fallback:
                self._selection = project
                self._fallback = None
            if self._marked != project:
                if self._marked is not None:
                    table.update_cell(
                        self._marked, "project", self._project_label(self._marked, False)
                    )
                table.update_cell(project, "project", self._project_label(project, True))
                self._marked = project
            self._show_details(index)

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if self.loading or not self.is_active or not 0 <= event.cursor_row < len(self._visible):
            return
        row = self._visible[event.cursor_row]
        if row.project_id != event.row_key.value:
            return
        self._selection = row.project_id
        self._opening = True
        self._generation += 1
        self.loading = True
        self.query_one("#projects_status", Static).update("Checking selected project…")
        generation = self._generation
        self.run_worker(
            lambda: self._resolve_selected(generation, str(row.config_file)), thread=True
        )

    def _resolve_selected(self, generation: int, path: str) -> None:
        try:
            context = resolve_context(project_config=path)
            _, error = inspect_project(context)
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            context, error = None, str(exc)
        self.app.call_from_thread(self._open_checked, generation, context, error)

    def _open_checked(
        self, generation: int, context: RuntimeContext | None, error: str | None
    ) -> None:
        if generation != self._generation or not self.is_active:
            return
        self.loading = False
        self._opening = False
        if error or context is None:
            self.query_one("#projects_status", Static).update(
                escape(error or "Project unavailable")
            )
            return
        self.on_open(context)

    def on_screen_suspend(self) -> None:
        # A late open/read response must not reopen a screen after the user goes back.
        self._refresh_on_resume = self.loading
        self._generation += 1
        self.loading = False

    def on_screen_resume(self) -> None:
        if self._refresh_on_resume:
            self._refresh_on_resume = False
            self.action_refresh()
        self.app.sub_title = "Projects"
        self.query_one(DataTable).focus()
