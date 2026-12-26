"""Shared terminal output for the keytheft scripts."""

from rich.console import Console
from rich.panel import Panel

console = Console()


def print_section(title: str):
    """Print a section header."""
    console.print(Panel(title, style="bold blue"))


def print_info_panel(title: str, content: dict):
    """Print a dict as a panel. Values of any type are rendered as text."""
    if not content:
        console.print(Panel("No information available", title=title, style="cyan"))
        return
    lines = [f"{key}: {value if value is not None else 'Not specified'}" for key, value in content.items()]
    console.print(Panel("\n".join(lines), title=title, style="cyan"))


def mask(key: str) -> str:
    """Show the ends of a key only."""
    return f"{key[:8]}...{key[-5:]}" if len(key) > 16 else "<short key>"


def short(text, limit: int = 100) -> str:
    """Collapse text to one line and truncate it."""
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit] + "..."


def truncate(text, limit: int = 100) -> str:
    return str(text)[:limit]


def wait_with_progress(description: str, seconds: int, console_=None):
    """Sleep while showing a progress bar."""
    import time

    from rich.progress import BarColumn, Progress, TaskProgressColumn, TextColumn, TimeRemainingColumn

    seconds = max(1, int(seconds))
    with Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TaskProgressColumn(),
        TimeRemainingColumn(),
        console=console_ or console,
    ) as progress:
        task = progress.add_task(description, total=seconds)
        for _ in range(seconds):
            time.sleep(1)
            progress.advance(task, 1)
