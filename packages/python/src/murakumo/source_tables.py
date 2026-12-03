"""A connected source's tables, offered to the model one at a time and column by column.

Nothing is added to the model until it is chosen: a source lists what it can give (every table a
Dynamics app can read; every table in a Snowflake database, with its row count; the tables a
connection fetches), each table's columns come with what their values look like (from a sample, so
a choice can be made from the data), and only the chosen columns become the raw table. For
Dynamics and Snowflake, only those columns are fetched too (``$select``; a SELECT of them).
"""

from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from murakumo import dynamics, extract, install
from murakumo.project import Project

SAMPLE_ROWS = 100
SNOWFLAKE_ROWS = 1000  # read straight from the table, so a sample big enough to say how full each column is
EXAMPLES = 3
KEPT_FOR = 600  # seconds a Snowflake sample is kept: choosing columns and adding them read it once


class SourceTableError(ValueError):
    pass


def _declaration(project: Project, source: str):
    from murakumo.generate.ingestion import connected

    declaration = next((d for d in project.manifest.sources if d.name.lower() == source.lower()), None)
    if declaration is None:
        raise SourceTableError(f"no source {source} in murakumo.yaml")
    if declaration.connection is None:  # signed in to Snowflake: its sign-in fetches its rows
        declaration = next((d for d in connected(project) if d.name == declaration.name), declaration)
    if declaration.connection is None:
        raise SourceTableError(f"{source} has no connection: connect it first (Sources → {source} → Connect…)")
    return declaration


def _connection(declaration) -> dict[str, Any]:
    return declaration.connection.model_dump(exclude_none=True, by_alias=True)


def _exact(connection: dict[str, Any]) -> bool:
    """Whether a source's columns keep their names as they are, leading underscores and all: a
    database's and Snowflake's do, since their rows land under those names."""
    return connection.get("kind") in ("snowflake", "database")


def _landed(project: Project, source: str, table: str) -> Path:
    from murakumo.ingest import landing_folder

    return Path(landing_folder(project, source, table))


def available(project: Project, source: str) -> list[dict[str, Any]]:
    """The tables a source can give: for each, whether it is in the model, fetched, and has landed."""
    declaration = _declaration(project, source)
    connection = _connection(declaration)
    fetched = {e.get("table"): e for e in connection.get("endpoints", [])}

    def state(table: str) -> dict[str, Any]:
        entity = project.model.entity(table)
        folder = _landed(project, declaration.name, table)
        return {
            "in_model": entity is not None,
            "columns_in_model": len(entity.attributes) if entity is not None else 0,
            "fetched": table in fetched or table in declaration.tables(),
            "landed": folder.is_dir() and any(folder.glob("*.jsonl")),
        }

    if dynamics.is_dynamics(connection):
        try:
            found = dynamics.tables(connection)
        except extract.ExtractError as exc:
            raise SourceTableError(dynamics.explain(str(exc))) from None
        return [{**t, **state(t["table"])} for t in found]
    if connection.get("kind") == "snowflake":
        return [{**t, **state(t["table"])} for t in _snowflake_tables(project, declaration)]
    return [
        {"table": table, "entity_set": None, "logical_name": None, "label": table, "custom": True, **state(table)}
        for table in declaration.tables()
    ]


def _landed_files(folder: Path) -> list[dict[str, Any]]:
    """A sample of the rows in the newest files landed as they came (CSV, TSV, Parquet, JSON,
    Excel), read with DuckDB, so a files source's columns can be picked like any other's."""
    readers = {
        ".csv": "read_csv_auto",
        ".tsv": "read_csv_auto",
        ".parquet": "read_parquet",
        ".json": "read_json_auto",
        ".ndjson": "read_json_auto",
        ".xlsx": "read_xlsx",
    }
    files = sorted((p for p in folder.iterdir() if p.suffix.lower() in readers), key=lambda p: p.stat().st_mtime)
    if not files:
        return []
    try:
        import duckdb
    except ImportError:
        raise SourceTableError(f"reading landed files needs DuckDB: {install.hint('duckdb')}") from None
    newest = files[-1]
    connection = duckdb.connect()
    try:
        reader = readers[newest.suffix.lower()]
        if reader == "read_xlsx":
            connection.execute("install excel; load excel")
        result = connection.execute(f"select * from {reader}(?) limit {SAMPLE_ROWS}", [str(newest)])
        names = [d[0] for d in result.description]
        return [dict(zip(names, row, strict=True)) for row in result.fetchall()]
    except Exception as exc:  # noqa: BLE001 - a file DuckDB cannot read
        raise SourceTableError(f"cannot read {newest.name}: {str(exc).splitlines()[0]}") from None
    finally:
        connection.close()


# Snowflake -----------------------------------------------------------------------------------------

_SAMPLES: dict[tuple[str, str, str], tuple[float, list[dict[str, Any]], dict[str, str]]] = {}
_SAMPLES_LOCK = threading.Lock()


def _snowflake_url(declaration) -> str:
    url = (declaration.from_ or "").removeprefix("introspect:")
    if not url.startswith("snowflake://"):
        raise SourceTableError(f"{declaration.name} has no Snowflake sign-in: sign in to it in Sources first")
    return url


def _snowflake(declaration):
    """A connection, kept open for this process: one browser sign-in (SSO) for the whole visit."""
    from murakumo.importers import snowflake

    try:
        return snowflake.connect(_snowflake_url(declaration))
    except snowflake.SnowflakeUnavailable as exc:
        raise SourceTableError(str(exc)) from None


def _quoted(*parts: str) -> str:
    return ".".join('"' + p.replace('"', '""') + '"' for p in parts)


def _raw_name(name: str) -> str:
    return dynamics.table_name(name)


def _snowflake_tables(project: Project, declaration) -> list[dict[str, Any]]:
    """Every table and view in the source's database, with its row count: the same name in two
    schemas gets the schema in front, so each raw table's name is its own."""
    connection = _snowflake(declaration)
    try:
        cursor = connection.cursor()
        cursor.execute(
            "select table_schema, table_name, table_type, row_count, comment from information_schema.tables"
            " where table_schema <> 'INFORMATION_SCHEMA' order by table_schema, table_name"
        )
        rows = cursor.fetchall()
    except Exception as exc:  # noqa: BLE001 - the connector's own errors, said plainly
        raise SourceTableError(f"cannot list {declaration.name}'s tables: {str(exc).strip().splitlines()[0]}") from None
    finally:
        connection.close()
    # A raw table already made from a Snowflake table keeps its name.
    made = {
        ((e.properties or {}).get("schema", "").upper(), (e.properties or {}).get("table", "").upper()): e.name
        for e in project.model.entities
        if (e.source or "").lower() == declaration.name.lower() and (e.properties or {}).get("table")
    }
    counts: dict[str, int] = {}
    for _schema, name, *_ in rows:
        counts[_raw_name(name)] = counts.get(_raw_name(name), 0) + 1
    found = []
    for schema, name, kind, row_count, comment in rows:
        table = made.get((schema.upper(), name.upper())) or (
            _raw_name(name) if counts[_raw_name(name)] == 1 else _raw_name(f"{schema}_{name}")
        )
        found.append(
            {
                "table": table,
                "entity_set": f"{schema}.{name}",  # where it is: schema and name as Snowflake has them
                "logical_name": None,
                "label": name.lower() if name == name.upper() else name,
                "schema": schema,
                "rows": row_count,
                "view": "VIEW" in (kind or "").upper(),
                "description": comment or None,
                "custom": True,
            }
        )
    return found


def _where(declaration, table: str, entity_set: str | None) -> tuple[str, str] | None:
    """A Snowflake table's schema and name: as listed, or as the source's connection names it."""
    if entity_set and "." in entity_set:
        schema, _, name = entity_set.partition(".")
        return schema, name
    for spec in _connection(declaration).get("tables", []):
        if spec.get("table") == table and spec.get("schema"):
            return spec["schema"], spec.get("name") or table.upper()
    return None


def _snowflake_sample(project: Project, declaration, table: str, entity_set: str | None):
    """The first SNOWFLAKE_ROWS rows of a table, as they land (``C_NAME`` named c_name, values as
    JSON has them), and each column's name in Snowflake. Kept a while, so choosing columns and
    adding them read the table once."""
    where = _where(declaration, table, entity_set)
    key = (str(project.root), declaration.name, f"{where[0]}.{where[1]}" if where else table)
    with _SAMPLES_LOCK:
        kept = _SAMPLES.get(key)
        if kept and time.monotonic() - kept[0] < KEPT_FOR:
            return kept[1], kept[2]
    connection = _snowflake(declaration)
    try:
        cursor = connection.cursor()
        if where:
            target = _quoted(*where)
        else:
            spec = next((q for q in _connection(declaration).get("tables", []) if q.get("table") == table), None)
            if spec is None:
                raise SourceTableError(f"{declaration.name} has no table {table}")
            target = extract._snowflake_table(cursor, spec, None)
            if target.lstrip().lower().startswith("select"):
                target = f"({target})"
        cursor.execute(f"select * from {target} limit {SNOWFLAKE_ROWS}")
        originals = dict(
            zip(
                extract._table_names([extract._fold(d[0]) for d in cursor.description]),
                [d[0] for d in cursor.description],
                strict=True,
            )
        )
        names = list(originals)
        records = [
            json.loads(json.dumps(dict(zip(names, row, strict=True)), default=extract._json_default))
            for row in cursor.fetchall()
        ]
    except (SourceTableError, extract.ExtractError):
        raise
    except Exception as exc:  # noqa: BLE001 - the connector's own errors, said plainly
        raise SourceTableError(f"cannot read {table} from Snowflake: {str(exc).strip().splitlines()[0]}") from None
    finally:
        connection.close()
    with _SAMPLES_LOCK:
        _SAMPLES[key] = (time.monotonic(), records, originals)
    return records, originals


def _records(project: Project, declaration, table: str, entity_set: str | None) -> list[dict[str, Any]]:
    """A sample of a table's records: from Dynamics or Snowflake itself, else what landed, else one
    request."""
    connection = _connection(declaration)
    if connection.get("kind") == "snowflake":
        return _snowflake_sample(project, declaration, table, entity_set)[0]
    if dynamics.is_dynamics(connection):
        try:
            return dynamics.sample(connection, entity_set or table, SAMPLE_ROWS)
        except extract.ExtractError as exc:
            raise SourceTableError(dynamics.explain(str(exc))) from None
    folder = _landed(project, declaration.name, table)
    records: list[dict[str, Any]] = []
    if folder.is_dir():
        for file in sorted(folder.glob("*.jsonl"), reverse=True):
            with file.open(encoding="utf-8") as handle:
                for line in handle:
                    if line.strip():
                        records.append(json.loads(line))
                    if len(records) >= SAMPLE_ROWS:
                        return records
    if records:
        return records
    if folder.is_dir():  # files landed as they came: CSV, Parquet, JSON, Excel
        records = _landed_files(folder)
        if records:
            return records
    endpoint = next((e for e in connection.get("endpoints", []) if e.get("table") == table), None)
    if endpoint is None:
        raise SourceTableError(f"nothing has landed for {table} yet: fetch {declaration.name} first")
    try:
        return extract.preview({**connection, "endpoints": []}, endpoint)["sample"]
    except extract.ExtractError as exc:
        raise SourceTableError(str(exc)) from None


def columns(project: Project, source: str, table: str, entity_set: str | None = None) -> dict[str, Any]:
    """Each column of a table, from a sample: its type, how many sampled rows have a value, and
    a few of its values. Which column is the id, and which says when a row changed."""
    from murakumo.importers.api import _infer
    from murakumo.importers.base import safe_name

    declaration = _declaration(project, source)
    records = _records(project, declaration, table, entity_set)
    keys: dict[str, list[Any]] = {}
    for record in records:
        for key in record:
            keys.setdefault(key, [])
    for record in records:
        for key, values in keys.items():
            values.append(record.get(key))
    entity = project.model.entity(table)
    have = {a.name for a in entity.attributes} if entity is not None else set()
    is_dynamics = dynamics.is_dynamics(_connection(declaration))
    exact = _exact(_connection(declaration))
    found = []
    for key, values in keys.items():
        label_for = dynamics.labelled(key) if is_dynamics and dynamics.is_label(key) else None
        if label_for is not None and not dynamics.worth_a_label(label_for, keys.get(label_for, []), values):
            continue  # a date's or a number's label is only the value, formatted
        present = [v for v in values if v not in (None, "", [], {})]
        examples: list[str] = []
        for value in present:
            text = value if isinstance(value, str) else json.dumps(value, default=str)
            if text not in examples:
                examples.append(text[:80])
            if len(examples) >= EXAMPLES:
                break
        name = extract.column_name(key) if label_for else safe_name(key, keep_leading=exact)
        found.append(
            {
                "key": key,  # as the source names it
                "name": name,  # as the raw table's column is named
                "type": _infer(values),
                "filled": len(present),
                "examples": examples,
                # Made before leading underscores were kept (message_id): adding it renames it.
                "in_model": name in have or (exact and safe_name(key) in have),
                "label_for": label_for,  # the column whose values this names: Approved for 100006
                "annotation": label_for is None and "@" in key,  # Dynamics' own bookkeeping
            }
        )
    # Each label straight after the column it names.
    order = {c["key"]: i for i, c in enumerate(found)}
    found.sort(key=lambda c: (order.get(c["label_for"], order[c["key"]]), c["label_for"] is not None))
    names = [c["key"] for c in found if not c["label_for"]]
    key = dynamics.primary_id(names, entity_set or table, None) if is_dynamics else None
    watermark = dynamics.WATERMARK if is_dynamics and dynamics.WATERMARK in names else None
    return {"table": table, "rows": len(records), "columns": found, "key": key, "watermark": watermark}


@contextmanager
def keeping_columns(project: Project, table: str):
    """Adding columns from a sample keeps every column the table already has exactly as it is: its
    type, whether it may be empty, its key, its description. A sample is not all of the data, and
    what you set by hand wins. Only columns it did not have are added, after the others."""
    existing = project.model.entity(table)
    had = [a.model_copy(deep=True) for a in existing.attributes] if existing is not None else []
    yield
    entity = project.model.entity(table)
    if entity is None or not had:
        return
    known = {a.name.lower() for a in had}
    entity.attributes = had + [a for a in entity.attributes if a.name.lower() not in known]


def add(
    project: Project,
    source: str,
    table: str,
    chosen: list[str],
    entity_set: str | None = None,
    logical_name: str | None = None,
) -> dict[str, Any]:
    """Make (or add to) a raw table with only the chosen columns, and fetch only those. Returns
    what was added and the connection to save (None when it does not change)."""
    from murakumo.importers.api import import_records
    from murakumo.importers.base import merge, safe_name

    if not chosen:
        raise SourceTableError("choose at least one column")
    declaration = _declaration(project, source)
    connection = _connection(declaration)
    is_dynamics = dynamics.is_dynamics(connection)
    records = _records(project, declaration, table, entity_set)
    if not records:
        raise SourceTableError(f"{table} has no rows yet to read its columns from")
    present = {k for r in records for k in r}
    wanted = [c for c in dict.fromkeys(chosen) if c in present]
    missing = [c for c in chosen if c not in present]
    if missing:
        raise SourceTableError(f"not in {table}: {', '.join(missing)}")
    if is_dynamics:  # its id and when it changed are always kept: they are how it loads
        key = dynamics.primary_id(sorted(present), entity_set or table, logical_name)
        wanted = [c for c in (key, dynamics.WATERMARK) if c and c in present and c not in wanted] + wanted
    # Named as they land: a label is its column's name and _label.
    rows = [{extract.column_name(k) if dynamics.is_label(k) else k: r.get(k) for k in wanted} for r in records]
    exact = _exact(connection)
    if exact:
        _keep_underscores(project, table, sorted(present))
    with keeping_columns(project, table):  # columns it has stay exactly as you left them
        report = merge(project, import_records(rows, safe_name(declaration.name, "source"), table, keep_leading=exact))
    entity = project.model.entity(table)
    if entity is None:
        raise SourceTableError(f"{table} could not be made")
    if is_dynamics:
        dynamics.shape(entity, entity_set or table, logical_name)
    new_connection = None
    if is_dynamics:
        # What to ask for, by the raw table's column: a label comes with its column, so asking for a
        # label is asking for the column it names.
        by_name: dict[str, str] = {}
        for k in present:
            if dynamics.is_label(k):
                by_name.setdefault(extract.column_name(k), dynamics.labelled(k))
            elif "@" not in k:
                by_name.setdefault(safe_name(k), k)
        selected = [by_name[a.name] for a in entity.stored_attributes if a.name in by_name]
        spec = dynamics.endpoint(entity_set or table, dynamics.WATERMARK in present)
        spec["table"] = table
        spec["params"] = {"$select": ",".join(sorted(dict.fromkeys(selected)))}
        others = [e for e in connection.get("endpoints", []) if e.get("table") != table]
        new_connection = {**dynamics.with_labels(connection), "endpoints": [*others, spec]}
    elif connection.get("kind") == "snowflake":
        new_connection = _fetch_from_snowflake(project, declaration, entity, entity_set)
    elif table not in declaration.tables():
        raise SourceTableError(f"{source} does not fetch {table}")
    return {
        "table": table,
        "columns": len(entity.attributes),
        "added": report.added,
        "changed": report.changed,
        "key": next((a.name for a in entity.attributes if a.key and a.key.value == "primary"), None),
        "connection": new_connection,
    }


def _keep_underscores(project: Project, table: str, names: list[str]) -> None:
    """A column made before leading underscores were kept (message_id for _message_id) is renamed
    to the name its rows land under, so the load finds it; what uses it follows the rename."""
    from murakumo import edit
    from murakumo.importers.base import safe_name

    entity = project.model.entity(table)
    if entity is None:
        return
    have = {a.name for a in entity.attributes}
    for name in names:
        exact = safe_name(name, keep_leading=True)
        old = safe_name(name)
        if exact != old and old in have and exact not in have:
            edit.rename_column(project, table, old, exact)


def _fetch_from_snowflake(project: Project, declaration, entity, entity_set: str | None) -> dict[str, Any]:
    """The source's connection, fetching this table's columns (a SELECT of them, by their names in
    Snowflake) beside its other tables. A source fetched by its sign-in alone lists each table it
    fetched before too, so nothing stops being fetched."""
    from murakumo.importers.base import safe_name

    table = entity.name
    where = _where(declaration, table, entity_set)
    _records_, originals = _snowflake_sample(project, declaration, table, entity_set)
    by_name = {safe_name(k, keep_leading=True): original for k, original in originals.items()}
    chosen = [by_name.get(a.name) for a in entity.stored_attributes]
    spec: dict[str, Any] = {"table": table}
    if where:
        entity.properties = {**(entity.properties or {}), "schema": where[0], "table": where[1]}
        if all(chosen):
            columns = ", ".join(_quoted(c) for c in chosen)  # type: ignore[arg-type]
            spec["source"] = f"select {columns} from {_quoted(*where)}"
        else:  # a column it had before is not in the table now: fetch them all
            spec.update({"schema": where[0], "name": where[1]})
    connection = _connection(declaration)
    tables = [t for t in connection.get("tables", []) if t.get("table") != table]
    return {**connection, "kind": "snowflake", "tables": [*tables, spec]}


def fetched_columns(project: Project, table: str) -> tuple[str, dict[str, Any]] | None:
    """After columns are removed from a Dynamics table: its source and connection, fetching only the
    columns it still has. None when nothing changes."""
    entity = project.model.entity(table)
    if entity is None or not entity.source:
        return None
    declaration = next(
        (d for d in project.manifest.sources if d.name.lower() == entity.source.lower() and d.connection), None
    )
    if declaration is None:
        return None
    connection = _connection(declaration)
    if not dynamics.is_dynamics(connection):
        return None
    names = {a.name for a in entity.attributes}
    endpoints, changed = [], False
    for endpoint in connection.get("endpoints", []):
        chosen = (endpoint.get("params") or {}).get("$select")
        if endpoint.get("table") == table and chosen:
            # A column stays fetched while it, or its label, is still in the table.
            kept = [c for c in chosen.split(",") if {extract.column_name(c), extract.column_name(c) + "_label"} & names]
            if kept != chosen.split(","):
                endpoint = {**endpoint, "params": {**endpoint["params"], "$select": ",".join(kept)}}
                changed = True
        endpoints.append(endpoint)
    return (declaration.name, {**connection, "endpoints": endpoints}) if changed else None


__all__ = ["SourceTableError", "add", "available", "columns", "fetched_columns"]


LANDED_ROWS = 200_000  # enough to see every kind of value a column takes, quickly


def check_types(project: Project, table: str, apply: bool = False) -> list[dict[str, str]]:
    """Each column whose type does not fit everything the table has landed, and the type that
    does: read from every landed row (up to LANDED_ROWS), not a sample. Only ever widens a type
    (date to string, bigint to double); with ``apply`` the model is changed. Columns you made
    narrower by hand and the data fits are left alone."""
    from murakumo.importers.api import _infer
    from murakumo.ingest import landing_folder

    entity = project.model.entity(table)
    if entity is None or not entity.source:
        raise SourceTableError(f"no raw table {table}")
    folder = landing_folder(project, entity.source, entity.name)
    if "://" in folder:
        raise SourceTableError("checking types reads the landing area on this computer; it is in the cloud here")
    values: dict[str, list[Any]] = {}
    rows = 0
    for path in sorted(Path(folder).glob("*.jsonl"), reverse=True):  # the newest first
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not isinstance(record, dict):
                continue
            rows += 1
            for key, value in record.items():
                values.setdefault(extract.column_name(str(key)).lower(), []).append(None if value == "" else value)
            if rows >= LANDED_ROWS:
                break
        if rows >= LANDED_ROWS:
            break
    if not rows:
        raise SourceTableError(f"{table} has nothing landed yet: fetch it first")
    widen_to = {
        "bigint": {"double", "string"},
        "integer": {"bigint", "double", "string"},
        "double": {"string"},
        "decimal": {"double", "string"},
        "date": {"timestamp", "string"},
        "timestamp": {"string"},
        "boolean": {"string"},
        "uuid": {"string"},
    }
    changes = []
    for attribute in entity.stored_attributes:
        seen = values.get(attribute.name.lower())
        if not seen:
            continue
        fits = _infer(seen)
        if fits == "json" and not any(isinstance(v, dict | list) for v in seen):
            fits = "string"  # numbers mixed with words: text holds them all
        have = attribute.type.split("(")[0]
        family = attribute.logical_type.family
        if fits == have or family in ("text", "json"):
            continue
        current = "date" if family == "date" else "timestamp" if family.startswith("timestamp") else have
        if fits not in widen_to.get(current, set()):
            continue
        examples = [str(v) for v in seen if v is not None and _infer([v]) != current][:3]
        changes.append({"column": attribute.name, "was": attribute.type, "now": fits, "because": ", ".join(examples)})
        if apply:
            attribute.type = fits
    return changes
