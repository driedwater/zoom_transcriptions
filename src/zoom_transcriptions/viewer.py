"""List saved transcripts grouped by estimated week (read-only, no network)."""

import os
import re
import sys
from datetime import UTC, date, datetime
from pathlib import Path

from rich.console import Console
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

from .store import resolve_module_dir

DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")

WEEK_WIDTH = 6
DATE_WIDTH = 10


# Filenames can contain brackets (e.g. "[INF2004]_LECTURE_..."), so markup is off.
def make_console() -> Console:
    """Create a console, treating MSYS/Git-Bash ptys as interactive.

    Native Windows Python sees MinTTY's pty as a pipe, which would disable screen
    clearing and colours even though the user is looking at a real terminal.
    """
    force_terminal = True if os.environ.get("MSYSTEM") else None
    return Console(markup=False, highlight=False, force_terminal=force_terminal)


DEFAULT_CONSOLE = make_console()


def ensure_utf8_output():
    """Windows consoles may default to cp1252, which cannot encode emoji.

    Line buffering keeps output streaming when stdout is a pipe (e.g. the menu
    runs downloads as a child process and reads its output live).
    """
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    except (AttributeError, ValueError, OSError):
        pass


def extract_date(path: Path) -> tuple[date, bool]:
    """Extract the recording date from a transcript filename, falling back to mtime."""
    match = DATE_RE.search(path.name)
    if match:
        try:
            return date.fromisoformat(match.group(1)), True
        except ValueError:
            pass  # date-shaped but impossible (e.g. 2026-13-01); treat as uncertain
    modified = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC).astimezone()
    return modified.date(), False


def bucket_by_week(records: list[dict]) -> dict[int, list[dict]]:
    """Group records into weeks relative to the earliest date (earliest = week 1)."""
    if not records:
        return {}
    anchor = records[0]["date"]
    weeks: dict[int, list[dict]] = {}
    for record in records:
        week = (record["date"] - anchor).days // 7 + 1
        weeks.setdefault(week, []).append(record)
    for members in weeks.values():
        members.sort(key=lambda r: (r["date"], r["path"].name))
    return weeks


def collect_transcripts(directory: Path) -> list[dict]:
    """Gather dated transcript files from a module directory."""
    if not directory.is_dir():
        return []
    records = []
    for path in directory.glob("*.md"):
        if path.name == "announcements.md":
            continue
        recording_date, exact = extract_date(path)
        records.append({"path": path, "date": recording_date, "exact": exact})
    records.sort(key=lambda r: (r["date"], r["path"].name))
    return records


def shorten_path(path: Path) -> str:
    """Abbreviate the user's home directory to '~' for compact display."""
    try:
        return "~" + os.sep + str(path.relative_to(Path.home()))
    except ValueError:
        return str(path)


def render_module(
    console: Console,
    module_code: str,
    module_config: dict,
    config: dict,
    output_dir_override: str | None,
) -> tuple[int, int]:
    """Render one module's listing. Returns (transcript count, gap count)."""
    directory = resolve_module_dir(
        config, module_code, module_config, output_dir_override
    )
    title = (
        module_code if output_dir_override else (directory.parent.name or module_code)
    )

    heading = Text()
    heading.append("📚 ", style="")
    heading.append(module_code, style="bold cyan")
    heading.append(f" — {title}", style="bold")

    records = collect_transcripts(directory)
    if not records:
        console.print(Rule(heading, style="dim cyan"))
        console.print(Text("   (no transcripts yet)", style="dim"))
        location = Text(f"   looked in: {shorten_path(directory)}", style="dim")
        location.truncate(console.width, overflow="ellipsis")
        console.print(location)
        return 0, 0

    weeks = bucket_by_week(records)
    first, last = min(r["date"] for r in records), max(r["date"] for r in records)

    console.print(Rule(heading, style="cyan"))

    meta = Text()
    meta.append(f"   {len(records)} transcript(s)", style="bold")
    meta.append(f" · {first.isoformat()} → {last.isoformat()}", style="dim")
    meta.truncate(console.width, overflow="ellipsis")
    console.print(meta)

    location = Text(f"   {shorten_path(directory)}", style="dim")
    location.truncate(console.width, overflow="ellipsis")
    console.print(location)

    table = Table(
        show_header=True,
        header_style="dim",
        box=None,
        pad_edge=False,
        show_edge=False,
        padding=(0, 1),
    )
    table.add_column("Wk", width=WEEK_WIDTH, no_wrap=True)
    table.add_column("Date", width=DATE_WIDTH, no_wrap=True)
    table.add_column("Recording", overflow="fold")

    gaps = 0
    for week in range(min(weeks), max(weeks) + 1):
        members = weeks.get(week)
        if not members:
            gaps += 1
            table.add_row(
                Text(f"Wk {week}"),
                Text("—"),
                Text("no recording found", style="dim"),
            )
            continue
        for index, member in enumerate(members):
            week_label = Text(f"Wk {week}") if index == 0 else Text("")
            uncertain = "" if member["exact"] else "?"
            date_text = Text(f"{member['date'].isoformat()}{uncertain}")
            if not member["exact"]:
                date_text.stylize("yellow")
            table.add_row(week_label, date_text, Text(member["path"].name))

    console.print(table)
    return len(records), gaps


def list_transcriptions(
    modules: dict,
    config: dict,
    output_dir_override: str | None = None,
    console: Console | None = None,
) -> int:
    """Print every configured module's saved transcripts grouped by estimated week."""
    ensure_utf8_output()
    console = console or DEFAULT_CONSOLE

    if not modules:
        console.print(Text("❌ No modules configured.", style="red"))
        return 1

    console.print(Rule(Text("🗂️  Saved Transcriptions", style="bold"), style="cyan"))

    total_transcripts = 0
    total_gaps = 0
    for module_code, module_config in modules.items():
        console.print()
        count, gaps = render_module(
            console, module_code, module_config, config, output_dir_override
        )
        total_transcripts += count
        total_gaps += gaps

    console.print()
    summary = Text()
    summary.append(
        f"Total: {total_transcripts} transcript(s) across {len(modules)} module(s)",
        style="bold",
    )
    if total_gaps:
        summary.append(f", {total_gaps} missing week(s)", style="yellow")
    console.print(Rule(summary, style="cyan"))
    return 0
