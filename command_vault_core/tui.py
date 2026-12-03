"""Mouse-friendly, responsive full-screen UI for Command Vault (built on Textual).

Everything is clickable: sections in the sidebar, command rows (double-click
runs), action buttons, footer shortcuts. Forms are used to add/edit commands
and sections, and to fill in {{placeholders}} before running.
"""

from __future__ import annotations

import os
import re
import shlex
from pathlib import Path

from rich.markup import escape
from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    ListItem,
    ListView,
    Select,
    Static,
    Switch,
    TextArea,
)

from .commands_mgmt import (
    Section,
    create_section,
    delete_section,
    list_sections,
    remove_command,
    save_command,
    set_favorite,
    update_section,
)
from .db import load_commands, record_usage, recent_keys, usage_counts
from .models import PLACEHOLDER_RE, CommandVaultCommand
from .search import ranked_commands
from .system import append_to_shell_history, copy_command, current_git_branch, run_shell

CMD_BUFFER = Path.home() / ".command-vault" / ".command_vault_cmd_buffer"
NEW_SECTION = "__new_section__"
# Commands that only make sense in the user's own shell (a subprocess can't change its cwd/env).
SHELL_ONLY_RE = re.compile(r"^\s*(cd|pushd|popd|export|unset|source|\.|alias|unalias|nvm|conda\s+activate|workon)\b")

ALL, FAVORITES, RECENTS, HISTORY, FOLDERS = "@all", "@favorites", "@recents", "@history", "@folders"
SPECIAL_VIEWS = [
    (ALL, "🔎", "All commands"),
    (FAVORITES, "★", "Favorites"),
    (RECENTS, "⏱", "Recents"),
    (HISTORY, "⌛", "Shell history"),
    (FOLDERS, "📂", "Browse folders"),
]

# Typing one of these in the search box switches the list to a folder browser (like the classic UI).
DIR_PREFIXES = ("/", "~", "./", "../")


def is_dir_query(query: str) -> bool:
    q = query.strip()
    return q in (".", "..") or q.startswith(DIR_PREFIXES)


def pretty_path(path: Path) -> str:
    text, home = str(path), str(Path.home())
    if text == home or text.startswith(home + os.sep):
        return "~" + text[len(home):]
    return text


def list_dir(query: str) -> tuple[Path, list[Path], str | None, str]:
    """Resolve a typed path into (folder, entries, error). The last path part filters entries."""
    raw = os.path.expanduser(query.strip())
    if raw in (".", ".."):
        raw += "/"
    typed = Path(raw)
    if raw.endswith("/") or typed.is_dir():
        folder, needle = typed, ""
    else:
        folder, needle = typed.parent, typed.name
    folder = folder.resolve()
    try:
        entries = list(folder.iterdir())
    except PermissionError:
        return folder, [], "Permission denied", needle
    except OSError:
        return folder, [], "No such folder", needle
    if not needle.startswith("."):
        entries = [e for e in entries if not e.name.startswith(".")]
    if needle:
        entries = [e for e in entries if needle.lower() in e.name.lower()]

    def is_dir(e: Path) -> bool:
        try:
            return e.is_dir()
        except OSError:
            return False

    low = needle.lower()
    # folders first, then names that start with what was typed, then alphabetical
    entries.sort(key=lambda e: (not is_dir(e), bool(low) and not e.name.lower().startswith(low), e.name.lower()))
    return folder, entries[:500], None, needle


def search_path(path: Path) -> str:
    """How a folder is written back into the search box: ./relative when under the cwd."""
    try:
        rel = path.resolve().relative_to(Path.cwd())
        text = "./" if str(rel) == "." else f"./{rel}/"
    except ValueError:
        text = pretty_path(path).rstrip("/") + "/"
    return text if text != "//" else "/"


def placeholders(cmd: str) -> list[str]:
    seen: list[str] = []
    for match in PLACEHOLDER_RE.finditer(cmd):
        name = match.group(1).strip()
        if name not in seen:
            seen.append(name)
    return seen


def fill_placeholders(cmd: str, values: dict[str, str]) -> str:
    for name, value in values.items():
        cmd = re.sub(r"{{\s*" + re.escape(name) + r"\s*}}", lambda _m, v=value: v, cmd)
    return cmd


# Glyphs whose width terminals disagree on (iTerm2 draws "⚙️" as 2 cells, Textual counts 1),
# which shifts the rest of the line and tears borders. Strip the emoji variation selector.
_WIDTH_TRAPS = str.maketrans({"\ufe0f": None, "\ufe0e": None})


def tidy(text: str) -> str:
    return str(text).translate(_WIDTH_TRAPS)


def clip(text: str, width: int) -> str:
    text = " ".join(tidy(text).split())
    if width <= 1:
        return ""
    return text if len(text) <= width else text[: width - 1] + "…"


def highlight_cmd(cmd: str) -> str:
    cmd = tidy(cmd)
    return PLACEHOLDER_RE.sub(lambda m: f"[b $warning]{{{{{escape(m.group(1).strip())}}}}}[/]", escape(cmd))


# ---------------------------------------------------------------------------
# Modal dialogs
# ---------------------------------------------------------------------------


class ConfirmScreen(ModalScreen[bool]):
    BINDINGS = [Binding("escape", "dismiss(False)", "Cancel")]

    def __init__(self, title: str, body: str, confirm_label: str = "Yes", danger: bool = False) -> None:
        super().__init__()
        self.title_text, self.body, self.confirm_label, self.danger = title, body, confirm_label, danger

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog small" + (" danger" if self.danger else "")):
            yield Label(self.title_text, classes="dialog-title")
            yield Static(self.body, classes="dialog-body")
            with Horizontal(classes="dialog-buttons"):
                yield Button("Cancel", id="cancel")
                yield Button(self.confirm_label, id="ok", variant="error" if self.danger else "primary")

    def on_mount(self) -> None:
        self.query_one("#cancel" if self.danger else "#ok", Button).focus()

    @on(Button.Pressed, "#ok")
    def _ok(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#cancel")
    def _cancel(self) -> None:
        self.dismiss(False)


class VariablesScreen(ModalScreen[str | None]):
    """Ask for {{placeholder}} values with a live preview of the final command."""

    BINDINGS = [Binding("escape", "dismiss(None)", "Cancel"), Binding("ctrl+s", "submit", "Run", show=False)]

    def __init__(self, command: CommandVaultCommand, verb: str = "Run") -> None:
        super().__init__()
        self.command, self.verb = command, verb
        self.names = placeholders(command.cmd)

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(f"{self.verb}: {self.command.name}", classes="dialog-title")
            with VerticalScroll(classes="form"):
                for idx, name in enumerate(self.names):
                    yield Label(name, classes="field-label")
                    yield Input(placeholder=f"value for {name}", id=f"var-{idx}", compact=True)
                yield Label("Preview", classes="field-label")
                yield Static(id="preview", classes="code")
            with Horizontal(classes="dialog-buttons"):
                yield Button("Cancel", id="cancel")
                yield Button(f"▶ {self.verb}", id="ok", variant="success")

    def on_mount(self) -> None:
        self._update_preview()

    def values(self) -> dict[str, str]:
        return {name: self.query_one(f"#var-{idx}", Input).value for idx, name in enumerate(self.names)}

    def _update_preview(self) -> None:
        filled = {k: v for k, v in self.values().items() if v}
        self.query_one("#preview", Static).update(highlight_cmd(fill_placeholders(self.command.cmd, filled)))

    @on(Input.Changed)
    def _changed(self) -> None:
        self._update_preview()

    @on(Input.Submitted)
    def _submitted(self, event: Input.Submitted) -> None:
        idx = int(event.input.id.split("-")[1])
        if idx + 1 < len(self.names):
            self.query_one(f"#var-{idx + 1}", Input).focus()
        else:
            self.action_submit()

    def action_submit(self) -> None:
        values = self.values()
        missing = [name for name, value in values.items() if not value.strip()]
        if missing:
            self.notify(f"Please fill: {', '.join(missing)}", severity="warning")
            return
        self.dismiss(fill_placeholders(self.command.cmd, values))

    @on(Button.Pressed, "#ok")
    def _ok(self) -> None:
        self.action_submit()

    @on(Button.Pressed, "#cancel")
    def _cancel(self) -> None:
        self.dismiss(None)


class CommandFormScreen(ModalScreen[bool]):
    """Add or edit a command. Saves to YAML itself; dismisses True when saved."""

    BINDINGS = [Binding("escape", "dismiss(False)", "Cancel"), Binding("ctrl+s", "save", "Save")]

    def __init__(
        self,
        sections: list[Section],
        command: CommandVaultCommand | None = None,
        default_section: str | None = None,
        prefill_cmd: str = "",
    ) -> None:
        super().__init__()
        self.sections = sections
        self.command = command if command and command.source_file else None
        self.template = command
        self.default_section = default_section
        self.prefill_cmd = prefill_cmd

    def compose(self) -> ComposeResult:
        c = self.template
        editing = self.command is not None
        options = [(f"{s.icon} {s.name}".strip(), s.name) for s in self.sections]
        options.append(("➕ New section…", NEW_SECTION))
        names = {s.name for s in self.sections}
        if editing and c and c.group in names:
            initial = c.group
        elif self.default_section in names:
            initial = self.default_section
        elif self.sections:
            initial = self.sections[0].name
        else:
            initial = NEW_SECTION

        with Vertical(classes="dialog wide"):
            yield Label("Edit command" if editing else "Add a favourite command", classes="dialog-title")
            with VerticalScroll(classes="form"):
                yield Label("Section", classes="field-label")
                yield Select(options, value=initial, allow_blank=False, id="section", compact=True)
                with Horizontal(id="new-section-row", classes="row"):
                    yield Input(placeholder="New section name, e.g. Kubernetes", id="new-section", compact=True)
                    yield Input(placeholder="Icon", id="new-icon", max_length=4, compact=True)
                yield Label("Name *", classes="field-label")
                yield Input(value=c.name if c and editing else "", placeholder="Short title, e.g. Tail app logs", id="name", compact=True)
                yield Label("Command *", classes="field-label")
                yield Static("Use {{name}} for values you'll be asked for when it runs.", classes="hint")
                yield TextArea(c.cmd if c else self.prefill_cmd, id="cmd", soft_wrap=True, show_line_numbers=False)
                yield Label("Description", classes="field-label")
                yield Input(value=c.description if c else "", placeholder="Optional", id="description", compact=True)
                yield Label("Tags", classes="field-label")
                yield Input(value=", ".join(c.tags or []) if c else "", placeholder="comma, separated", id="tags", compact=True)
                with Horizontal(classes="row switches"):
                    yield Switch(value=bool(c and c.favorite), id="favorite")
                    yield Label("★ Favorite", classes="switch-label")
                    yield Switch(value=bool(c and c.dangerous), id="dangerous")
                    yield Label("⚠ Ask before running", classes="switch-label")
                yield Static("", id="error", classes="error")
            with Horizontal(classes="dialog-buttons"):
                yield Button("Cancel", id="cancel")
                yield Button("Save", id="save", variant="primary")

    def on_mount(self) -> None:
        self._toggle_new_section()
        (self.query_one("#new-section", Input) if not self.sections else self.query_one("#name", Input)).focus()

    @on(Select.Changed, "#section")
    def _toggle_new_section(self) -> None:
        is_new = self.query_one("#section", Select).value == NEW_SECTION
        self.query_one("#new-section-row").display = is_new

    def _error(self, message: str) -> None:
        self.query_one("#error", Static).update(message)
        self.notify(message, severity="error")

    def action_save(self) -> None:
        section_value = self.query_one("#section", Select).value
        fields = {
            "name": self.query_one("#name", Input).value,
            "cmd": self.query_one("#cmd", TextArea).text,
            "description": self.query_one("#description", Input).value,
            "tags": self.query_one("#tags", Input).value,
            "favorite": self.query_one("#favorite", Switch).value,
            "dangerous": self.query_one("#dangerous", Switch).value,
        }
        if not fields["name"].strip() or not fields["cmd"].strip():
            self._error("Name and command are required.")
            return
        try:
            if section_value == NEW_SECTION:
                section = create_section(
                    self.query_one("#new-section", Input).value,
                    self.query_one("#new-icon", Input).value,
                )
            else:
                section = next(s for s in self.sections if s.name == section_value)
            save_command(section, fields, self.command)
        except (ValueError, OSError) as exc:
            self._error(str(exc))
            return
        self.app.notify(f"Saved '{fields['name'].strip()}' in {section.name}")
        self.dismiss(True)

    @on(Button.Pressed, "#save")
    def _save(self) -> None:
        self.action_save()

    @on(Button.Pressed, "#cancel")
    def _cancel(self) -> None:
        self.dismiss(False)


class SectionFormScreen(ModalScreen[str | None]):
    """Create / rename / delete a section. Dismisses with the resulting section name ('' if deleted)."""

    BINDINGS = [Binding("escape", "dismiss(None)", "Cancel"), Binding("ctrl+s", "save", "Save")]

    def __init__(self, section: Section | None = None) -> None:
        super().__init__()
        self.section = section

    def compose(self) -> ComposeResult:
        s = self.section
        with Vertical(classes="dialog small"):
            yield Label(f"Edit section · {s.name}" if s else "New section", classes="dialog-title")
            yield Label("Name *", classes="field-label")
            yield Input(value=s.name if s else "", placeholder="e.g. Kubernetes", id="name", compact=True)
            yield Label("Icon (emoji, optional)", classes="field-label")
            yield Input(value=s.icon if s else "", placeholder="☸️", id="icon", max_length=4, compact=True)
            if s:
                yield Static(f"File: {s.path.name} · {s.count} commands", classes="hint")
            yield Static("", id="error", classes="error")
            with Horizontal(classes="dialog-buttons"):
                if s:
                    yield Button("Delete", id="delete", variant="error")
                yield Button("Cancel", id="cancel")
                yield Button("Save", id="save", variant="primary")

    def on_mount(self) -> None:
        self.query_one("#name", Input).focus()

    @on(Input.Submitted)
    def action_save(self) -> None:
        name = self.query_one("#name", Input).value
        icon = self.query_one("#icon", Input).value
        try:
            result = update_section(self.section, name, icon) if self.section else create_section(name, icon)
        except (ValueError, OSError) as exc:
            self.query_one("#error", Static).update(str(exc))
            return
        self.dismiss(result.name)

    @on(Button.Pressed, "#save")
    def _save(self) -> None:
        self.action_save()

    @on(Button.Pressed, "#cancel")
    def _cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#delete")
    def _delete(self) -> None:
        s = self.section
        assert s is not None

        def done(ok: bool | None) -> None:
            if ok:
                delete_section(s)
                self.dismiss("")

        self.app.push_screen(
            ConfirmScreen(
                "Delete section?",
                f"This deletes [b]{escape(s.name)}[/] and its {s.count} commands ({escape(s.path.name)}).",
                "Delete",
                danger=True,
            ),
            done,
        )


# ---------------------------------------------------------------------------
# Main screen widgets
# ---------------------------------------------------------------------------


class SectionItem(ListItem):
    def __init__(self, key: str, label: str, classes: str = "") -> None:
        super().__init__(Label(label), classes=classes)
        self.key = key


class SearchInput(Input):
    BINDINGS = [
        Binding("down", "app.focus_table", "Results", show=False),
        Binding("escape", "app.clear_search", "Clear", show=False),
        Binding("tab", "app.search_tab", "Complete folder", show=False),
    ]


class CommandTable(DataTable):
    BINDINGS = [
        Binding("enter", "app.run", "Run", priority=True),
        Binding("s", "app.run_in_shell", "Run in my shell"),
        Binding("c", "app.copy", "Copy"),
        Binding("f", "app.toggle_favorite", "Fav"),
        Binding("e", "app.edit", "Edit"),
        Binding("d", "app.delete", "Delete"),
        Binding("right", "app.dir_open", "Open folder", show=False),
        Binding("left", "app.dir_up", "Up a folder", show=False),
    ]

    def on_key(self, event) -> None:
        app = self.app
        if not app.dir_mode:
            return
        search = app.query_one("#search", Input)
        if event.character and event.character.isprintable() and event.key not in ("enter",):
            search.insert_text_at_cursor(event.character)
        elif event.key == "backspace":
            search.action_delete_left()
        else:
            return
        event.stop()
        event.prevent_default()

    def on_click(self, event) -> None:
        if getattr(event, "chain", 1) >= 2:  # double-click: run a command / open a folder
            if self.app.dir_mode:
                self.app.action_dir_open(or_cd=True)
            else:
                self.app.action_run()


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------


class CommandVaultApp(App):
    TITLE = "Command Vault"
    CSS = """
    #body { height: 1fr; }

    #sidebar { width: 32; background: $boost; border-right: vkey $primary 40%; }
    #sidebar.-hidden { display: none; }
    .-narrow #sidebar { display: none; dock: left; layer: overlay; width: 32; border-right: thick $primary; background: $surface; }
    .-narrow #sidebar.-open { display: block; }
    #sidebar-title { padding: 1 1 0 1; color: $text-muted; text-style: bold; }
    #sections { height: 1fr; background: transparent; }
    #sections > ListItem { padding: 0 1; }
    #sections > ListItem.divider { height: 1; color: $text-muted; }
    #sidebar-actions { height: auto; padding: 0 1 1 1; }
    #sidebar-actions Button { width: 1fr; min-width: 4; margin-right: 1; }

    #main { width: 1fr; }
    #toolbar { height: auto; padding: 1 1 0 1; }
    #toolbar Button { min-width: 5; margin-left: 1; }
    #toggle-sidebar { margin-left: 0; margin-right: 1; }
    #search { width: 1fr; }
    #view-title { padding: 0 2; height: 1; color: $text-muted; }
    #commands { height: 1fr; margin: 0 1; }

    #detail { height: auto; max-height: 45%; border: round $primary 60%; margin: 0 1; padding: 0 1; }
    #detail-scroll { height: auto; max-height: 12; }
    #detail-cmd { background: $panel; padding: 0 1; margin: 1 0 0 0; }
    #detail-meta { color: $text-muted; }
    #actions { layout: grid; grid-size: 7; grid-gutter: 0 1; grid-rows: 3; height: auto; margin-top: 1; }
    #actions Button { width: 100%; min-width: 4; }
    .-narrow #actions { grid-size: 4; }
    .-tiny #actions { grid-size: 3; }
    .-dirmode #actions { grid-size: 4; }
    .-short #actions { grid-rows: 1; }
    .-short #detail-cmd { margin: 0; }
    .-short #actions Button { height: 1; border: none; }
    .-short #detail-scroll { max-height: 5; }
    .-short #actions { margin-top: 0; }

    ModalScreen { align: center middle; background: $background 60%; }
    .dialog { width: 90; max-width: 96%; height: auto; max-height: 96%; border: thick $primary; background: $surface; padding: 1 2; }
    .dialog.small { width: 64; }
    .dialog.wide { height: 90%; max-height: 40; }
    .dialog.wide .form { height: 1fr; max-height: 100%; }
    .dialog.danger { border: thick $error; }
    .dialog-title { text-style: bold; color: $primary; margin-bottom: 1; }
    .dialog-body { margin-bottom: 1; }
    .dialog-buttons { height: auto; align-horizontal: right; margin-top: 1; }
    .dialog-buttons Button { margin-left: 1; }
    .form { height: auto; max-height: 18; }
    .form Input, .form Select { margin-top: 0; }
    .field-label { margin-top: 1; text-style: bold; }
    .hint { color: $text-muted; }
    .error { color: $error; height: auto; }
    .code { background: $panel; padding: 0 1; }
    .row { height: auto; }
    #new-section { width: 1fr; }
    #new-icon { width: 12; }
    #cmd { height: 6; }
    .switches { margin-top: 1; }
    .switch-label { padding: 1 3 0 1; }
    """

    BINDINGS = [
        Binding("ctrl+q", "quit", "Quit", priority=True),
        Binding("slash", "focus_search", "Search"),
        Binding("ctrl+n", "add", "Add command", priority=True),
        Binding("ctrl+b", "toggle_sidebar", "Sections", priority=True),
        Binding("ctrl+r", "reload", "Reload", show=False),
        Binding("ctrl+space,ctrl+@", "browse", "Folders", priority=True),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.view_key = ALL
        self.all_commands: list[CommandVaultCommand] = []
        self.sections: list[Section] = []
        self.rows: list[CommandVaultCommand] = []
        self.counts: dict[str, int] = {}
        self.queued_for_shell: str | None = None
        self.dir_mode = False
        self.dir_folder: Path | None = None
        self.dir_rows: list[Path] = []
        self.pending_cd: Path | None = None  # folder chosen with "cd here"; the shell follows on quit

    # -- layout -------------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="body"):
            with Vertical(id="sidebar"):
                yield Label("SECTIONS", id="sidebar-title")
                yield ListView(id="sections")
                with Horizontal(id="sidebar-actions"):
                    yield Button("+ Section", id="new-section", tooltip="Create a new section")
                    yield Button("✎ Edit", id="edit-section", tooltip="Rename / delete the selected section")
            with Vertical(id="main"):
                with Horizontal(id="toolbar"):
                    yield Button("≡", id="toggle-sidebar", tooltip="Show / hide sections (Ctrl+B)")
                    yield SearchInput(placeholder="Search…   > runs raw text  ·  ./ or ~/ browses folders", id="search", select_on_focus=False)
                    yield Button("+ Add", id="add", variant="primary", tooltip="Add a favourite command (Ctrl+N)")
                yield Static(id="view-title")
                yield CommandTable(id="commands", cursor_type="row", zebra_stripes=True)
                with Vertical(id="detail"):
                    with VerticalScroll(id="detail-scroll"):
                        yield Static(id="detail-title")
                        yield Static(id="detail-cmd")
                        yield Static(id="detail-meta")
                    with Horizontal(id="actions"):
                        yield Button("▶ Run", id="run", variant="success", tooltip="Run here (Enter / double-click)")
                        yield Button("⏎ Shell", id="run-shell", tooltip="Quit and run it in your shell — needed for cd/export (s)")
                        yield Button("⧉ Copy", id="copy", tooltip="Copy to clipboard (c)")
                        yield Button("★ Fav", id="fav", tooltip="Toggle favorite (f)")
                        yield Button("✎ Edit", id="edit", tooltip="Edit (e)")
                        yield Button("🗑 Delete", id="delete", variant="error", tooltip="Delete (d)")
                        yield Button("＋ Save to vault", id="save-history", variant="primary", tooltip="Save this command into a section")
                        yield Button("⏎ cd here", id="cd-stay", variant="success", tooltip="Move here and keep Vault open: commands you run next start in this folder (Enter)")
                        yield Button("⏏ cd & quit", id="cd-exit", tooltip="Close Vault and cd your terminal here")
                        yield Button("→ Open", id="dir-open", tooltip="Show what's inside (→ / double-click)")
                        yield Button("← Up", id="dir-up", tooltip="Parent folder (←)")
        yield Footer()

    def update_subtitle(self) -> None:
        branch = current_git_branch()
        self.sub_title = f"📁 {pretty_path(Path.cwd())}" + (f"  ·  🔀 {branch}" if branch else "")

    def on_mount(self) -> None:
        self.update_subtitle()
        self.reload_data()
        self.apply_responsive(self.size.width, self.size.height)
        self.query_one(CommandTable).focus()

    def on_resize(self, event) -> None:
        self.apply_responsive(event.size.width, event.size.height)

    def apply_responsive(self, width: int, height: int) -> None:
        narrow = width < 90
        if narrow != self.screen.has_class("-narrow"):
            self.query_one("#sidebar").remove_class("-open")
        self.screen.set_class(narrow, "-narrow")
        self.screen.set_class(width < 60, "-tiny")
        self.screen.set_class(height < 28, "-short")
        self.call_after_refresh(self.rebuild_table)

    # -- data ---------------------------------------------------------------

    def reload_data(self, keep_view: bool = True) -> None:
        self.all_commands = load_commands()
        self.sections = list_sections()
        for item in [*self.all_commands, *self.sections]:
            item.icon = tidy(item.icon).strip()  # display-only field; names stay untouched (they're keys)
        self.counts = usage_counts()
        if not keep_view or (self.view_key not in {v[0] for v in SPECIAL_VIEWS} and self.view_key not in {s.name for s in self.sections}):
            self.view_key = ALL
        self.rebuild_sidebar()
        self.rebuild_table()

    def rebuild_sidebar(self) -> None:
        lv = self.query_one("#sections", ListView)
        lv.clear()
        fav_count = sum(1 for c in self.all_commands if c.favorite)
        items: list[ListItem] = []
        for key, icon, label in SPECIAL_VIEWS:
            suffix = f"  {fav_count}" if key == FAVORITES else (f"  {len(self.all_commands)}" if key == ALL else "")
            items.append(SectionItem(key, f"{icon} {label}{suffix}"))
        items.append(SectionItem("", "─" * 26, classes="divider"))
        for s in self.sections:
            items.append(SectionItem(s.name, f"{s.icon or '📁'} {tidy(s.name)}  {s.count}"))
        lv.extend(items)
        keys = [getattr(i, "key", "") for i in items]
        if self.view_key in keys:
            target = keys.index(self.view_key)
            self.call_after_refresh(lambda: setattr(lv, "index", target))

    def current_section(self) -> Section | None:
        return next((s for s in self.sections if s.name == self.view_key), None)

    def view_commands(self) -> tuple[str, list[CommandVaultCommand]]:
        key = self.view_key
        if key == FAVORITES:
            return "★ Favorites", [c for c in self.all_commands if c.favorite]
        if key == RECENTS:
            by_key = {c.key: c for c in self.all_commands}
            return "⏱ Recently run", [by_key[k] for k in recent_keys(50) if k in by_key]
        if key == HISTORY:
            from .ui import load_history_commands

            return "⌛ Shell history (save any of these to the vault)", load_history_commands(limit=200)
        section = self.current_section()
        if section:
            return f"{section.icon or '📁'} {section.name}", [c for c in self.all_commands if c.source_file == section.path]
        return "🔎 All commands", self.all_commands

    def rebuild_dir_table(self, query: str) -> None:
        table = self.query_one(CommandTable)
        prev = self.selected_path()
        folder, entries, error, needle = list_dir(query)
        self.dir_folder = folder
        has_parent = folder.parent != folder and not needle  # typing a filter hides everything unrelated
        rows: list[Path] = []
        if has_parent:
            rows.append(folder.parent)
        rows.extend(entries)
        self.dir_rows = rows
        self.rows = []
        width = max(20, (table.size.width or self.size.width - 4) - 2)
        note = error or (f"{len(entries)} matching “{needle}”" if needle else f"{len(entries)} items")
        hint = "   Enter: cd here · → open · ← up · Tab: complete"
        line = f"📂 {pretty_path(folder)} — {note}"
        self.query_one("#view-title", Static).update(escape(clip(line, width - 2) if len(line) + len(hint) > width - 2 else line + hint))
        name_w = max(10, width - 16)
        table.clear(columns=True)
        table.add_column(" ", width=2, key="icon")
        table.add_column("Name", width=name_w, key="name")
        table.add_column("Type", width=8, key="type")
        for idx, path in enumerate(rows):
            if idx == 0 and has_parent:
                cells = ["⬆", ".. (parent folder)", "up"]
            else:
                try:
                    is_dir = path.is_dir()
                except OSError:
                    is_dir = False
                cells = ["📁" if is_dir else "📄", clip(path.name + ("/" if is_dir else ""), name_w), "folder" if is_dir else "file"]
            table.add_row(*(Text(c) for c in cells), key=f"d{idx}")
        target = 1 if has_parent and len(rows) > 1 else 0
        if prev is not None and prev in rows:
            target = rows.index(prev)
        if rows:
            table.move_cursor(row=target, animate=False)
        self.update_detail()

    def rebuild_table(self) -> None:
        table = self.query_one(CommandTable)
        query = self.query_one("#search", Input).value.strip()
        was_dir_mode, self.dir_mode = self.dir_mode, is_dir_query(query)
        if was_dir_mode != self.dir_mode:
            self.screen.set_class(self.dir_mode, "-dirmode")
            self.refresh_bindings()  # footer shows folder keys instead of command keys
        if self.dir_mode:
            self.rebuild_dir_table(query)
            return
        self.dir_rows = []
        title, commands = self.view_commands()

        if query.startswith(">"):
            raw = query[1:].strip()
            commands = [CommandVaultCommand(name=raw or "(type a command)", cmd=raw, group="Ad hoc", icon="⚡", description="Run exactly this text")] if raw else []
            title = "⚡ Raw command — Enter runs exactly what you typed"
        elif query:
            commands = ranked_commands(self.all_commands, query)
            title = f"Search “{query}” in all sections — {len(commands)} results"
        self.query_one("#view-title", Static).update(escape(title))

        prev = self.selected_command()
        self.rows = commands
        width = max(20, (table.size.width or self.size.width - 4) - 2)
        show_section = (self.view_key in (ALL, FAVORITES, RECENTS) or bool(query)) and width >= 80
        show_runs = width >= 60
        fixed = 3 + (7 if show_runs else 0) + (18 if show_section else 0)
        remaining = max(10, width - fixed - 4)
        name_w = max(8, min(34, remaining * 2 // 5))
        cmd_w = max(8, remaining - name_w - 2) if width >= 50 else 0

        table.clear(columns=True)
        table.add_column("★", width=1, key="fav")
        table.add_column("Name", width=name_w, key="name")
        if cmd_w:
            table.add_column("Command", width=cmd_w, key="cmd")
        if show_section:
            table.add_column("Section", width=16, key="section")
        if show_runs:
            table.add_column("Runs", width=5, key="runs")
        for idx, c in enumerate(commands):
            cells: list[str] = ["★" if c.favorite else ("⚠" if c.dangerous else " "), clip(c.name, name_w)]
            if cmd_w:
                cells.append(clip(c.cmd, cmd_w))
            if show_section:
                cells.append(clip(f"{c.icon.strip()} {c.group}".strip(), 16))
            if show_runs:
                n = self.counts.get(c.key, 0)
                cells.append(f"{n}×" if n else "")
            table.add_row(*(Text(c) for c in cells), key=str(idx))

        if prev is not None:
            for idx, c in enumerate(commands):
                if c.key == prev.key and c.cmd == prev.cmd:
                    table.move_cursor(row=idx, animate=False)
                    break
        self.update_detail()

    def selected_path(self) -> Path | None:
        table = self.query_one(CommandTable)
        if not self.dir_mode or not self.dir_rows or table.row_count == 0:
            return None
        row = table.cursor_row
        return self.dir_rows[row] if 0 <= row < len(self.dir_rows) else None

    def selected_command(self) -> CommandVaultCommand | None:
        table = self.query_one(CommandTable)
        if self.dir_mode or not self.rows or table.row_count == 0:
            return None
        row = table.cursor_row
        return self.rows[row] if 0 <= row < len(self.rows) else None

    def update_detail(self) -> None:
        dir_buttons = ("cd-exit", "cd-stay", "dir-open", "dir-up")
        cmd_buttons = ("run", "run-shell", "copy", "fav", "edit", "delete", "save-history")
        title, cmd, meta = (self.query_one(f"#detail-{x}", Static) for x in ("title", "cmd", "meta"))
        if self.dir_mode:
            self.query_one("#detail").display = True
            for bid in cmd_buttons:
                self.query_one(f"#{bid}", Button).display = False
            path = self.selected_path()
            target = self.cd_target(path)
            title.update(f"[b]📂 {escape(target.name or str(target))}[/b]" if target else "[b]No folder selected[/b]")
            if target:
                quoted = shlex.quote(str(target))
                cmd.update(escape("cd " + (pretty_path(target) if quoted == str(target) else quoted)))
            else:
                cmd.update("")
            meta.update(
                "⏎ cd here: stay in Vault, commands you run next start here  ·  ⏏ cd & quit: back to your terminal in this folder"
                + ("  ·  (file selected → uses its folder)" if path and target != path else "")
            )
            is_dir = bool(path and target == path)
            self.query_one("#cd-exit", Button).display = target is not None
            self.query_one("#cd-stay", Button).display = target is not None
            self.query_one("#dir-open", Button).display = is_dir
            self.query_one("#dir-up", Button).display = bool(self.dir_folder and self.dir_folder.parent != self.dir_folder)
            return
        for bid in dir_buttons:
            self.query_one(f"#{bid}", Button).display = False
        c = self.selected_command()
        detail = self.query_one("#detail")
        detail.display = c is not None or not self.rows
        stored = bool(c and c.source_file)
        if c is None:
            section = self.current_section()
            title.update("[b]Nothing here yet[/b]")
            cmd.update(
                "Click [b]+ Add[/b] to save a favourite command"
                + (f" in {escape(section.name)}" if section else "")
                + ", or pick [b]⌛ Shell history[/b] to save one you already ran."
            )
            meta.update("")
        else:
            title.update(f"[b]{escape(c.icon)} {escape(tidy(c.name))}[/b]  [dim]{escape(tidy(c.group))}[/dim]")
            cmd.update(highlight_cmd(c.cmd))
            bits = []
            if c.description:
                bits.append(escape(tidy(c.description)))
            if c.tags:
                bits.append("tags: " + escape(", ".join(c.tags)))
            n = self.counts.get(c.key, 0)
            if n:
                bits.append(f"run {n}×")
            if placeholders(c.cmd):
                bits.append("asks for: " + escape(", ".join(placeholders(c.cmd))))
            if c.dangerous:
                bits.append("[b $error]⚠ asks before running[/]")
            if SHELL_ONLY_RE.match(c.cmd):
                bits.append("[b $warning]tip: changes your shell, so it runs in your shell after Vault closes[/]")
            meta.update("  ·  ".join(bits))
            self.query_one("#fav", Button).label = "☆ Unfav" if c.favorite else "★ Fav"
        for bid in ("run", "run-shell", "copy"):
            self.query_one(f"#{bid}", Button).display = c is not None
        for bid in ("fav", "edit", "delete"):
            self.query_one(f"#{bid}", Button).display = stored
        self.query_one("#save-history", Button).display = c is not None and not stored

    # -- events -------------------------------------------------------------

    def switch_view(self, key: str) -> None:
        if key == self.view_key:
            return
        self.view_key = key
        self.query_one("#search", Input).value = ""
        self.query_one(CommandTable).move_cursor(row=0, animate=False)
        self.rebuild_table()

    @on(ListView.Highlighted, "#sections")
    def _section_highlighted(self, event: ListView.Highlighted) -> None:
        # Live preview while arrowing through the sidebar; ignore programmatic index changes.
        if event.list_view.has_focus and isinstance(event.item, SectionItem) and event.item.key and event.item.key != FOLDERS:
            self.switch_view(event.item.key)

    @on(ListView.Selected, "#sections")
    def _section_selected(self, event: ListView.Selected) -> None:
        if isinstance(event.item, SectionItem) and event.item.key == FOLDERS:
            self.query_one("#sidebar").remove_class("-open")
            self.action_browse()
            return
        if isinstance(event.item, SectionItem) and event.item.key:
            self.switch_view(event.item.key)
            self.query_one("#sidebar").remove_class("-open")
            self.query_one(CommandTable).focus()

    @on(DataTable.RowHighlighted, "#commands")
    def _row_highlighted(self) -> None:
        self.update_detail()

    @on(Input.Changed, "#search")
    def _search_changed(self) -> None:
        self.query_one(CommandTable).move_cursor(row=0, animate=False)
        self.rebuild_table()

    @on(Input.Submitted, "#search")
    def _search_submitted(self) -> None:
        value = self.query_one("#search", Input).value.strip()
        if self.dir_mode:
            typed = Path(os.path.expanduser(value))
            if value not in ("./", ".", "~", "~/") and typed.is_dir():
                self.cd_to(typed.resolve(), exit_app=False)
            elif self.dir_rows:
                self.query_one(CommandTable).focus()
            return
        if value.startswith(">"):
            self.action_run()
        elif self.rows:
            self.query_one(CommandTable).focus()

    @on(Button.Pressed)
    def _button(self, event: Button.Pressed) -> None:
        actions = {
            "toggle-sidebar": self.action_toggle_sidebar,
            "add": self.action_add,
            "new-section": self.action_new_section,
            "edit-section": self.action_edit_section,
            "run": self.action_run,
            "run-shell": self.action_run_in_shell,
            "copy": self.action_copy,
            "fav": self.action_toggle_favorite,
            "edit": self.action_edit,
            "delete": self.action_delete,
            "save-history": self.action_save_to_vault,
            "cd-exit": lambda: self.action_cd(exit_app=True),
            "cd-stay": lambda: self.action_cd(exit_app=False),
            "dir-open": self.action_dir_open,
            "dir-up": self.action_dir_up,
        }
        action = actions.get(event.button.id or "")
        if action:
            action()

    # -- actions ------------------------------------------------------------

    # -- folder browser ---------------------------------------------------------

    def check_action(self, action: str, parameters) -> bool | None:
        # In folder mode letters are for filtering, so command shortcuts step aside.
        if self.dir_mode and action in {"run_in_shell", "copy", "toggle_favorite", "edit", "delete", "focus_search"}:
            return False
        return True

    def set_search(self, value: str) -> None:
        search = self.query_one("#search", Input)
        search.value = value
        search.cursor_position = len(value)

    def action_browse(self) -> None:
        self.set_search("./")
        self.query_one("#search", Input).focus()

    def cd_target(self, path: Path | None) -> Path | None:
        if path is None:
            return self.dir_folder
        try:
            return path if path.is_dir() else path.parent
        except OSError:
            return path.parent

    def action_dir_open(self, or_cd: bool = False) -> None:
        if not self.dir_mode:
            return
        path = self.selected_path()
        if path is None:
            return
        if path.is_dir():
            self.set_search(search_path(path))
            self.query_one(CommandTable).move_cursor(row=0, animate=False)
        elif or_cd:
            self.action_cd(exit_app=False)

    def action_dir_up(self) -> None:
        if self.dir_mode and self.dir_folder and self.dir_folder.parent != self.dir_folder:
            self.set_search(search_path(self.dir_folder.parent))

    def action_search_tab(self) -> None:
        if not self.dir_mode:
            self.screen.focus_next()
            return
        path = self.selected_path()
        if path is None or path == (self.dir_folder.parent if self.dir_folder else None):
            path = next((p for p in self.dir_rows if p.is_dir() and p != (self.dir_folder.parent if self.dir_folder else None)), None)
        if path is not None and path.is_dir():
            self.set_search(search_path(path))

    def action_cd(self, exit_app: bool = True) -> None:
        target = self.cd_target(self.selected_path())
        if target is not None:
            self.cd_to(target, exit_app)

    def cd_to(self, target: Path, exit_app: bool) -> None:
        if exit_app:
            self.queue_for_shell(f"cd {shlex.quote(str(target))}")
            return
        try:
            os.chdir(target)
        except OSError as exc:
            self.notify(f"Can't open {pretty_path(target)}: {exc}", severity="error")
            return
        self.pending_cd = target
        self.update_subtitle()
        self.set_search("")
        self.query_one(CommandTable).focus()
        self.notify(f"📂 Now in {pretty_path(target)} — pick a command to run here. Your terminal follows when you quit.")

    def queue_for_shell(self, text: str) -> None:
        """Hand a command to the parent shell (via the `vault` shell function) and quit."""
        CMD_BUFFER.parent.mkdir(parents=True, exist_ok=True)
        CMD_BUFFER.write_text(text + "\n", encoding="utf-8")
        self.queued_for_shell = text
        self.exit()

    def action_focus_search(self) -> None:
        self.query_one("#search", Input).focus()

    def action_focus_table(self) -> None:
        self.query_one(CommandTable).focus()

    def action_clear_search(self) -> None:
        search = self.query_one("#search", Input)
        if search.value:
            search.value = ""
        else:
            self.action_focus_table()

    def action_toggle_sidebar(self) -> None:
        sidebar = self.query_one("#sidebar")
        sidebar.toggle_class("-open" if self.screen.has_class("-narrow") else "-hidden")
        if sidebar.has_class("-open"):
            self.query_one("#sections", ListView).focus()
        self.call_after_refresh(self.rebuild_table)

    def action_reload(self) -> None:
        self.reload_data()
        self.notify("Reloaded")

    def with_values(self, verb: str, callback) -> None:
        """Resolve {{placeholders}} for the selected command, then call callback(command, text)."""
        c = self.selected_command()
        if c is None or not c.cmd.strip():
            return
        if placeholders(c.cmd):
            self.push_screen(VariablesScreen(c, verb), lambda text: text is not None and callback(c, text))
        else:
            callback(c, c.cmd)

    def confirm_if_dangerous(self, c: CommandVaultCommand, text: str, then) -> None:
        if not c.dangerous:
            then()
            return
        self.push_screen(
            ConfirmScreen("⚠ Dangerous command", f"[b]{escape(text)}[/b]\n\nThis may modify or delete data. Run it?", "Run", danger=True),
            lambda ok: ok and then(),
        )

    def action_run(self) -> None:
        if self.dir_mode:
            self.action_cd(exit_app=False)
            return
        c = self.selected_command()
        if c and SHELL_ONLY_RE.match(c.cmd):
            # `cd`, `export`… do nothing in a child process — hand them to the user's shell.
            self.action_run_in_shell()
            return
        self.with_values("Run", self._run_here)

    def _run_here(self, c: CommandVaultCommand, text: str) -> None:
        def go() -> None:
            append_to_shell_history(text)
            with self.suspend():
                status = run_shell(text)
                try:
                    input(f"\n{'✔' if status == 0 else '✘ exit ' + str(status)}  — press Enter to return to Command Vault ")
                except (EOFError, KeyboardInterrupt):
                    pass
            if status == 0 and c.source_file:
                record_usage(c)
            self.reload_data()

        self.confirm_if_dangerous(c, text, go)

    def action_run_in_shell(self) -> None:
        def queue(c: CommandVaultCommand, text: str) -> None:
            def go() -> None:
                if c.source_file:
                    record_usage(c)
                append_to_shell_history(text)
                # if the user picked a folder with "cd here", run the command from there too
                prefix = f"cd {shlex.quote(str(self.pending_cd))}\n" if self.pending_cd else ""
                self.queue_for_shell(prefix + text)

            self.confirm_if_dangerous(c, text, go)

        self.with_values("Run in my shell", queue)

    def action_copy(self) -> None:
        def copy(_c: CommandVaultCommand, text: str) -> None:
            if not copy_command(text):
                self.copy_to_clipboard(text)  # OSC 52 fallback
            self.notify(f"Copied: {clip(text, 60)}")

        self.with_values("Copy", copy)

    def action_toggle_favorite(self) -> None:
        c = self.selected_command()
        if not c or not c.source_file:
            return
        set_favorite(c, not c.favorite)
        self.notify(f"{'Removed from' if c.favorite else 'Added to'} favorites: {c.name}")
        self.reload_data()

    def _after_form(self, saved: bool | None) -> None:
        if saved:
            self.reload_data()

    def action_add(self) -> None:
        section = self.current_section()
        self.push_screen(CommandFormScreen(self.sections, default_section=section.name if section else None), self._after_form)

    def action_save_to_vault(self) -> None:
        c = self.selected_command()
        if not c:
            return
        self.push_screen(CommandFormScreen(self.sections, command=c), self._after_form)

    def action_edit(self) -> None:
        c = self.selected_command()
        if c and c.source_file:
            self.push_screen(CommandFormScreen(self.sections, command=c), self._after_form)

    def action_delete(self) -> None:
        c = self.selected_command()
        if not c or not c.source_file:
            return

        def done(ok: bool | None) -> None:
            if ok:
                try:
                    remove_command(c)
                    self.notify(f"Deleted '{c.name}'")
                except ValueError as exc:
                    self.notify(str(exc), severity="error")
                self.reload_data()

        self.push_screen(
            ConfirmScreen("Delete command?", f"[b]{escape(c.name)}[/b]\n{escape(c.cmd)}", "Delete", danger=True),
            done,
        )

    def action_new_section(self) -> None:
        def done(name: str | None) -> None:
            if name:
                self.view_key = name
                self.reload_data()
                self.notify(f"Created section '{name}' — now add commands to it")

        self.push_screen(SectionFormScreen(), done)

    def action_edit_section(self) -> None:
        section = self.current_section()
        if not section:
            self.notify("Select one of your sections in the sidebar first.", severity="warning")
            return

        def done(name: str | None) -> None:
            if name is None:
                return
            self.view_key = name or ALL
            self.reload_data()

        self.push_screen(SectionFormScreen(section), done)


def run_tui() -> int:
    app = CommandVaultApp()
    app.run()
    if not app.queued_for_shell and app.pending_cd:
        # "cd here" was used: move the user's terminal there on quit, like the classic UI
        app.queued_for_shell = f"cd {shlex.quote(str(app.pending_cd))}"
        CMD_BUFFER.parent.mkdir(parents=True, exist_ok=True)
        CMD_BUFFER.write_text(app.queued_for_shell + "\n", encoding="utf-8")
    if app.queued_for_shell:
        print(f"⏎ {app.queued_for_shell.splitlines()[-1]}")
    return 0
