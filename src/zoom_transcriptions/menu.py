"""Interactive terminal menu for zoom-transcriptions."""

from __future__ import annotations

import os
import subprocess
import sys
from urllib.parse import parse_qs, urlparse

from rich.console import Console
from rich.prompt import Confirm, Prompt
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

from .admin import (
    MODULE_FIELDS,
    AdminError,
    add_module,
    edit_module,
    remove_modules,
    set_credentials,
    set_module_field,
)
from .store import (
    DEFAULT_BASE_URL,
    ENV_PATH,
    load_config,
    read_env,
    resolve_module_dir,
    validate_url,
)
from .viewer import ensure_utf8_output, list_transcriptions, shorten_path

MAIN_MENU = [
    ("1", "Download recordings"),
    ("2", "List saved transcripts"),
    ("3", "Manage modules (config.json)"),
    ("4", "Edit credentials (.env)"),
    ("0", "Exit"),
]

DOWNLOAD_MODES = [
    ("1", "All recordings (skip existing)", []),
    ("2", "All recordings (skip announcements)", ["--skip-announcements"]),
    ("3", "Latest recording only", ["--latest"]),
    ("4", "Specific module", None),
    ("5", "Re-download all (overwrite existing)", ["--no-skip-existing"]),
]


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #


def _clear(console: Console) -> None:
    if console.is_terminal:
        console.clear()


def _make_console() -> Console:
    """Create a console; MinTTY reports its pty as a pipe to native Windows Python."""
    force_terminal = True if os.environ.get("MSYSTEM") else None
    return Console(force_terminal=force_terminal)


def _pause(console: Console) -> None:
    Prompt.ask("Press Enter to return", default="")


def _apply(console: Console, command, **kwargs) -> None:
    """Run an admin command and print its success or failure line."""
    try:
        console.print(Text(command(**kwargs), style="green"))
    except AdminError as exc:
        console.print(Text(f"❌ {exc}", style="red"))


def _mask_email(email: str) -> str:
    if not email:
        return "not set"
    if "@" not in email:
        return "***"
    local, domain = email.split("@", 1)
    keep = local[:2] if len(local) > 2 else local[:1]
    return f"{keep}***@{domain}"


def _parse_selection(raw: str, count: int) -> list[int] | None:
    """Parse '1,3-5' into 1-based indexes. Returns None when invalid."""
    picks: set[int] = set()
    for part in raw.replace(" ", "").split(","):
        if not part:
            continue
        if "-" in part:
            start, _, end = part.partition("-")
            if not (start.isdigit() and end.isdigit()):
                return None
            low, high = int(start), int(end)
            if low > high:
                return None
            picks.update(range(low, high + 1))
        elif part.isdigit():
            picks.add(int(part))
        else:
            return None
    if not picks or min(picks) < 1 or max(picks) > count:
        return None
    return sorted(picks)


def _selected_codes(console: Console, modules: dict, raw: str) -> list[str] | None:
    indexes = _parse_selection(raw, len(modules))
    if indexes is None:
        console.print(Text("Invalid selection", style="red"))
        return None
    codes = list(modules)
    return [codes[index - 1] for index in indexes]


# --------------------------------------------------------------------------- #
# Downloading
# --------------------------------------------------------------------------- #


def _run_cli(console: Console, args: list[str]) -> int:
    """Run a download in a child process and stream its output into this console."""
    command = [sys.executable, "-u", "-m", "zoom_transcriptions", *args]
    console.print(
        Text(
            "⏳ Starting the downloader: importing Playwright, launching Chromium, "
            "then checking the D2L session…",
            style="dim",
        )
    )
    console.print()
    env = {**os.environ, "PYTHONUNBUFFERED": "1"}
    try:
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
        )
    except OSError as exc:
        console.print(Text(f"❌ Could not start the downloader: {exc}", style="red"))
        return 1
    assert process.stdout is not None
    for line in process.stdout:
        console.print(Text(line.rstrip("\n")))
    return process.wait()


def _pick_module(console: Console) -> str | None:
    config = load_config()
    modules = config.get("modules", {})
    if not modules:
        console.print(Text("❌ No modules configured.", style="red"))
        _pause(console)
        return None

    table = Table(show_header=False, box=None, pad_edge=False, padding=(0, 1))
    output_width = max(18, console.width - 3 - 10 - 6)
    table.add_column("#", width=3, no_wrap=True)
    table.add_column("Code", width=10, no_wrap=True)
    table.add_column(
        "Output folder", width=output_width, no_wrap=True, overflow="ellipsis"
    )
    for index, (code, module_config) in enumerate(modules.items(), start=1):
        location = shorten_path(resolve_module_dir(config, code, module_config))
        table.add_row(
            str(index),
            Text(code, style="bold cyan"),
            Text(location, style="dim"),
        )
    console.print(table)
    console.print()

    raw = (Prompt.ask("Module number (blank to cancel)", default="") or "").strip()
    if not raw:
        return None
    if raw.isdigit() and 1 <= int(raw) <= len(modules):
        return list(modules)[int(raw) - 1]
    console.print(Text("Invalid module number", style="red"))
    return None


def _download_screen(console: Console) -> None:
    while True:
        _clear(console)
        console.print(
            Rule(Text("Download recordings", style="bold cyan"), style="cyan")
        )
        for key, label, _ in DOWNLOAD_MODES:
            console.print(f"  [bold cyan]{key}[/]  {label}")
        console.print("  [bold cyan]0[/]  Back")
        console.print()

        choice = (Prompt.ask("Select option", default="0") or "0").strip()
        if choice == "0":
            return

        mode = next((mode for mode in DOWNLOAD_MODES if mode[0] == choice), None)
        if mode is None:
            console.print(Text("Invalid option", style="red"))
            _pause(console)
            continue

        args = list(mode[2] or [])
        label = mode[1]
        if mode[2] is None:
            code = _pick_module(console)
            if code is None:
                continue
            args = ["--module", code]
            label = f"Module {code}"

        if Confirm.ask(
            "Show browser window (only needed to solve a CAPTCHA)", default=False
        ):
            args.append("--headed")

        _clear(console)
        console.print(
            Rule(Text(f"Download · {label}", style="bold cyan"), style="cyan")
        )
        console.print()
        exit_code = _run_cli(console, args)
        console.print()
        if exit_code == 0:
            console.print(Text("✅ Finished", style="green"))
        else:
            console.print(Text(f"❌ Exited with code {exit_code}", style="red"))
        _pause(console)
        return


# --------------------------------------------------------------------------- #
# Module manager
# --------------------------------------------------------------------------- #


def _ou_label(url: str) -> str:
    """Compact identifier for a D2L LTI URL (the URL is only distinguishable by ou)."""
    org_units = parse_qs(urlparse(url).query).get("ou", [])
    if org_units and org_units[0].isdigit():
        return f"ou={org_units[0]}"
    return "—"


def _render_modules(console: Console, config: dict, modules: dict) -> None:
    if not modules:
        console.print(Text("  No modules configured yet.", style="dim"))
        return
    output_width = max(18, console.width - 3 - 10 - 12 - 8)
    table = Table(
        show_header=True, header_style="dim", box=None, pad_edge=False, padding=(0, 1)
    )
    table.add_column("#", width=3, no_wrap=True)
    table.add_column("Code", width=10, no_wrap=True)
    table.add_column(
        "Output folder", width=output_width, no_wrap=True, overflow="ellipsis"
    )
    table.add_column("D2L", width=12, no_wrap=True)
    for index, (code, module_config) in enumerate(modules.items(), start=1):
        location = shorten_path(resolve_module_dir(config, code, module_config))
        table.add_row(
            str(index),
            Text(code, style="bold cyan"),
            Text(location, style="dim"),
            Text(_ou_label(module_config.get("url", ""))),
        )
    console.print(table)


def _number_modules(console: Console, modules: dict) -> None:
    for index, code in enumerate(modules, start=1):
        console.print(
            Text.assemble(("  ", ""), (str(index), "bold cyan"), ("  ", ""), (code, ""))
        )


def _pick_index(console: Console, modules: dict) -> int | None:
    raw = (Prompt.ask("Module number (blank to cancel)", default="") or "").strip()
    if not raw:
        return None
    if raw.isdigit() and 1 <= int(raw) <= len(modules):
        return int(raw) - 1
    console.print(Text("Invalid module number", style="red"))
    return None


def _add_module(console: Console, modules: dict) -> None:
    console.print()
    code = (Prompt.ask("Module code (e.g. INF2005)") or "").strip().upper()
    if not code:
        return
    if code in modules:
        console.print(Text(f"Module {code} already exists", style="red"))
        _pause(console)
        return

    url = (Prompt.ask("D2L Zoom LTI URL") or "").strip()
    problem = validate_url(url)
    force = False
    if problem:
        console.print(Text(f"⚠️  {problem}", style="yellow"))
        if not Confirm.ask("Save this URL anyway?", default=False):
            return
        force = True

    base = (
        Prompt.ask("Output base folder (blank = top-level output_dir)", default="")
        or ""
    ).strip()
    folder = (
        Prompt.ask("Subfolder name", default="transcriptions") or "transcriptions"
    ).strip()

    _apply(
        console,
        add_module,
        code=code,
        url=url,
        output_dir=base or None,
        folder_name=folder,
        force=force,
    )
    _pause(console)


def _edit_module(console: Console, modules: dict) -> None:
    if not modules:
        console.print(Text("No modules to edit", style="yellow"))
        _pause(console)
        return
    console.print()
    _number_modules(console, modules)
    index = _pick_index(console, modules)
    if index is None:
        return

    code = list(modules)[index]
    entry = modules[code]
    console.print(
        Text(f"Editing {code} (press Enter to keep the current value)", style="dim")
    )

    new_code = (Prompt.ask("Code", default=code) or code).strip().upper()
    url = (
        Prompt.ask("D2L URL", default=entry.get("url", "")) or entry.get("url", "")
    ).strip()
    base = (
        Prompt.ask("Output base folder", default=entry.get("output_dir", ""))
        or entry.get("output_dir", "")
    ).strip()
    folder = (
        Prompt.ask("Subfolder name", default=entry.get("folder_name") or code)
        or entry.get("folder_name")
        or code
    ).strip()

    # Only a changed URL is passed on, so a previously force-saved URL never
    # blocks unrelated edits; an invalid new URL gets the usual confirmation.
    changed_url = url if url != entry.get("url") else None
    force = False
    if changed_url is not None:
        problem = validate_url(changed_url)
        if problem:
            console.print(Text(f"⚠️  {problem}", style="yellow"))
            if not Confirm.ask("Save this URL anyway?", default=False):
                return
            force = True

    _apply(
        console,
        edit_module,
        code=code,
        new_code=new_code if new_code != code else None,
        url=changed_url,
        output_dir=base or None,
        folder_name=folder,
        force=force,
    )
    _pause(console)


def _delete_modules(console: Console, modules: dict) -> None:
    if not modules:
        console.print(Text("No modules to delete", style="yellow"))
        _pause(console)
        return
    console.print()
    _number_modules(console, modules)
    raw = (
        Prompt.ask("Modules to delete (e.g. 1,3-4; blank to cancel)", default="") or ""
    ).strip()
    if not raw:
        return
    targets = _selected_codes(console, modules, raw)
    if targets is None:
        _pause(console)
        return

    pretty = ", ".join(targets)
    if not Confirm.ask(f"Delete {pretty}?", default=False):
        return
    _apply(console, remove_modules, codes=targets, assume_yes=True)
    _pause(console)


def _batch_update(console: Console, modules: dict) -> None:
    if not modules:
        console.print(Text("No modules to update", style="yellow"))
        _pause(console)
        return
    console.print()
    _number_modules(console, modules)
    raw = (
        Prompt.ask("Modules to update (e.g. 1,3-4; blank to cancel)", default="") or ""
    ).strip()
    if not raw:
        return
    targets = _selected_codes(console, modules, raw)
    if targets is None:
        _pause(console)
        return

    console.print()
    for key, label in MODULE_FIELDS.items():
        console.print(f"  [bold cyan]{key}[/]  {label}")
    field_choice = (Prompt.ask("Field to update", default="") or "").strip()
    if field_choice not in MODULE_FIELDS:
        console.print(Text("Invalid field", style="red"))
        _pause(console)
        return
    label = MODULE_FIELDS[field_choice]
    value = (Prompt.ask(f"New {label}") or "").strip()
    if not value:
        return
    force = False
    if field_choice == "url":
        problem = validate_url(value)
        if problem:
            console.print(Text(f"⚠️  {problem}", style="yellow"))
            if not Confirm.ask("Use this URL anyway?", default=False):
                return
            force = True

    _apply(
        console,
        set_module_field,
        codes=targets,
        field=field_choice,
        value=value,
        force=force,
    )
    _pause(console)


def _manage_modules(console: Console) -> None:
    while True:
        config = load_config()
        modules = config.setdefault("modules", {})
        _clear(console)
        console.print(
            Rule(Text("Manage modules (config.json)", style="bold cyan"), style="cyan")
        )
        _render_modules(console, config, modules)
        console.print()
        console.print(
            "  [bold cyan]A[/]dd   [bold cyan]E[/]dit   [bold cyan]D[/]elete   "
            "[bold cyan]U[/]pdate multiple   [bold cyan]B[/]ack"
        )
        action = (Prompt.ask("Action", default="B") or "B").strip().upper()
        if action == "A":
            _add_module(console, modules)
        elif action == "E":
            _edit_module(console, modules)
        elif action == "D":
            _delete_modules(console, modules)
        elif action == "U":
            _batch_update(console, modules)
        elif action == "B":
            return
        else:
            console.print(Text("Unknown action", style="red"))
            _pause(console)


# --------------------------------------------------------------------------- #
# Credentials
# --------------------------------------------------------------------------- #


def _edit_credentials(console: Console) -> None:
    while True:
        values = read_env()
        email = values.get("D2L_EMAIL", "")
        password = values.get("D2L_PASSWORD", "")
        base_url = values.get("D2L_BASE_URL", "") or DEFAULT_BASE_URL

        _clear(console)
        console.print(Rule(Text("Credentials (.env)", style="bold cyan"), style="cyan"))
        file_line = Text.assemble(
            ("  File:      ", "dim"), (shorten_path(ENV_PATH), "dim")
        )
        file_line.truncate(console.width, overflow="ellipsis")
        console.print(file_line)
        console.print(
            Text.assemble(
                ("  Email:     ", "bold"),
                (_mask_email(email), "green" if email else "red"),
            )
        )
        console.print(
            Text.assemble(
                ("  Password:  ", "bold"),
                (
                    "set (hidden)" if password else "not set",
                    "green" if password else "red",
                ),
            )
        )
        console.print(Text.assemble(("  Base URL:  ", "bold"), (base_url, "")))
        console.print()
        console.print(
            "  [bold cyan]E[/]  Email   [bold cyan]P[/]  Password   "
            "[bold cyan]U[/]  Base URL   [bold cyan]B[/]  Back"
        )
        action = (Prompt.ask("Action", default="B") or "B").strip().upper()

        if action == "E":
            new_email = (Prompt.ask("New email", default=email) or email).strip()
            if new_email:
                _apply(console, set_credentials, email=new_email)
            _pause(console)
        elif action == "P":
            new_password = Prompt.ask("New password", password=True)
            if new_password:
                _apply(console, set_credentials, password=new_password)
            _pause(console)
        elif action == "U":
            new_url = (Prompt.ask("New base URL", default=base_url) or base_url).strip()
            if new_url:
                _apply(console, set_credentials, base_url=new_url)
            _pause(console)
        elif action == "B":
            return


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #


def _print_main_menu(console: Console) -> None:
    console.print(Rule(Text("Zoom Transcriptions", style="bold cyan"), style="cyan"))
    console.print(Text("  Automate Zoom transcript downloads from D2L", style="dim"))
    console.print()
    for key, label in MAIN_MENU:
        console.print(f"  [bold cyan]{key}[/]  {label}")
    console.print()


def run_menu() -> int:
    """Interactive menu loop. Returns a process exit code."""
    ensure_utf8_output()
    console = _make_console()

    try:
        while True:
            _clear(console)
            _print_main_menu(console)
            choice = (Prompt.ask("Select option", default="1") or "1").strip()

            if choice == "0":
                _clear(console)
                console.print(Text("Bye 👋"))
                return 0
            if choice == "1":
                _download_screen(console)
            elif choice == "2":
                _clear(console)
                config = load_config()
                list_transcriptions(config.get("modules", {}), config, console=console)
                _pause(console)
            elif choice == "3":
                _manage_modules(console)
            elif choice == "4":
                _edit_credentials(console)
            else:
                console.print(Text("Invalid option", style="red"))
                _pause(console)
    except (KeyboardInterrupt, EOFError):
        console.print()
        console.print(Text("Cancelled.", style="dim"))
        return 0
    except AdminError as exc:
        console.print(Text(f"❌ {exc}", style="red"))
        return 1
