import argparse
import os
import re
import subprocess
import questionary
import time
from pathlib import Path
from typing import Any
from .models import console, CommandVaultCommand, COMMANDS_DIR
from .db import load_yaml, write_yaml

def slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or "custom"

def append_command(group: str, name: str, cmd: str, description: str = "", tags_raw: str = "", dangerous: bool = False) -> int:
    slug = slugify(group)
    path = COMMANDS_DIR / f"{slug}.yaml"
    data = load_yaml(path, {"group": group, "icon": "", "commands": []})
    if not data.get("group"):
        data["group"] = group
    data.setdefault("commands", [])
    if any(item.get("name") == name for item in data["commands"]):
        console.print(f"[red]Command already exists in {path.name}: {name}[/red]")
        return 1
    item: dict[str, Any] = {
        "name": name,
        "cmd": cmd,
        "description": description,
        "tags": [tag.strip() for tag in tags_raw.split(",") if tag.strip()],
    }
    if dangerous:
        item["dangerous"] = True
    data["commands"].append(item)
    write_yaml(path, data)
    console.print(f"[green]Added command to {path}[/green]")
    return 0

def add_command(args: argparse.Namespace) -> int:
    if args.from_history:
        return add_from_history()
    name = args.name or questionary.text("Name:").ask()
    cmd = args.cmd or questionary.text("Command:").ask()
    group = args.group or questionary.text("Group:", default="Custom").ask()
    if not name or not cmd or not group:
        console.print("[red]Name, command, and group are required.[/red]")
        return 2
    description = args.description or questionary.text("Description:", default="").ask() or ""
    tags_raw = args.tags or questionary.text("Tags (comma-separated):", default="").ask() or ""
    dangerous = bool(args.dangerous)
    if not args.dangerous and args.name is None:
        dangerous = bool(questionary.confirm("Dangerous?", default=False).ask())
    return append_command(group, name, cmd, description, tags_raw, dangerous)

def shell_history_path() -> Path | None:
    shell_name = Path(os.environ.get("SHELL", "")).name
    candidates: list[Path] = []
    if shell_name == "zsh":
        candidates.append(Path.home() / ".zsh_history")
    if shell_name == "bash":
        candidates.append(Path.home() / ".bash_history")
    candidates.extend([Path.home() / ".zsh_history", Path.home() / ".bash_history"])
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None

def parse_history_line(line: str) -> str:
    line = line.strip()
    if not line:
        return ""
    if line.startswith(": ") and ";" in line:
        line = line.split(";", 1)[1]
    return line.strip()

def add_from_history() -> int:
    history_path = shell_history_path()
    if not history_path or not history_path.exists():
        console.print("[red]No zsh or bash history file found.[/red]")
        return 1
    counts: dict[str, int] = {}
    for line in history_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        command = parse_history_line(line)
        if command:
            counts[command] = counts.get(command, 0) + 1
    choices = [
        questionary.Choice(f"{count}x  {command}", command)
        for command, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:50]
    ]
    if not choices:
        console.print("[yellow]History file did not contain importable commands.[/yellow]")
        return 1
    selected = questionary.select("Import command from history", choices=choices).ask()
    if not selected:
        return 130
    name = questionary.text("Name:", default=selected[:50]).ask()
    group = questionary.text("Group:", default="Imported").ask()
    tags = questionary.text("Tags:", default="history").ask() or "history"
    dangerous = bool(questionary.confirm("Dangerous?", default=False).ask())
    return append_command(group, name, selected, "", tags, dangerous)

def edit_group(group: str | None) -> int:
    from .db import load_config
    editor = os.environ.get("EDITOR") or str(load_config().get("editor", "vim")).replace("${EDITOR:-", "").rstrip("}")
    if group:
        path = COMMANDS_DIR / f"{slugify(group)}.yaml"
        if not path.exists():
            matches = [path for path in COMMANDS_DIR.glob("*.yaml") if group.lower() in path.stem.lower()]
            if matches:
                path = matches[0]
    else:
        choices = [questionary.Choice(path.stem, path) for path in sorted(COMMANDS_DIR.glob("*.yaml"))]
        path = questionary.select("Edit command file", choices=choices).ask()
    if not path:
        return 130
    return subprocess.call([editor, str(path)])

def delete_command(command: CommandVaultCommand) -> None:
    if not command.source_file or not command.source_file.exists():
        console.print("[red]Cannot delete: Source file not found.[/red]")
        time.sleep(1.5)
        return
    if not questionary.confirm(f"Delete command '{command.name}' from {command.group}?", default=False).ask():
        return
    data = load_yaml(command.source_file, {})
    cmds = data.get("commands", [])
    data["commands"] = [c for c in cmds if c.get("name") != command.name or c.get("cmd") != command.cmd]
    write_yaml(command.source_file, data)
    console.print(f"[green]Deleted '{command.name}'.[/green]")
    time.sleep(1)


# ---------------------------------------------------------------------------
# Non-interactive helpers used by the mouse-driven TUI (tui.py).
# They raise ValueError with a user-facing message instead of printing.
# ---------------------------------------------------------------------------

from dataclasses import dataclass
import sqlite3


@dataclass
class Section:
    name: str
    icon: str
    path: Path
    count: int


def list_sections() -> list[Section]:
    COMMANDS_DIR.mkdir(parents=True, exist_ok=True)
    sections: list[Section] = []
    for path in sorted(COMMANDS_DIR.glob("*.yaml")):
        data = load_yaml(path, {})
        if not isinstance(data, dict):
            continue
        items = [c for c in data.get("commands") or [] if isinstance(c, dict) and c.get("name") and c.get("cmd")]
        sections.append(
            Section(
                name=str(data.get("group") or path.stem.title()),
                icon=str(data.get("icon") or "").strip(),
                path=path,
                count=len(items),
            )
        )
    sections.sort(key=lambda s: s.name.lower())
    return sections


def _find_index(items: list, command: CommandVaultCommand) -> int | None:
    for idx, item in enumerate(items):
        if isinstance(item, dict) and item.get("name") == command.name and item.get("cmd") == command.cmd:
            return idx
    for idx, item in enumerate(items):
        if isinstance(item, dict) and item.get("name") == command.name:
            return idx
    return None


def _rename_usage_key(old_key: str, new_key: str) -> None:
    from .models import DB_PATH
    if old_key == new_key or not DB_PATH.exists():
        return
    try:
        with sqlite3.connect(DB_PATH) as db:
            db.execute("DELETE FROM command_usage WHERE command_key = ? AND EXISTS (SELECT 1 FROM command_usage WHERE command_key = ?)", (new_key, old_key))
            db.execute("UPDATE command_usage SET command_key = ? WHERE command_key = ?", (new_key, old_key))
            db.commit()
    except sqlite3.Error:
        pass


def save_command(section: Section, fields: dict[str, Any], original: CommandVaultCommand | None = None) -> None:
    """Create a command in `section`, or update `original` (possibly moving it)."""
    from .db import load_favorites, save_favorites

    name = str(fields.get("name", "")).strip()
    cmd = str(fields.get("cmd", "")).strip()
    if not name or not cmd:
        raise ValueError("Name and command are required.")

    item: dict[str, Any] = {"name": name, "cmd": cmd}
    if str(fields.get("description", "")).strip():
        item["description"] = str(fields["description"]).strip()
    tags = [t.strip() for t in str(fields.get("tags", "")).split(",") if t.strip()]
    if tags:
        item["tags"] = tags
    if fields.get("dangerous"):
        item["dangerous"] = True

    old_path = original.source_file if original and original.source_file and original.source_file.exists() else None
    old_data: dict[str, Any] | None = None
    old_idx: int | None = None
    if old_path and original:
        old_data = load_yaml(old_path, {})
        old_data.setdefault("commands", [])
        old_idx = _find_index(old_data["commands"], original)
        if old_idx is not None:
            # keep keys the form doesn't manage (aliases, custom fields...)
            managed = {"name", "cmd", "description", "tags", "dangerous", "favorite"}
            for key, value in old_data["commands"][old_idx].items():
                if key not in managed:
                    item[key] = value

    same_file = old_path is not None and old_idx is not None and old_path.resolve() == section.path.resolve()
    if same_file:
        assert old_data is not None and old_idx is not None
        if any(i != old_idx and isinstance(c, dict) and c.get("name") == name for i, c in enumerate(old_data["commands"])):
            raise ValueError(f"'{name}' already exists in {section.name}.")
        old_data["commands"][old_idx] = item
        write_yaml(section.path, old_data)
    else:
        data = load_yaml(section.path, {"group": section.name, "icon": section.icon, "commands": []})
        data.setdefault("commands", [])
        if any(isinstance(c, dict) and c.get("name") == name for c in data["commands"]):
            raise ValueError(f"'{name}' already exists in {section.name}.")
        data["commands"].append(item)
        write_yaml(section.path, data)
        if old_data is not None and old_idx is not None and old_path is not None:
            old_data["commands"].pop(old_idx)
            write_yaml(old_path, old_data)

    new_key = f"{section.name}::{name}"
    favorites = load_favorites()
    if original:
        favorites.discard(original.key)
        _rename_usage_key(original.key, new_key)
    if fields.get("favorite"):
        favorites.add(new_key)
    else:
        favorites.discard(new_key)
    save_favorites(favorites)


def remove_command(command: CommandVaultCommand) -> None:
    from .db import load_favorites, save_favorites

    if not command.source_file or not command.source_file.exists():
        raise ValueError("This command is not stored in a section file.")
    data = load_yaml(command.source_file, {})
    items = data.get("commands") or []
    idx = _find_index(items, command)
    if idx is None:
        raise ValueError("Command not found in its section file.")
    items.pop(idx)
    data["commands"] = items
    write_yaml(command.source_file, data)
    favorites = load_favorites()
    if command.key in favorites:
        favorites.discard(command.key)
        save_favorites(favorites)


def set_favorite(command: CommandVaultCommand, value: bool) -> None:
    from .db import load_favorites, save_favorites

    favorites = load_favorites()
    if value:
        favorites.add(command.key)
    else:
        favorites.discard(command.key)
        # a `favorite: true` flag in YAML would otherwise keep it starred
        if command.source_file and command.source_file.exists():
            data = load_yaml(command.source_file, {})
            idx = _find_index(data.get("commands") or [], command)
            if idx is not None and data["commands"][idx].pop("favorite", None) is not None:
                write_yaml(command.source_file, data)
    save_favorites(favorites)


def create_section(name: str, icon: str = "") -> Section:
    name = name.strip()
    if not name:
        raise ValueError("Section name is required.")
    if any(s.name.lower() == name.lower() for s in list_sections()):
        raise ValueError(f"Section '{name}' already exists.")
    base = slugify(name)
    path = COMMANDS_DIR / f"{base}.yaml"
    n = 2
    while path.exists():
        path = COMMANDS_DIR / f"{base}-{n}.yaml"
        n += 1
    write_yaml(path, {"group": name, "icon": icon.strip(), "commands": []})
    return Section(name=name, icon=icon.strip(), path=path, count=0)


def update_section(section: Section, name: str, icon: str) -> Section:
    from .db import load_favorites, save_favorites

    name = name.strip()
    if not name:
        raise ValueError("Section name is required.")
    if name.lower() != section.name.lower() and any(s.name.lower() == name.lower() for s in list_sections()):
        raise ValueError(f"Section '{name}' already exists.")
    data = load_yaml(section.path, {})
    data["group"] = name
    data["icon"] = icon.strip()
    data.setdefault("commands", [])
    # keep group/icon/commands at the top of the file
    ordered = {"group": data.pop("group"), "icon": data.pop("icon"), **data}
    write_yaml(section.path, ordered)
    if name != section.name:
        favorites = load_favorites()
        for item in ordered["commands"] or []:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            old_key, new_key = f"{section.name}::{item['name']}", f"{name}::{item['name']}"
            if old_key in favorites:
                favorites.discard(old_key)
                favorites.add(new_key)
            _rename_usage_key(old_key, new_key)
        save_favorites(favorites)
    return Section(name=name, icon=icon.strip(), path=section.path, count=section.count)


def delete_section(section: Section) -> None:
    from .db import load_favorites, save_favorites

    if section.path.exists():
        section.path.unlink()
    favorites = load_favorites()
    kept = {key for key in favorites if not key.startswith(f"{section.name}::")}
    if kept != favorites:
        save_favorites(kept)
