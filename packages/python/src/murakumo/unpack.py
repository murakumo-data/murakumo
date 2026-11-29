"""Unpack a JSON column into columns of their own, in the staging view.

``keys`` reads a sample of the column's values from the loaded table and says what is in it:
an object's keys (nested ones as paths), or, for a list of name/value pairs, the names. Each with
a column name, a type that fits every value seen, how often it is filled, and a few examples.
``add`` puts the chosen ones on the raw table as columns with ``from_json``: the raw table keeps
the JSON as it came, and staging reads each value out (see ``generate/json_fields.py``).
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from typing import Any

from murakumo.ir.model import Attribute, FromJson
from murakumo.project import Project

SAMPLE = 500
DEPTH = 3  # how far into nested objects keys are offered
_NAME_FIELDS = ("name", "key", "field", "label", "attribute", "code")
_VALUE_FIELDS = ("value", "val", "answer", "data", "text")


class UnpackError(ValueError):
    pass


def _snake(text: str) -> str:
    name = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", text)
    name = re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_").lower()
    return name if name and not name[0].isdigit() else f"f_{name}"


def _as_text(column: str, dialect: str) -> str:
    return {
        "snowflake": f"to_json({column})",
        "redshift": f"json_serialize({column})",
        "bigquery": f"to_json_string({column})",
        "postgres": f"cast({column} as text)",
        "tsql": f"cast({column} as nvarchar(max))",
    }.get(dialect, f"cast({column} as varchar)")


def _parsed(text: Any) -> Any:
    if isinstance(text, dict | list):
        return text
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        value = json.loads(text)
    except ValueError:
        return None
    if isinstance(value, str):  # JSON kept as a JSON string: read once more
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _type_of(values: list[Any]) -> str:
    """The logical type that holds every value seen."""
    seen = [v for v in values if v is not None and v != ""]
    if not seen:
        return "string"
    if all(isinstance(v, bool) for v in seen):
        return "boolean"
    if all(isinstance(v, int) and not isinstance(v, bool) for v in seen):
        return "bigint"
    if all(isinstance(v, int | float) and not isinstance(v, bool) for v in seen):
        return "double"
    if all(isinstance(v, dict | list) for v in seen):
        return "json"
    if all(isinstance(v, str) for v in seen):
        try:
            if all(len(v) == 10 for v in seen):
                [date.fromisoformat(v) for v in seen]
                return "date"
            [datetime.fromisoformat(v.replace("Z", "+00:00")) for v in seen]
            return "timestamp_tz" if any(v.endswith("Z") or "+" in v[10:] for v in seen) else "timestamp"
        except ValueError:
            pass
    return "string"


def _pairs_of(items: list[Any]) -> tuple[str, str] | None:
    """The name and value fields of a list of name/value pairs, or None for any other list."""
    dicts = [i for i in items if isinstance(i, dict)]
    if not dicts or len(dicts) != len(items):
        return None
    shared = set.intersection(*(set(d) for d in dicts))
    lowered = {k.lower(): k for k in shared}
    name = next((lowered[f] for f in _NAME_FIELDS if f in lowered), None)
    value = next((lowered[f] for f in _VALUE_FIELDS if f in lowered), None)
    if name and value and name != value and all(isinstance(d[name], str) for d in dicts):
        return name, value
    return None


def _walk(value: dict, path: list[str], found: dict[tuple[str, ...], list[Any]]) -> None:
    for key, inner in value.items():
        here = [*path, str(key)]
        if isinstance(inner, dict) and inner and len(here) < DEPTH:
            _walk(inner, here, found)
        else:
            found.setdefault(tuple(here), []).append(inner)


def read(values: list[Any]) -> dict[str, Any]:
    """What a sample of a JSON column's values hold: {shape, pairs, rows, keys}."""
    parsed = [_parsed(v) for v in values]
    present = [p for p in parsed if p is not None]
    lists = [p for p in present if isinstance(p, list)]
    pairs = None
    found: dict[tuple[str, ...], list[Any]] = {}
    if lists and len(lists) >= len(present) / 2:
        pairs = next((_pairs_of(p) for p in lists if p and _pairs_of(p)), None)
        if pairs is None:
            raise UnpackError(
                "its values are lists, not objects or name/value pairs: unpack them in an intermediate model"
            )
        name, value = pairs
        for items in lists:
            for item in items:
                if isinstance(item, dict) and isinstance(item.get(name), str):
                    found.setdefault((item[name],), []).append(item.get(value))
    else:
        for item in present:
            if isinstance(item, dict):
                _walk(item, [], found)
    rows = len(present)
    keys = []
    for path, seen in sorted(found.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        examples = list(
            dict.fromkeys(json.dumps(v) if isinstance(v, dict | list) else str(v) for v in seen if v is not None)
        )
        keys.append(
            {
                "path": list(path),
                "name": _snake("_".join(path)),
                "type": _type_of(seen),
                "filled": round(sum(1 for v in seen if v not in (None, "")) / rows, 3) if rows else 0,
                "examples": [e[:80] for e in examples[:3]],
            }
        )
    return {
        "shape": "pairs" if pairs else "object",
        "pairs": list(pairs) if pairs else None,
        "rows": rows,
        "keys": keys,
    }


def keys(project: Project, entity_name: str, column: str, environment: str | None = None) -> dict[str, Any]:
    """Read a sample of the loaded column, and say what is in it. Raises UnpackError."""
    from murakumo import query
    from murakumo.explore import ExploreError, Places

    entity = project.model.entity(entity_name)
    attribute = entity.attribute(column) if entity is not None else None
    if attribute is None or attribute.from_json is not None:
        raise UnpackError(f"{entity_name} has no stored column {column}")
    try:
        places = Places(project, environment)
        located = places.get(entity.name)  # type: ignore[union-attr]
    except ExploreError as exc:
        raise UnpackError(str(exc)) from None
    q = places.quote(column)
    sample = places.sample(located.relation, SAMPLE, q)
    sql = f"select {_as_text(q, places.dialect)} as v from {sample} as s where {q} is not null"
    try:
        rows = query.run(project, sql, "warehouse", environment, SAMPLE, 60).rows
    except query.QueryError as exc:
        raise UnpackError(
            f"{entity_name} is not loaded yet, so its keys cannot be read: type them instead ({exc})"
        ) from None
    found = read([r[0] for r in rows])
    taken = {a.name.lower(): a for a in entity.attributes}  # type: ignore[union-attr]
    for key in found["keys"]:
        existing = next(
            (
                a
                for a in entity.attributes
                if a.from_json and a.from_json.column == column and a.from_json.path == key["path"]
            ),  # type: ignore[union-attr]
            None,
        )
        key["added"] = existing.name if existing else None
        if not existing and key["name"] in taken:
            key["name"] = f"{key['name']}_{_snake(column)}"
    return found


def add(
    project: Project, entity_name: str, column: str, chosen: list[dict[str, Any]], pairs: list[str] | None
) -> list[str]:
    """Add the chosen keys as columns unpacked from ``column``, right after it (and after any
    already unpacked from it). Returns the names added."""
    entity = project.model.entity(entity_name)
    holder = entity.attribute(column) if entity is not None else None
    if entity is None or holder is None or holder.from_json is not None:
        raise UnpackError(f"{entity_name} has no stored column {column}")
    if entity.layer.value != "raw":
        raise UnpackError("only a raw table's JSON columns are unpacked, in its staging view")
    if not chosen:
        raise UnpackError("choose at least one key")
    taken = {a.name.lower() for a in entity.attributes}
    made = []
    for item in chosen:
        path = [str(p) for p in item.get("path") or [] if str(p)]
        if not path:
            raise UnpackError("each column needs the key it is read from")
        if pairs and len(path) != 1:
            raise UnpackError("from name/value pairs, each column is one name")
        name = _snake(str(item.get("name") or "_".join(path)))
        if name.lower() in taken:
            raise UnpackError(f"{entity_name} already has a column {name}: give this one another name")
        taken.add(name.lower())
        made.append(
            Attribute(
                name=name,
                type=str(item.get("type") or "string"),
                description=f"From {column}: {' > '.join(path)}",
                from_json=FromJson(column=column, path=path, pairs=pairs or None),
            )
        )
    after = max(
        i for i, a in enumerate(entity.attributes) if a.name == column or (a.from_json and a.from_json.column == column)
    )
    entity.attributes = [*entity.attributes[: after + 1], *made, *entity.attributes[after + 1 :]]
    return [a.name for a in made]


__all__ = ["UnpackError", "add", "keys", "read"]
