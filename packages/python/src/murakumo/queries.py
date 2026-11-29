"""Tables written as SQL: the columns a query gives, with their types, read from the query alone.

The canvas offers them as the table's columns, so writing the SQL is all it takes: no data is read,
the types come from the columns it reads (as the model types them) and the functions it applies.
"""

from __future__ import annotations

from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.annotate_types import annotate_types
from sqlglot.optimizer.qualify import qualify

from murakumo.generate.targets import target_for
from murakumo.importers.typemap import sql_to_logical
from murakumo.ir.model import Attribute, Entity
from murakumo.manifest import Warehouse
from murakumo.project import Project


class QueryError(ValueError):
    pass


def columns(project: Project, sql: str, own: str | None = None) -> list[dict[str, Any]]:
    """Each column the query gives: its name and logical type ('string' when it cannot be told)."""
    duck = target_for(Warehouse.DUCKDB)
    schema = {
        e.name.lower(): {a.name.lower(): duck.physical(a.logical_type) for a in e.attributes}
        for e in project.model.entities
        if not own or e.name.lower() != own.lower()
    }
    try:
        tree = sqlglot.parse_one(sql, read="duckdb")
    except sqlglot.errors.ParseError as exc:
        raise QueryError(f"cannot read the query: {str(exc).splitlines()[0]}") from None
    if not isinstance(tree, exp.Query):
        raise QueryError("the query must be one SELECT")
    for table in tree.find_all(exp.Table):
        named = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}
        if table.name and table.name.lower() not in named and table.name.lower() not in schema:
            raise QueryError(f"it reads {table.name}, which is not a table of the model")
    try:
        typed = annotate_types(qualify(tree.copy(), schema=schema, dialect="duckdb", validate_qualify_columns=False))
    except Exception:  # noqa: BLE001 - names alone, then
        typed = tree
    out = []
    for select in typed.selects:
        name = select.alias_or_name
        if not name or name == "*":
            raise QueryError("name every column with AS, and list them rather than select *")
        kind = (
            select.type.sql(dialect="duckdb")
            if select.type and not select.type.is_type(exp.DataType.Type.UNKNOWN)
            else ""
        )
        logical = sql_to_logical(kind)[0] if kind else "string"
        out.append({"name": name, "type": "string" if logical == "text" else logical})
    return out


def take_columns(project: Project, entity: Entity) -> list[str]:
    """Add the columns the table's query gives that it does not have yet; returns their names."""
    if not entity.sql:
        raise QueryError(f"{entity.name} is not built from SQL")
    have = {a.name.lower() for a in entity.attributes}
    added = []
    for column in columns(project, entity.sql, entity.name):
        if column["name"].lower() in have:
            continue
        entity.attributes.append(Attribute(name=column["name"], type=column["type"]))
        added.append(column["name"])
    return added


__all__ = ["QueryError", "columns", "take_columns"]
