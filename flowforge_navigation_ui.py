"""Menu and project screens. Execution remains owned by the project task screen."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from rich.markup import escape
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.timer import Timer
from textual.widgets import DataTable, Footer, Header, Static

from flowforge_config import RuntimeContext, resolve_context
from flowforge_navigation import ProjectListing, inspect_project, load_project_overview
from flowforge_sections import Item, Section, load_attention

SECTION_READ_TIMEOUT = 10.0


class NavigationHelp(ModalScreen[None]):
    DEFAULT_CSS = """
    NavigationHelp { align: center middle; background: $background 80%; }
    NavigationHelp VerticalScroll { width: 90%; height: auto; max-height: 90%;
        border: round $accent; padding: 1 2; background: $surface; }
    """
    BINDINGS = [("escape", "close", "Close help")]

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Static(
                "[b]FlowForge navigation[/b]\n\n"
                "↑/↓ select · Enter open · Esc back · ? help\n"
                "Projects: u refresh/retry; full paths in scrollable details.\n"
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
        border: round $accent; padding: 1; background: $surface; }
    """
    BINDINGS = [("escape", "close", "Back")]

    def __init__(self, section: str, item: Item) -> None:
        super().__init__()
        self.section = section
        self.item = item

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Static(Text(f"{self.section} / Details · Esc back\n\n{self.item.details}"))
        yield Footer()

    def on_mount(self) -> None:
        self.query_one(VerticalScroll).focus()

    def action_close(self) -> None:
        self.dismiss(None)


class SectionScreen(Screen):
    """A retained snapshot and cursor per menu section, never an execution owner."""

    DEFAULT_CSS = """
    SectionScreen { background: #0a0f16; color: #d8e5f5; }
    #section_heading { height: 2; margin: 0 1; }
    #section_table { height: 1fr; min-height: 3; margin: 0 1; }
    #section_preview { height: 5; margin: 0 1; padding: 0 1; border: round #244463; }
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
            self.app.push_screen(SectionDetails(self.section, item))


class ProjectsScreen(Screen):
    DEFAULT_CSS = """
    ProjectsScreen { background: #0a0f16; color: #d8e5f5; }
    #projects_heading { height: 2; margin: 0 1; }
    #projects_table { height: 1fr; min-height: 3; margin: 0 1; }
    #project_details_panel { height: 6; margin: 0 1; border: round #244463; }
    #project_details { height: auto; }
    #projects_attention { height: 1; margin: 0 1; }
    #projects_status { height: auto; max-height: 3; min-height: 1; margin: 0 1; }
    """
    BINDINGS = [
        ("u", "refresh", "Refresh/retry"),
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
        self._preferred_config: Path | None = None
        self._refresh_on_resume = False
        self._opening = False

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(
            "[b]FlowForge / Projects[/b]\nNo active project · Enter opens tasks",
            id="projects_heading",
        )
        yield DataTable(id="projects_table", cursor_type="row")
        with VerticalScroll(id="project_details_panel"):
            yield Static("Loading projects…", id="project_details")
        yield Static("Loading projects…", id="projects_status")
        yield Static("", id="projects_attention")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        table.add_columns("Project", "Tasks", "Read access")
        table.focus()
        self.query_one("#projects_attention", Static).display = False
        self.action_refresh()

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
        decisions = sum(item.status == "Decision pending" for item in summary.items)
        active = sum(item.status == "active" for item in summary.items)
        failed = len(summary.items) - decisions - active
        if summary.incomplete and not summary.items:
            widget.update("a Attention unavailable · u retries")
        else:
            title = "Attention (partial)" if summary.incomplete else "Attention"
            widget.update(
                f"a {title}: {decisions} decisions · {active} active records · {failed} failed"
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
        scroll = table.scroll_y
        selected = self._selection
        if self._preferred_config is not None:
            selected = next(
                (
                    row.project_id
                    for row in listing.projects
                    if row.config_file.resolve() == self._preferred_config
                ),
                selected,
            )
            self._preferred_config = None
        table.clear()
        for row in listing.projects:
            table.add_row(
                Text(row.project_id),
                str(row.task_count) if row.task_count is not None else "unknown",
                Text(row.error or "Queue readable; runtime unknown"),
                key=row.project_id,
            )
        index = next((i for i, row in enumerate(listing.projects) if row.project_id == selected), 0)
        table.move_cursor(row=index)
        table.scroll_to(y=scroll, animate=False)
        self._selection = listing.projects[index].project_id if listing.projects else None
        self._show_details(index)
        status = listing.error or (
            "No registered projects. Use flowforge project add; u retries."
            if not listing.projects
            else "↑/↓ select · Enter open · u refresh · Esc back"
        )
        if selected and selected != self._selection:
            status = "Selected project disappeared; select another. " + status
        self.query_one("#projects_status", Static).update(escape(status))

    def select_project(self, config_file: Path | None) -> None:
        """Seed Back from a direct project launch without guessing a registered ID."""
        self._preferred_config = config_file.resolve() if config_file else None
        if not self.is_mounted or self.loading or self._preferred_config is None:
            return
        for index, row in enumerate(self.listing.projects):
            if row.config_file.resolve() == self._preferred_config:
                self._selection = row.project_id
                self.query_one(DataTable).move_cursor(row=index)
                self._show_details(index)
                self._preferred_config = None
                break

    def _show_details(self, index: int) -> None:
        if not self.listing.projects:
            text = self.listing.error or "No registered projects. Use flowforge project add --help."
        else:
            row = self.listing.projects[index]
            context = row.context
            text = f"Project: {row.project_id}\nConfig: {row.config_file}\n"
            if context:
                text += (
                    f"Workspace: {context.workspace}\nQueue: {context.tasks_file}\n"
                    f"Runs: {context.runs_dir}\n"
                )
            text += row.error or "Queue readable. Runtime/integration health has not been checked."
        self.query_one("#project_details", Static).update(escape(text))

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if 0 <= event.cursor_row < len(self.listing.projects):
            self._selection = self.listing.projects[event.cursor_row].project_id
            self._show_details(event.cursor_row)

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if self.loading or not 0 <= event.cursor_row < len(self.listing.projects):
            return
        row = self.listing.projects[event.cursor_row]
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
