"""``murakumo import``, ``add``, ``rename`` and ``remove``: change the model from the command line."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import typer
from rich.markup import escape

from murakumo import edit
from murakumo.console import console, fail, print_diagnostics
from murakumo.diagnostics import Diagnostic, Level
from murakumo.importers import SourceImport, import_declared, merge
from murakumo.importers.base import MergeReport, safe_name
from murakumo.importers.database import SourceUnavailable
from murakumo.ir.model import Cardinality, Classification, EntityKind, Layer, SourceType
from murakumo.project import Project, find_root, load_project, save_model
from murakumo.validate import validate_project

import_app = typer.Typer(
    help="Import metadata from dictionaries, databases, files and APIs. "
    "With no subcommand, imports every source in murakumo.yaml that has a from: line.",
    invoke_without_command=True,
)
add_app = typer.Typer(help="Add a source, domain, entity, column or relationship to the model.", no_args_is_help=True)
remove_app = typer.Typer(help="Remove a source, domain, entity or column from the model.", no_args_is_help=True)
rename_app = typer.Typer(
    help="Rename a domain, entity or column, and every reference to it in the model.", no_args_is_help=True
)
move_app = typer.Typer(help="Change the order of an entity's columns.", no_args_is_help=True)

ProjectOption = typer.Option(Path("."), "--project", "-p", help="Project folder, or any folder inside it.")
DryRunOption = typer.Option(False, "--dry-run", help="Show what would change without writing anything.")
PruneOption = typer.Option(False, "--prune", help="Also remove tables and foreign keys the source no longer has.")


def open_project(path: Path) -> Project:
    """Load a project for editing. Refuses if any file failed to load, so nothing is overwritten."""
    root = find_root(path)
    if root is None:
        fail(f"no murakumo.yaml in {path.resolve()} or above; run `murakumo init` first")
        raise typer.Exit(1)
    result = load_project(root)
    blocking = [d for d in result.diagnostics if d.level is Level.ERROR]
    if result.project is None or blocking:
        print_diagnostics(blocking, root)
        fail("fix the errors above before changing the model")
        raise typer.Exit(1)
    return result.project


def finish(project: Project, prune: bool = False, extra: list[Diagnostic] | None = None) -> None:
    """Save, then validate and show what is left to fix."""
    save_model(project, prune=prune)
    diagnostics = (extra or []) + validate_project(project)
    print_diagnostics(diagnostics, project.root)
    errors = sum(d.level is Level.ERROR for d in diagnostics)
    warnings = len(diagnostics) - errors
    if diagnostics:
        console.print(f"Saved. The model has {errors} error(s) and {warnings} warning(s).")
    else:
        console.print("Saved. The model is valid.")


def _guarded(action: Callable[[], list[SourceImport]]) -> list[SourceImport]:
    try:
        return action()
    except (SourceUnavailable, ValueError, OSError) as exc:
        fail(str(exc))
        raise typer.Exit(1) from None


def _print_report(report: MergeReport) -> None:
    lines: list[str] = []
    if report.added_source:
        lines.append(f"[green]+[/green] source {report.source}")
    lines += [f"[green]+[/green] table {name}" for name in report.added]
    lines += [f"[yellow]~[/yellow] {escape(change)}" for change in report.changed]
    lines += [f"[red]-[/red] column {name}" for name in report.removed_columns]
    lines += [f"[red]-[/red] table {name}" for name in report.removed]
    lines += [f"[green]+[/green] relationship {escape(r)}" for r in report.added_relationships]
    lines += [f"[red]-[/red] relationship {escape(r)}" for r in report.removed_relationships]
    lines += [
        f"[dim]?[/dim] table {name} is no longer in the source; kept (use --prune to remove)" for name in report.missing
    ]
    console.print(f"[bold]{report.source}[/bold]: " + ("no changes" if not lines else f"{len(lines)} change(s)"))
    for line in lines:
        console.print(f"  {line}")


def apply_imports(project: Project, imports: list[SourceImport], dry_run: bool, prune: bool) -> None:
    diagnostics: list[Diagnostic] = []
    changed = False
    for imported in imports:
        report = merge(project, imported, prune=prune)
        _print_report(report)
        diagnostics += report.diagnostics
        changed |= report.has_changes
    if any(d.level is Level.ERROR for d in diagnostics) or dry_run:
        print_diagnostics(diagnostics, project.root)
        if dry_run:
            console.print("Dry run: nothing was written.")
        else:
            fail("nothing was written: fix the import errors above")
            raise typer.Exit(1)
        return
    if not changed:
        print_diagnostics(diagnostics, project.root)
        console.print("The model is already up to date.")
        return
    finish(project, prune=prune, extra=diagnostics)


# murakumo import ------------------------------------------------------------------------------


@import_app.callback()
def import_declared_sources(
    ctx: typer.Context,
    project_path: Path = ProjectOption,
    dry_run: bool = DryRunOption,
    prune: bool = PruneOption,
) -> None:
    if ctx.invoked_subcommand is not None:
        return
    project = open_project(project_path)
    declared = [s for s in project.manifest.sources if s.from_]
    if not declared:
        fail("no sources with a from: line in murakumo.yaml; use a subcommand, for example `murakumo import csv`")
        console.print("Run `murakumo import --help` to see them.")
        raise typer.Exit(1)
    imports: list[SourceImport] = []
    for declaration in declared:
        imports += _guarded(lambda d=declaration: import_declared(d, project.root))
    apply_imports(project, imports, dry_run, prune)


def _dictionary(path: Path, source: str | None, sheet: str | None, project_path: Path, dry_run: bool, prune: bool):
    from murakumo.importers.dictionary import import_dictionary

    project = open_project(project_path)
    imports = _guarded(lambda: import_dictionary(path, source=source, sheet=sheet))
    apply_imports(project, imports, dry_run, prune)


@import_app.command("csv")
def import_csv(
    path: Path = typer.Argument(..., exists=True, dir_okay=False, help="The dictionary CSV file."),
    source: str | None = typer.Option(
        None, help="Source name. Defaults to the source_system column, then the file name."
    ),
    project_path: Path = ProjectOption,
    dry_run: bool = DryRunOption,
    prune: bool = PruneOption,
) -> None:
    """Import a data dictionary from a CSV file (one row per column)."""
    _dictionary(path, source, None, project_path, dry_run, prune)


@import_app.command("excel")
def import_excel(
    path: Path = typer.Argument(..., exists=True, dir_okay=False, help="The dictionary workbook (.xlsx)."),
    sheet: str | None = typer.Option(None, help="Read only this sheet. By default every dictionary sheet is read."),
    source: str | None = typer.Option(
        None, help="Source name. Defaults to the source_system column, then the file name."
    ),
    project_path: Path = ProjectOption,
    dry_run: bool = DryRunOption,
    prune: bool = PruneOption,
) -> None:
    """Import a data dictionary from an Excel workbook."""
    _dictionary(path, source, sheet, project_path, dry_run, prune)


@import_app.command("database")
def import_database(
    url: str = typer.Argument(..., help="duckdb:///file.duckdb, postgresql://user@host/db, or env:VARIABLE."),
    source: str = typer.Option(..., help="Name for this source system."),
    schema: list[str] = typer.Option(None, help="Only these schemas. Repeat for several. Default: all."),
    table: list[str] = typer.Option(
        None, "--table", help="Only these tables, as table or schema.table. Repeat for several. Default: all."
    ),
    project_path: Path = ProjectOption,
    dry_run: bool = DryRunOption,
    prune: bool = PruneOption,
) -> None:
    """Read tables, columns, keys and comments from a live database (metadata only, never rows).

    With --table, only those tables are imported, and tables already in the model from this source
    are left as they are.
    """
    from murakumo.importers.database import introspect

    project = open_project(project_path)
    imports = _guarded(
        lambda: [introspect(url, safe_name(source, "source"), schemas=schema or None, tables=table or None)]
    )
    apply_imports(project, imports, dry_run, prune)


@import_app.command("dbt")
def import_dbt(
    folder: Path = typer.Argument(
        ..., exists=True, file_okay=False, help="The dbt project: the folder with dbt_project.yml."
    ),
    project_path: Path = ProjectOption,
    dry_run: bool = DryRunOption,
) -> None:
    """Bring an existing dbt project into the model: its sources, models, keys and relationships,
    and where each column comes from (run `dbt compile` in it first). The dbt project is only read."""
    from murakumo.importers import dbt_project

    project = open_project(project_path)
    try:
        imported = dbt_project.read(folder)
    except dbt_project.DbtImportError as exc:
        fail(str(exc))
        raise typer.Exit(1) from None
    report = dbt_project.apply(project, imported)
    console.print(f"[bold]{imported.name}[/bold] (dbt)")
    for name in report.added_sources:
        console.print(f"  + source {name}")
    for name in report.added:
        console.print(f"  + {name}")
    for name in report.existing:
        console.print(f"  = {name} is already in the model: left as it is")
    if report.skipped:
        console.print(
            f"  {len(report.skipped)} staging model(s) not imported, because Murakumo generates staging itself: "
            + ", ".join(report.skipped[:8])
            + ("..." if len(report.skipped) > 8 else "")
        )
    console.print(
        f"  {report.mapped} column(s) mapped to where they come from, {report.unmapped} left to map, "
        f"{report.relationships} relationship(s)."
    )
    for note in report.notes[:40]:
        console.print(f"  [yellow]to do[/yellow] {escape(note)}")
    if len(report.notes) > 40:
        console.print(f"  ... and {len(report.notes) - 40} more.")
    if dry_run:
        console.print("Dry run: nothing was written.")
        return
    if not (report.added or report.added_sources or report.relationships):
        console.print("The model is already up to date.")
        return
    finish(project)


@import_app.command("odcs")
def import_odcs(
    path: Path = typer.Argument(..., exists=True, dir_okay=False, help="An ODCS v3 data contract (YAML)."),
    source: str | None = typer.Option(None, help="The source its tables come from. Default: the contract's."),
    project_path: Path = ProjectOption,
    dry_run: bool = DryRunOption,
) -> None:
    """Bring in a data contract (ODCS v3) someone sent: a raw table per table it describes, with its
    columns, keys and quality rules. A table already in the model gains what it lacks; what differs
    is listed, not changed."""
    from murakumo import contracts

    project = open_project(project_path)
    try:
        data = contracts.read(path)
        results = contracts.apply(project, data, source)
    except (ValueError, edit.EditError) as exc:
        fail(str(exc))
        raise typer.Exit(1) from None
    console.print(
        f"[bold]{escape(str(data.get('name') or path.name))}[/bold] (ODCS {data.get('apiVersion')}, "
        f"version {data.get('version')})"
    )
    for result in results:
        mark = "+" if result.new else "="
        added = f", {len(result.added)} column(s) added" if result.added and not result.new else ""
        columns = f"{len(result.added)} column(s), " if result.new else ""
        console.print(f"  {mark} {result.entity}: {columns}{result.rules} rule(s){added}")
        for difference in result.different:
            console.print(f"    [yellow]differs[/yellow] {escape(difference)}")
    if dry_run:
        console.print("Dry run: nothing was written.")
        return
    finish(project)


def _in_project(project, location: str) -> str:
    """A path typed from wherever the command runs, or from the project's folder (-p): whichever
    exists. URLs and globs are left as they are."""
    if "://" in location or any(c in location for c in "*?[") or Path(location).exists():
        return location
    inside = project.root / location
    return str(inside) if inside.exists() else location


@import_app.command("file")
def import_file_command(
    location: str = typer.Argument(..., help="Path, glob or https:// URL of a Parquet, CSV or JSON file."),
    source: str = typer.Option(..., help="Source system the file belongs to."),
    name: str | None = typer.Option(None, help="Table name. Defaults to the file name without dates."),
    format: str | None = typer.Option(None, "--format", help="parquet, csv or json, if the extension does not say."),
    project_path: Path = ProjectOption,
    dry_run: bool = DryRunOption,
) -> None:
    """Read a data file's schema and add it as a table."""
    from murakumo.importers.files import import_file

    project = open_project(project_path)
    location = _in_project(project, location)
    imports = _guarded(lambda: [import_file(location, safe_name(source, "source"), name=name, fmt=format)])
    apply_imports(project, imports, dry_run, prune=False)
    declared = any(d.name.lower() == source.lower() for d in project.manifest.sources)
    if not dry_run and not declared and "://" not in location and Path(location).is_file():
        # A file of its own (a reference table): declared, so every build loads it
        from murakumo.sources import SourceError, set_from

        path = Path(location).resolve()
        written = (
            path.relative_to(project.root.resolve()).as_posix()
            if path.is_relative_to(project.root.resolve())
            else str(path)
        )
        try:
            set_from(open_project(project_path), safe_name(source, "source"), f"file:{written}")
            console.print(f"Declared {source} in murakumo.yaml (from: file:{written}): every build loads it.")
        except SourceError:
            pass


@import_app.command("openapi")
def import_openapi_command(
    location: str = typer.Argument(..., help="Path or URL of an OpenAPI (or Swagger 2) document, JSON or YAML."),
    source: str = typer.Option(..., help="Name for this API source."),
    only: list[str] = typer.Option(None, "--schema", help="Only these schemas. Repeat for several."),
    project_path: Path = ProjectOption,
    dry_run: bool = DryRunOption,
    prune: bool = PruneOption,
) -> None:
    """Add one table per object schema in an OpenAPI spec."""
    from murakumo.importers.api import import_openapi

    project = open_project(project_path)
    imports = _guarded(lambda: [import_openapi(location, safe_name(source, "source"), only=only or None)])
    apply_imports(project, imports, dry_run, prune)


@import_app.command("protobuf")
def import_protobuf_command(
    location: str = typer.Argument(..., help="Path of a .proto file, or a folder of them."),
    source: str = typer.Option(..., help="Name for this source."),
    only: list[str] = typer.Option(None, "--message", help="Only these message types. Repeat for several."),
    project_path: Path = ProjectOption,
    dry_run: bool = DryRunOption,
) -> None:
    """Add one raw table per protobuf message type in a .proto file (or every one in a folder); a
    versioned envelope, a oneof of messages, becomes a table per choice."""
    from murakumo.importers.protobuf import import_proto

    project = open_project(project_path)
    imports = _guarded(
        lambda: [import_proto(location, safe_name(source, "source"), only=only or None, root=project.root)]
    )
    apply_imports(project, imports, dry_run, prune=False)


@import_app.command("json")
def import_json_command(
    location: str = typer.Argument(..., help="Path or URL of a sample JSON response."),
    source: str = typer.Option(..., help="Name for this API source."),
    name: str = typer.Option(..., help="Table name for these records."),
    path: str | None = typer.Option(None, "--path", help="Dotted path to the rows, such as data.items or hourly."),
    project_path: Path = ProjectOption,
    dry_run: bool = DryRunOption,
) -> None:
    """Infer a table from a sample JSON response: a list of objects, one object, or columnar arrays."""
    from murakumo.importers.api import import_json

    project = open_project(project_path)
    imports = _guarded(lambda: [import_json(location, safe_name(source, "source"), name, path=path)])
    apply_imports(project, imports, dry_run, prune=False)


# murakumo add / remove ------------------------------------------------------------------------


def _edit(project_path: Path, change: Callable[[Project], str], prune: bool = False) -> None:
    project = open_project(project_path)
    try:
        message = change(project)
    except edit.EditError as exc:
        fail(str(exc))
        raise typer.Exit(1) from None
    console.print(message)
    finish(project, prune=prune)


@add_app.command("source")
def add_source(
    name: str,
    type: SourceType = typer.Option(SourceType.DATABASE, "--type", help="database, file, api, stream or manual."),
    connection: str | None = typer.Option(None, help="Connection string; use env:NAME for anything secret."),
    description: str | None = typer.Option(None),
    project_path: Path = ProjectOption,
) -> None:
    """Add a source system."""
    _edit(project_path, lambda p: f"Added source {edit.add_source(p, name, type, connection, description).name}.")


@add_app.command("domain")
def add_domain(
    name: str,
    owner: str | None = typer.Option(None, help="The team or person responsible for it."),
    description: str | None = typer.Option(None),
    project_path: Path = ProjectOption,
) -> None:
    """Add a domain to project.domains in murakumo.yaml. Put entities in it with --domain."""
    _edit(project_path, lambda p: f"Added domain {edit.add_domain(p, name, owner, description).name}.")


def _schedule_edit(project_path: Path, change: Callable[[Project], str]) -> None:
    from murakumo.schedules import ScheduleError

    def guarded(project: Project) -> str:
        try:
            return change(project)
        except ScheduleError as exc:
            raise edit.EditError(str(exc)) from None

    _edit(project_path, guarded)


@add_app.command("schedule")
def add_schedule(
    name: str,
    cron: str = typer.Option(..., "--cron", help="When it runs, as a cron time: '0 6 * * *' is every day at 06:00."),
    select: list[str] = typer.Option(
        None,
        "--select",
        help="What it refreshes: domain:NAME, layer:NAME, source:NAME or an entity, with + for upstream (+x) or "
        "downstream (x+). Repeat for several. Leave out to refresh everything other schedules do not.",
    ),
    description: str | None = typer.Option(None),
    project_path: Path = ProjectOption,
) -> None:
    """Add a schedule to murakumo.yaml: when part of the project is refreshed."""
    from murakumo.cron import describe
    from murakumo.schedules import add_schedule as add

    def change(project: Project) -> str:
        schedule = add(project, name, cron, select or [], description)
        what = ", ".join(schedule.select) if schedule.select else "everything other schedules do not"
        when = describe(schedule.cron, project.manifest.orchestration.timezone)
        return f"Added schedule {schedule.name}: {what}, {when}."

    _schedule_edit(project_path, change)


@add_app.command("entity")
def add_entity(
    name: str,
    layer: Layer = typer.Option(Layer.RAW, help="raw, staging, intermediate, marts or semantic."),
    kind: EntityKind = typer.Option(EntityKind.TABLE, help="table, fact, dimension, bridge, hub, link, satellite..."),
    source: str | None = typer.Option(None, help="Source system, for raw tables."),
    domain: str | None = typer.Option(None),
    description: str | None = typer.Option(None),
    project_path: Path = ProjectOption,
) -> None:
    """Add an entity (a table). Add its columns with `murakumo add column`."""
    _edit(
        project_path,
        lambda p: f"Added entity {edit.add_entity(p, name, layer, kind, source, domain, description).name}.",
    )


@add_app.command("column")
def add_column(
    entity: str,
    name: str,
    type: str = typer.Argument(..., help="Logical type: string, integer, decimal(10,2), timestamp, money..."),
    primary_key: bool = typer.Option(False, "--pk", help="Part of the primary key (implies not null)."),
    not_null: bool = typer.Option(False, "--not-null"),
    pii: bool = typer.Option(False, "--pii", help="Holds personal data."),
    classification: Classification | None = typer.Option(None),
    description: str | None = typer.Option(None),
    project_path: Path = ProjectOption,
) -> None:
    """Add a column to an entity."""

    def change(project: Project) -> str:
        nullable = False if (not_null or primary_key) else None
        column = edit.add_column(project, entity, name, type, primary_key, nullable, description, pii, classification)
        return f"Added {entity}.{column.name} ({column.type})."

    _edit(project_path, change)


@add_app.command("relationship")
def add_relationship(
    from_entity: str = typer.Argument(..., metavar="FROM", help="The entity holding the foreign key."),
    to_entity: str = typer.Argument(..., metavar="TO", help="The entity it points to."),
    on: list[str] = typer.Option(..., "--on", help="Join as from_column=to_column. Repeat for composite keys."),
    cardinality: Cardinality = typer.Option(Cardinality.MANY_TO_ONE),
    name: str | None = typer.Option(None),
    optional: bool = typer.Option(False, "--optional", help="A row may have no match."),
    role: str | None = typer.Option(None, help="Tells apart two links between the same tables."),
    project_path: Path = ProjectOption,
) -> None:
    """Add a relationship between two entities."""

    def change(project: Project) -> str:
        keys = [edit.parse_join(text) for text in on]
        rel = edit.add_relationship(project, from_entity, to_entity, keys, cardinality, name, optional, role)
        return f"Added relationship {rel.from_} -> {rel.to}."

    _edit(project_path, change)


@remove_app.command("entity")
def remove_entity(name: str, project_path: Path = ProjectOption) -> None:
    """Remove an entity, its file and the relationships that use it."""

    def change(project: Project) -> str:
        removed = edit.remove_entity(project, name)
        extra = f" and {len(removed)} relationship(s)" if removed else ""
        return f"Removed {name}{extra}."

    _edit(project_path, change, prune=True)


@remove_app.command("column")
def remove_column(entity: str, name: str, project_path: Path = ProjectOption) -> None:
    """Remove a column from an entity."""
    _edit(project_path, lambda p: f"Removed {entity}.{edit.remove_column(p, entity, name).name}.")


@remove_app.command("source")
def remove_source(name: str, project_path: Path = ProjectOption) -> None:
    """Remove a source that has no tables: its entry in murakumo.yaml and its file in model/sources/."""
    from murakumo import sources

    def change(project: Project) -> str:
        try:
            return f"Removed source {sources.remove_source(project, name)}."
        except sources.SourceError as exc:
            raise edit.EditError(str(exc)) from None

    _edit(project_path, change, prune=True)


@remove_app.command("schedule")
def remove_schedule(name: str, project_path: Path = ProjectOption) -> None:
    """Remove a schedule from murakumo.yaml."""
    from murakumo.schedules import remove_schedule as remove

    _schedule_edit(project_path, lambda p: f"Removed schedule {remove(p, name).name}.")


@remove_app.command("domain")
def remove_domain(name: str, project_path: Path = ProjectOption) -> None:
    """Remove a domain that no entity uses."""
    _edit(project_path, lambda p: f"Removed domain {edit.remove_domain(p, name).name}.")


@rename_app.command("schedule")
def rename_schedule(name: str, new_name: str, project_path: Path = ProjectOption) -> None:
    """Rename a schedule (and its dbt selector and pipelines, on the next generate)."""
    from murakumo.schedules import update_schedule

    _schedule_edit(
        project_path, lambda p: f"Renamed schedule {name} to {update_schedule(p, name, {'name': new_name}).name}."
    )


@rename_app.command("domain")
def rename_domain(name: str, new_name: str, project_path: Path = ProjectOption) -> None:
    """Rename a domain, and move every entity in it to the new name."""

    def change(project: Project) -> str:
        count = len(edit.domain_usage(project, name))
        renamed = edit.update_domain(project, name, {"name": new_name})
        return f"Renamed domain {name} to {renamed.name} ({count} entities)."

    _edit(project_path, change)


@rename_app.command("entity")
def rename_entity(name: str, new_name: str, project_path: Path = ProjectOption) -> None:
    """Rename an entity. Relationships, mappings and metrics that use it follow, and so does its file."""
    _edit(project_path, lambda p: f"Renamed {name} to {edit.rename_entity(p, name, new_name).name}.", prune=True)


@rename_app.command("column")
def rename_column(entity: str, name: str, new_name: str, project_path: Path = ProjectOption) -> None:
    """Rename a column. Keys, grain, tests, mappings and relationships that use it follow."""
    _edit(
        project_path,
        lambda p: f"Renamed {entity}.{name} to {edit.rename_column(p, entity, name, new_name).name}.",
    )


@move_app.command("column")
def move_column(
    entity: str,
    name: str,
    after: str | None = typer.Option(None, "--after", help="Put it straight after this column."),
    before: str | None = typer.Option(None, "--before", help="Put it straight before this column."),
    project_path: Path = ProjectOption,
) -> None:
    """Move a column. With neither --after nor --before, it moves to the start.

    Generated tables and models list columns in this order. Tables that already exist keep theirs:
    no warehouse reorders columns in place, and nothing needs to read them by position.
    """

    def change(project: Project) -> str:
        moved = edit.move_column(project, entity, name, after, before)
        return f"{moved.name}: {', '.join(a.name for a in moved.attributes)}"

    _edit(project_path, change)


def lineage_command(
    target: str = typer.Argument(..., metavar="ENTITY[.COLUMN]", help="A column, or a whole entity."),
    down: bool = typer.Option(False, "--down", help="Show what the column feeds instead of where it comes from."),
    output: str = typer.Option("tree", "--format", help="tree or json."),
    project_path: Path = ProjectOption,
) -> None:
    """Show where a column comes from (or, with --down, what uses it), column by column."""
    import json

    from rich.tree import Tree

    from murakumo.lineage import build_lineage, resolve_ref, trace

    project = open_project(project_path)
    try:
        entity, column = resolve_ref(project, target)
    except ValueError as exc:
        fail(str(exc))
        raise typer.Exit(1) from None
    lineage = build_lineage(project)
    if output == "json":
        typer.echo(json.dumps(trace(project, entity, column, lineage), indent=2))
        return

    links = lineage.downstream if down else lineage.upstream

    def label(ref: tuple[str, str], expression: str | None = None) -> str:
        layer = lineage.layers.get(ref[0], "")
        text = f"[bold]{escape(ref[0])}[/bold].{escape(ref[1])} [dim]{layer}[/dim]"
        return text + (f"  [cyan]{escape(expression)}[/cyan]" if expression else "")

    def grow(tree: Tree, ref: tuple[str, str], path: set) -> None:
        for flow in links.get(ref, []):
            nxt = flow.target if down else flow.source
            # The expression belongs to the column it calculates: the target of the flow.
            shown = flow.expression if (down and flow.expression) else None
            branch = tree.add(label(nxt, shown))
            if nxt in path:
                branch.add("[dim](loops back)[/dim]")
                continue
            grow(branch, nxt, path | {nxt})

    columns = [column] if column else lineage.columns.get(entity, [])
    for name in columns:
        ref = (entity, name)
        expression = None if down else next((f.expression for f in links.get(ref, []) if f.expression), None)
        tree = Tree(label(ref, expression))
        grow(tree, ref, {ref})
        if not tree.children:
            tree.add(
                "[dim]" + ("nothing uses it" if down else "no mapping: a source column, or not mapped yet") + "[/dim]"
            )
        console.print(tree)


def schedules_command(
    project_path: Path = ProjectOption,
    timezone: str | None = typer.Option(None, "--timezone", help="Set the time zone schedules run in, such as UTC."),
) -> None:
    """List the schedules: when each runs, its next runs, and what it refreshes."""
    from rich.table import Table

    from murakumo.schedules import ScheduleError, set_timezone, summary

    project = open_project(project_path)
    if timezone:
        try:
            set_timezone(project, timezone)
        except ScheduleError as exc:
            fail(str(exc))
            raise typer.Exit(1) from None
        console.print(f"Schedules now run in {timezone}.")
    info = summary(project)
    if info["implicit"]:
        console.print("No schedules in murakumo.yaml, so everything is refreshed once a day:")
    table = Table(box=None, pad_edge=False)
    for column in ("Schedule", "When", "Next run", "Refreshes"):
        table.add_column(column)
    for row in info["schedules"]:
        names = row["entities"]
        tables = f"{len(names)}: " + ", ".join(names[:3]) + (", ..." if len(names) > 3 else "") if names else "nothing"
        next_run = row["next_runs"][0][:16].replace("T", " ") if row["next_runs"] else ""
        table.add_row(row["name"], row["when"], next_run, tables)
    console.print(table)
    console.print("[dim]Add one with `murakumo add schedule NAME --cron '0 6 * * *' --select domain:sales`.[/dim]")
