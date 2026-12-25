"""Menu and project screens. Execution remains owned by the project task screen."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from rich.markup import escape
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Center, Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.timer import Timer
from textual.widgets import Button, DataTable, Footer, Header, Input, Static

import flowforge_dispatch as dispatch
from flowforge_config import RuntimeContext, resolve_context
from flowforge_navigation import (
    ProjectListing,
    ProjectOverview,
    inspect_project,
    load_project_overview,
)
from flowforge_sections import AcceptOffer, Item, Section, load_attention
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
                "Projects: p checks coordinator pause · y confirms pause/resume.\n"
                "Projects: a opens recorded attention items when shown.\n"
                "Task views: h recorded runs · l live feed, then a saved log · i settings.\n"
                "Task runs: l saved log · a check acceptance for the selected run.\n"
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
            yield Static(heading.append(" · Esc back"))
            yield Static(Text(self.details), id="section_detail_body")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one(VerticalScroll).focus()

    def set_details(self, details: str) -> None:
        self.details = details
        for body in self.query("#section_detail_body").results(Static):
            body.update(Text(details))

    def action_close(self) -> None:
        self.dismiss(None)


class ProjectPausePanel(SectionDetails):
    """Offer one explicit change for the registration shown when the panel opened."""

    BINDINGS = [Binding("y,Y", "confirm", "Confirm", show=False)]

    def __init__(self, owner: ProjectsScreen, row: ProjectOverview) -> None:
        super().__init__(f"Coordinator · {row.project_id}", "Checking project pause…")
        self.owner = owner
        self.row = row
        self.snapshot: dispatch.PauseSnapshot | None = None

    def on_mount(self) -> None:
        super().on_mount()
        self.owner.pause_pending = True
        self.owner.run_worker(self.read_status())

    async def read_status(self) -> None:
        try:
            snapshot = await asyncio.to_thread(dispatch.pause_snapshot, self.row.project_id)
            if snapshot.context != self.row.context:
                raise ValueError("Project registration changed")
        except Exception:
            self.set_details(
                "Coordinator pause unavailable. Check pool registration and coordinator state. "
                "Esc to return, then u to refresh Projects."
            )
            return
        finally:
            self.owner.pause_pending = False
        self.snapshot = snapshot
        paused = snapshot.paused
        status = "Paused" if paused else "Not paused"
        action = "resume" if paused else "pause"
        self.set_details(
            f"{status} · y to {action} coordinator admissions for this project.\n\n"
            "Only new coordinator admissions are affected. Active runs and direct runs "
            "are unchanged. Resume starts no work."
        )

    def action_confirm(self) -> None:
        if not self.is_active or self.snapshot is None:
            return
        snapshot, self.snapshot = self.snapshot, None
        self.owner.pause_pending = True
        self.set_details("Saving coordinator pause… Esc leaves without cancelling the change.")
        self.owner.run_worker(self._save(snapshot))

    async def _save(self, snapshot: dispatch.PauseSnapshot) -> None:
        try:
            paused = await asyncio.to_thread(dispatch.confirm_pause, snapshot)
            self.set_details(
                "Coordinator paused. Existing runs continue."
                if paused
                else "Coordinator not paused. No work started."
            )
        except Exception:
            self.set_details("Change unconfirmed. Esc and reopen to check coordinator status.")
        finally:
            self.owner.pause_pending = False


class AcceptPanel(SectionDetails):
    BINDINGS = [
        Binding("y,Y", "confirm", "Confirm", show=False),
        Binding("enter", "close", "Cancel", priority=True),
    ]

    offer: AcceptOffer | None = None
    sending = False
    may_dismiss = False

    def action_close(self) -> None:
        if not self.sending or self.may_dismiss:
            super().action_close()

    def action_confirm(self) -> None:
        if not self.is_active or self.sending or self.offer is None:
            return
        offer, self.offer = self.offer, None
        self.sending = True
        self.set_details("Recording the confirmed decision…")
        self.set_timer(SECTION_READ_TIMEOUT, self._slow_submit)
        self.run_worker(self._submit(offer))

    def _slow_submit(self) -> None:
        if self.sending:
            self.may_dismiss = True
            self.set_details(
                "Decision still pending. Esc leaves without cancelling it. "
                "Check status before any retry."
            )

    async def _submit(self, offer: AcceptOffer) -> None:
        try:
            await asyncio.to_thread(offer.submit)
            self.set_details("Accepted this exact result. Esc to go back.")
        except Exception:
            self.set_details("Acceptance not confirmed. Reopen to check current status.")
        finally:
            self.sending = False


class DetailReader:
    """One bounded background read per owner, including after Escape or timeout."""

    def __init__(self) -> None:
        self.pending = False

    def open(
        self,
        owner: Screen,
        title: str,
        read: Callable[[], str | AcceptOffer],
        *,
        confirm: bool = False,
    ) -> bool:
        if self.pending:
            return False
        self.pending = True
        panel = (AcceptPanel if confirm else SectionDetails)(title, "Loading selected attempt…")
        owner.app.push_screen(panel)
        owner.run_worker(self._read_result(panel, read))
        return True

    async def _read_result(
        self, panel: SectionDetails, read: Callable[[], str | AcceptOffer]
    ) -> None:
        # Keep one read per retained History screen even after timeout/dismissal.
        work = asyncio.create_task(asyncio.to_thread(read))
        try:
            done, _ = await asyncio.wait({work}, timeout=SECTION_READ_TIMEOUT)
            if not done:
                panel.set_details("Read timed out. Esc and reopen after the local read finishes.")
            result = await work
            if done and isinstance(result, AcceptOffer) and isinstance(panel, AcceptPanel):
                panel.offer = result
                panel.set_details(result.summary)
            elif done and isinstance(result, str):
                panel.set_details(result)
        except Exception:
            panel.set_details("Result unavailable. Esc and reopen to retry.")
        finally:
            self.pending = False


class SectionScreen(Screen):
    """A retained snapshot and cursor per menu section, never an execution owner."""

    DEFAULT_CSS = """
    SectionScreen { background: $background; color: $text; }
    #section_heading { height: 2; margin: 0 1; }
    #section_table { height: 1fr; min-height: 3; margin: 0 1; }
    #section_preview { height: 5; margin: 0 1; padding: 0 1; border: round $plum-divider; }
    #section_status { height: auto; max-height: 3; margin: 0 1; }
    """
    BINDINGS = [
        ("u", "refresh", "Refresh/retry"),
        Binding("l", "saved_log", "Saved log", show=False),
        Binding("a", "check_acceptance", "Check acceptance", show=False),
    ]

    def __init__(
        self,
        section: str,
        load: Callable[[], Section],
        location: str = "",
        load_detail: Callable[[Item], str] | None = None,
        load_archive: Callable[[Item], str] | None = None,
        check_acceptance: Callable[[Item], AcceptOffer | str] | None = None,
    ) -> None:
        super().__init__()
        self.section = section
        self.load = load
        self.load_detail = load_detail
        self.load_archive = load_archive
        self.check_acceptance = check_acceptance
        self.mode_label = "Confirm to accept" if check_acceptance else "Read-only"
        self.location = location
        self.snapshot = Section((), "")
        self.loading = False
        self._generation = 0
        self._read_timeout: Timer | None = None
        self._read_pending = False
        self._reader = DetailReader()

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(
            Text(f"FlowForge / {self.location}{self.section} · {self.mode_label}"),
            id="section_heading",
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
            Text(f"FlowForge / {self.location}{self.section} · {self.mode_label}{hint}")
        )

    def on_screen_resume(self) -> None:
        self.app.sub_title = self.section
        self.query_one(DataTable).focus()

    @property
    def read_pending(self) -> bool:
        return self._read_pending or self._reader.pending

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
        if self.load_archive and snapshot.items:
            status += " · l saved log"
        if self.check_acceptance and snapshot.items:
            status += " · a check acceptance"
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
            detail = self.load_detail
            if detail is None:
                self.app.push_screen(SectionDetails(self.section, item.details))
                return
            self._open_selected("Run result", item, detail)

    def action_check_acceptance(self) -> None:
        item, check = self._current(), self.check_acceptance
        if check and item and self.is_active and not self.loading:
            if not self._reader.open(self, "Acceptance", lambda: check(item), confirm=True):
                self.query_one("#section_status", Static).update("Previous read still pending.")

    def action_saved_log(self) -> None:
        item = self._current()
        if self.load_archive and item and self.is_active and not self.loading:
            self._open_selected("Saved log", item, self.load_archive)

    def _open_selected(self, title: str, item: Item, load: Callable[[Item], str]) -> None:
        if not self._reader.open(self, title, lambda: load(item)):
            self.query_one("#section_status", Static).update(
                "Previous result read is pending. Reopen after it finishes."
            )


class ProjectFilter(Input):
    """Printable keys are input; Escape returns to the list without clearing it."""

    BINDINGS = [
        Binding("escape,down,up", "return_to_projects", "Back to list"),
    ]

    def action_return_to_projects(self) -> None:
        self.screen.query_one("#projects_table", DataTable).focus()


# Fixed-grid terminals cannot select a larger point size for one label.
_DEFAULT_PROJECT_WIDTH = 28
_TASK_COUNT_WIDTH = 7
_QUEUE_COLUMN_WIDTH = 17


class FirstProjectSetup(ModalScreen[None]):
    """Show explicit registration commands without running them."""

    DEFAULT_CSS = """
    FirstProjectSetup { align: center middle; background: $background 80%; }
    FirstProjectSetup VerticalScroll {
        width: 90%; max-width: 76; height: auto; max-height: 90%;
        padding: 1 2; border: round $accent; background: $surface;
    }
    FirstProjectSetup Static { height: auto; }
    """
    BINDINGS = [("escape", "close", "Back")]

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Static(
                Text("Add your first project", style="bold")
                .append(
                    "\n\nFrom the FlowForge checkout, replace the example name and paths with yours.\n"
                )
                .append(
                    "\n./flowforge project add my-project \\\n"
                    "  --workspace /path/to/repo \\\n"
                    "  --tasks-dir /path/to/inbox\n"
                    "./flowforge sync --project my-project\n",
                    style="bold",
                )
                .append(
                    "\nFor an existing JSONL queue, use --tasks-file instead and skip sync."
                    "\nReturn here with Esc, then press u to refresh. Nothing has been created."
                )
            )
        yield Footer()

    def on_mount(self) -> None:
        self.query_one(VerticalScroll).focus()

    def action_close(self) -> None:
        self.dismiss(None)


class ProjectsScreen(Screen):
    DEFAULT_CSS = """
    ProjectsScreen { background: $surface; color: $text; }
    #projects_bar {
        background: $panel; color: $text; height: 2; padding: 0 2;
        border-bottom: solid $plum-divider;
    }
    #projects_breadcrumb { width: 1fr; }
    #projects_theme_label { width: auto; color: $plum-muted; display: none; }
    #project_center { height: 1fr; min-height: 0; padding: 0 1; align: center middle; }
    #project_switcher { width: 100%; max-width: 58; height: auto; max-height: 100%; }
    #projects_brand {
        height: 3; margin-bottom: 1; color: $text; content-align: center middle;
    }
    .projects-home-card {
        display: none; width: 100%; max-width: 56; height: auto; align: center middle;
        padding: 1 2; border: round $plum-divider; background: $background;
    }
    ProjectsScreen.-spaced .projects-home-card { padding: 2 3; }
    .projects-home-card Static { height: auto; content-align: center middle; text-align: center; }
    .projects-home-caption { color: $plum-muted; margin: 0 0 1 0; }
    .projects-home-connector {
        display: none; height: 1; color: $plum-divider; text-align: center; content-align: center middle;
    }
    ProjectsScreen.-welcome .projects-home-connector,
    ProjectsScreen.-single .projects-home-connector { display: block; }
    ProjectsScreen.-welcome #projects_brand,
    ProjectsScreen.-single #projects_brand { margin-bottom: 0; }
    .projects-home-name { margin: 0 0 1 0; color: $text; text-style: bold; }
    .projects-home-action { height: 3; }
    .projects-home-card Button {
        width: auto; min-width: 0; height: 3; padding: 0 1;
        background: $surface; color: $text; border: round $plum-divider;
    }
    .projects-home-card Button:focus {
        background: $plum-selection; border: round $accent; text-style: bold;
    }
    ProjectsScreen.-small .projects-home-card { padding: 0 1; }
    ProjectsScreen.-small .projects-home-name { margin: 0; }
    ProjectsScreen.-small .projects-home-caption { margin: 0; }
    #projects_filter { height: 3; margin: 0 0 1 0; color: $text;
        background: $background; border: round $plum-divider; }
    #projects_filter:focus { border: round $accent; }
    #projects_filter > .input--placeholder { color: $plum-muted; }
    #projects_table {
        height: auto; min-height: 3; max-height: 5; background: $surface;
        overflow-x: hidden; scrollbar-size-vertical: 1;
    }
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
    ProjectsScreen.-desktop #project_switcher { width: 70%; min-width: 58; max-width: 108; }
    ProjectsScreen.-spaced #project_center { align: center top; padding: 4 1 0 1; }
    ProjectsScreen.-tall #project_center { padding: 5 1 0 1; }
    ProjectsScreen.-spaced #projects_table { max-height: 10; }
    ProjectsScreen.-spaced #projects_rule { display: none; }
    ProjectsScreen.-spaced #projects_attention { padding: 1; max-height: 4; }
    ProjectsScreen.-dense #project_center { padding: 3 1 0 1; }
    ProjectsScreen.-dense #projects_table { max-height: 7; }
    ProjectsScreen.-small #projects_brand { height: 1; margin-bottom: 0; }
    ProjectsScreen.-small #projects_filter { margin-bottom: 0; }
    ProjectsScreen.-small #projects_table { max-height: 5; }
    ProjectsScreen.-small #projects_attention { margin-top: 0; }
    ProjectsScreen.-compact-keys #projects_keys { padding: 0 1; }
    """
    BINDINGS = [
        ("slash", "filter", "Filter"),
        ("u", "refresh", "Refresh/retry"),
        ("d", "project_details", "Project details"),
        ("p", "project_pause", "Coordinator pause"),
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
        self.pause_pending = False
        self.listing = ProjectListing(())
        self._listing_loaded = False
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
        self._project_width = _DEFAULT_PROJECT_WIDTH
        self._applied_project_width = 0
        self._home_mode = "table"

    def compose(self) -> ComposeResult:
        with Horizontal(id="projects_bar"):
            yield Static(
                f"[{COLOR_FOCUS}]■[/] [b]FlowForge[/b] / Projects", id="projects_breadcrumb"
            )
            yield Static("MIDNIGHT PLUM / 01", id="projects_theme_label")
        with Center(id="project_center"), Vertical(id="project_switcher"):
            yield Static(self._brand_mark(compact=False), id="projects_brand")
            yield Static("│", classes="projects-home-connector")
            with Center():
                with Vertical(id="projects-welcome", classes="projects-home-card"):
                    yield Static("Welcome to FlowForge", classes="projects-home-name")
                    yield Static(
                        "Connect an existing workspace and its task queue to get started.",
                        classes="projects-home-caption",
                    )
                    with Center(classes="projects-home-action"):
                        yield Button(
                            "Add first project · setup instructions", id="projects-add-first"
                        )
                with Vertical(id="projects-single", classes="projects-home-card"):
                    yield Static("", id="projects-single-name", classes="projects-home-name")
                    yield Static("", id="projects-single-summary", classes="projects-home-caption")
                    with Center(classes="projects-home-action"):
                        yield Button("Open project", id="projects-open-single")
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

    def _brand_mark(self, *, compact: bool) -> Text:
        # The README's circuit-board F, simplified to standard terminal cells.
        theme = self.app.current_theme
        line = theme.accent or theme.primary
        node = theme.variables["plum-info"]
        wordmark = Text("  Flow", style="bold").append("Forge", style=f"bold {node}")
        mark = Text(no_wrap=True, end="")
        if compact:
            return mark.append("╭──", style=line).append("●", style=node).append_text(wordmark)
        width = len("├──●") + len(wordmark)
        return (
            mark.append("╭────", style=line)
            .append("●", style=node)
            .append(" " * (width - len("╭────●")) + "\n")
            .append("├──", style=line)
            .append("●", style=node)
            .append_text(wordmark)
            .append("\n")
            .append("●", style=node)
            .append(" " * (width - 1))
        )

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        if not table.columns:
            self._add_columns(table)
        table.focus()
        self.query_one("#projects_attention", Static).display = False
        self.action_refresh()

    def _add_columns(self, table: DataTable) -> None:
        table.add_column("PROJECT", key="project", width=self._project_width)
        table.add_column("TASKS", width=_TASK_COUNT_WIDTH)
        table.add_column("QUEUE", width=_QUEUE_COLUMN_WIDTH)
        self._applied_project_width = self._project_width

    def _render_keys(self) -> None:
        # A late Attention callback may see its badge before the footer unmounts,
        # or after the footer has already gone away during screen teardown.
        footer = next(iter(self.query("#projects_keys").results(Static)), None)
        if footer is None:
            return
        compact = self.has_class("-compact-keys")
        if self._home_mode == "welcome":
            actions = [("Enter", "Setup"), ("u", "Refresh")]
        elif self._home_mode == "single":
            actions = [("Enter", "Open"), ("d", "Info"), ("u", "Refresh")]
        else:
            actions = [("↑↓", "Select"), ("/", "Filter"), ("Enter", "Open"), ("d", "Info")]
        if self._home_mode != "welcome":
            actions.append(("p", "Pause"))
        if not compact and (self.attention.items or self.attention.incomplete):
            actions.append(("a", "Attention"))
        actions.extend((("?", "Help"), ("q", "Quit")))
        keys = Text(" " if compact or self.size.width < 81 else "  ").join(
            Text().append(key, style=f"bold {COLOR_FOCUS}").append(" " + label)
            for key, label in actions
        )
        footer.update(keys)

    def on_resize(self, event: events.Resize) -> None:
        width = event.size.width
        small = event.size.height < 24 or width < 58
        spaced = event.size.height >= 28 and not small
        desktop = width >= 84
        self.set_class(small, "-small")
        self.set_class(small or width < 74, "-compact-keys")
        self.set_class(spaced, "-spaced")
        self.set_class(desktop, "-desktop")
        self.set_class(spaced and event.size.height >= 35, "-tall")
        self.set_class(spaced and event.size.height < 35, "-dense")
        self.query_one("#projects_brand", Static).update(self._brand_mark(compact=small))
        self.query_one("#projects_theme_label", Static).display = (
            width >= 95 and self.app.current_theme.name == "midnight-plum"
        )
        self._render_keys()
        body_width = min(max((width - 2) * 70 // 100, 58), 108) if desktop else min(width - 2, 58)
        # Three pairs of cell paddings plus a slim scrollbar on wider tables.
        columns = max(body_width - _TASK_COUNT_WIDTH - _QUEUE_COLUMN_WIDTH - 7, 8)
        if spaced != self._spaced_rows or columns != self._project_width:
            self._spaced_rows = spaced
            self._project_width = columns
            self._render_listing()

    def set_loading(self, loading: bool) -> None:
        # We render local status ourselves. Textual's Screen loading overlay steals
        # key events (including Esc needed to cancel an in-flight project open).
        pass

    def _listing_mode(self) -> str:
        if not self._listing_loaded or self.listing.error:
            return "table"
        projects = self.listing.projects
        if not projects and not self.loading:
            return "welcome"
        if len(projects) == 1:
            row = projects[0]
            if row.context is not None and row.task_count is not None and row.error is None:
                return "single"
        return "table"

    def _focus_projects(self) -> None:
        if self._home_mode == "welcome":
            self.query_one("#projects-add-first", Button).focus()
        elif self._home_mode == "single":
            self.query_one("#projects-open-single", Button).focus()
        else:
            self.query_one(DataTable).focus()

    def _render_home(self, mode: str) -> None:
        changed = mode != self._home_mode
        self._home_mode = mode
        for state in ("welcome", "single"):
            self.set_class(mode == state, f"-{state}")
            self.query_one(f"#projects-{state}", Vertical).display = mode == state
        for selector in ("#projects_filter", "#projects_table"):
            self.query_one(selector).display = mode == "table"
        self.query_one("#projects_rule").display = mode == "table" and not self._spaced_rows
        if mode == "single":
            row = self.listing.projects[0]
            self.query_one("#projects-single-name", Static).update(
                Text(row.project_id, style="bold", overflow="ellipsis", no_wrap=True)
            )
            count = row.task_count
            summary = Text(f"{count} {'task' if count == 1 else 'tasks'} · Queue: ")
            self.query_one("#projects-single-summary", Static).update(
                summary.append_text(self._queue_label(row))
            )
        self._render_keys()
        if changed and self.is_active:
            self._focus_projects()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if self.loading or not self.is_active:
            return
        if event.button.id == "projects-add-first" and self._home_mode == "welcome":
            self.app.push_screen(FirstProjectSetup())
        elif event.button.id == "projects-open-single" and self._home_mode == "single":
            self._start_project_open(self.listing.projects[0])

    def action_filter(self) -> None:
        if self._home_mode != "table":
            return
        self.cancel_open()
        self.query_one(ProjectFilter).focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "projects_filter":
            self.cancel_open()
            self._render_listing(keep_scroll=False)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "projects_filter":
            self.query_one(DataTable).focus()

    def action_project_pause(self) -> None:
        index = self.query_one(DataTable).cursor_row
        if self.loading or not self.is_active or not 0 <= index < len(self._visible):
            return
        row = self._visible[index]
        if self._marked != row.project_id:
            return
        if self.pause_pending:
            self.notify("A coordinator check or change is pending. Reopen when it finishes.")
            return
        self.app.push_screen(ProjectPausePanel(self, row))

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
        self._listing_loaded = True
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
        accent = "▏› " if selected and self._spaced_rows else "› " if selected else ""
        padding = " " * ((3 if self._spaced_rows else 2) - len(accent))
        label = Text(accent + padding + project, no_wrap=True, overflow="ellipsis")
        if selected:
            label.stylize(self.app.current_theme.primary, 0, len(accent))
        return self._project_cell(label, self._project_width)

    def _render_listing(self, *, disappeared: bool = False, keep_scroll: bool = True) -> None:
        table = self.query_one(DataTable)
        mode = self._listing_mode()
        if self.loading and mode == "table" and self._home_mode == "welcome":
            mode = self._home_mode
        query = self.query_one(ProjectFilter).value.strip().casefold() if mode == "table" else ""
        scroll = table.scroll_y
        visible = tuple(row for row in self.listing.projects if query in row.project_id.casefold())
        selected = self._selection
        match = next((i for i, row in enumerate(visible) if row.project_id == selected), None)
        index = 0 if match is None else match
        self._visible = visible
        self._fallback = visible[index].project_id if visible and match is None else None
        if selected is None and visible:
            self._selection = visible[index].project_id
        columns_changed = self._applied_project_width != self._project_width
        table.clear(columns=columns_changed)
        if columns_changed:
            self._add_columns(table)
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
        self._render_home(mode)
        self._show_details(index)
        status = self.listing.error or (
            "No projects match this filter. Press / to change it."
            if mode == "table" and self.listing.projects and not visible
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
        self.query_one("#project_details_panel", VerticalScroll).display = (
            bool(text) and self._home_mode == "table"
        )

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
        if (
            self._home_mode != "table"
            or self.loading
            or not self.is_active
            or not 0 <= event.cursor_row < len(self._visible)
        ):
            return
        row = self._visible[event.cursor_row]
        if row.project_id != event.row_key.value:
            return
        self._start_project_open(row)

    def _start_project_open(self, row: ProjectOverview) -> None:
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
            reason = error or "Project unavailable"
            if self._home_mode == "single":
                # Do not keep saying "Readable" after the Enter recheck proved otherwise.
                row = self.listing.projects[0]
                self.listing = ProjectListing(
                    (replace(row, context=context, task_count=None, error=reason),)
                )
                self._render_listing()
            self.query_one("#projects_status", Static).update(escape(reason))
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
        self._focus_projects()
