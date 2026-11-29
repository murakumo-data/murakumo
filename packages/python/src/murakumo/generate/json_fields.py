"""Reading one value out of a JSON column, in each warehouse's own SQL.

A raw table can keep a column of JSON as it came (``json_data``); its staging view unpacks the
values people need into columns of their own (see ``FromJson``). Two shapes are read:

- an object, by its keys: ``{"Loan Amount": 100, "customer": {"id": "C1"}}``, path
  ``[Loan Amount]`` or ``[customer, id]``;
- a list of name/value pairs: ``[{"name": "Loan Amount", "value": 100}, ...]``, picked by name.

The value comes back as text; staging then converts it to the column's type, giving null (not an
error) for a value that is not one, as it does for raw columns kept as text.
"""

from __future__ import annotations

import re

from murakumo.ir.model import FromJson

_PLAIN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# Warehouses whose JSON column type is not text: read through their own JSON type.
_TEXT_TYPES = ("VARCHAR", "STRING", "TEXT", "NVARCHAR", "CHAR")


class JsonFieldError(ValueError):
    pass


def _literal(text: str, dialect: str) -> str:
    if dialect in ("databricks", "spark"):
        return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"
    return "'" + text.replace("'", "''") + "'"


def _json_path(path: list[str], dialect: str) -> str:
    """A JSONPath for the keys: ``$."Loan Amount"."id"``, or ``$['Loan Amount']`` on Spark."""
    if all(_PLAIN.match(k) for k in path):
        return "$." + ".".join(path)
    if dialect in ("databricks", "spark"):
        return "$" + "".join(f"['{k}']" for k in path)
    return "$" + "".join('."' + k.replace('"', '\\"') + '"' for k in path)


def is_text(physical: str) -> bool:
    return physical.upper().split("(")[0].strip() in _TEXT_TYPES


def extract(column_sql: str, physical: str, field: FromJson, dialect: str) -> str:
    """SQL for the text of ``field`` read from ``column_sql`` (whose type here is ``physical``)."""
    if field.pairs:
        return _pair(column_sql, physical, field, dialect)
    path, lit = field.path, (lambda t: _literal(t, dialect))
    if dialect == "duckdb":
        return f"json_extract_string({column_sql}, {lit(_json_path(path, dialect))})"
    if dialect == "snowflake":
        value = column_sql if not is_text(physical) else f"try_parse_json({column_sql})"
        for key in path:
            value = f"get({value}, {lit(key)})"
        return f"cast({value} as varchar)"
    if dialect == "postgres":
        keys = ", ".join(lit(k) for k in path)
        return f"jsonb_extract_path_text(cast({column_sql} as jsonb), {keys})"
    if dialect == "redshift":
        text = column_sql if is_text(physical) else f"json_serialize({column_sql})"
        keys = ", ".join(lit(k) for k in path)
        return f"json_extract_path_text({text}, {keys}, true)"
    if dialect == "bigquery":
        return f"json_value({column_sql}, {lit(_json_path(path, dialect))})"
    if dialect in ("databricks", "spark"):
        return f"get_json_object({column_sql}, {lit(_json_path(path, dialect))})"
    if dialect == "tsql":
        return f"json_value({column_sql}, {lit(_json_path(path, dialect))})"
    raise JsonFieldError(f"unpacking JSON is not written for {dialect} yet")


def _pair(column_sql: str, physical: str, field: FromJson, dialect: str) -> str:
    name_field, value_field = field.pairs  # type: ignore[misc]
    wanted = _literal(field.path[0], dialect)
    n, v = _literal(name_field, dialect), _literal(value_field, dialect)
    if dialect == "duckdb":
        return (
            f"(select json_extract_string(e, {_literal(_json_path([value_field], dialect), dialect)})"
            f" from unnest(cast(json_extract({column_sql}, '$[*]') as json[])) as pairs(e)"
            f" where json_extract_string(e, {_literal(_json_path([name_field], dialect), dialect)}) = {wanted} limit 1)"
        )
    if dialect == "snowflake":
        value = column_sql if not is_text(physical) else f"try_parse_json({column_sql})"
        return f"cast(get(filter({value}, e -> cast(get(e, {n}) as varchar) = {wanted})[0], {v}) as varchar)"
    if dialect == "postgres":
        return (
            f"(select e ->> {v} from jsonb_array_elements(cast({column_sql} as jsonb)) as pairs(e)"
            f" where e ->> {n} = {wanted} limit 1)"
        )
    if dialect == "bigquery":
        return (
            f"(select json_value(e, {_literal(_json_path([value_field], dialect), dialect)})"
            f" from unnest(json_query_array({column_sql}, '$')) as e"
            f" where json_value(e, {_literal(_json_path([name_field], dialect), dialect)}) = {wanted} limit 1)"
        )
    if dialect in ("databricks", "spark"):
        return (
            f"try_element_at(filter(from_json({column_sql}, 'array<map<string,string>>'),"
            f" e -> e[{n}] = {wanted}), 1)[{v}]"
        )
    if dialect == "tsql":
        return (
            f"(select top 1 json_value(e.value, {_literal(_json_path([value_field], dialect), dialect)})"
            f" from openjson({column_sql}) as e"
            f" where json_value(e.value, {_literal(_json_path([name_field], dialect), dialect)}) = {wanted})"
        )
    raise JsonFieldError(
        f"picking a value out of a list of name/value pairs is not possible in a {dialect} view; "
        "unpack an object's keys, or do it in an intermediate model"
    )


__all__ = ["JsonFieldError", "extract", "is_text"]
