"""Menu and project screens. Execution remains owned by the project task screen."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from rich.markup import escape
from rich.text import Text
from textual.app import ComposeResult
from textual.containers import VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import DataTable, Footer, Header, OptionList, Static
from textual.widgets.option_list import Option

from flowforge_config import RuntimeContext, resolve_context
from flowforge_navigation import ProjectListing, inspect_project, load_project_overview

MENU_SECTIONS = ("Projects", "Tasks", "Agents", "Runs", "Approvals", "Integrations")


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
                "Tasks: f filter · u refresh · e edit · g workflow · r run · s stop\n"
                "Profiles: w project default · p task override · Enter save · Esc cancel\n\n"
                "Opening a screen never starts work.\n"
                "Q exits. An active UI-owned run is stopped first; exit waits for finalization.\n"
                "Project switching is blocked while that run is active.\n"
                "Background detach and other menu sections are not available yet."
            )
        yield Footer()

    def action_close(self) -> None:
        self.dismiss(None)


class MainMenuScreen(Screen):
    DEFAULT_CSS = """
    MainMenuScreen { background: #0a0f16; color: #d8e5f5; }
    #menu_heading { height: 2; margin: 1 2 0 2; }
    #menu { height: 1fr; max-height: 10; margin: 0 2; border: round #244463; }
    #menu_status { height: auto; min-height: 2; margin: 1 2; }
    """

    def __init__(self, on_projects: Callable[[], None]) -> None:
        super().__init__()
        self.on_projects = on_projects

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("[b]FlowForge[/b] / Main menu", id="menu_heading")
        yield OptionList(
            *(
                Option(name if name == "Projects" else f"{name} — unavailable", id=name.lower())
                for name in MENU_SECTIONS
            ),
            id="menu",
        )
        yield Static(
            "Open Projects to choose a registered project. No active project.", id="menu_status"
        )
        yield Footer()

    def on_mount(self) -> None:
        self.query_one(OptionList).focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option.id == "projects":
            self.on_projects()
        else:
            self.query_one("#menu_status", Static).update(
                "Section unavailable; planned in FP-10. Open a project to use its task screen."
            )


class ProjectsScreen(Screen):
    DEFAULT_CSS = """
    ProjectsScreen { background: #0a0f16; color: #d8e5f5; }
    #projects_heading { height: 2; margin: 0 1; }
    #projects_table { height: 1fr; min-height: 3; margin: 0 1; }
    #project_details_panel { height: 6; margin: 0 1; border: round #244463; }
    #project_details { height: auto; }
    #projects_status { height: auto; max-height: 3; min-height: 1; margin: 0 1; }
    """
    BINDINGS = [("u", "refresh", "Refresh/retry")]

    def __init__(self, on_open: Callable[[RuntimeContext], None]) -> None:
        super().__init__()
        self.on_open = on_open
        self.listing = ProjectListing(())
        self.loading = False
        self._generation = 0
        self._selection: str | None = None
        self._preferred_config: Path | None = None
        self._refresh_on_resume = False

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
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        table.add_columns("Project", "Tasks", "Read access")
        table.focus()
        self.action_refresh()

    def action_refresh(self) -> None:
        self._generation += 1
        self.loading = True
        self.query_one("#projects_status", Static).update("Loading projects…")
        generation = self._generation
        self.run_worker(lambda: self._read_listing(generation), thread=True)

    def _read_listing(self, generation: int) -> None:
        listing = load_project_overview()
        self.app.call_from_thread(self._apply_listing, generation, listing)

    def _apply_listing(self, generation: int, listing: ProjectListing) -> None:
        if generation != self._generation:
            return
        self.loading = False
        self.listing = listing
        table = self.query_one(DataTable)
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
