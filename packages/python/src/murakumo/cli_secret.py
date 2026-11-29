"""`murakumo secret`: the project's secrets, kept in its .env (out of git) instead of exported."""

from __future__ import annotations

from pathlib import Path

import typer

from murakumo.cli_model import ProjectOption, open_project
from murakumo.console import console, fail

secret_app = typer.Typer(
    help="Secrets for the sources and the warehouse, kept in the project's .env: never committed, read by "
    "Murakumo itself. A variable set in the environment (by CI, say) wins over the file.",
    no_args_is_help=True,
)


def _clipboard() -> str:
    import shutil
    import subprocess

    for command in (
        ["pbpaste"],
        ["wl-paste", "--no-newline"],
        ["xclip", "-selection", "clipboard", "-o"],
        ["powershell", "-NoProfile", "-Command", "Get-Clipboard"],
    ):
        if shutil.which(command[0]):
            result = subprocess.run(command, capture_output=True, text=True, check=False)
            if result.returncode == 0:
                return result.stdout.rstrip("\r\n")
    raise RuntimeError("cannot read the clipboard here: type the value at the prompt instead")


@secret_app.command("set")
def set_command(
    name: str = typer.Argument(..., help="The variable, such as CRM_CLIENT_SECRET."),
    value: str | None = typer.Option(
        None, "--value", help="The value. It stays in your shell history: prefer the prompt or --from-clipboard."
    ),
    from_clipboard: bool = typer.Option(False, "--from-clipboard", help="Take the value from the clipboard."),
    force: bool = typer.Option(False, "--force", help="Keep it even if it looks wrong (tabs, quotes, a command)."),
    project_path: Path = ProjectOption,
) -> None:
    """Keep a secret in the project's .env (and add .env to .gitignore). Asked for without showing
    it, by default; says how long the kept value is, and stops when it looks wrong."""
    from murakumo import secret_file

    project = open_project(project_path)
    if from_clipboard:
        try:
            value = _clipboard()
        except RuntimeError as exc:
            fail(str(exc))
            raise typer.Exit(1) from None
    elif value is not None:
        console.print(
            "[yellow]The value is now in your shell history.[/yellow] Next time, leave out --value to be asked."
        )
    else:
        value = typer.prompt(
            f"{name} (not shown; paste it, then Enter)", hide_input=True, default="", show_default=False
        )
    found = secret_file.problems(value)
    if found and not force:
        for problem in found:
            console.print(f"  [yellow]![/yellow] {problem}")
        if not typer.confirm(f"Keep it anyway ({secret_file.describe(value)})?", default=False):
            console.print("Nothing kept. Try again: murakumo secret set " + name)
            raise typer.Exit(1)
    try:
        secret_file.save(project.root, name, value)
    except secret_file.SecretError as exc:
        fail(str(exc))
        raise typer.Exit(1) from None
    console.print(f"Kept {name} in {secret_file.FILE} ({secret_file.describe(value)}), which git ignores.")


@secret_app.command("list")
def list_command(project_path: Path = ProjectOption) -> None:
    """The secrets the connections read, and where each is set. Never their values."""
    from murakumo import secret_file

    project = open_project(project_path)
    names: list[str] = []
    for declaration in project.manifest.sources:
        if declaration.connection is None:
            continue
        data = declaration.connection.model_dump(exclude_none=True)
        for holder in (data, data.get("auth") or {}):
            names += [str(v) for k, v in holder.items() if k.endswith("_env") or k == "env"]
    names += [n for n in secret_file.read(project.root) if n not in names]
    if not names:
        console.print("No secrets yet. Connect a source on the canvas, or: murakumo secret set NAME")
        return
    for item in secret_file.status(project.root, names):
        where = {"file": "in .env", "environment": "in the environment"}.get(str(item["from"]), "[red]not set[/red]")
        console.print(f"  {item['name']}: {where}")


@secret_app.command("remove")
def remove_command(name: str = typer.Argument(...), project_path: Path = ProjectOption) -> None:
    """Take a secret out of the project's .env."""
    from murakumo import secret_file

    project = open_project(project_path)
    if secret_file.remove(project.root, name):
        console.print(f"Removed {name} from {secret_file.FILE}.")
    else:
        console.print(f"{name} is not in {secret_file.FILE}.")
