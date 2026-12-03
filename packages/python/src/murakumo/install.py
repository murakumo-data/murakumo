"""How to add something to the environment Murakumo runs in, without losing what it already has.

``uv tool install --force "murakumo[verify]"`` rebuilds Murakumo's environment with only the extras
it names: run to add verify, it took canvas and snowflake away, and the next hint added one of
those back and took verify away. So every command Murakumo suggests names every extra already
installed (from uv's record of the install, else from what is importable) and every package added
beside it (``--with``), as well as the new ones.
"""

from __future__ import annotations

import importlib.metadata
import importlib.util
import os
import re
import sys
from pathlib import Path


def installed(module: str) -> bool:
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def uv_tool() -> bool:
    """Whether Murakumo runs from ``uv tool install``: its own environment, with uv's record of
    the install beside it (wherever UV_TOOL_DIR puts it), under uv's tools folder by default."""
    return (Path(sys.prefix) / "uv-receipt.toml").is_file() or "/uv/tools/" in sys.prefix.replace("\\", "/")


def _receipt() -> tuple[list[str], list[str]] | None:
    """The extras and the other packages uv installed Murakumo with, from its receipt; None if
    there is none to read."""
    path = Path(sys.prefix) / "uv-receipt.toml"
    try:
        import tomllib

        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    extras: list[str] = []
    withs: list[str] = []
    for requirement in (data.get("tool") or {}).get("requirements") or []:
        if not isinstance(requirement, dict):
            continue
        if str(requirement.get("name", "")).lower() == "murakumo":
            extras += [str(e) for e in requirement.get("extras") or []]
        elif requirement.get("name"):
            withs.append(str(requirement["name"]) + str(requirement.get("specifier") or ""))
    return extras, withs


def _requirement_name(text: str) -> str:
    return re.split(r"[\s\[<>=!~;(]", text.strip(), maxsplit=1)[0]


def present_extras() -> list[str]:
    """The extras whose packages are all installed here (a pip or uv-pip environment)."""
    try:
        metadata = importlib.metadata.metadata("murakumo")
        requires = importlib.metadata.requires("murakumo") or []
    except importlib.metadata.PackageNotFoundError:
        return []
    found = []
    for extra in metadata.get_all("Provides-Extra") or []:
        names = [
            _requirement_name(r)
            for r in requires
            if re.search(rf"extra\s*==\s*['\"]{re.escape(extra)}['\"]", r)
            and "python_version <" not in r  # pyspark only below 3.13: not needed to count it
        ]
        if not names:
            continue
        try:
            for name in names:
                importlib.metadata.distribution(name)
        except importlib.metadata.PackageNotFoundError:
            continue
        found.append(extra)
    return found


def current() -> tuple[list[str], list[str]]:
    """The extras Murakumo has now, and the packages beside it: uv's record when it installed it."""
    receipt = _receipt() if uv_tool() else None
    if receipt is not None:
        return receipt
    return present_extras(), []


def install_command(extras: list[str], packages: list[str]) -> str:
    """The command that adds ``extras`` and ``packages`` to the environment murakumo runs in,
    keeping everything it already has."""
    if os.environ.get("MURAKUMO_LAUNCHER") == "npm":  # started by the npm package, through uvx
        settings = []
        if extras:
            have = [e for e in os.environ.get("MURAKUMO_EXTRAS", "").split(",") if e.strip()]
            settings.append(f'MURAKUMO_EXTRAS="{",".join(sorted(set(have + extras)))}"')
        if packages:
            have = os.environ.get("MURAKUMO_WITH", "").split()
            settings.append(f'MURAKUMO_WITH="{" ".join(sorted(set(have + packages)))}"')
        return f"export {' '.join(settings)}   # then run murakumo again; add it to ~/.zshrc to keep it"
    have_extras, have_packages = current()
    every = sorted(set(have_extras) | set(extras))
    requirement = f'"murakumo[{",".join(every)}]"' if every else "murakumo"
    if uv_tool():
        # --force rebuilds the environment from exactly what is named: so name all of it.
        withs = "".join(f" --with {p}" for p in sorted(set(have_packages) | set(packages)))
        return f"uv tool install --force --python '>=3.11' {requirement}{withs}"
    if installed("pip"):
        return f"pip install {requirement} {' '.join(packages)}".rstrip()
    return f"uv pip install {requirement} {' '.join(packages)}".rstrip()  # a uv-made venv has no pip


def hint(extra: str) -> str:
    """How to add one extra, keeping the rest: for an error that says what is missing."""
    return install_command([extra], [])


__all__ = ["current", "hint", "install_command", "installed", "present_extras", "uv_tool"]
