"""Fetching the sources' data here: ``murakumo ingest``, and the landed files a build loads.

``murakumo ingest`` runs the same extract code the platform runs (``generated/ingestion/python``),
for each source with a connection, into the landing area. ``murakumo load`` and
``murakumo build --ingest`` then load what has landed: each table's folder,
``<landing>/<source>/<table>/``, whose files are loaded once each.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from murakumo import extract, install
from murakumo.generate.ingestion import connected, settings
from murakumo.project import Project

SETTINGS_DIR = "generated/ingestion/python/sources"


class IngestError(Exception):
    pass


@dataclass
class Fetched:
    source: str
    tables: dict[str, tuple[int, list[str]]] = field(default_factory=dict)
    error: str | None = None


def _declaration(project: Project, source: str):
    match = next((d for d in connected(project) if d.name.lower() == source.lower()), None)
    if match is None:
        names = ", ".join(d.name for d in connected(project)) or "none yet"
        raise IngestError(f"no source {source!r} with a connection; sources with one: {names}")
    return match


def run(
    project: Project, source: str | None = None, table: str | None = None, rows: int | None = None
) -> list[Fetched]:
    """Fetch what is new from each source with a connection (or one), into the landing area.
    ``rows``: only that many rows of each database or Snowflake table, a sample that replaces the
    last one (huge tables are slow to fetch whole, and a sample is enough to model from)."""
    if project.manifest.stack.extract == "none":
        raise IngestError("the stack's extract is none: something else fetches the data")
    if project.manifest.stack.extract in ("airbyte", "fivetran"):
        raise IngestError(f"{project.manifest.stack.extract.capitalize()} fetches the data: run a sync there")
    if uses_dlt(project, source):
        raise IngestError("dlt fetches these sources: use run_dlt, or `murakumo ingest`")
    declarations = [_declaration(project, source)] if source else connected(project)
    if not declarations:
        raise IngestError("no source has a connection yet: add one to a source in murakumo.yaml or the canvas")
    _ignore_landing(project)
    results = []
    for declaration in declarations:
        fetched = Fetched(declaration.name)
        try:
            fetched.tables = extract.run(
                settings(project, declaration), only=table, here=project.root / SETTINGS_DIR, rows=rows
            )
        except extract.ExtractError as exc:
            fetched.error = str(exc)
        results.append(fetched)
    return results


def uses_dlt(project: Project, source: str | None = None) -> bool:
    """Whether dlt, not Murakumo's own extract code, fetches these sources."""
    if project.manifest.stack.extract != "dlt":
        return False
    from murakumo.generate.managed import DLT_KINDS

    chosen = [_declaration(project, source)] if source else connected(project)
    return any(d.connection.kind in DLT_KINDS for d in chosen)


def run_dlt(project: Project, source: str | None = None) -> list[str]:
    """Run the generated dlt pipeline, which fetches and loads in one step. Returns what it said."""
    import importlib.util
    import os
    import subprocess
    import sys

    script = project.root / "generated" / "ingestion" / "dlt" / "pipeline.py"
    if not script.is_file():
        raise IngestError("generated/ingestion/dlt/pipeline.py is not there yet: run `murakumo generate`")
    if importlib.util.find_spec("dlt") is None:
        raise IngestError(
            f"dlt is not installed beside Murakumo: add the extra (`{install.hint('dlt')}`), or run "
            "`python generated/ingestion/dlt/pipeline.py` where dlt is installed"
        )
    done = subprocess.run(  # noqa: S603 - our own generated script, with this Python
        [sys.executable, str(script), *([source] if source else [])],
        capture_output=True,
        text=True,
        cwd=project.root,
        env={**os.environ, "MURAKUMO_PROJECT_DIR": str(project.root), "RUNTIME__DLTHUB_TELEMETRY": "false"},
    )
    if done.returncode != 0:
        raise IngestError((done.stderr or done.stdout).strip()[-2000:] or "the dlt pipeline failed")
    return [line for line in done.stdout.splitlines() if line.strip()]


def _ignore_landing(project: Project) -> None:
    """Data fetched into a folder in the project stays out of git, as uploads do."""
    landing = project.manifest.stack.landing.strip("/")
    if "://" in landing or Path(landing).is_absolute():
        return
    ignore = project.root / ".gitignore"
    text = ignore.read_text(encoding="utf-8") if ignore.is_file() else ""
    if not any(line.strip().strip("/") == landing for line in text.splitlines()):
        prefix = "" if text.endswith("\n") or not text else "\n"
        note = "# Data fetched from the sources, waiting to be loaded"
        ignore.write_text(f"{text}{prefix}{note}\n{landing}/\n", encoding="utf-8")


def landing_folder(project: Project, source: str, table: str) -> str:
    landing = project.manifest.stack.landing.rstrip("/")
    if "://" in landing:
        return f"{landing}/{source}/{table}/*.jsonl"
    return str((project.root / landing / source / table).resolve())


def reference_files(project: Project) -> dict[str, str]:
    """Raw tables read from one file of their own (a source whose from: line is file:PATH, with no
    connection, as an uploaded reference CSV is): {table: path}, so building loads them too."""
    data: dict[str, str] = {}
    for declaration in project.manifest.sources:
        line = declaration.from_ or ""
        if declaration.connection is not None or not line.startswith("file:"):
            continue
        target = line.removeprefix("file:")
        path = target if "://" in target else str((project.root / target).resolve())
        if "://" not in target and not Path(path).exists():
            continue
        for entity in project.model.entities:
            if (entity.source or "").lower() == declaration.name.lower() and entity.layer.value == "raw":
                data[entity.name] = path
    return data


def landed(project: Project) -> dict[str, str]:
    """Each connected raw table with files landed, and where: {table: location} for --data.

    A table loaded in full (``load: full``) takes only the latest run's files: each run fetched the
    whole of it. Other tables take every file, each loaded once."""
    from murakumo.ir.model import LoadPattern

    data: dict[str, str] = {}
    for declaration in connected(project):
        replaced = _replaced(project, declaration.name)
        for table in declaration.tables():
            location = landing_folder(project, declaration.name, table)
            if "://" in location:
                data[table] = location
                continue
            folder = Path(location)
            files = (
                sorted(p.name for p in folder.iterdir() if p.is_file() and not p.name.startswith("."))
                if folder.is_dir()
                else []
            )
            if not files:
                continue
            entity = project.model.entity(table)
            if entity is not None and table in replaced:
                # A sample, or the first whole fetch after one: it replaces what the raw table has
                # (here only: the model keeps its own load).
                entity.load = LoadPattern.FULL
            stamps = sorted({_run_of(table, name) for name in files} - {None})
            if entity is not None and entity.load is LoadPattern.FULL and stamps:
                data[table] = str(folder / f"{table}_{stamps[-1]}_*")
            else:
                data[table] = location
    return data


def _replaced(project: Project, source: str) -> set[str]:
    """A source's tables whose last fetch replaces what they had: a sample (``--rows``), or the
    first whole fetch after one."""
    landing = project.manifest.stack.landing.rstrip("/")
    if "://" in landing:
        return set()
    state = extract.Landing(str((project.root / landing).resolve()), source).read_state()
    return {table for table, value in state.items() if isinstance(value, dict) and value.get("replace")}


def missing_tables(project: Project) -> list[tuple[Any, str]]:
    """Each fetched table the model has no raw table for: (its source's declaration, the table)."""
    return [
        (declaration, table)
        for declaration in connected(project)
        for table in declaration.tables()
        if project.model.entity(table) is None
    ]


def _run_of(table: str, name: str) -> str | None:
    """When the run that landed a file ran: <table>_<YYYYmmddTHHMMSSffffffZ>_..."""
    rest = name[len(table) + 1 :] if name.startswith(f"{table}_") else ""
    stamp = rest.split("_", 1)[0]
    return stamp if len(stamp) == 22 and stamp.endswith("Z") and "T" in stamp else None


def preview(connection: dict, endpoint: dict) -> dict:
    """Try one request of a REST endpoint, for the canvas's request builder and `source test`."""
    try:
        return extract.preview(connection, endpoint)
    except extract.ExtractError as exc:
        raise IngestError(str(exc)) from None


def test(project: Project, source: str) -> list[str]:
    """Check a source's connection without landing anything: what it can see."""
    declaration = _declaration(project, source)
    c: Any = declaration.connection
    lines: list[str] = []
    try:
        if c.kind == "rest":
            data = c.model_dump(exclude_none=True)
            for endpoint in data.get("endpoints", []):
                result = extract.preview(data, endpoint)
                lines.append(
                    f"{endpoint['table']}: {result['status']} in {result['milliseconds']} ms, "
                    f"{result['records']} record(s) on the first page"
                )
        elif c.kind in {"files", "protobuf"}:
            location = c.location
            base = location if "://" in location else str(project.root / location)
            for item in c.files if c.kind == "files" else c.messages:
                if "://" in base:
                    lines.append(f"{item.table}: {base}/{item.pattern} (listed when fetched)")
                else:
                    found = [p for p in Path(base).glob(item.pattern) if p.is_file()]
                    lines.append(f"{item.table}: {len(found)} file(s) match {item.pattern} in {location}")
            if c.kind == "protobuf":
                from murakumo.importers.protobuf import parse

                for proto in sorted({m.proto or c.proto for m in c.messages if m.proto or c.proto}):
                    if not (project.root / proto).is_file():
                        raise ValueError(f"no .proto file at {proto}")
                    messages = parse((project.root / proto).read_text(encoding="utf-8"))
                    lines.append(f"{proto}: {len(messages)} message type(s)")
        elif c.kind == "kafka":
            consumer = extract.kafka_consumer(c.model_dump(exclude_none=True), f"murakumo-{declaration.name}-test")
            try:
                topics = consumer.topics()
            finally:
                consumer.close()
            for item in c.topics:
                found = "found" if item.topic in topics else "not found"
                lines.append(f"{item.table}: topic {item.topic} {found} on {c.bootstrap_servers}")
        elif c.kind == "database":
            try:
                import sqlalchemy
            except ImportError:
                raise IngestError("databases need sqlalchemy and the database's driver") from None
            engine = sqlalchemy.create_engine(extract.secret(c.url_env, "the database URL"))
            with engine.connect() as connection:
                for query in c.tables:
                    sql = query.source
                    if not sql.lower().lstrip().startswith("select"):
                        sql = f"select * from {sql}"
                    connection.execute(sqlalchemy.text(f"select 1 from ({sql}) as source where 1 = 0"))
                    lines.append(f"{query.table}: {query.source} is readable")
        elif c.kind == "snowflake":
            settings_ = settings(project, declaration)["connection"]
            connection = extract._snowflake_connection(settings_)
            try:
                cursor = connection.cursor()
                for query in settings_.get("tables", []):
                    where = extract._snowflake_table(cursor, query, settings_.get("database"))
                    sql = where if where.lstrip().lower().startswith("select") else f"select * from {where}"
                    cursor.execute(f"select 1 from ({sql}) as source where 1 = 0")
                    lines.append(f"{query['table']}: {where} is readable")
            finally:
                connection.close()
        elif c.kind == "sftp":
            try:
                import paramiko
            except ImportError:
                raise IngestError(f"SFTP needs paramiko: {install.hint('sftp')}") from None
            transport = paramiko.Transport((c.host, c.port))
            user = extract.secret(c.user_env, "the SFTP user")
            if c.key_file_env:
                key = paramiko.PKey.from_path(extract.secret(c.key_file_env, "the SFTP key file"))
                transport.connect(username=user, pkey=key)
            else:
                transport.connect(username=user, password=extract.secret(c.password_env, "the SFTP password"))
            sftp = paramiko.SFTPClient.from_transport(transport)
            try:
                names = sftp.listdir(c.path)
            finally:
                transport.close()
            import fnmatch

            for item in c.files:
                count = sum(fnmatch.fnmatch(n, item.pattern) for n in names)
                lines.append(f"{item.table}: {count} file(s) match {item.pattern} in {c.path}")
    except extract.ExtractError as exc:
        raise IngestError(str(exc)) from None
    except IngestError:
        raise
    except Exception as exc:  # noqa: BLE001 - any driver's error, said plainly
        raise IngestError(" ".join(str(exc).split()) or type(exc).__name__) from None
    return lines


__all__ = [
    "Fetched",
    "IngestError",
    "landed",
    "landing_folder",
    "missing_tables",
    "preview",
    "run",
    "test",
]
