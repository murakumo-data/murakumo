"""Introspect a live database: tables, columns, types, primary keys, foreign keys and comments.

Uses ``information_schema`` for DuckDB and PostgreSQL, and Snowflake's catalogue plus ``SHOW
... KEYS`` for Snowflake (see ``snowflake.py``). Only metadata is read, never rows, and
connections are opened read-only where the driver allows it.

Connection strings:
    duckdb:///path/to/file.duckdb   or just  path/to/file.duckdb
    postgresql://user@host:5432/db  (put the password in PGPASSWORD or ~/.pgpass, not in the URL)
    snowflake://ACCOUNT/DATABASE    the rest, including the key file, from SNOWFLAKE_* variables
    env:NAME                        read the connection string from an environment variable

Signed in from the canvas (see ``murakumo.signin``), with the user and secrets in .env:
    postgresql://HOST/DB?user_env=..&password_env=..     redshift://ENDPOINT/DB?...
    bigquery://PROJECT[/DATASET]?auth=gcloud|service_account&key_file_env=..
    databricks://HOST/CATALOG?http_path=..&token_env=..
"""

from __future__ import annotations

import os
from collections import defaultdict
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from murakumo.diagnostics import warning
from murakumo.importers.base import SourceImport, fk_relationship, safe_name, unique_names
from murakumo.importers.typemap import sql_to_logical
from murakumo.ir.model import Attribute, Entity, KeyRole, SourceSystem, SourceType

SYSTEM_SCHEMAS = {"information_schema", "pg_catalog", "pg_toast", "pg_internal"}


class SourceUnavailable(Exception):
    """The database could not be reached or the driver is not installed."""


@dataclass
class Column:
    schema: str
    table: str
    name: str
    position: int
    data_type: str
    nullable: bool
    comment: str | None = None


def resolve(url: str) -> str:
    if url.startswith("env:"):
        name = url[4:]
        value = os.environ.get(name)
        if not value:
            raise SourceUnavailable(f"environment variable {name} is not set")
        return value
    return url


def redact(url: str) -> str:
    """A connection string safe to store in the model: env: references kept, passwords and query removed."""
    if url.startswith("env:") or "://" not in url:
        return url
    parts = urlsplit(url)
    if not parts.password and not parts.query:
        return url
    if parts.password:
        user = f"{parts.username}@" if parts.username else ""
        port = f":{parts.port}" if parts.port else ""
        parts = parts._replace(netloc=f"{user}{parts.hostname or ''}{port}")
    return urlunsplit(parts._replace(query=""))


def dialect_of(url: str) -> str:
    if url.startswith(("postgresql://", "postgres://")):
        return "postgres"
    if url.startswith("snowflake://"):
        return "snowflake"
    if url.startswith("redshift://"):
        return "redshift"
    if url.startswith("bigquery://"):
        return "bigquery"
    if url.startswith("databricks://"):
        return "databricks"
    if url.startswith("duckdb:") or url.endswith((".duckdb", ".db")) or url == ":memory:":
        return "duckdb"
    raise SourceUnavailable(
        f"unsupported connection string {redact(url)!r}; use duckdb:///file.duckdb, postgresql://, "
        "redshift://, snowflake://, bigquery:// or databricks://"
    )


def connect(url: str) -> Any:
    real = resolve(url)
    dialect = dialect_of(real)
    if dialect == "duckdb":
        try:
            import duckdb
        except ImportError:
            raise SourceUnavailable("DuckDB support is not installed: pip install 'murakumo[duckdb]'") from None
        path = real.removeprefix("duckdb:").removeprefix("///").removeprefix("//") or ":memory:"
        try:
            return duckdb.connect(path, read_only=path != ":memory:")
        except duckdb.Error as exc:
            raise SourceUnavailable(f"cannot open {path}: {exc}") from None
    try:
        import psycopg
    except ImportError:
        raise SourceUnavailable("PostgreSQL support is not installed: pip install 'murakumo[postgres]'") from None
    from murakumo import signin

    try:
        if signin.signed_in(real):
            try:
                v = signin.values(real)
            except signin.SignInError as exc:
                raise SourceUnavailable(str(exc)) from None
            connection = psycopg.connect(
                host=v["host"],
                port=int(v.get("port") or (5439 if dialect == "redshift" else 5432)),
                dbname=v["database"],
                user=v["user"],
                password=v.get("password"),
                sslmode="require" if dialect == "redshift" else v.get("sslmode") or "prefer",
                connect_timeout=10,
                application_name="murakumo",
            )
        else:
            connection = psycopg.connect(real, connect_timeout=10)
        connection.read_only = True
        return connection
    except psycopg.Error as exc:
        first = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
        raise SourceUnavailable(f"cannot connect to {redact(real)}: {first}") from None


def _rows(connection: Any, sql: str) -> list[tuple]:
    cursor = connection.cursor()
    cursor.execute(sql)
    return list(cursor.fetchall())


def _columns(connection: Any, dialect: str) -> list[Column]:
    extra = ", udt_name" if dialect == "postgres" else ", NULL"
    rows = _rows(
        connection,
        "select table_schema, table_name, column_name, ordinal_position, data_type, is_nullable,"
        f" character_maximum_length, numeric_precision, numeric_scale{extra}"
        " from information_schema.columns order by table_schema, table_name, ordinal_position",
    )
    columns = []
    for schema, table, name, position, data_type, nullable, length, precision, scale, udt in rows:
        if schema in SYSTEM_SCHEMAS:
            continue
        text = str(data_type)
        lowered = text.lower()
        if dialect == "postgres":
            if lowered in ("numeric", "decimal") and precision is not None:
                text = f"DECIMAL({precision},{scale or 0})"
            elif lowered in ("character varying", "character") and length is not None:
                text = f"VARCHAR({length})"
            elif lowered == "array" and udt:
                text = f"{str(udt).lstrip('_')}[]"
            elif lowered == "user-defined" and udt:
                text = str(udt)
        columns.append(Column(schema, table, name, int(position), text, str(nullable).upper() == "YES"))
    return columns


def _constraints(connection: Any) -> tuple[dict, list]:
    """Primary keys per table, and foreign keys as (schema, table, columns, ref schema, ref table, ref columns)."""
    rows = _rows(
        connection,
        "select tc.constraint_schema, tc.constraint_name, tc.constraint_type, kcu.table_schema, kcu.table_name,"
        " kcu.column_name, kcu.ordinal_position"
        " from information_schema.table_constraints tc"
        " join information_schema.key_column_usage kcu"
        "   on kcu.constraint_schema = tc.constraint_schema and kcu.constraint_name = tc.constraint_name"
        "  and kcu.table_name = tc.table_name"
        " where tc.constraint_type in ('PRIMARY KEY', 'UNIQUE', 'FOREIGN KEY')"
        " order by tc.constraint_schema, tc.constraint_name, kcu.ordinal_position",
    )
    by_name: dict[tuple[str, str], dict[str, Any]] = {}
    for c_schema, c_name, c_type, schema, table, column, _pos in rows:
        entry = by_name.setdefault(
            (c_schema, c_name), {"type": c_type, "schema": schema, "table": table, "columns": []}
        )
        entry["columns"].append(column)

    primary: dict[tuple[str, str], list[str]] = defaultdict(list)
    for entry in by_name.values():
        if entry["type"] == "PRIMARY KEY":
            primary[(entry["schema"], entry["table"])] = entry["columns"]

    foreign = []
    references = _rows(
        connection,
        "select constraint_schema, constraint_name, unique_constraint_schema, unique_constraint_name"
        " from information_schema.referential_constraints",
    )
    for c_schema, c_name, u_schema, u_name in references:
        fk, target = by_name.get((c_schema, c_name)), by_name.get((u_schema, u_name))
        if fk and target and len(fk["columns"]) == len(target["columns"]):
            foreign.append(
                (fk["schema"], fk["table"], fk["columns"], target["schema"], target["table"], target["columns"])
            )
    return primary, foreign


def _comments(connection: Any, dialect: str) -> tuple[dict, dict]:
    """Table and column comments, where the database has them. Best effort: missing is fine."""
    tables: dict[tuple[str, str], str] = {}
    columns: dict[tuple[str, str, str], str] = {}
    try:
        if dialect == "duckdb":
            for schema, table, comment in _rows(
                connection, "select schema_name, table_name, comment from duckdb_tables()"
            ):
                if comment:
                    tables[(schema, table)] = comment
            for schema, table, column, comment in _rows(
                connection, "select schema_name, table_name, column_name, comment from duckdb_columns()"
            ):
                if comment:
                    columns[(schema, table, column)] = comment
        else:
            for schema, table, column, comment in _rows(
                connection,
                "select n.nspname, c.relname, a.attname, col_description(c.oid, a.attnum)"
                " from pg_class c join pg_namespace n on n.oid = c.relnamespace"
                " join pg_attribute a on a.attrelid = c.oid and a.attnum > 0 and not a.attisdropped"
                " where c.relkind in ('r', 'p', 'v', 'm', 'f')",
            ):
                if comment:
                    columns[(schema, table, column)] = comment
            for schema, table, comment in _rows(
                connection,
                "select n.nspname, c.relname, obj_description(c.oid, 'pg_class')"
                " from pg_class c join pg_namespace n on n.oid = c.relnamespace"
                " where c.relkind in ('r', 'p', 'v', 'm', 'f')",
            ):
                if comment:
                    tables[(schema, table)] = comment
    except Exception:  # noqa: BLE001 - comments are optional extras
        return {}, {}
    return tables, columns


def _snowflake(url: str) -> tuple[list[Column], dict, list, dict, dict]:
    from murakumo.importers import snowflake

    try:
        database = snowflake.settings(url).get("database")
        if not database:
            raise SourceUnavailable(
                "name the database: snowflake://ACCOUNT/DATABASE, snowflake:///DATABASE with "
                "SNOWFLAKE_ACCOUNT set, or set SNOWFLAKE_DATABASE"
            )
        connection = snowflake.connect(url)
        try:
            rows, primary, foreign, table_comments, column_comments = snowflake.read_catalogue(connection, database)
        finally:
            connection.close()
    except snowflake.SnowflakeUnavailable as exc:
        raise SourceUnavailable(str(exc)) from None
    columns = [
        Column(schema, table, name, position, data_type, nullable)
        for schema, table, name, position, data_type, nullable in rows
    ]
    return columns, primary, foreign, table_comments, column_comments


def _signed(url: str) -> dict[str, str]:
    from murakumo import signin

    try:
        return signin.values(url)
    except signin.SignInError as exc:
        raise SourceUnavailable(str(exc)) from None


def _key(text: str) -> str:
    from murakumo import signin

    try:
        return signin.key_file(text)
    except signin.SignInError as exc:
        raise SourceUnavailable(f"the key file: {exc}") from None


def _bigquery(url: str) -> tuple[list[Column], dict, list, dict, dict]:
    """A BigQuery project's datasets (or one), from each dataset's INFORMATION_SCHEMA."""
    v = _signed(url)
    try:
        from google.cloud import bigquery
    except ImportError:
        raise SourceUnavailable("BigQuery support is not installed: pip install 'murakumo[bigquery]'") from None
    try:
        if v.get("auth") == "service_account":
            client = bigquery.Client.from_service_account_json(
                _key(v["key_file"]), project=v["project"], location=v.get("location") or None
            )
        else:
            client = bigquery.Client(project=v["project"], location=v.get("location") or None)
        datasets = [v["dataset"]] if v.get("dataset") else [d.dataset_id for d in client.list_datasets()]
    except Exception as exc:  # noqa: BLE001 - google.auth and google.api_core errors vary
        raise SourceUnavailable(_first(f"cannot sign in to BigQuery project {v['project']}", exc)) from None
    columns: list[Column] = []
    primary: dict[tuple[str, str], list[str]] = {}
    tables: dict[tuple[str, str], str] = {}
    described: dict[tuple[str, str, str], str] = {}
    for dataset in datasets:
        where = f"`{v['project']}`.`{dataset}`.INFORMATION_SCHEMA"
        try:
            rows = client.query(
                "select table_schema, table_name, column_name, ordinal_position, data_type, is_nullable"
                f" from {where}.COLUMNS order by table_name, ordinal_position"
            ).result()
        except Exception as exc:  # noqa: BLE001
            raise SourceUnavailable(_first(f"cannot read dataset {dataset}", exc)) from None
        for schema, table, name, position, data_type, nullable in rows:
            text = "TIMESTAMPTZ" if str(data_type).upper() == "TIMESTAMP" else str(data_type)  # an instant, in UTC
            columns.append(Column(schema, table, name, int(position), text, str(nullable).upper() == "YES"))
        try:  # keys and descriptions are extras: best effort
            for schema, table, name in client.query(
                f"select k.table_schema, k.table_name, k.column_name from {where}.TABLE_CONSTRAINTS c"
                f" join {where}.KEY_COLUMN_USAGE k on k.constraint_name = c.constraint_name"
                " where c.constraint_type = 'PRIMARY KEY' order by k.ordinal_position"
            ).result():
                primary.setdefault((schema, table), []).append(name)
            for schema, table, text in client.query(
                f"select table_schema, table_name, option_value from {where}.TABLE_OPTIONS"
                " where option_name = 'description'"
            ).result():
                tables[(schema, table)] = str(text).strip('"')
            for schema, table, name, text in client.query(
                f"select table_schema, table_name, column_name, description from {where}.COLUMN_FIELD_PATHS"
                " where description is not null and field_path = column_name"
            ).result():
                described[(schema, table, name)] = text
        except Exception:  # noqa: BLE001
            pass
    return columns, primary, [], tables, described


def _databricks(url: str) -> tuple[list[Column], dict, list, dict, dict]:
    """A Unity Catalog catalog's schemas, from its information_schema."""
    v = _signed(url)
    try:
        from databricks import sql
    except ImportError:
        raise SourceUnavailable("Databricks support is not installed: pip install 'murakumo[databricks]'") from None
    catalog = v["catalog"].replace("`", "")
    try:
        connection = sql.connect(server_hostname=v["host"], http_path=v["http_path"], access_token=v["token"])
    except Exception as exc:  # noqa: BLE001
        raise SourceUnavailable(_first(f"cannot sign in to Databricks at {v['host']}", exc)) from None
    try:
        info = f"`{catalog}`.information_schema"
        try:
            rows = _rows(
                connection,
                "select table_schema, table_name, column_name, ordinal_position, full_data_type, is_nullable, comment"
                f" from {info}.columns where table_schema <> 'information_schema'"
                " order by table_schema, table_name, ordinal_position",
            )
        except Exception as exc:  # noqa: BLE001
            raise SourceUnavailable(_first(f"cannot read catalog {catalog}", exc)) from None
        columns, described = [], {}
        for schema, table, name, position, data_type, nullable, comment in rows:
            text = "TIMESTAMPTZ" if str(data_type).lower() == "timestamp" else str(data_type)  # an instant; _ntz is not
            columns.append(Column(schema, table, name, int(position), text, str(nullable).upper() == "YES"))
            if comment:
                described[(schema, table, name)] = comment
        primary: dict[tuple[str, str], list[str]] = {}
        foreign: list = []
        tables: dict[tuple[str, str], str] = {}
        try:
            for schema, table, comment in _rows(
                connection, f"select table_schema, table_name, comment from {info}.tables where comment is not null"
            ):
                tables[(schema, table)] = comment
            keys = _rows(
                connection,
                "select c.constraint_schema, c.constraint_name, c.constraint_type, k.table_schema, k.table_name,"
                f" k.column_name from {info}.table_constraints c join {info}.key_column_usage k"
                " on k.constraint_schema = c.constraint_schema and k.constraint_name = c.constraint_name"
                " where c.constraint_type in ('PRIMARY KEY', 'FOREIGN KEY') order by k.ordinal_position",
            )
            named: dict[tuple[str, str], dict[str, Any]] = {}
            for c_schema, c_name, c_type, schema, table, column in keys:
                named.setdefault((c_schema, c_name), {"type": c_type, "schema": schema, "table": table, "columns": []})[
                    "columns"
                ].append(column)
            for entry in named.values():
                if entry["type"] == "PRIMARY KEY":
                    primary[(entry["schema"], entry["table"])] = entry["columns"]
            for c_schema, c_name, u_schema, u_name in _rows(
                connection,
                "select constraint_schema, constraint_name, unique_constraint_schema, unique_constraint_name"
                f" from {info}.referential_constraints",
            ):
                fk, target = named.get((c_schema, c_name)), named.get((u_schema, u_name))
                if fk and target and len(fk["columns"]) == len(target["columns"]):
                    foreign.append(
                        (fk["schema"], fk["table"], fk["columns"], target["schema"], target["table"], target["columns"])
                    )
        except Exception:  # noqa: BLE001 - keys and comments are extras
            pass
    finally:
        connection.close()
    return columns, primary, foreign, tables, described


def _first(what: str, exc: Exception) -> str:
    text = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
    return f"{what}: {text[:300]}"


def check(url: str) -> dict[str, Any]:
    """Sign in, and say as whom and which schemas (or datasets) there are: proof a sign-in works,
    without reading the whole catalogue. Raises SourceUnavailable with the database's reason."""
    real = resolve(url)
    dialect = dialect_of(real)
    if dialect == "snowflake":
        from murakumo.importers import snowflake

        try:
            return snowflake.check(real)
        except snowflake.SnowflakeUnavailable as exc:
            raise SourceUnavailable(str(exc)) from None
    if dialect == "bigquery":
        v = _signed(real)
        try:
            from google.cloud import bigquery
        except ImportError:
            raise SourceUnavailable("BigQuery support is not installed: pip install 'murakumo[bigquery]'") from None
        try:
            if v.get("auth") == "service_account":
                client = bigquery.Client.from_service_account_json(_key(v["key_file"]), project=v["project"])
            else:
                client = bigquery.Client(project=v["project"])
            if v.get("dataset"):
                client.get_dataset(f"{v['project']}.{v['dataset']}")
                schemas = [v["dataset"]]
            else:
                schemas = sorted(d.dataset_id for d in client.list_datasets())
            who = getattr(client._credentials, "service_account_email", None) or "your Google login"
        except Exception as exc:  # noqa: BLE001
            raise SourceUnavailable(_first(f"cannot read BigQuery project {v['project']}", exc)) from None
        return {"user": who, "database": v["project"], "schemas": schemas}
    if dialect == "databricks":
        v = _signed(real)
        try:
            from databricks import sql
        except ImportError:
            raise SourceUnavailable("Databricks support is not installed: pip install 'murakumo[databricks]'") from None
        try:
            connection = sql.connect(server_hostname=v["host"], http_path=v["http_path"], access_token=v["token"])
        except Exception as exc:  # noqa: BLE001
            raise SourceUnavailable(_first(f"cannot sign in to Databricks at {v['host']}", exc)) from None
        try:
            catalog = v["catalog"].replace("`", "")
            (user,) = _rows(connection, "select current_user()")[0]
            try:
                schemas = [
                    r[0] for r in _rows(connection, f"show schemas in `{catalog}`") if r[0] != "information_schema"
                ]
            except Exception as exc:  # noqa: BLE001
                raise SourceUnavailable(
                    _first(f"signed in as {user}, but cannot read catalog {catalog}", exc)
                ) from None
        finally:
            connection.close()
        return {"user": user, "database": catalog, "schemas": schemas}
    connection = connect(url)
    try:
        user, database = _rows(connection, "select current_user, current_database()")[0]
        schemas = [
            r[0]
            for r in _rows(connection, "select schema_name from information_schema.schemata order by schema_name")
            if r[0] not in SYSTEM_SCHEMAS and not str(r[0]).startswith("pg_")
        ]
    finally:
        connection.close()
    return {"user": user, "database": database, "schemas": schemas}


def catalogue(url: str) -> tuple[list[Column], dict, list, dict, dict]:
    """Columns, primary keys, foreign keys and comments of every table. Raises SourceUnavailable."""
    real = resolve(url)
    dialect = dialect_of(real)
    if dialect == "snowflake":
        return _snowflake(real)
    if dialect == "bigquery":
        return _bigquery(real)
    if dialect == "databricks":
        return _databricks(real)
    connection = connect(url)
    try:
        columns = _columns(connection, "postgres" if dialect == "redshift" else dialect)
        try:
            primary, foreign = _constraints(connection)
        except Exception:  # noqa: BLE001 - Redshift's catalogue lacks some views on some versions
            connection.rollback()
            primary, foreign = {}, []
        table_comments, column_comments = _comments(connection, dialect)
    finally:
        connection.close()
    return columns, primary, foreign, table_comments, column_comments


def browse(url: str) -> list[dict[str, Any]]:
    """Schemas, their tables and the tables' columns, for picking what to import. Metadata only."""
    columns, primary, _foreign, table_comments, _ = catalogue(url)
    schemas: dict[str, dict[str, list[Column]]] = defaultdict(lambda: defaultdict(list))
    for column in columns:
        schemas[column.schema][column.table].append(column)
    return [
        {
            "name": schema,
            "tables": [
                {
                    "name": table,
                    "description": table_comments.get((schema, table)),
                    "columns": [
                        {
                            "name": c.name,
                            "type": c.data_type,
                            "nullable": c.nullable,
                            "primary_key": c.name in primary.get((schema, table), []),
                        }
                        for c in sorted(table_columns, key=lambda c: c.position)
                    ],
                }
                for table, table_columns in sorted(tables.items(), key=lambda t: t[0].lower())
            ],
        }
        for schema, tables in sorted(schemas.items(), key=lambda s: s[0].lower())
    ]


def _picked(tables: list[str] | None) -> set[str] | None:
    """``schema.table`` or ``table`` names, lower-cased, to compare with a table's two names."""
    return {t.lower() for t in tables} if tables else None


def introspect(
    url: str, source: str, schemas: list[str] | None = None, tables: list[str] | None = None
) -> SourceImport:
    """Read a database's structure into a SourceImport. Raises SourceUnavailable.

    ``tables`` limits the import to those tables (``schema.table`` or ``table``); the import is
    then partial, so tables it leaves out are not reported as missing.
    """
    columns, primary, foreign, table_comments, column_comments = catalogue(url)

    wanted = {s.lower() for s in schemas} if schemas else None
    if wanted is not None:
        columns = [c for c in columns if c.schema.lower() in wanted]
    picked = _picked(tables)

    result = SourceImport(source=SourceSystem(name=source, type=SourceType.DATABASE, connection=redact(url)))
    result.partial = picked is not None
    if not columns:
        found = "no tables" if wanted is None else f"no tables in schema(s) {', '.join(sorted(wanted))}"
        result.diagnostics.append(warning("MK404", f"{found} found in {redact(url)}"))
        return result

    tables: dict[tuple[str, str], list[Column]] = defaultdict(list)
    for column in columns:
        tables[(column.schema, column.table)].append(column)
    # Tables keep their own names; the schema is added only when two schemas share a table name.
    counts: dict[str, int] = defaultdict(int)
    for _schema, table in tables:
        counts[table.lower()] += 1

    def entity_name(schema: str, table: str) -> str:
        return safe_name(f"{schema}__{table}" if counts[table.lower()] > 1 else table, "table")

    def chosen(schema: str, table: str) -> bool:
        return picked is None or table.lower() in picked or f"{schema}.{table}".lower() in picked

    # Names are decided from every table, then the picked ones are kept, so a table keeps the same
    # entity name whichever tables are imported with it.
    present = set(tables)
    for (schema, table), table_columns in [(k, v) for k, v in tables.items() if chosen(*k)]:
        pk = {c.lower() for c in primary.get((schema, table), [])}
        attributes = []
        for column in table_columns:
            logical, exact = sql_to_logical(column.data_type)
            fields: dict[str, Any] = {
                "name": safe_name(column.name, keep_leading=True),  # rows land under _message_id
                "type": logical,
                "source_type": column.data_type,
                "nullable": column.nullable,
            }
            if column.name.lower() in pk:
                fields["key"] = KeyRole.PRIMARY
            comment = column_comments.get((schema, table, column.name))
            if comment:
                fields["description"] = comment
            if not exact:
                result.diagnostics.append(
                    warning("MK404", f"{table}.{column.name}: unknown type {column.data_type!r}; using string")
                )
            attributes.append(Attribute(**fields))
        fields = {"name": entity_name(schema, table), "source": source, "attributes": attributes}
        if (schema, table) in table_comments:
            fields["description"] = table_comments[(schema, table)]
        if wanted is None or len(wanted) > 1:
            fields["properties"] = {"schema": schema}
        result.entities.append(Entity(**fields))

    relationships = []
    for schema, table, cols, ref_schema, ref_table, ref_cols in foreign:
        if (schema, table) not in present or (ref_schema, ref_table) not in present:
            continue
        if not chosen(schema, table) or not chosen(ref_schema, ref_table):
            continue
        nullable = any(c.nullable for c in tables[(schema, table)] if c.name in cols)
        relationships.append(
            fk_relationship(
                entity_name(schema, table),
                entity_name(ref_schema, ref_table),
                [
                    (safe_name(a, keep_leading=True), safe_name(b, keep_leading=True))
                    for a, b in zip(cols, ref_cols, strict=True)
                ],
                nullable,
            )
        )
    result.relationships = unique_names(relationships)
    return result
