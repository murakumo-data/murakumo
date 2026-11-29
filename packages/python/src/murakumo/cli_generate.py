"""``murakumo generate``, ``migrate``, ``verify`` and ``build``."""

from __future__ import annotations

from pathlib import Path

import typer
from rich.markup import escape

from murakumo.cli_model import ProjectOption, open_project
from murakumo.console import console, fail, print_diagnostics
from murakumo.diagnostics import Level
from murakumo.generate import GENERATED_DIR, compare, generate, write
from murakumo.manifest import Warehouse
from murakumo.migrate import MIGRATIONS_DIR, plan_migration, render, write_migration
from murakumo.validate import validate_project

WarehouseOption = typer.Option(None, "--warehouse", help="Generate for this warehouse instead of the manifest's.")


def generate_command(
    project_path: Path = ProjectOption,
    check: bool = typer.Option(False, "--check", help="Write nothing; fail if generated/ is out of date (for CI)."),
    warehouse: Warehouse | None = WarehouseOption,
) -> None:
    """Compile the model into generated/: a dbt project and DDL."""
    project = open_project(project_path)
    problems = validate_project(project)
    if any(d.level is Level.ERROR for d in problems):
        print_diagnostics([d for d in problems if d.level is Level.ERROR], project.root)
        fail("the model has errors; fix them (see `murakumo validate`) before generating")
        raise typer.Exit(1)

    output = generate(project, warehouse)
    print_diagnostics(output.diagnostics, project.root)
    if any(d.level is Level.ERROR for d in output.diagnostics):
        console.print("[yellow]Entities with errors were skipped; the rest was generated.[/yellow]")

    if check:
        changes = compare(output, project.root)
        if changes.any:
            for path in changes.added + changes.changed + changes.removed:
                console.print(f"  out of date: {GENERATED_DIR}/{path}")
            fail("generated/ is out of date; run `murakumo generate` and commit the result")
            raise typer.Exit(1)
        console.print(f"generated/ is up to date ({len(output.files)} files).")
        return

    changes = write(output, project.root)
    plan = output.plan
    staging = sum(m.layer == "staging" for m in plan.models)
    console.print(
        f"Generated {len(output.files)} files for {plan.target.warehouse.value}: "
        f"{staging} staging and {len(plan.models) - staging} modelled dbt models, "
        f"{len(plan.snapshots)} snapshot(s), and DDL."
    )
    if changes.any:
        console.print(f"  {len(changes.added)} added, {len(changes.changed)} changed, {len(changes.removed)} removed")
    else:
        console.print("  No changes.")
    for path in changes.edited_by_hand:
        console.print(f"  [yellow]overwrote hand edits in {GENERATED_DIR}/{path}[/yellow]; put custom code in custom/")


def migrate_command(
    project_path: Path = ProjectOption,
    name: str | None = typer.Option(None, "--name", help="Name the migration file, e.g. split_customer_name."),
    check: bool = typer.Option(False, "--check", help="Write nothing; fail if the model needs a migration (for CI)."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Print the migration instead of writing it."),
    warehouse: Warehouse | None = WarehouseOption,
    apply: bool = typer.Option(
        False, "--apply", help="Run the migration files the warehouse has not run yet, instead of writing one."
    ),
    prefix: str = typer.Option("", "--prefix", help="With --apply: run them on the schemas under this prefix."),
    environment: str | None = typer.Option(
        None, "--env", help="With --apply: the environment (its database). Default: your own."
    ),
    mark_applied: bool = typer.Option(
        False, "--mark-applied", help="With --apply: record them as run without running them (tables changed by hand)."
    ),
) -> None:
    """Write the next migration: ALTER statements for tables that keep data, from what changed in the model.

    With --apply, run the migrations the warehouse has not run yet instead, recording each in
    audit.murakumo_migrations; with --prefix, on a personal, pull-request or cloned environment.
    """
    project = open_project(project_path)
    if apply:
        _apply_migrations(project, warehouse, prefix, mark_applied, environment)
        return
    problems = validate_project(project)
    if any(d.level is Level.ERROR for d in problems):
        print_diagnostics([d for d in problems if d.level is Level.ERROR], project.root)
        fail("the model has errors; fix them (see `murakumo validate`) before writing a migration")
        raise typer.Exit(1)

    pending = plan_migration(project, warehouse)
    if name:
        pending.title = name
    where = f"{MIGRATIONS_DIR}/{pending.warehouse.value}"
    if check:
        if pending.baseline:
            console.print(f"No migrations in {where}; nothing to check.")
        elif pending.changes:
            for change in pending.changes:
                console.print(f"  needs a migration: {escape(change.summary)}")
            fail("the model changed since the last migration; run `murakumo migrate` and commit the result")
            raise typer.Exit(1)
        else:
            console.print(f"{where} is up to date.")
        return
    for note in pending.notes:
        console.print(f"  [dim]note: {escape(note)}[/dim]")
    if not pending.changes and not pending.baseline:
        console.print("No changes to tables that keep data; no migration needed.")
        return
    if dry_run:
        typer.echo(render(pending), nl=False)
        return
    path = write_migration(project, pending)
    console.print(f"Wrote {path.relative_to(project.root)} ({len(pending.changes)} change(s)).")
    for change in pending.changes:
        marker = "[yellow]![/yellow]" if change.destructive else "-"
        console.print(f"  {marker} {escape(change.summary)}")
    if any(c.destructive for c in pending.changes):
        console.print("[yellow]Statements that would lose data are commented out; review them.[/yellow]")


def _data_files(project, data: list[str] | None) -> dict[str, str]:
    files: dict[str, str] = {}
    for item in data or []:
        table, sep, location = (part.strip() for part in item.partition("="))
        if not sep or not table or not location:
            fail(f"cannot read --data {item!r}; write TABLE=PATH")
            raise typer.Exit(1)
        entity = project.model.entity(table.rsplit(".", 1)[-1])
        if entity is None or entity.layer.value != "raw":
            fail(f"--data {table}: no raw table of that name in the model")
            raise typer.Exit(1)
        files[table] = location
    return files


def _report(result, files: dict[str, str]) -> None:
    for table, (new, known) in sorted(getattr(result, "files", {}).items()):
        if not new:
            console.print(f"  {table}: nothing new ({known} file(s) already loaded)")
    for table, count in sorted(result.loaded.items()):
        source = {k.lower(): v for k, v in files.items()}.get(table.lower())
        new, known = getattr(result, "files", {}).get(table, (0, 0))
        mode = getattr(result, "modes", {}).get(table)
        how = f"from {source}" if source else "synthetic"
        if source and (new > 1 or known):
            how += f": {new} new file(s)" + (f", {known} already loaded" if known else "")
        if mode and mode != "append":
            how += f"; {'replaced the table' if mode == 'full' else 'merged by key'}"
        console.print(f"  loaded {table}: {count} rows ({how})")
        refused, why = getattr(result, "rejected", {}).get(table, (0, None))
        if refused:
            console.print(
                f"  [yellow]{refused} row(s) of {table} rejected[/yellow]: {why or 'they did not fit the columns'}"
                " (counted in audit.row_counts)",
                markup=True,
            )
    for node in result.nodes:
        if node.status not in ("success", "pass"):
            colour = "yellow" if node.status == "warn" else "red"
            detail = f" ({node.failures} failing rows)" if node.failures else ""
            console.print(f"  [{colour}]{node.status}[/{colour}] {node.kind} {node.name}{detail}")
            if getattr(node, "explanation", None):
                console.print(f"      {escape(node.explanation)}")
            elif node.message and node.status not in ("warn",):
                console.print(f"      {escape(node.message.strip().splitlines()[0][:300])}")


def verify_command(
    project_path: Path = ProjectOption,
    rows: int = typer.Option(200, help="Synthetic rows per raw table."),
    data: list[str] = typer.Option(
        None, "--data", help="Load a real file into a raw table: TABLE=PATH_OR_URL. Repeat for several."
    ),
    landed: bool = typer.Option(
        False, "--landed", help="Load what each fetched table has landed (the real data), instead of made-up rows."
    ),
    limit: int | None = typer.Option(None, help="Load at most this many rows from each --data file."),
    keep: Path | None = typer.Option(None, help="Keep the build folder here, to inspect the project and database."),
    once: bool = typer.Option(False, "--once", help="Build once; skip the second, incremental build."),
    changed_since: str | None = typer.Option(
        None,
        "--changed-since",
        help="Build only what changed in the model since this branch, tag or commit, and what that reaches.",
    ),
    warehouse: Warehouse = typer.Option(
        Warehouse.DUCKDB,
        "--warehouse",
        help="duckdb (local, the default), or any other warehouse: it reads the variables its dbt profile reads.",
    ),
    keep_tables: bool = typer.Option(
        False, "--keep-tables", help="On Snowflake, keep the run's schemas instead of dropping them."
    ),
) -> None:
    """Build the generated dbt project and run every test, twice: on DuckDB, or on Snowflake."""
    from murakumo.generate.verify import verify
    from murakumo.importers.database import SourceUnavailable

    project = open_project(project_path)
    problems = validate_project(project)
    if any(d.level is Level.ERROR for d in problems):
        print_diagnostics([d for d in problems if d.level is Level.ERROR], project.root)
        fail("the model has errors; fix them before verifying")
        raise typer.Exit(1)
    files = _data_files(project, data)
    if landed:
        from murakumo.ingest import landed as landed_files

        found = landed_files(project)
        if not found:
            fail("nothing has landed yet: fetch the sources first (murakumo ingest)")
            raise typer.Exit(1)
        files = {**found, **files}
        console.print(f"Verifying on what {len(found)} table(s) have landed; the rest get made-up rows.")
    select = None
    if changed_since:
        from murakumo import slim

        try:
            chosen = slim.changed_since(project, changed_since)
        except slim.SlimError as exc:
            fail(str(exc))
            raise typer.Exit(1) from None
        if chosen.nothing:
            console.print(
                f"[green]verified[/green]: the model has not changed since {changed_since}; nothing to build."
            )
            return
        if chosen.everything:
            console.print(f"Building everything: {chosen.why}.")
        else:
            select = chosen.select
            console.print(
                f"Changed since {changed_since}, or built from what changed: {', '.join(chosen.tables)}. "
                "Building those, and what they are built from."
            )

    with console.status(f"Generating for {warehouse.value}, loading raw tables and running dbt build..."):
        try:
            result = verify(
                project,
                rows=rows,
                data=files,
                limit=limit,
                keep=keep,
                rerun=not once,
                warehouse=warehouse,
                keep_tables=keep_tables,
                select=select,
            )
        except SourceUnavailable as exc:
            fail(str(exc))
            raise typer.Exit(1) from None

    _report(result, files)
    if result.error:
        fail(result.error)
        raise typer.Exit(1)
    models = result.count("model") + result.count("snapshot")
    tests = result.count("test")
    passed = result.count("test", "pass")
    summary = f"{models} models and snapshots built, {passed}/{tests} tests passed"
    if result.rerun is not None:
        summary += ", incremental rebuild " + ("passed" if result.rerun else "failed")
    summary += f" on {result.warehouse}"
    if not changed_since:  # the steps say whether the whole model last verified
        from murakumo.next_steps import record_verify

        failed = [n.name for n in result.nodes if n.kind == "test" and n.status not in ("pass", "success", "warn")]
        record_verify(project.root, result.ok, passed, tests, failed, result.warehouse)
    if result.ok:
        console.print(f"[green]verified[/green]: {summary}.")
    else:
        console.print(f"[red]failed[/red]: {summary}.")
        if passed < tests:
            made_up = not files
            console.print(
                "  Everything built; the checks above found rows that break the model's rules. "
                + (
                    "These rows are made up to fit the model, so a failure means the model contradicts itself "
                    "(most often a relationship drawn the wrong way round). "
                    if made_up
                    else ""
                )
                + "Fix it in the model (canvas: Problems), then verify again."
            )
    if keep:
        console.print(f"dbt project kept in {keep}.")
    if result.location and (keep_tables or warehouse is Warehouse.DUCKDB):
        console.print(f"Tables kept in {result.location}.")
    if not result.ok:
        raise typer.Exit(1)


def build_command(
    project_path: Path = ProjectOption,
    environment: str | None = typer.Option(
        None, "--env", help="Environment to build (its schemas and profile). Defaults to the first in murakumo.yaml."
    ),
    sample: int = typer.Option(0, help="Load this many synthetic rows into raw tables that are still empty."),
    data: list[str] = typer.Option(
        None, "--data", help="Load a real file into a raw table: TABLE=PATH_OR_URL. Repeat for several."
    ),
    limit: int | None = typer.Option(None, help="Load at most this many rows from each --data file."),
    warehouse: Warehouse | None = typer.Option(None, "--warehouse", help="Defaults to the project's warehouse."),
    schedule: str | None = typer.Option(
        None, "--schedule", help="Build only what this schedule refreshes, as its orchestrator would."
    ),
    prefix: str | None = typer.Option(
        None,
        "--prefix",
        help="Build into the schemas under this prefix, such as pr_42_. On a shared warehouse, dev builds go "
        "to dev_<your name>_ by default.",
    ),
    run_date: str | None = typer.Option(
        None, "--run-date", help="The day cumulative tables add (YYYY-MM-DD). Default: the latest day with data."
    ),
    ingest: bool = typer.Option(
        False, "--ingest", help="Fetch what is new from the sources first, and load everything that has landed."
    ),
    raw_only: bool = typer.Option(
        False,
        "--raw-only",
        help="Create and load the raw tables, and stop: no dbt. The cheapest build, to explore the data before "
        "modelling it.",
    ),
) -> None:
    """Build the project into the warehouse and keep it: raw tables, then every dbt model and test.

    Unlike `verify`, nothing is dropped afterwards; the tables are there to query. With --raw-only,
    only the raw tables are created and loaded, so they can be queried before anything is modelled.
    """
    from murakumo.generate.verify import build
    from murakumo.importers.database import SourceUnavailable

    project = open_project(project_path)
    problems = validate_project(project)
    if any(d.level is Level.ERROR for d in problems):
        print_diagnostics([d for d in problems if d.level is Level.ERROR], project.root)
        fail("the model has errors; fix them before building")
        raise typer.Exit(1)
    files = _data_files(project, data)
    from murakumo.ingest import reference_files

    files = {**reference_files(project), **files}  # reference files of their own: loaded every build, once each
    if ingest:
        from murakumo import ingest as ingesting

        try:
            with console.status("Fetching what is new from the sources..."):
                fetched = ingesting.run(project)
        except ingesting.IngestError as exc:
            fail(str(exc))
            raise typer.Exit(1) from None
        for item in fetched:
            if item.error:
                fail(f"{item.source}: {item.error}")
                raise typer.Exit(1)
            for name, (count, landed_files) in item.tables.items():
                console.print(f"  fetched {item.source}.{name}: {count} new, {len(landed_files)} file(s) landed")
        for declaration, name in ingesting.missing_tables(project):
            console.print(
                f"  [yellow]{declaration.name}.{name} was fetched but is not on the canvas: not loaded[/yellow]"
            )
        files = {**ingesting.landed(project), **files}
    if warehouse in (None, project.manifest.targets.warehouse.type) and compare(generate(project), project.root).any:
        console.print(
            f"[yellow]![/yellow] {GENERATED_DIR}/ is out of date with the model; building the model as it is now. "
            "Run [bold]murakumo generate[/bold] to bring the files in line."
        )
    if (project.root / MIGRATIONS_DIR).is_dir():
        pending = plan_migration(project, warehouse)
        if pending.changes:
            console.print(
                f"[yellow]![/yellow] {len(pending.changes)} table change(s) have no migration yet. Existing raw "
                "tables keep their old shape until you run [bold]murakumo migrate[/bold] and apply the SQL."
            )

    from murakumo.environments import EnvError, placement_for

    chosen = Warehouse(warehouse or project.manifest.targets.warehouse.type)
    target = chosen.value
    try:
        placement = placement_for(project, environment, chosen, prefix)
    except EnvError as exc:
        fail(str(exc))
        raise typer.Exit(1) from None
    console.print(f"Building {placement.describe()}.")
    doing = "loading the raw tables" if raw_only else "raw tables, then dbt build"
    with console.status(f"Building on {target}: {doing}..."):
        try:
            result = build(
                project,
                warehouse,
                environment,
                data=files,
                limit=limit,
                sample=sample,
                schedule=schedule,
                schema_prefix=prefix,
                dbt_vars={"run_date": run_date} if run_date else None,
                load_only=raw_only,
            )
        except SourceUnavailable as exc:
            fail(str(exc))
            raise typer.Exit(1) from None

    if raw_only:
        _report(result, files)
        if result.error:
            fail(result.error)
            raise typer.Exit(1)
        console.print(
            f"[green]loaded[/green]: the raw tables are in {result.location}. Query them with "
            "[bold]murakumo query[/bold] or the canvas's Query panel, preview a model with "
            "[bold]murakumo preview TABLE[/bold], then build the rest with [bold]murakumo build[/bold]."
        )
        return

    for breach in result.breaches:
        mark = "[red]error[/red]" if breach["level"] == "error" else "[yellow]warn[/yellow] "
        console.print(f"  {mark} contract {breach['table']}: {escape(breach['message'])}")
    _report(result, files)
    if result.published:
        console.print("  audited in the wap_ schemas, then published: every test passed there first")
    if result.skipped:
        console.print(f"  kept the rows already in {', '.join(sorted(result.skipped))} (no sample added)")
    if result.error:
        fail(result.error)
        raise typer.Exit(1)
    models = result.count("model") + result.count("snapshot")
    tests = result.count("test")
    passed = result.count("test", "pass")
    summary = f"{models} models and snapshots, {passed}/{tests} tests passed"
    colour, word = ("green", "built") if result.ok else ("red", "failed")
    console.print(f"[{colour}]{word}[/{colour}]: {summary}. Tables are in {result.location}.")
    if not result.ok:
        raise typer.Exit(1)


def export_command(
    what: str = typer.Argument("sql", help="What to export: sql, the project as plain SQL scripts."),
    project_path: Path = ProjectOption,
    warehouse: Warehouse | None = WarehouseOption,
    out: Path | None = typer.Option(None, "--out", help="Folder to write to. Default: export/sql/<warehouse>."),
) -> None:
    """Export the project as plain SQL: scripts that build it without dbt, in order, with tests as queries.

    Set `plain_sql: true` under generation in murakumo.yaml to keep them in generated/sql/ instead,
    written (and checked) with everything else.
    """
    from murakumo.generate import export_sql

    if what != "sql":
        fail(f"cannot export {what!r}; `murakumo export sql` is the one there is")
        raise typer.Exit(1)
    project = open_project(project_path)
    problems = validate_project(project)
    if any(d.level is Level.ERROR for d in problems):
        print_diagnostics([d for d in problems if d.level is Level.ERROR], project.root)
        fail("the model has errors; fix them before exporting")
        raise typer.Exit(1)
    output = generate(project, warehouse)
    files = export_sql(output.plan, output.files)
    folder = out or project.root / "export" / "sql" / output.plan.target.warehouse.value
    folder.mkdir(parents=True, exist_ok=True)
    for stale in folder.rglob("*.sql"):
        stale.unlink()
    for path, content in files.items():
        target = folder / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    scripts = sum(1 for p in files if p.endswith(".sql") and "/" not in p)
    tests = sum(1 for p in files if p.startswith("tests/"))
    shown = folder.relative_to(project.root) if folder.is_relative_to(project.root) else folder
    console.print(f"Wrote {scripts} scripts and {tests} test files to {shown}/. README.md there says how to run them.")


def docs_command(
    project_path: Path = ProjectOption,
    open_browser: bool = typer.Option(True, "--open/--no-open", help="Open the page in the browser."),
) -> None:
    """Show the pipeline docs: tables, columns, lineage, schedules and sources, on one page.

    `murakumo generate` keeps the same page in generated/docs/index.html, for committing; this
    shows it as the model is now, without writing anything to the project.
    """
    import tempfile
    import webbrowser

    from murakumo.generate import docs
    from murakumo.generate.plan import build_plan
    from murakumo.generate.targets import target_for

    project = open_project(project_path)
    plan = build_plan(project, target_for(project.manifest.targets.warehouse.type))
    folder = Path(tempfile.gettempdir()) / "murakumo-docs" / project.manifest.project.name
    folder.mkdir(parents=True, exist_ok=True)
    page = folder / "index.html"
    page.write_text(docs.html(project, plan), encoding="utf-8")
    console.print(f"Docs: {page}")
    if open_browser:
        webbrowser.open(page.as_uri())


def next_command(
    project_path: Path = ProjectOption,
    environment: str | None = typer.Option(None, "--env", help="The environment to look at; yours by default."),
    offline: bool = typer.Option(False, "--offline", help="Do not ask the warehouse what is loaded and built."),
) -> None:
    """What to do next: each step from a new project to one that runs on its own, checked against
    this project, with the canvas action and the command for it."""
    from murakumo import next_steps

    project = open_project(project_path)
    found = next_steps.steps(project, environment, live=not offline)
    marks = {
        "done": "[green]✓[/green]",
        "next": "[bold yellow]→[/bold yellow]",
        "todo": "[dim]○[/dim]",
        "optional": "[dim]·[/dim]",
    }
    for number, step in enumerate(found, 1):
        title = f"[bold]{escape(step.title)}[/bold]" if step.status == "next" else escape(step.title)
        console.print(f"{marks[step.status]} {number}. {title}  [dim]{escape(step.detail)}[/dim]")
        if step.status in ("next", "todo"):
            for problem in step.problems[:5]:
                console.print(f"     [yellow]![/yellow] {escape(problem)}")
        if step.status == "next":
            console.print(f"     {escape(step.why)}")
            console.print(f"     canvas:   {escape(step.canvas)}")
            console.print(f"     terminal: [bold]{escape(step.command)}[/bold]")
    if all(s.status in ("done", "optional") for s in found):
        console.print("[green]All set.[/green] It fetches, loads, builds and checks; schedule it to run on its own.")


def guide_command(
    project_path: Path = ProjectOption,
    check: bool = typer.Option(
        False, "--check", help="Rebuild the project from the guide's SQL alone, on DuckDB, and compare it with a build."
    ),
    rows: int = typer.Option(50, "--rows", help="--check: sample rows per raw table."),
    open_browser: bool = typer.Option(False, "--open", help="Open the guide's page in the browser."),
) -> None:
    """The replication guide: every step to rebuild the platform by hand, without Murakumo.

    Writes generated/guide/: a chapter per part of the platform (accounts, sources, raw tables,
    every model, schedules, CI, the data dictionary and the decisions log), with the SQL and
    commands in full, and the scripts they run. `murakumo generate` keeps it up to date too.
    """
    import webbrowser

    from murakumo.generate import replication

    project = open_project(project_path)
    if check:
        from murakumo.generate.rebuild import check as rebuild

        console.print("Rebuilding from the guide alone, on DuckDB, then with Murakumo, twice over...")
        result = rebuild(project, rows=rows)
        if result.error:
            fail(result.error)
            raise typer.Exit(1)
        for name, guided, built in result.mismatched:
            console.print(f"  [red]differs[/red] {name}: the guide built {guided}, Murakumo {built} (rows, checksum)")
        for test, failing in result.failed_tests:
            console.print(f"  [red]test failed[/red] {escape(test)}: {failing} row(s)")
        for name, before, after in result.changed_on_rerun:
            console.print(f"  [red]not safe to run again[/red] {name}: {before} then {after}")
        if not result.ok:
            fail("the guide does not rebuild the project as Murakumo does")
            raise typer.Exit(1)
        tables = len({name.split(" (run ")[0] for name, _, _ in result.tables})
        console.print(
            f"[green]The guide rebuilds the project:[/green] all {tables} tables match a Murakumo build, in rows "
            f"and values, after each of {result.rounds} runs of new files; every test passes, and running it again "
            f"changes nothing ({result.scripts} scripts run)."
        )
        return

    output = generate(project)
    folder = project.root / GENERATED_DIR
    files = {p: c for p, c in output.files.items() if p.startswith(f"{replication.FOLDER}/")}
    if not project.manifest.generation.guide:
        files = {
            f"{replication.FOLDER}/{p}": c for p, c in replication.render(project, output.plan, output.files).items()
        }
        files = {p.split("/", 1)[1]: c for p, c in files.items()}
    for path, content in files.items():
        target = folder / path
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists() or target.read_text(encoding="utf-8") != content:
            target.write_text(content, encoding="utf-8")
    chapters = replication.chapters(project, output.plan, output.files)
    for chapter in chapters:
        console.print(f"  {chapter.number:>2}. {chapter.title} ({len(chapter.steps)} step(s))")
    steps = sum(len(c.steps) for c in chapters)
    page = folder / replication.FOLDER / "index.html"
    console.print(f"The guide: {GENERATED_DIR}/{replication.FOLDER}/README.md, {steps} steps; one page: {page}")
    if open_browser:
        webbrowser.open(page.as_uri())


def ci_command(
    project_path: Path = ProjectOption,
    provider: str = typer.Option("github", "--provider", help="github (GitHub Actions) or gitlab."),
    deploy: bool = typer.Option(
        False, "--deploy", help="Also build production on pushes to main, after approval, with the CI's secrets."
    ),
    preview: bool = typer.Option(
        False,
        "--preview",
        help="Also build each pull request on a clone of production, with its new migrations (Snowflake).",
    ),
    force: bool = typer.Option(False, "--force", help="Replace a CI file that has changes of its own."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Print the file instead of writing it."),
    run: bool = typer.Option(False, "--run", help="Run the CI's checks here instead, one after another."),
) -> None:
    """Write a CI workflow that checks every change: validate, generate --check, migrate --check, verify.

    The file goes at the root of the git repository. Once written it is yours: Murakumo will not
    overwrite changes you make to it without --force, and shows the difference instead.
    """
    from murakumo import ci

    project = open_project(project_path)
    if run:
        result = ci.run_checks(project.root, ci.Run())
        for step in result.steps:
            mark = "[green]✓[/green]" if step.state == "passed" else "[red]✗[/red]"
            console.print(f"{mark} {step.name}  [dim]{step.command}[/dim]")
            if step.state == "failed":
                console.print(escape(step.output))
        if any(s.state == "failed" for s in result.steps):
            raise typer.Exit(1)
        return
    try:
        info = ci.status(project, provider, deploy, preview)
    except ci.CIError as exc:
        fail(str(exc))
        raise typer.Exit(1) from None
    if dry_run:
        typer.echo(info["content"], nl=False)
        return
    if deploy and not info["deploy_possible"]:
        console.print(
            "[yellow]![/yellow] The project builds into a DuckDB file, so there is no production to deploy to."
        )
    if info["state"] == "differs" and not force:
        typer.echo(info["diff"], nl=False)
        fail(f"{info['file']} has changes of its own (above); keep them, or replace it with --force")
        raise typer.Exit(1)
    if info["state"] == "current":
        console.print(f"{info['file']} is up to date.")
        return
    if preview and not info["preview_possible"]:
        console.print("[yellow]![/yellow] Pull-request previews clone production, which needs Snowflake; left out.")
    ci.write(project, provider, deploy, force=True, preview=preview)
    console.print(f"Wrote {info['file']} in {info['repository']}. Commit it, and the checks run on every push.")
    if deploy and info["deploy_possible"]:
        where = "Settings → Secrets and variables → Actions" if provider == "github" else "Settings → CI/CD → Variables"
        console.print(
            f"Add the warehouse credentials as secrets ({where}), "
            "and reviewers to each environment you want approved (prod, say)."
        )
    if not info["in_git"]:
        console.print("[yellow]![/yellow] The project is not in a git repository yet: run `git init` first.")


def _apply_migrations(project, warehouse, prefix: str, mark_applied: bool, environment: str | None = None) -> None:
    from murakumo.environments import EnvError, connect, placement_for
    from murakumo.migrate import apply_migrations

    try:
        placement = placement_for(
            project, environment, Warehouse(warehouse or project.manifest.targets.warehouse.type), prefix or None
        )
        connection = connect(project, warehouse, database=placement.database, environment=placement.environment)
    except EnvError as exc:
        fail(str(exc))
        raise typer.Exit(1) from None
    try:
        applied = apply_migrations(project, connection, placement, mark_only=mark_applied)
    except Exception as exc:  # noqa: BLE001 - a warehouse error; show it and stop
        fail(f"a migration failed: {' '.join(str(exc).split())}")
        raise typer.Exit(1) from None
    finally:
        connection.close()
    where = placement.describe()
    verb = "Recorded" if mark_applied else "Applied"
    if applied:
        console.print(f"{verb} {len(applied)} migration(s) on {where}: {', '.join(applied)}")
    else:
        console.print(f"{where[0].upper() + where[1:]} have run every migration.")


env_app = typer.Typer(
    help="Your own schemas, and pull-request ones: see, clone and drop them.", invoke_without_command=True
)


@env_app.callback()
def env_show(
    ctx: typer.Context,
    project_path: Path = ProjectOption,
    environment: str | None = typer.Option(None, "--env", help="The environment. Default: the first one."),
    prefix: str | None = typer.Option(None, "--prefix", help="Look at this prefix instead of your own."),
) -> None:
    """Show the schemas your builds use, and what is in them."""
    if ctx.invoked_subcommand:
        return
    from murakumo.environments import EnvError, connect, describe, developer, placement_for

    project = open_project(project_path)
    warehouse = project.manifest.targets.warehouse.type
    try:
        placement = placement_for(project, environment, warehouse, prefix)
        console.print(f"You are [bold]{developer()}[/bold]; this goes to {placement.describe()}.")
        connection = connect(project, database=placement.database, environment=placement.environment)
    except EnvError as exc:
        fail(str(exc))
        raise typer.Exit(1) from None
    try:
        for row in describe(project, connection, placement):
            state = f"{row['tables']} table(s)" if row["exists"] else "[dim]not created yet[/dim]"
            console.print(f"  {row['schema']:<32} {state}")
    finally:
        connection.close()


@env_app.command("provision")
def env_provision(project_path: Path = ProjectOption) -> None:
    """Print what an administrator runs once to create the environments: databases, roles, grants."""
    from murakumo.environments import provision

    typer.echo(provision(open_project(project_path)), nl=False)


@env_app.command("clone")
def env_clone(
    prefix: str | None = typer.Option(
        None, "--prefix", help="Copy into this prefix, such as pr_42_. Default: your own schema."
    ),
    environment: str | None = typer.Option(None, "--env", help="The environment to copy. Default: the last (prod)."),
    source: str = typer.Option("", "--from-prefix", help="Copy these schemas instead of the environment's own."),
    project_path: Path = ProjectOption,
) -> None:
    """Copy an environment's tables: into a prefix beside them (a pull request's preview), or into
    your own schema to work on real data. Zero-copy clones on Snowflake, table copies on DuckDB.

    Then `murakumo migrate --apply --env prod --prefix X` runs the branch's new migrations there, and
    `murakumo build --env prod --prefix X` builds and tests on real data, before anything reaches it.
    """
    from murakumo.environments import EnvError, clone, clone_into, connect, placement_for

    project = open_project(project_path)
    warehouse = project.manifest.targets.warehouse.type
    try:
        origin = placement_for(project, environment or project.manifest.targets.names[-1], warehouse)
        if prefix:
            connection = connect(project, database=origin.database, environment=origin.environment)
            try:
                copied = clone(project, connection, prefix, source)
            finally:
                connection.close()
        else:
            mine = placement_for(project, None, warehouse)
            if not mine.single:
                fail(
                    "your own builds use the project's DuckDB file; name a prefix to copy into, such as --prefix pr_1_"
                )
                raise typer.Exit(1)
            connection = connect(project, database=mine.database, environment=mine.environment)
            try:
                copied = clone_into(project, connection, mine, origin)
            finally:
                connection.close()
    except EnvError as exc:
        fail(str(exc))
        raise typer.Exit(1) from None
    for line in copied:
        console.print(f"  {line}")
    console.print(
        f"Cloned {len(copied)} schema(s)." if copied else "Nothing to clone: the source schemas do not exist."
    )


@env_app.command("drop")
def env_drop(
    prefix: str | None = typer.Option(None, "--prefix", help="The prefix to drop. Default: your own schema."),
    environment: str | None = typer.Option(None, "--env", help="With --prefix: the environment it is beside."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Do not ask first."),
    project_path: Path = ProjectOption,
) -> None:
    """Drop every project schema under a prefix (your own by default). The shared schemas are never dropped."""
    from murakumo.environments import EnvError, connect, drop, placement_for

    project = open_project(project_path)
    warehouse = project.manifest.targets.warehouse.type
    try:
        placement = placement_for(project, environment if prefix else None, warehouse, prefix)
    except EnvError as exc:
        fail(str(exc))
        raise typer.Exit(1) from None
    if placement.shared:
        fail("name a prefix, such as --prefix pr_42_: your builds use the shared schemas, which are never dropped")
        raise typer.Exit(1)
    if not yes and not typer.confirm(f"Drop {placement.describe()} and everything in it?"):
        raise typer.Exit(1)
    try:
        connection = connect(project, database=placement.database, environment=placement.environment)
        try:
            dropped = drop(project, connection, placement)
        finally:
            connection.close()
    except EnvError as exc:
        fail(str(exc))
        raise typer.Exit(1) from None
    console.print(f"Dropped {', '.join(dropped)}." if dropped else f"Nothing to drop in {placement.describe()}.")


def runs_command(
    project_path: Path = ProjectOption,
    prefix: str | None = typer.Option(None, "--prefix", help="Read this environment's audit schema."),
    environment: str | None = typer.Option(None, "--env", help="Default: the first environment."),
    limit: int = typer.Option(10, help="How many runs to show."),
) -> None:
    """The latest runs, loads and failed tests, from the audit tables every run writes."""
    from rich.table import Table

    from murakumo import runlog

    project = open_project(project_path)
    log = runlog.read(project, environment, prefix, limit, read_only=False)
    if not log["recorded"]:
        console.print(log["reason"])
        return

    def table(title: str, columns: list[str], keys: list[str], rows: list[dict]) -> None:
        view = Table(title=title, title_justify="left", box=None, pad_edge=False)
        for column in columns:
            view.add_column(column)
        for row in rows:
            view.add_row(*["" if row[k] is None else str(row[k])[:60] for k in keys])
        console.print(view)

    table(
        "By day",
        ["Day", "Runs", "Rows in", "Rejected", "Models failed", "Tests failed"],
        ["day", "runs", "rows_ingested", "rows_rejected", "models_failed", "tests_failed"],
        log["days"][:7],
    )
    table(
        "Runs",
        ["Started", "Engine", "Env", "Schedule", "Status", "Models ok", "Failed", "Tests ok", "Failed"],
        [
            "started_at",
            "engine",
            "environment",
            "schedule",
            "status",
            "models_ok",
            "models_failed",
            "tests_passed",
            "tests_failed",
        ],
        log["runs"],
    )
    table(
        "Loads",
        ["Loaded", "Table", "Rows in", "Rejected", "Why rejected"],
        ["loaded_at", "table", "rows_ingested", "rows_rejected", "reason"],
        log["loads"],
    )
    if log["failed"]:
        table(
            "Failed tests in the last run",
            ["Model", "Test", "Failing rows"],
            ["model", "test", "failures"],
            log["failed"],
        )


def monitor_command(
    project_path: Path = ProjectOption,
    prefix: str | None = typer.Option(None, "--prefix", help="Read this environment's audit schema."),
    environment: str | None = typer.Option(None, "--env", help="Default: your own environment."),
    notify: bool = typer.Option(False, "--notify", help="Send what is found to the webhooks under quality.alerts."),
    as_json: bool = typer.Option(False, "--json", help="Print the findings as JSON."),
) -> None:
    """Say what is unusual: loads far from their usual size, late tables, rejected rows, failed runs.

    Exits with 1 when something is an error, so an orchestrator step can fail on it."""
    import json

    from murakumo import monitor

    project = open_project(project_path)
    result = monitor.check(project, environment, prefix)
    if as_json:
        console.print_json(json.dumps(result))
    elif not result["recorded"]:
        console.print(result["reason"])
    elif not result["findings"]:
        console.print(f"Nothing unusual in {result['tables']} table(s), from {result['loads']} recorded load(s).")
    else:
        for finding in result["findings"]:
            mark = "[red]error[/red]" if finding["level"] == "error" else "[yellow]warn[/yellow] "
            console.print(f"  {mark} {finding['check']:<8} {finding['subject']}: {finding['message']}")
    if notify and result["findings"]:
        for line in monitor.notify(project, result["findings"], environment):
            console.print(f"  {line}")
    if any(f["level"] == "error" for f in result["findings"]):
        raise typer.Exit(1)


def query_command(
    sql: str = typer.Argument(..., help="One SELECT, DESCRIBE or SHOW."),
    engine: str = typer.Option("warehouse", "--engine", help="warehouse, files, lake or source:<name>."),
    environment: str | None = typer.Option(None, "--env", help="Default: your own environment."),
    limit: int = typer.Option(100, "--limit", help="At most this many rows (up to 10,000)."),
    project_path: Path = ProjectOption,
    as_csv: bool = typer.Option(False, "--csv", help="Print the rows as CSV."),
) -> None:
    """Read any table at any stage, or files anywhere, as the canvas's query console does. Only
    reads: anything that would change data is refused."""
    import csv
    import io

    from rich.table import Table

    from murakumo import query

    try:
        result = query.run(open_project(project_path), sql, engine, environment, limit)
    except query.QueryError as exc:
        fail(str(exc))
        raise typer.Exit(1) from None
    if as_csv:
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(result.columns)
        writer.writerows(["" if v is None else v for v in row] for row in result.rows)
        print(out.getvalue(), end="")
        return
    table = Table(box=None, pad_edge=False)
    for column in result.columns:
        table.add_column(column, overflow="fold")
    for row in result.rows:
        table.add_row(*("null" if v is None else escape(str(v)) for v in row))
    console.print(table)
    more = f" (the first {len(result.rows):,}; there are more)" if result.truncated else ""
    console.print(f"[dim]{len(result.rows):,} row(s){more} in {result.elapsed_ms} ms[/dim]")


def contract_command(
    project_path: Path = ProjectOption,
    environment: str | None = typer.Option(None, "--env", help="Default: your own environment."),
    as_json: bool = typer.Option(False, "--json", help="Print the result as JSON."),
) -> None:
    """Check each raw table's latest load against its data contract: the columns and types it
    promises, its rules and how fresh it is. Exits with 1 on a breach of a contract that blocks."""
    import json

    from murakumo import contracts

    result = contracts.check(open_project(project_path), environment)
    if as_json:
        console.print_json(json.dumps(result, default=str))
    elif not result["checked"]:
        console.print(result["reason"])
    elif not result["tables"]:
        console.print("No raw table has been loaded yet: nothing to check.")
    elif not result["breaches"]:
        console.print(f"Every load kept to its contract ({len(result['tables'])} table(s)).")
    else:
        for breach in result["breaches"]:
            mark = "[red]error[/red]" if breach["level"] == "error" else "[yellow]warn[/yellow] "
            console.print(f"  {mark} {breach['what']:<6} {breach['table']}: {escape(breach['message'])}")
    if any(b["level"] == "error" for b in result["breaches"]):
        raise typer.Exit(1)


def cost_command(
    project_path: Path = ProjectOption,
    environment: str | None = typer.Option(None, "--env", help="Measure run times from this environment's run log."),
    as_json: bool = typer.Option(False, "--json", help="Print the estimate as JSON."),
) -> None:
    """Roughly what the schedules cost to run each month, with every assumption shown."""
    import json

    from rich.table import Table

    from murakumo import cost

    result = cost.estimate(open_project(project_path), environment)
    if as_json:
        console.print_json(json.dumps(result.as_dict()))
        return
    table = Table(box=None, pad_edge=False)
    for column in (
        "Schedule",
        "Cron",
        "Runs a month",
        "Minutes a run",
        f"{result.unit}s",
        f"{result.currency} a month",
    ):
        table.add_column(column)
    for line in result.lines:
        minutes = f"{line.minutes:g}" + ("" if line.measured else " (assumed)")
        table.add_row(line.schedule, line.cron, f"{line.runs:g}", minutes, f"{line.units:.2f}", f"{line.cost:,.2f}")
    console.print(table)
    console.print(
        f"\n[bold]About {result.total:,.2f} {result.currency} a month[/bold] on {result.warehouse}. An estimate:"
    )
    for assumption in result.assumptions:
        console.print(f"  - {assumption}")


def backfill_command(
    table: str = typer.Argument(..., help="A cumulative table."),
    start: str = typer.Option(..., "--from", help="The first day to add, YYYY-MM-DD."),
    end: str = typer.Option(..., "--to", help="The last day to add, YYYY-MM-DD."),
    project_path: Path = ProjectOption,
    environment: str | None = typer.Option(None, "--env"),
    prefix: str | None = typer.Option(None, "--prefix", help="Build under this schema prefix."),
) -> None:
    """Build a cumulative table day by day, from one day to another, as its daily runs would have."""
    from datetime import date, timedelta

    from murakumo.generate.verify import build
    from murakumo.importers.database import SourceUnavailable
    from murakumo.ir.model import EntityKind

    project = open_project(project_path)
    entity = project.model.entity(table)
    if entity is None or entity.kind is not EntityKind.CUMULATIVE:
        fail(f"{table} is not a cumulative table")
        raise typer.Exit(1)
    try:
        first, last = date.fromisoformat(start), date.fromisoformat(end)
    except ValueError:
        fail("write the days as YYYY-MM-DD")
        raise typer.Exit(1) from None
    if last < first or (last - first).days > 3660:
        fail("--to must be on or after --from, and within ten years of it")
        raise typer.Exit(1)
    day = first
    while day <= last:
        try:
            result = build(
                project,
                environment=environment,
                schema_prefix=prefix,
                select=entity.name,
                dbt_vars={"run_date": day.isoformat()},
            )
        except SourceUnavailable as exc:
            fail(str(exc))
            raise typer.Exit(1) from None
        if result.error or not result.ok:
            fail(f"{day}: {result.error or 'a model or test failed'}")
            raise typer.Exit(1)
        console.print(f"  {day}: built")
        day += timedelta(days=1)
    console.print(f"[green]Backfilled[/green] {entity.name} from {first} to {last}.")


def run_command(
    engine: str = typer.Option(..., "--engine", help="polars or pyspark."),
    project_path: Path = ProjectOption,
    schedule: str | None = typer.Option(None, "--schedule", help="Build only what this schedule refreshes."),
    sample: int = typer.Option(0, help="Run on this many made-up rows per raw table instead of real ones."),
    data: list[str] = typer.Option(None, "--data", help="Read a raw table from a file: TABLE=PATH. Repeat."),
    run_date: str | None = typer.Option(None, "--run-date", help="The day cumulative tables add (YYYY-MM-DD)."),
    output: Path | None = typer.Option(None, "--output", help="Where tables are written. Default: lake/<engine>."),
    table_format: str = typer.Option("parquet", "--format", help="parquet, or delta (Spark, with delta-spark)."),
) -> None:
    """Run the pipeline as Python: PySpark or Polars jobs built from the same SQL as the dbt project.

    Raw tables come from --data files, made-up rows (--sample), or the project's DuckDB file.
    The pipeline runs in its own environment, from its requirements.txt, when uv is installed.
    """
    import csv
    import shutil
    import subprocess
    import sys
    import tempfile

    from murakumo.generate import python
    from murakumo.generate.sample import sample_rows
    from murakumo.generate.verify import _duckdb_path
    from murakumo.ir.model import Layer

    if engine not in python.ENGINES:
        fail("--engine is polars or pyspark")
        raise typer.Exit(1)
    project = open_project(project_path)
    problems = validate_project(project)
    if any(d.level is Level.ERROR for d in problems):
        print_diagnostics([d for d in problems if d.level is Level.ERROR], project.root)
        fail("the model has errors; fix them before running")
        raise typer.Exit(1)
    output = (output or project.root / "lake" / engine).resolve()
    with tempfile.TemporaryDirectory(prefix="murakumo-run-") as tmp:
        folder = Path(tmp) / engine
        for path, content in python.render(project, engine).items():
            target = folder / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        arguments = ["--output", str(output), "--format", table_format]
        for item in data or []:
            table, _, path = item.partition("=")
            if path and "://" not in path:
                path = str(Path(path).expanduser().resolve())  # the pipeline runs in another folder
            arguments += ["--data", f"{table}={path}" if path else item]
        if sample:
            raw = [e for e in project.model.entities if e.layer is Layer.RAW]
            rows = sample_rows(project.model, raw, rows=sample)
            given = {item.split("=", 1)[0].lower() for item in data or []}
            for entity in raw:
                if entity.name.lower() in given:
                    continue  # a table's own file wins over made-up rows
                path = Path(tmp) / "sample" / f"{entity.name}.csv"
                path.parent.mkdir(parents=True, exist_ok=True)
                names = [a.name for a in entity.attributes]
                with path.open("w", newline="", encoding="utf-8") as handle:
                    writer = csv.writer(handle)
                    writer.writerow(names)
                    for row in rows[entity.name]:
                        writer.writerow(["" if row.get(n) is None else row.get(n) for n in names])
                arguments += ["--data", f"{entity.name}={path}"]
        elif project.manifest.targets.warehouse.type is Warehouse.DUCKDB and _duckdb_path(project).is_file():
            arguments += ["--duckdb", str(_duckdb_path(project))]
        if schedule:
            arguments += ["--schedule", schedule]
        if run_date:
            arguments += ["--run-date", run_date]
        uv = shutil.which("uv")
        if uv:
            python_version = "3.11" if engine == "pyspark" else "3.12"  # PySpark 3.5 runs up to Python 3.12
            command = [uv, "run", "--no-project", "--quiet", "--python", python_version]
            command += ["--with-requirements", str(folder / "requirements.txt"), "python", "run.py", *arguments]
        else:
            command = [sys.executable, "run.py", *arguments]
        console.print(f"Running the {engine} pipeline" + (f" for {schedule}" if schedule else "") + "...")
        done = subprocess.run(command, cwd=folder)
    if done.returncode != 0:
        raise typer.Exit(done.returncode)


def scheduler_command(
    project_path: Path = ProjectOption,
    environment: str | None = typer.Option(None, "--env", help="Build into this environment. Default: your own."),
    data: list[str] = typer.Option(
        None, "--data", help="TABLE=FOLDER: load the new files in a folder before each run. Repeat."
    ),
) -> None:
    """Run the schedules on this computer at their times, until stopped (Ctrl+C).

    Each run is `murakumo build --schedule NAME`, recorded in the run log with its schedule.
    """
    from murakumo import scheduler

    project = open_project(project_path)
    _data_files(project, data)
    console.print("Running the schedules here; Ctrl+C stops. Each run is recorded in the run log.")
    try:
        scheduler.run(project, environment, data or [], say=lambda line: console.print(escape(line)))
    except KeyboardInterrupt:
        console.print("Stopped.")
