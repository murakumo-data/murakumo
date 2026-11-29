"""Relationships the model is missing, each with the proof for it, across every table at once.

Two places say where a relationship is, and the data says whether it holds:

1. **The source's own definitions.** A Dynamics table's lookups are defined in Dynamics
   (``vrp_productid`` points to ``product.productid``): read from its metadata, they are exact.
2. **Names.** For other sources, a column whose name means another table's key (``o_custkey`` and
   ``customer.c_custkey`` are both ``customer_id``, see ``relations.canonical``).
3. **The data.** Each pair is checked on what is loaded: the share of a sample of the column's
   distinct values found in the other table's column, and whether that column is unique there.

A suggestion is *confirmed* only when the data agrees: at least ``CONFIRM`` of the sampled values
are found, in a column whose values are unique. From names alone it also needs enough values to
judge by (``ENOUGH``); the source's own definition needs only one, since it already says where the
column points. Anything short of that is offered as *not confirmed*, with what fell short, and a
pair that cannot be checked yet (nothing loaded, no values) as *not checked*.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from murakumo import dynamics, edit, extract
from murakumo.ir.model import Cardinality, Entity, KeyRole
from murakumo.project import Project, load_canvas

CONFIRM = 0.9  # share of sampled values found in the other column
ENOUGH = 20  # distinct values a match by name needs before it is confirmed
MAX_CHECKED = 80  # pairs compared in one go; the rest wait for a narrower look (one table)


@dataclass
class Suggestion:
    from_entity: str
    from_column: str
    to_entity: str
    to_column: str
    source: str  # "dynamics" (the source defines it) or "name" (names that mean the same id)
    why: str  # where it came from, in words
    cardinality: str = "many_to_one"
    status: str = "unchecked"  # confirmed | unconfirmed | unchecked
    reason: str = ""  # what the data says, in words
    sampled: int = 0  # distinct values compared
    found: float | None = None  # share of them in the other column
    filled: float | None = None  # share of sampled rows with a value
    unique: bool | None = None  # the other column's values are unique
    also: list[str] = field(default_factory=list)  # other tables the same lookup can point to

    @property
    def key(self) -> str:
        return f"{self.from_entity}.{self.from_column}>{self.to_entity}.{self.to_column}".lower()

    def as_dict(self) -> dict[str, Any]:
        return {**asdict(self), "key": self.key}


def _column(entity: Entity, name: str) -> str | None:
    found = entity.attribute(name)
    return found.name if found is not None else None


def _is_key(entity: Entity, column: str) -> bool:
    """Whether the column alone tells the table's rows apart: its whole primary key, or its grain.
    Part of a key (location_key of location and date) is not one: other tables cannot point at it."""
    primary = [a.name.lower() for a in entity.attributes if a.key is KeyRole.PRIMARY]
    if primary:
        return primary == [column.lower()]
    if [g.lower() for g in entity.grain] == [column.lower()]:
        return True
    attribute = entity.attribute(column)
    return attribute is not None and attribute.key in (KeyRole.NATURAL, KeyRole.SURROGATE)


def _from_dynamics(project: Project, problems: list[str]) -> list[Suggestion]:
    """Each Dynamics source's lookups between tables in the model, as Dynamics defines them."""
    found: list[Suggestion] = []
    for declaration in project.manifest.sources:
        connection = declaration.connection.model_dump(exclude_none=True) if declaration.connection else None
        if not dynamics.is_dynamics(connection):
            continue
        assert connection is not None
        mine = [e for e in project.model.entities if (e.source or "").lower() == declaration.name.lower()]
        if not mine:
            continue
        try:
            tables = dynamics.tables(connection)
        except extract.ExtractError as exc:
            problems.append(f"{declaration.name}: {dynamics.explain(str(exc))}")
            continue
        by_table = {t["table"]: t for t in tables}
        logical_to_entity: dict[str, Entity] = {}
        for entity in mine:
            table = by_table.get(entity.name.lower())
            if table and table.get("logical_name"):
                logical_to_entity[table["logical_name"].lower()] = entity
        for logical, entity in logical_to_entity.items():
            try:
                defined = dynamics.lookups(connection, logical)
            except extract.ExtractError as exc:
                problems.append(f"{declaration.name}: {entity.name}: {dynamics.explain(str(exc))}")
                continue
            for lookup in defined:
                target = logical_to_entity.get(lookup["to"].lower())
                if target is None:
                    continue  # it points at a table that is not in the model
                column = _column(entity, dynamics.lookup_column(lookup["attribute"])) or _column(
                    entity, lookup["attribute"]
                )
                to_column = _column(target, lookup["to_attribute"])
                if column is None or to_column is None:
                    continue  # a column that was not chosen
                found.append(
                    Suggestion(
                        entity.name,
                        column,
                        target.name,
                        to_column,
                        "dynamics",
                        f"Dynamics defines it: {lookup['name']}",
                    )
                )
    # A lookup that can point to several tables: say so on each.
    for suggestion in found:
        suggestion.also = sorted(
            {
                other.to_entity
                for other in found
                if other is not suggestion
                and (other.from_entity, other.from_column) == (suggestion.from_entity, suggestion.from_column)
            }
        )
    return found


def _from_names(project: Project, skip: set[tuple[str, str]]) -> list[Suggestion]:
    """Columns whose names mean another table's key, in the raw and staging tables."""
    from murakumo.relations import LAYERS, canonical

    entities = [e for e in project.model.entities if e.layer.value in LAYERS]
    keys: dict[str, list[tuple[Entity, str]]] = {}
    for entity in entities:
        for attribute in entity.stored_attributes:
            if _is_key(entity, attribute.name):
                name = canonical(entity.name, attribute.name)
                if name:
                    keys.setdefault(name, []).append((entity, attribute.name))
    found = []
    for entity in entities:
        for attribute in entity.stored_attributes:
            if (entity.name.lower(), attribute.name.lower()) in skip or _is_key(entity, attribute.name):
                continue
            name = canonical(entity.name, attribute.name)
            for target, column in keys.get(name or "", []):
                if target is entity:
                    continue
                found.append(
                    Suggestion(
                        entity.name,
                        attribute.name,
                        target.name,
                        column,
                        "name",
                        f"both name a {name}",
                    )
                )
    return found


def _check(project: Project, found: list[Suggestion], environment: str | None) -> str | None:
    """Compare each pair's values on what is loaded. Returns why nothing could be compared, if so."""
    from murakumo import query
    from murakumo.explore import ExploreError, Places
    from murakumo.relations import _overlap_sql, profiles

    try:
        places = Places(project, environment)
        columns: dict[str, list[str]] = {}
        for s in found[:MAX_CHECKED]:
            columns.setdefault(s.from_entity, []).append(s.from_column)
            columns.setdefault(s.to_entity, []).append(s.to_column)
        summaries = profiles(project, columns, environment, places)
    except (ExploreError, query.QueryError) as exc:
        return str(exc)
    for s in found[MAX_CHECKED:]:
        s.reason = "Not checked: too many at once. Look at one table's suggestions to check these."
    for s in found[:MAX_CHECKED]:
        here, there = places.get(s.from_entity), places.get(s.to_entity)
        mine = summaries.get((here.entity, s.from_column))
        theirs = summaries.get((there.entity, s.to_column))
        if mine is None or theirs is None:
            missing = s.from_entity if mine is None else s.to_entity
            s.reason = f"Not checked: {missing} has no rows loaded yet."
            continue
        s.filled = round(mine.filled / mine.rows, 3) if mine.rows else 0.0
        s.unique = _is_key(project.model.entity(s.to_entity), s.to_column) or theirs.looks_unique  # type: ignore[arg-type]
        if mine.filled == 0:
            s.reason = f"Not checked: no sampled row of {s.from_entity} has a {s.from_column} yet."
            continue
        if theirs.filled == 0:
            s.reason = f"Not checked: {s.to_entity}.{s.to_column} has no values loaded yet."
            continue
        try:
            result = query.run(
                project, _overlap_sql(places, here, s.from_column, there, s.to_column), "warehouse", environment, 1, 60
            )
        except query.QueryError as exc:
            s.reason = f"Not checked: could not compare them: {exc}"
            continue
        sampled, matched = (int(v or 0) for v in result.rows[0][:2])
        s.sampled = sampled
        s.found = round(matched / sampled, 3) if sampled else 0.0
        if mine.looks_unique and s.unique and s.source == "name":
            s.cardinality = "one_to_one"
        _judge(s)
    return None


def _judge(s: Suggestion) -> None:
    share = f"{round(100 * (s.found or 0))}% of {s.sampled} sampled value{'s' if s.sampled != 1 else ''}"
    target = f"{s.to_entity}.{s.to_column}"
    if not s.unique:
        s.status = "unconfirmed"
        s.reason = f"{share} found in {target}, but its values are not unique there, so it is not a key."
    elif (s.found or 0) < CONFIRM:
        s.status = "unconfirmed"
        s.reason = f"Only {share} found in {target}."
        if s.also:
            s.reason += f" This lookup can also point to {', '.join(s.also)}: the rest may be there."
    elif s.source == "name" and s.sampled < ENOUGH:
        s.status = "unconfirmed"
        s.reason = f"{share} found in {target}, but that is too few values to be sure from names alone."
    else:
        s.status = "confirmed"
        s.reason = f"{share} found in {target}, which is unique."


def suggest(project: Project, environment: str | None = None, entity: str | None = None) -> dict[str, Any]:
    """The relationships the model does not have yet, with the proof for each: those the data
    confirms first. ``entity`` keeps those to or from one table."""
    problems: list[str] = []
    have = set()
    for r in project.model.relationships:
        for k in r.keys:
            have.add((r.from_.lower(), k.from_.lower(), r.to.lower(), k.to.lower()))
            have.add((r.to.lower(), k.to.lower(), r.from_.lower(), k.from_.lower()))
    dismissed = {str(d).lower() for d in (load_canvas(project.root).get("dismissed") or [])}

    found = _from_dynamics(project, problems)
    covered = {(s.from_entity.lower(), s.from_column.lower()) for s in found}
    found += _from_names(project, covered)
    seen: set[str] = set()
    kept = []
    for s in found:
        pair = (s.from_entity.lower(), s.from_column.lower(), s.to_entity.lower(), s.to_column.lower())
        if pair in have or s.key in dismissed or s.key in seen:
            continue
        if entity and entity.lower() not in (s.from_entity.lower(), s.to_entity.lower()):
            continue
        seen.add(s.key)
        kept.append(s)
    kept.sort(key=lambda s: (s.source != "dynamics", s.from_entity.lower(), s.from_column.lower()))
    unchecked = _check(project, kept, environment) if kept else None
    if unchecked:
        for s in kept:
            s.reason = f"Not checked: {unchecked}"
    order = {"confirmed": 0, "unconfirmed": 1, "unchecked": 2}
    kept.sort(key=lambda s: (order[s.status], s.from_entity.lower(), s.from_column.lower()))
    return {
        "suggestions": [s.as_dict() for s in kept],
        "confirmed": sum(1 for s in kept if s.status == "confirmed"),
        "problems": problems,
        "dismissed": len(dismissed),
        "rule": f"Confirmed: at least {round(CONFIRM * 100)}% of sampled values found in a unique column.",
    }


def add(project: Project, chosen: list[dict[str, str]]) -> list[str]:
    """Add the chosen suggestions ({from_entity, from_column, to_entity, to_column, cardinality}).
    A second relationship between the same two tables is told apart by its column (its role)."""
    added = []
    for item in chosen:
        source, target = item["from_entity"], item["to_entity"]
        column, to_column = item["from_column"], item["to_column"]
        exists = any(
            r.from_.lower() == source.lower()
            and r.to.lower() == target.lower()
            and any(k.from_.lower() == column.lower() and k.to.lower() == to_column.lower() for k in r.keys)
            for r in project.model.relationships
        )
        if exists:
            continue
        between = [
            r
            for r in project.model.relationships
            if r.from_.lower() == source.lower() and r.to.lower() == target.lower()
        ]
        role = None
        if (
            between
            or sum(
                1
                for i in chosen
                if i["from_entity"].lower() == source.lower() and i["to_entity"].lower() == target.lower()
            )
            > 1
        ):
            role = column.lower().removeprefix("_").removesuffix("_value").removesuffix("id").strip("_") or column
        edit.add_relationship(
            project,
            source,
            target,
            [(column, to_column)],
            Cardinality(item.get("cardinality") or "many_to_one"),
            role=role,
        )
        added.append(f"{source}.{column} → {target}.{to_column}")
    return added


__all__ = ["CONFIRM", "Suggestion", "add", "suggest"]
