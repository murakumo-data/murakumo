"""Turn the model into a build plan: which dbt models exist, what each selects, and its tests.

The plan is warehouse-aware but template-free; emitters render it. Planning never raises on a
bad model: problems become diagnostics (MK5xx) and the affected model is skipped, so one broken
mapping does not stop the rest of the project from generating.

Layers:
- every raw entity gets a staging view: snake_case names, casts to the logical type, and the
  audit columns ``_source_system`` and ``_record_hash``;
- an entity in a modelled layer is built from its mappings. Its first source entity drives the
  query and the others are joined through the model's relationships;
- SCD2 dimensions go through an intermediate view and a dbt snapshot; SCD4 splits the snapshot
  into a current table and a history table, and SCD6 adds each tracked column's current value to
  every version;
- SCD3 dimensions keep each tracked column's previous value beside it;
- incremental entities with a watermark only process new rows.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp

from murakumo.diagnostics import Diagnostic, error, warning
from murakumo.generate.targets import Target
from murakumo.ir.model import (
    Attribute,
    Cdc,
    Entity,
    EntityKind,
    History,
    KeyRole,
    Layer,
    LoadPattern,
    Mapping,
    QualityRule,
    Relationship,
    RuleAction,
    RuleType,
)
from murakumo.ir.types import parse_type
from murakumo.project import Project

# Columns the ingestion layer writes into every raw table, and staging passes through.
LANDING_COLUMNS = {"_ingested_at": "timestamp_tz", "_batch_id": "string"}
SNAPSHOT = "snp_{name}"
# Mapping expressions are written in DuckDB's SQL, the engine `murakumo verify` runs locally,
# and translated to each warehouse's dialect by SQLGlot.
EXPRESSION_DIALECT = "duckdb"
SCD2_PREP = "int_{name}__versions"
SCD4_HISTORY = "{name}_history"
# The history types that keep every version, through a snapshot.
VERSIONED = (History.SCD2, History.SCD4, History.SCD6)


def staging_name(project: Project, entity: Entity) -> str:
    """The staging view made from a raw table: stg_<source>__<table>, or the project's own pattern."""
    pattern = project.manifest.conventions.naming.get("staging", "stg_{source}__{entity}")
    source, name = snake(entity.source or "raw"), snake(entity.name)
    return pattern.format(source=source, entity=name, name=name).lower()


def snake(name: str) -> str:
    """``PULocationID`` -> ``pu_location_id``; ``VendorID`` -> ``vendor_id``; snake stays snake."""
    text = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", name)
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", text)
    return re.sub(r"_+", "_", text).strip("_").lower() or name.lower()


@dataclass
class Test:
    """A dbt data test on a column (``column`` set) or a model."""

    name: str  # unique, not_null, accepted_values, relationships, murakumo_range, ...
    column: str | None = None
    args: dict = field(default_factory=dict)
    severity: str = "error"


@dataclass
class Column:
    name: str
    sql: str  # the select expression, already in the target dialect
    data_type: str  # physical type
    description: str | None = None
    tests: list[Test] = field(default_factory=list)
    meta: dict = field(default_factory=dict)


@dataclass
class Join:
    alias: str
    relation: str  # a ref() or source() call
    on: str


@dataclass
class DbtModel:
    name: str
    layer: str  # staging | intermediate | marts | ...
    folder: str  # path under models/
    entity: Entity
    relation: str  # what the FROM clause reads: {{ source(...) }} or {{ ref(...) }}
    alias: str
    columns: list[Column]
    materialized: str = "view"
    joins: list[Join] = field(default_factory=list)
    where: str | None = None
    incremental_filter: str | None = None
    unique_key: list[str] = field(default_factory=list)
    tests: list[Test] = field(default_factory=list)
    config: dict = field(default_factory=dict)
    contract: bool = False
    description: str | None = None
    template: str | None = None  # a template of its own (cumulative tables); the layer's otherwise
    extra: dict = field(default_factory=dict)  # what that template needs


@dataclass
class Snapshot:
    name: str
    relation: str
    unique_key: list[str]
    description: str | None = None
    entity: Entity | None = None
    columns: list[Column] = field(default_factory=list)  # what it reads; dbt adds its own dbt_* columns


@dataclass
class SourceTable:
    entity: Entity
    columns: list[tuple[str, str, str | None]]  # quoted name, physical type, description


@dataclass
class SourceGroup:
    name: str
    schema: str
    description: str | None
    tables: list[SourceTable]
    freshness: dict | None = None


@dataclass
class Plan:
    project: Project
    target: Target
    sources: list[SourceGroup] = field(default_factory=list)
    models: list[DbtModel] = field(default_factory=list)
    snapshots: list[Snapshot] = field(default_factory=list)
    diagnostics: list[Diagnostic] = field(default_factory=list)

    def model(self, name: str) -> DbtModel | None:
        return next((m for m in self.models if m.name == name), None)


class _Skip(Exception):
    """An entity cannot be planned; the diagnostic is already recorded."""


class Planner:
    def __init__(self, project: Project, target: Target):
        self.project = project
        self.model = project.model
        self.target = target
        self.conventions = project.manifest.conventions
        self.plan = Plan(project=project, target=target)
        self.contracts = "marts" in project.manifest.contracts.enforce_on

    # names ------------------------------------------------------------------------------------

    def quote(self, name: str) -> str:
        return quote_identifier(name, self.target.dialect)

    def staging_name(self, entity: Entity) -> str:
        return staging_name(self.project, entity)

    def raw_schema(self, source: str) -> str:
        return f"raw_{snake(source)}"

    def relation(self, entity: Entity) -> tuple[str, dict[str, str]]:
        """How a downstream model reads an entity, and how each of its columns is named there."""
        if entity.layer is Layer.RAW:
            names = {a.name.lower(): snake(a.name) for a in entity.attributes}
            return f"{{{{ ref('{self.staging_name(entity)}') }}}}", names
        names = {a.name.lower(): a.name for a in entity.attributes}
        if entity.kind is EntityKind.SATELLITE:  # other tables read its latest row per key
            from murakumo.generate.vault import CURRENT

            return f"{{{{ ref('{CURRENT.format(name=entity.name)}') }}}}", names
        return f"{{{{ ref('{entity.name}') }}}}", names

    def file(self, entity: Entity):
        return self.project.origins.get(entity.id)

    def audit(self, name: str) -> str:
        """The name of a column Murakumo adds to modelled tables (_loaded_at, _updated_at): the
        project's own, from conventions.audit_names, or as it is."""
        return self.project.manifest.conventions.audit_names.get(name, name)

    def loaded_at(self, base: Entity, alias: str) -> Column | None:
        """When the row's source row was loaded: the raw row's _ingested_at, carried through every
        modelled table as _loaded_at, so incremental tables can pick up what arrived since."""
        if base.layer is Layer.RAW:
            source = f"{alias}._ingested_at"
        elif base.history in VERSIONED or base.kind is EntityKind.CUMULATIVE:
            return None
        else:
            source = f"{alias}.{self.quote(self.audit('_loaded_at'))}"
        data_type = self.target.physical_name("timestamp_tz")
        return Column(
            self.audit("_loaded_at"), self.cast(source, data_type), data_type, "When its source row was loaded."
        )

    def updated_at(self) -> Column:
        """When the row was last built. Cast, because ``current_timestamp`` has a different type per
        warehouse (Snowflake: TIMESTAMP_LTZ) and enforced contracts compare types exactly."""
        data_type = self.target.physical_name("timestamp_tz")
        return Column(self.audit("_updated_at"), self.cast("current_timestamp", data_type), data_type)

    def physical(self, attribute: Attribute) -> str:
        return self.target.physical(attribute.logical_type)

    def cast(self, sql: str, data_type: str) -> str:
        return f"cast({sql} as {data_type})"

    def try_cast(self, sql: str, data_type: str) -> str:
        """A conversion that gives null instead of failing (raw columns kept as text): each
        warehouse's own form (TRY_CAST, SAFE_CAST...)."""
        import sqlglot
        from sqlglot import exp

        dialect = "tsql" if self.target.dialect in ("fabric", "synapse") else self.target.dialect
        try:
            converted = exp.TryCast(
                this=sqlglot.parse_one(sql, read=dialect), to=exp.DataType.build(data_type, dialect=dialect)
            )
            return converted.sql(dialect=dialect)
        except sqlglot.errors.SqlglotError:
            return f"try_cast({sql} as {data_type})"

    def try_cast_around(self, sql: str, data_type: str) -> str:
        """``try_cast`` around SQL written for this warehouse already, left exactly as it is."""
        hole = "murakumo_value_here"
        return self.try_cast(hole, data_type).replace(hole, sql)

    # tests ------------------------------------------------------------------------------------

    def column_tests(self, entity: Entity, attribute: Attribute, column: str, history: bool = False) -> list[Test]:
        tests: list[Test] = []
        # A column is unique on its own only when it is the whole primary key; composite keys
        # get one murakumo_unique_combination test on the model instead.
        if attribute.key is KeyRole.PRIMARY and len(entity.primary_key) == 1 and not history:
            tests.append(Test("unique", column))
        if not attribute.nullable:
            tests.append(Test("not_null", column))
        if attribute.accepted_values:
            tests.append(Test("accepted_values", column, {"values": sorted(attribute.accepted_values)}))
        for rule in attribute.tests:
            tests.extend(self.rule_tests(rule, column))
        return _dedupe(tests)

    def rule_tests(self, rule: QualityRule, column: str | None, names: dict[str, str] | None = None) -> list[Test]:
        if rule.effective_action is RuleAction.QUARANTINE and rule.row_level:
            return []  # the rows that fail it are set aside before the model: see quarantine()
        severity = rule.severity.value
        columns = [names.get(c.lower(), c) if names else c for c in rule.columns]
        bounds = {k: v for k, v in (("min_value", rule.min), ("max_value", rule.max)) if v is not None}
        match rule.type:
            case RuleType.UNIQUE:
                return [Test("unique", column, severity=severity)] if column else []
            case RuleType.NOT_NULL:
                return [Test("not_null", column, severity=severity)] if column else []
            case RuleType.ACCEPTED_VALUES:
                return [Test("accepted_values", column, {"values": rule.values or []}, severity)] if column else []
            case RuleType.RANGE:
                args = {k: v for k, v in (("min_value", rule.min), ("max_value", rule.max)) if v is not None}
                return [Test("murakumo_range", column, args, severity)] if column else []
            case RuleType.UNIQUE_COMBINATION:
                return [Test("murakumo_unique_combination", None, {"columns": columns}, severity)]
            case RuleType.CUSTOM_SQL:
                return [Test("murakumo_expression", column, {"expression": rule.sql}, severity)]
            case RuleType.FRESHNESS:
                return []  # freshness belongs to sources.yml, handled there
            case RuleType.REGEX | RuleType.LENGTH:
                if not column:
                    return []
                failing = self.row_failure(rule, self.quote(column))
                return [Test("murakumo_expression", column, {"expression": f"not ({failing})"}, severity)]
            case RuleType.ROW_COUNT:
                return [Test("murakumo_row_count", None, bounds, severity)]
            case RuleType.NULL_SHARE:
                return [Test("murakumo_null_share", column, {"max_share": rule.max}, severity)] if column else []
            case RuleType.DISTINCT_COUNT:
                return [Test("murakumo_distinct_count", column, bounds, severity)] if column else []
            case RuleType.RECENT:
                hours = rule.max_age_hours
                return [Test("murakumo_recent", column, {"max_age_hours": hours}, severity)] if column else []
        return []

    def row_failure(self, rule: QualityRule, column: str | None) -> str:
        """SQL that is true for a row that fails ``rule`` (a row rule), in the target's dialect.
        ``column`` is the quoted column the rule is on, or None for a rule on the whole row."""
        dialect = self.target.dialect

        def number(value: float) -> str:
            return str(int(value)) if float(value).is_integer() else repr(value)

        def outside(expression: str) -> str:
            parts = []
            if rule.min is not None:
                parts.append(f"{expression} < {number(rule.min)}")
            if rule.max is not None:
                parts.append(f"{expression} > {number(rule.max)}")
            return " or ".join(parts)

        match rule.type:
            case RuleType.NOT_NULL:
                return f"{column} is null"
            case RuleType.ACCEPTED_VALUES:
                values = ", ".join("'" + str(v).replace("'", "''") + "'" for v in rule.values or [])
                return f"{column} is not null and {column} not in ({values})"
            case RuleType.RANGE:
                return f"{column} is not null and ({outside(column)})"
            case RuleType.REGEX:
                pattern = exp.Literal.string(rule.pattern or "")
                matches = exp.RegexpLike(this=sqlglot.parse_one(column, read=dialect), expression=pattern)
                return f"{column} is not null and not {matches.sql(dialect=dialect)}"
            case RuleType.LENGTH:
                length = exp.Length(this=sqlglot.parse_one(column, read=dialect)).sql(dialect=dialect)
                return f"{column} is not null and ({outside(length)})"
            case RuleType.CUSTOM_SQL:
                return f"not ({rule.sql})"
        raise ValueError(f"{rule.type.value} is not a row rule")

    def quarantine(self, entity: Entity, names: dict[str, str]) -> list[tuple[str, str]]:
        """The rules that set rows aside, as (rule name, SQL true for a row that fails it)."""
        found = []
        for attribute in entity.attributes:
            for rule in attribute.tests:
                if rule.effective_action is RuleAction.QUARANTINE and rule.row_level:
                    column = self.quote(names[attribute.name.lower()])
                    found.append(
                        (f"{names[attribute.name.lower()]}: {rule.type.value}", self.row_failure(rule, column))
                    )
        for index, rule in enumerate(entity.tests):
            if rule.effective_action is RuleAction.QUARANTINE and rule.type is RuleType.CUSTOM_SQL:
                found.append((rule.description or f"rule {index + 1}: custom_sql", self.row_failure(rule, None)))
        return found

    def quarantine_name(self, entity: Entity) -> str:
        return f"{self.staging_name(entity)}__quarantine"

    # staging ----------------------------------------------------------------------------------

    def plan_staging(self, entity: Entity) -> DbtModel:
        alias = "source"
        columns: list[Column] = []
        text = self.project.manifest.modelling.raw_columns == "text"
        string = self.target.physical_name("string")
        for attribute in entity.attributes:
            name = snake(attribute.name)
            data_type = self.physical(attribute)
            convert = self.try_cast if text and data_type != string else self.cast
            read = f"{alias}.{self.quote(attribute.name)}"
            if attribute.from_json is not None:
                # Unpacked from a JSON column: read its value as text, then convert, null if it is not one
                from murakumo.generate.json_fields import extract

                holder = entity.attribute(attribute.from_json.column)
                held = string if text or holder is None else self.physical(holder)
                read = extract(
                    f"{alias}.{self.quote(attribute.from_json.column)}", held, attribute.from_json, self.target.dialect
                )
                convert = (lambda sql, _t: sql) if data_type == string else self.try_cast_around
            columns.append(
                Column(
                    name=name,
                    sql=convert(read, data_type),
                    data_type=data_type,
                    description=attribute.description,
                    tests=self.column_tests(entity, attribute, name),
                    meta=_meta(attribute),
                )
            )
        for name, logical in LANDING_COLUMNS.items():
            columns.append(Column(name, f"{alias}.{name}", self.target.physical(parse_type(logical))))
        columns.append(
            Column(
                "_source_system",
                f"'{entity.source}'",
                self.target.physical_name("string"),
                "Source system the row came from.",
            )
        )
        columns.append(
            Column(
                "_record_hash",
                f"{{{{ murakumo_record_hash({_quoted_list(self, entity)}, '{alias}') }}}}",
                self.target.physical_name("string"),
                "Hash of every source column, to detect changed rows.",
            )
        )
        tests = []
        names = {a.name.lower(): snake(a.name) for a in entity.attributes}
        for rule in entity.tests:
            tests.extend(self.rule_tests(rule, None, names))
        pk = [snake(a.name) for a in entity.primary_key]
        if len(pk) > 1:
            tests.append(Test("murakumo_unique_combination", None, {"columns": pk}))
        extra = {}
        if entity.load is LoadPattern.CDC and entity.primary_key:
            # A change feed: the latest change of each key, and no key whose latest change deleted it.
            settings = entity.cdc or Cdc()
            latest = [settings.order or entity.watermark, "_ingested_at"]
            operation = entity.attribute(settings.operation) if settings.operation else None
            extra["cdc"] = {
                "keys": [self.quote(a.name) for a in entity.primary_key],
                "order": [self.quote(c) for c in dict.fromkeys(c for c in latest if c)],
                "operation": self.cast(self.quote(operation.name), string) if operation else None,
                "deletes": [d.lower().replace("'", "''") for d in settings.deletes],
            }
        rules = self.quarantine(entity, names)
        if rules:
            extra["quarantine"] = [(name.replace("'", "''"), failing) for name, failing in rules]
            extra["side"] = "passed"
        if self.project.manifest.quality.reconciliation:
            # Every raw row is in staging or set aside: none lost, none made up.
            reconcile: dict = {"source": f"source('{snake(entity.source or 'raw')}', '{entity.name}')"}
            if not extra.get("cdc"):  # a change feed keeps one row per key, on purpose
                tests.append(Test("murakumo_reconciles", None, reconcile))
        return DbtModel(
            extra=extra,
            name=self.staging_name(entity),
            layer="staging",
            folder=f"staging/{snake(entity.source or 'raw')}",
            entity=entity,
            relation=f"{{{{ source('{snake(entity.source or 'raw')}', '{entity.name}') }}}}",
            alias=alias,
            columns=columns,
            materialized="view",
            tests=tests,
            description=entity.description,
        )

    def plan_quarantine(self, staging: DbtModel) -> DbtModel:
        """The rows of a raw table that failed a quarantine rule, with the first rule each failed.
        Rebuilt each run from the raw table, so it always holds what the raw table holds that is bad."""
        entity = staging.entity
        string = self.target.physical_name("string")
        columns = [Column(c.name, c.sql, c.data_type, c.description) for c in staging.columns]
        columns.append(Column("_failed_rule", "_failed_rule", string, "The first quarantine rule the row failed."))
        # Reconciliation counts both sides, so it runs once both are built: on this one.
        tests = []
        for test in [t for t in staging.tests if t.name == "murakumo_reconciles"]:
            staging.tests.remove(test)
            tests.append(Test(test.name, None, {**test.args, "other": f"ref('{staging.name}')"}, test.severity))
        return DbtModel(
            tests=tests,
            extra={**staging.extra, "side": "quarantined"},
            name=self.quarantine_name(entity),
            layer="staging",
            folder=staging.folder,
            entity=entity,
            relation=staging.relation,
            alias=staging.alias,
            columns=columns,
            materialized="table",
            description=f"Rows of {entity.name} set aside by a quarantine rule; staging has the others.",
        )

    # modelled layers --------------------------------------------------------------------------

    def plan_modelled(self, entity: Entity) -> list[DbtModel]:
        if entity.kind is EntityKind.CUMULATIVE:
            return [self.cumulative(entity)]
        if entity.sql:
            return [self.plan_query(entity)]
        if not entity.mappings:
            self.plan.diagnostics.append(
                warning("MK504", f"{entity.name} has no mappings, so there is nothing to generate", self.file(entity))
            )
            raise _Skip
        referenced = self.referenced_entities(entity)
        base = referenced[0]
        aliases = {base.name.lower(): _alias(base.name, set())}
        relation, _ = self.relation(base)
        joins = self.joins(entity, base, referenced[1:], aliases)

        columns: list[Column] = []
        mapped = {m.target.lower(): m for m in entity.mappings}
        history = entity.history in VERSIONED
        for attribute in entity.attributes:
            data_type = self.physical(attribute)
            mapping = mapped.get(attribute.name.lower())
            if attribute.key is KeyRole.SURROGATE and (mapping is None or not mapping.expression):
                sql = self.surrogate_sql(entity, mapping, mapped, aliases)
                columns.append(
                    Column(
                        name=attribute.name,
                        sql=self.cast(sql, data_type),
                        data_type=data_type,
                        description=attribute.description
                        or f"A hash of {self.surrogate_of(entity, mapping)}: the same row always gets the same key.",
                        tests=self.column_tests(entity, attribute, attribute.name, history=history),
                        meta=_meta(attribute),
                    )
                )
                continue
            if mapping is None:
                self.plan.diagnostics.append(
                    warning(
                        "MK503",
                        f"{entity.name}.{attribute.name} has no mapping; it will be null",
                        self.file(entity),
                        f"attributes[{attribute.name}]",
                    )
                )
                sql = "null"
            else:
                sql = self.mapping_sql(entity, mapping, aliases)
            meta = _meta(attribute)
            if mapping is not None:
                from murakumo.lineage import mapping_reads  # lineage reads the plan's dialect

                reads = mapping_reads(self.project, mapping)
                if reads:
                    meta["lineage"] = [f"{e}.{c}" for e, c in reads]
            columns.append(
                Column(
                    name=attribute.name,
                    sql=self.cast(sql, data_type),
                    data_type=data_type,
                    description=attribute.description,
                    tests=self.column_tests(entity, attribute, attribute.name, history=history),
                    meta=meta,
                )
            )
        columns.append(self.updated_at())
        loaded = self.loaded_at(base, aliases[base.name.lower()])
        if loaded is not None:
            columns.append(loaded)

        names = {a.name.lower(): a.name for a in entity.attributes}
        tests: list[Test] = []
        for rule in entity.tests:
            tests.extend(self.rule_tests(rule, None, names))
        unique_columns = list(entity.grain) or [a.name for a in entity.primary_key]
        if len(unique_columns) > 1 and not history:
            tests.append(Test("murakumo_unique_combination", None, {"columns": unique_columns}))

        incremental = (
            entity.load is LoadPattern.INCREMENTAL
            or entity.kind is EntityKind.ACCUMULATING
            or entity.history is History.SCD3  # it needs the previous run's values
        ) and not history
        model = DbtModel(
            name=entity.name,
            layer=entity.layer.value,
            folder=f"{entity.layer.value}/{snake(entity.domain or 'core')}",
            entity=entity,
            relation=relation,
            alias=aliases[base.name.lower()],
            columns=columns,
            joins=joins,
            materialized="incremental" if incremental else "table",
            unique_key=list(entity.grain) or [a.name for a in entity.primary_key],
            tests=tests,
            contract=self.contracts and entity.layer is Layer.MARTS and not history,
            description=entity.description,
            config=self.warehouse_config(entity),
        )
        self.apply_rows(entity, model, aliases)
        if incremental and loaded is not None and entity.incremental_by == "load_time":
            # What was loaded since the last run (looking back a little, for stragglers): late rows
            # are picked up, and rows processed again are replaced by key.
            floor = self.cast("'1900-01-01'", loaded.data_type)
            latest = f"coalesce(max({self.quote(self.audit('_loaded_at'))}), {floor})"
            if entity.lookback_hours:
                latest = f"{{{{ dbt.dateadd('hour', -{int(entity.lookback_hours)}, \"{latest}\") }}}}"
            model.incremental_filter = f"{loaded.sql} > (select {latest} from {{{{ this }}}})"
        elif incremental and entity.watermark:
            watermark = mapped.get(entity.watermark.lower())
            target_column = entity.attribute(entity.watermark)
            if watermark is not None and target_column is not None:
                floor = self.cast("'1900-01-01'", self.physical(target_column))
                model.incremental_filter = (
                    f"{self.mapping_sql(entity, watermark, aliases)} > "
                    f"(select coalesce(max({self.quote(entity.watermark)}), {floor}) from {{{{ this }}}})"
                )
        if entity.kind is EntityKind.ACCUMULATING:
            return [self.accumulating(entity, model)]
        if entity.kind in (EntityKind.HUB, EntityKind.LINK, EntityKind.SATELLITE):
            from murakumo.generate import vault

            return vault.plan(self, entity, model)
        if entity.history is History.SCD3:
            return [self.scd3(entity, model)]
        if not history:
            model.extra["unknown"] = self.unknown_row(entity, model.columns)
            return [model]
        return self.scd2(entity, model)

    def cumulative(self, entity: Entity) -> DbtModel:
        """One row per key per day, each carrying the key's whole history (the brief's cumulative pattern).

        Each run computes one day (``run_date``, or the latest day with activity): yesterday's row
        for every key, with today's activity put in front of its arrays.
        """
        from murakumo.expressions import check_expression

        settings = entity.cumulative
        if settings is None or not entity.grain:
            raise _Skip  # reported by validate (MK310, MK312)
        source_name, _, date_column = settings.date.partition(".")
        base = self.model.entity(source_name)
        if base is None:
            self.plan.diagnostics.append(error("MK207", f"{settings.date} does not exist", self.file(entity)))
            raise _Skip
        relation, names = self.relation(base)
        aliases = {base.name.lower(): "src"}
        mapped = {m.target.lower(): m for m in entity.mappings}
        keys = []
        for key in entity.grain:
            attribute = entity.attribute(key)
            mapping = mapped.get(key.lower())
            if attribute is None or mapping is None:
                self.plan.diagnostics.append(
                    error("MK508", f"{entity.name}: grain column {key} needs a column and a mapping", self.file(entity))
                )
                raise _Skip
            keys.append((attribute.name, self.mapping_sql(entity, mapping, aliases), self.physical(attribute)))
        if date_column.lower() not in names:
            self.plan.diagnostics.append(error("MK207", f"{settings.date} does not exist", self.file(entity)))
            raise _Skip
        date_sql = f"src.{self.quote(names[date_column.lower()])}"
        measures = []
        for name, expression in settings.measures.items():
            check = check_expression(self.project, expression)
            mapping = Mapping(target=entity.grain[0], sources=check.references, expression=expression)
            logical = check.type or "double"
            element = self.target.physical(parse_type(logical))
            measures.append((name, self.mapping_sql(entity, mapping, aliases), element, logical))

        a = _ARRAYS.get(self.target.dialect, _ARRAYS["duckdb"])
        date_type = self.target.physical_name("date")
        columns = [Column(n, n, t) for n, _, t in keys]
        columns.append(Column("dates_active", "dates_active", self.target.physical_name("array<date>")))
        for name, _, _, logical in measures:
            columns.append(Column(name, name, self.target.physical(parse_type(f"array<{logical}>"))))
        columns += [
            Column("days_active", "days_active", self.target.physical_name("bigint"), "How many days it was active."),
            Column("last_active", "last_active", date_type, "Its latest active day."),
            Column("snapshot_date", "snapshot_date", date_type, "The day this row describes."),
        ]
        unique = [k for k, _, _ in keys] + ["snapshot_date"]
        return DbtModel(
            name=entity.name,
            layer=entity.layer.value,
            folder=f"{entity.layer.value}/{snake(entity.domain or 'core')}",
            entity=entity,
            relation=relation,
            alias="src",
            columns=columns,
            materialized="incremental",
            unique_key=unique,
            tests=[Test("murakumo_unique_combination", None, {"columns": unique})],
            description=entity.description,
            template="cumulative.sql.j2",
            extra={
                "keys": keys,
                "date": date_sql,
                "date_type": date_type,
                "measures": measures,
                "array": a,
                "array_type": {
                    "dates_active": self.target.physical_name("array<date>"),
                    **{n: self.target.physical(parse_type(f"array<{lg}>")) for n, _, _, lg in measures},
                },
            },
        )

    def tracked(self, entity: Entity, keys: list[str]) -> list[Attribute]:
        """The columns whose changes SCD3 and SCD6 keep: ``tracked``, else every column but the keys."""
        if entity.tracked:
            return [a for a in (entity.attribute(n) for n in entity.tracked) if a is not None]
        lowered = {k.lower() for k in keys}
        return [a for a in entity.attributes if a.name.lower() not in lowered and a.key is None]

    def scd3(self, entity: Entity, model: DbtModel) -> DbtModel:
        """SCD3: one row per key, with each tracked column's previous value beside it. Incremental,
        so each run compares what arrives with the row it replaces."""
        keys = list(entity.grain) or self.keys_of(entity)
        if not keys:
            self.plan.diagnostics.append(
                error("MK505", f"{entity.name} keeps scd3 history but has no primary or natural key", self.file(entity))
            )
            raise _Skip
        base = list(model.columns)
        previous = []
        for attribute in self.tracked(entity, keys):
            data_type = self.physical(attribute)
            previous.append(
                Column(
                    f"previous_{attribute.name}",
                    attribute.name,
                    data_type,
                    f"{attribute.name} before its latest change; null if it has not changed.",
                    meta=_meta(attribute),
                )
            )
        model.columns = base + previous
        model.materialized = "incremental"
        model.unique_key = keys
        model.template = "scd3.sql.j2"
        unknown = self.unknown_row(entity, base)
        model.extra = {
            "base": base,
            "previous": previous,
            "keys": keys,
            "unknown": unknown + [self.cast("null", c.data_type) for c in previous] if unknown else [],
        }
        return model

    def scd2(self, entity: Entity, versions: DbtModel) -> list[DbtModel]:
        """SCD2: the mapped rows as a view, a snapshot that keeps every version, and the dimension on top.

        SCD6 adds each tracked column's current value to every version. SCD4 splits it in two: the
        dimension holds only the current version of each key, and ``<name>_history`` every version.
        """
        keys = [a.name for a in entity.primary_key if a.key is KeyRole.PRIMARY] or [
            a.name for a in entity.attributes if a.key is KeyRole.NATURAL
        ]
        if not keys:
            self.plan.diagnostics.append(
                error("MK505", f"{entity.name} keeps scd2 history but has no primary or natural key", self.file(entity))
            )
            raise _Skip
        versions.name = SCD2_PREP.format(name=entity.name)
        versions.layer = "intermediate"
        versions.folder = f"intermediate/{snake(entity.domain or 'core')}"
        versions.materialized = "view"
        versions.contract = False
        versions.config = {k: v for k, v in versions.config.items() if k != "post_hook"}  # masking: the table's
        versions.tests = []
        versions.columns = [
            c for c in versions.columns if c.name not in (self.audit("_updated_at"), self.audit("_loaded_at"))
        ]
        for column in versions.columns:  # one row per key before the snapshot adds versions
            column.tests = [Test("unique", column.name)] if column.name in keys and len(keys) == 1 else []
        snapshot = Snapshot(
            name=SNAPSHOT.format(name=entity.name),
            relation=f"ref('{versions.name}')",
            unique_key=keys,
            description=f"Every version of {entity.name}.",
            entity=entity,
            columns=versions.columns,
        )
        self.plan.snapshots.append(snapshot)

        timestamp = self.target.physical_name("timestamp")
        columns = [
            Column(c.name, f"versions.{self.quote(c.name)}", c.data_type, c.description, meta=c.meta)
            for c in versions.columns
        ]
        for column, attribute in zip(columns, entity.attributes, strict=False):
            column.tests = self.column_tests(entity, attribute, column.name, history=True)
        columns += [
            Column(
                "valid_from", self.cast("versions.dbt_valid_from", timestamp), timestamp, "When this version began."
            ),
            Column(
                "valid_to", self.cast("versions.dbt_valid_to", timestamp), timestamp, "When it ended; null if current."
            ),
            Column(
                "is_current",
                "versions.dbt_valid_to is null",
                self.target.physical_name("boolean"),
                "True for the latest version.",
            ),
            self.updated_at(),
        ]
        if entity.history is History.SCD6:
            order = ", ".join(f"versions.{self.quote(k)}" for k in keys)
            current = [
                Column(
                    f"current_{a.name}",
                    f"first_value(versions.{self.quote(a.name)}) over "
                    f"(partition by {order} order by versions.dbt_valid_from desc)",
                    self.physical(a),
                    f"{a.name} as it is now, on every version.",
                    meta=_meta(a),
                )
                for a in self.tracked(entity, keys)
            ]
            columns = columns[:-1] + current + columns[-1:]
        if entity.history is History.SCD4:
            return [versions, *self.scd4(entity, snapshot, columns, keys)]
        timestamps = {"valid_from": self.cast("'1900-01-01'", timestamp), "is_current": "true"}
        unknown = self.unknown_row(entity, columns, timestamps)
        dimension = DbtModel(
            name=entity.name,
            layer=entity.layer.value,
            folder=f"{entity.layer.value}/{snake(entity.domain or 'core')}",
            entity=entity,
            relation=f"{{{{ ref('{snapshot.name}') }}}}",
            alias="versions",
            columns=columns,
            materialized="table",
            tests=[Test("murakumo_unique_combination", None, {"columns": [*keys, "valid_from"]})],
            contract=self.contracts and entity.layer is Layer.MARTS,
            description=entity.description,
            config=self.warehouse_config(entity),
            extra={"unknown": unknown},
        )
        return [versions, dimension]

    def scd4(self, entity: Entity, snapshot: Snapshot, columns: list[Column], keys: list[str]) -> list[DbtModel]:
        """SCD4: the current version of each key in the dimension, every version in its history table."""
        folder = f"{entity.layer.value}/{snake(entity.domain or 'core')}"
        relation = f"{{{{ ref('{snapshot.name}') }}}}"
        current_columns = [c for c in columns if c.name not in ("valid_to", "is_current")]
        for column, attribute in zip(current_columns, entity.attributes, strict=False):
            column.tests = self.column_tests(entity, attribute, column.name)
        since = next(c for c in current_columns if c.name == "valid_from")
        since.description = "Since when this version has been current."
        timestamp = self.target.physical_name("timestamp")
        unknown = self.unknown_row(entity, current_columns, {"valid_from": self.cast("'1900-01-01'", timestamp)})
        current = DbtModel(
            name=entity.name,
            layer=entity.layer.value,
            folder=folder,
            entity=entity,
            relation=relation,
            alias="versions",
            columns=current_columns,
            materialized="table",
            where="versions.dbt_valid_to is null",
            tests=[Test("murakumo_unique_combination", None, {"columns": keys})] if len(keys) > 1 else [],
            contract=self.contracts and entity.layer is Layer.MARTS,
            description=entity.description,
            config=self.warehouse_config(entity),
            extra={"unknown": unknown},
        )
        history_columns = [Column(c.name, c.sql, c.data_type, c.description, meta=dict(c.meta)) for c in columns]
        history = DbtModel(
            name=SCD4_HISTORY.format(name=entity.name),
            layer=entity.layer.value,
            folder=folder,
            entity=entity,
            relation=relation,
            alias="versions",
            columns=history_columns,
            materialized="table",
            tests=[Test("murakumo_unique_combination", None, {"columns": [*keys, "valid_from"]})],
            contract=self.contracts and entity.layer is Layer.MARTS,
            description=f"Every version of {entity.name}, with when each was current.",
            config=self.warehouse_config(entity),
            extra={"history": True},
        )
        return [current, history]

    # unknown members --------------------------------------------------------------------------

    def has_unknown(self, entity: Entity) -> bool:
        """Whether a dimension has an unknown member: its own setting, else modelling.unknown_members."""
        if entity.kind is not EntityKind.DIMENSION or not self.keys_of(entity):
            return False
        wanted = entity.unknown_member
        return self.project.manifest.modelling.unknown_members if wanted is None else wanted

    def keys_of(self, entity: Entity) -> list[str]:
        return [a.name for a in entity.primary_key] or [a.name for a in entity.attributes if a.key is KeyRole.NATURAL]

    def unknown_value(self, attribute: Attribute | None, key: bool) -> str:
        """What the unknown member holds in a column: -1 for its key, "Unknown" for its text."""
        if attribute is None:
            return "null"
        family = attribute.logical_type.family
        if key:
            return "-1" if family in ("integer", "number") else "'-1'"
        if family == "text" and not attribute.accepted_values:
            return "'Unknown'"
        if attribute.nullable or attribute.accepted_values:
            return "null"
        return {"integer": "0", "number": "0", "boolean": "false", "date": "'1900-01-01'"}.get(
            family, "'1900-01-01'" if family.startswith("timestamp") else "null"
        )

    def unknown_row(self, entity: Entity, columns: list[Column], fixed: dict[str, str] | None = None) -> list[str]:
        """The unknown member's row, a value per column (in order), or none for a table without one."""
        if not self.has_unknown(entity):
            return []
        # Every key column, surrogate ones too, holds -1 for the unknown member
        keys = {k.lower() for k in self.keys_of(entity)} | {a.name.lower() for a in entity.attributes if a.key}
        values = []
        for column in columns:
            if fixed and column.name in fixed:
                values.append(fixed[column.name])
                continue
            if column.name == self.audit("_updated_at"):
                value = "current_timestamp"
            else:
                value = self.unknown_value(entity.attribute(column.name), column.name.lower() in keys)
            values.append(self.cast(value, column.data_type))
        return values

    def unknown_keys(self) -> None:
        """Facts point at a dimension's unknown member when their key to it is missing."""
        built = {m.entity.name.lower(): m for m in self.plan.models if m.layer != "intermediate" and not is_history(m)}
        for rel in self.model.pointing:
            child, parent = built.get(rel.from_.lower()), built.get(rel.to.lower())
            if child is None or parent is None or len(rel.keys) != 1 or not self.has_unknown(parent.entity):
                continue
            if child.entity.kind is EntityKind.DIMENSION:
                continue  # a snowflaked dimension keeps its own nulls
            column = next((c for c in child.columns if c.name.lower() == rel.keys[0].from_.lower()), None)
            target = parent.entity.attribute(rel.keys[0].to)
            if column is None or target is None or column.sql.startswith("coalesce("):
                continue
            missing = self.cast(self.unknown_value(target, key=True), column.data_type)
            column.sql = f"coalesce({column.sql}, {missing})"
            column.description = (column.description + " " if column.description else "") + (
                f"-1 (the unknown {parent.name}) when it is missing."
            )

    # accumulating snapshots -------------------------------------------------------------------

    def accumulating(self, entity: Entity, model: DbtModel) -> DbtModel:
        """One row per key, updated as it passes each milestone: a milestone once reached keeps its
        date, and the time between consecutive milestones is computed."""
        settings = entity.accumulating
        keys = list(entity.grain) or [a.name for a in entity.primary_key]
        if settings is None or not keys:
            raise _Skip  # reported by validate (MK314)
        milestones = []
        for name in settings.milestones:
            attribute = entity.attribute(name)
            if attribute is None:
                raise _Skip  # reported by validate (MK315)
            milestones.append(attribute.name)
        unit = settings.unit
        number = self.target.physical_name("bigint")
        base = list(model.columns)
        derived = []
        for start, end in zip(milestones, milestones[1:], strict=False):
            derived.append(
                Column(
                    f"{start}_to_{end}_{unit}s",
                    # Cast: a difference is an integer on some warehouses and a bigint on others, and
                    # the model's contract names one type.
                    self.cast(
                        f"{{{{ dbt.datediff('merged.{self.quote(start)}', 'merged.{self.quote(end)}', '{unit}') }}}}",
                        number,
                    ),
                    number,
                    f"{unit.capitalize()}s from {start} to {end}; null until both are reached.",
                )
            )
        text = self.target.physical_name("string")
        reached = " ".join(f"when merged.{self.quote(m)} is not null then '{m}'" for m in reversed(milestones))
        derived.append(Column("current_milestone", f"case {reached} end", text, "The latest milestone it has reached."))
        model.columns = base + derived
        model.materialized = "incremental"
        model.unique_key = keys
        model.template = "accumulating.sql.j2"
        model.extra = {"base": base, "derived": derived, "milestones": milestones, "keys": keys}
        return model

    def referenced_entities(self, entity: Entity) -> list[Entity]:
        """The entities an entity's mappings read, in first-use order."""
        seen: dict[str, Entity] = {}
        for mapping in entity.mappings:
            for ref in mapping.sources:
                name = ref.split(".", 1)[0].lower()
                found = self.model.entity(name)
                if found is None:
                    self.plan.diagnostics.append(
                        error("MK207", f"mapping source entity {name!r} does not exist", self.file(entity))
                    )
                    raise _Skip
                seen.setdefault(name, found)
        if not seen:
            self.plan.diagnostics.append(
                error(
                    "MK506",
                    f"{entity.name}: no mapping names a source column, so there is no table to select from",
                    self.file(entity),
                )
            )
            raise _Skip
        return list(seen.values())

    def joins(self, entity: Entity, base: Entity, others: list[Entity], aliases: dict[str, str]) -> list[Join]:
        joins = []
        for other in others:
            candidates = [r for r in self.model.relationships if _connects(r, base, other)]
            if len(candidates) != 1:
                problem = "no relationship" if not candidates else f"{len(candidates)} relationships"
                self.plan.diagnostics.append(
                    error(
                        "MK501",
                        f"{entity.name} reads {base.name} and {other.name}, but there is {problem} between them; "
                        "the join needs exactly one",
                        self.file(entity),
                    )
                )
                raise _Skip
            rel = candidates[0]
            alias = _alias(other.name, set(aliases.values()))
            aliases[other.name.lower()] = alias
            _, base_names = self.relation(base)
            relation, other_names = self.relation(other)
            pairs = []
            for key in rel.keys:
                if rel.from_.lower() == base.name.lower():
                    left, right = key.from_, key.to
                else:
                    left, right = key.to, key.from_
                pairs.append(
                    f"{aliases[base.name.lower()]}.{self.quote(base_names[left.lower()])} = "
                    f"{alias}.{self.quote(other_names[right.lower()])}"
                )
            joins.append(Join(alias, relation, " and ".join(pairs)))
        return joins

    def surrogate_of(self, entity: Entity, mapping) -> str:
        if mapping is not None and mapping.sources:
            return ", ".join(mapping.sources)
        natural = [a.name for a in entity.attributes if a.key is KeyRole.NATURAL]
        return ", ".join(natural or list(entity.grain) or (entity.rows.one_per if entity.rows else []))

    def surrogate_sql(self, entity: Entity, mapping, mapped: dict, aliases: dict[str, str]) -> str:
        """A surrogate key: an MD5 hash of what it is made from, the same for the same row every
        run. Its own mapping's columns, or else the table's natural key (or grain, or one row per)."""
        parts: list[str] = []
        if mapping is not None and mapping.sources:
            for source in mapping.sources:
                one = mapping.model_copy(update={"sources": [source], "expression": None})
                parts.append(self.mapping_sql(entity, one, aliases))
        else:
            natural = [a.name for a in entity.attributes if a.key is KeyRole.NATURAL]
            names = natural or list(entity.grain) or (list(entity.rows.one_per) if entity.rows else [])
            for name in names:
                own = mapped.get(name.lower())
                if own is None:
                    continue
                parts.append(self.mapping_sql(entity, own, aliases))
        if not parts:
            self.plan.diagnostics.append(
                warning(
                    "MK503",
                    f"{entity.name}: its surrogate key has nothing to be made from: mark its natural key "
                    "(key: natural), or map the key to the columns it identifies",
                    self.file(entity),
                )
            )
            return "null"
        holes = [f"murakumo_p{i}" for i in range(len(parts))]
        generic = "md5(" + " || '|' || ".join(f"coalesce(cast({h} as varchar), '')" for h in holes) + ")"
        dialect = "tsql" if self.target.dialect in ("fabric", "synapse") else self.target.dialect
        written = sqlglot.transpile(generic, read=EXPRESSION_DIALECT, write=dialect)[0]
        if dialect == "tsql":
            written = f"convert(varchar(32), {written}, 2)"
        for hole, part in sorted(zip(holes, parts, strict=True), key=lambda hp: -len(hp[0])):
            written = re.sub(rf"\b{hole}\b", lambda _m, part=part: part, written)
        return written

    def apply_rows(self, entity: Entity, model: DbtModel, aliases: dict[str, str] | None) -> None:
        """Which rows it keeps: the conditions as its where clause, and one row per key, the newest."""
        rows = entity.rows
        if rows is None:
            return
        if rows.where and aliases is not None:
            parts = [f"({self.condition_sql(entity, text, aliases)})" for text in rows.where]
            model.where = " and ".join([*([model.where] if model.where else []), *parts])
        if rows.distinct and not rows.one_per:
            # Every column of the table but Murakumo's own: rows that repeat another in all of them
            own = {self.audit("_updated_at").lower(), self.audit("_loaded_at").lower()}
            keys = [c.name for c in model.columns if c.name.lower() not in own]
            loaded_name = self.audit("_loaded_at")
            loaded = [c.name for c in model.columns if c.name.lower() == loaded_name.lower()]
            model.extra["one_per"] = {
                "note": "Rows that repeat another in every column, once",
                "keys": [self.quote(k) for k in keys],
                "order": [f"{self.quote(c)} desc" for c in loaded] or [self.quote(k) for k in keys],
                "columns": [self.quote(c.name) for c in model.columns],
            }
        if rows.one_per:
            names = {c.name.lower(): c.name for c in model.columns}
            keys = [names.get(k.lower()) for k in rows.one_per]
            if None in keys:
                missing = [k for k in rows.one_per if k.lower() not in names]
                self.plan.diagnostics.append(
                    error(
                        "MK334",
                        f"{entity.name}: one row per {', '.join(missing)}, which it has no column for",
                        self.file(entity),
                    )
                )
                raise _Skip
            order = [f"{self.quote(names[c.lower()])} desc" for c in rows.latest_by if c.lower() in names]
            loaded_name = self.audit("_loaded_at")
            if not order and loaded_name.lower() in names:
                order = [f"{self.quote(names[loaded_name.lower()])} desc"]
            model.extra["one_per"] = {
                "keys": [self.quote(k) for k in keys],  # type: ignore[arg-type]
                "order": order or [self.quote(k) for k in keys],  # type: ignore[arg-type]
                "columns": [self.quote(c.name) for c in model.columns],
            }

    def condition_sql(self, entity: Entity, text: str, aliases: dict[str, str]) -> str:
        """A condition over the tables a model reads (``companies.status = 'active'``, or a bare
        column when only one of them has it), in the target dialect."""
        resolved: dict[str, tuple[str, str]] = {}
        bare: dict[str, list[tuple[str, str]]] = {}
        for name, alias in aliases.items():
            source = self.model.entity(name)
            if source is None:
                continue
            _, names = self.relation(source)
            for lower, actual in names.items():
                resolved[f"{source.name.lower()}.{lower}"] = (alias, actual)
                bare.setdefault(lower, []).append((alias, actual))
        try:
            tree = sqlglot.parse_one(text, read=EXPRESSION_DIALECT)
        except sqlglot.errors.ParseError as exc:
            self.plan.diagnostics.append(
                error("MK508", f"{entity.name}: cannot read the condition {text!r}: {exc}", self.file(entity))
            )
            raise _Skip from None

        def rewrite(node: exp.Expression) -> exp.Expression:
            if not isinstance(node, exp.Column):
                return node
            if node.table:
                found = resolved.get(f"{node.table.lower()}.{node.name.lower()}")
            else:
                options = bare.get(node.name.lower(), [])
                found = options[0] if len(options) == 1 else None
            if found is None:
                where = f"{node.table}.{node.name}" if node.table else node.name
                self.plan.diagnostics.append(
                    error(
                        "MK508",
                        f"{entity.name}: the condition {text!r} reads {where}, which is not a column of the tables "
                        f"its columns come from ({', '.join(sorted(aliases))}); write it as table.column",
                        self.file(entity),
                    )
                )
                raise _Skip
            alias, column = found
            return exp.column(column, table=alias, quoted=not re.fullmatch(r"[a-z_][a-z0-9_]*", column))

        return _text_concat_arguments(tree.transform(rewrite)).sql(dialect=self.target.dialect)

    def plan_query(self, entity: Entity) -> DbtModel:
        """A table built from its own query: the tables it names become refs (or sources), and its
        result is cast to the table's columns, so types, tests and contracts hold as for any other."""
        try:
            tree = sqlglot.parse_one(entity.sql or "", read=EXPRESSION_DIALECT)
        except sqlglot.errors.ParseError as exc:
            self.plan.diagnostics.append(
                error("MK509", f"{entity.name}: cannot read its query: {exc}", self.file(entity))
            )
            raise _Skip from None
        if not isinstance(tree, exp.Query):
            self.plan.diagnostics.append(
                error("MK509", f"{entity.name}: its query must be one SELECT", self.file(entity))
            )
            raise _Skip
        named = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}
        holes: dict[str, str] = {}
        reads: list[str] = []
        for table in list(tree.find_all(exp.Table)):
            name = table.name
            if not name or name.lower() in named:
                continue
            source = self.model.entity(name)
            if source is None or source is entity:
                self.plan.diagnostics.append(
                    error(
                        "MK509",
                        f"{entity.name}: its query reads {name}, which is not a table of the model",
                        self.file(entity),
                    )
                )
                raise _Skip
            relation, _ = self.relation(source)
            reads.append(source.name)
            hole = f"murakumo_table_{len(holes)}"
            holes[hole] = relation
            alias = table.alias or source.name
            table.replace(exp.alias_(exp.to_table(hole), alias, table=True) if alias else exp.to_table(hole))
        if self.target.dialect in T_SQL:
            for select in list(tree.find_all(exp.Select)):
                for projection in select.expressions:
                    target = projection.this if isinstance(projection, exp.Alias) else projection
                    target.replace(_bit_values(target.copy(), self.target.dialect))
        written = tree.sql(dialect=self.target.dialect, pretty=True)
        for hole, relation in holes.items():
            written = re.sub(rf"\b{hole}\b", lambda _m, r=relation: r, written)
        selects = tree.selects if hasattr(tree, "selects") else []
        made = {(s.alias_or_name or "").lower() for s in selects}
        if "*" not in made:
            missing = [a.name for a in entity.attributes if a.name.lower() not in made]
            if missing:
                self.plan.diagnostics.append(
                    error(
                        "MK509",
                        f"{entity.name}: its query gives no {', '.join(missing)}; name each column with AS",
                        self.file(entity),
                    )
                )
                raise _Skip
        alias = "query"
        history = entity.history in VERSIONED
        columns = [
            Column(
                name=a.name,
                sql=self.cast(f"{alias}.{self.quote(a.name)}", self.physical(a)),
                data_type=self.physical(a),
                description=a.description,
                tests=self.column_tests(entity, a, a.name, history=history),
                meta=_meta(a),
            )
            for a in entity.attributes
        ]
        columns.append(self.updated_at())
        names = {a.name.lower(): a.name for a in entity.attributes}
        tests: list[Test] = []
        for rule in entity.tests:
            tests.extend(self.rule_tests(rule, None, names))
        unique_columns = list(entity.grain) or [a.name for a in entity.primary_key]
        if len(unique_columns) > 1 and not history:
            tests.append(Test("murakumo_unique_combination", None, {"columns": unique_columns}))
        model = DbtModel(
            name=entity.name,
            layer=entity.layer.value,
            folder=f"{entity.layer.value}/{snake(entity.domain or 'core')}",
            entity=entity,
            relation="(\n" + "\n".join("        " + line for line in written.splitlines()) + "\n    ) as written",
            alias=alias,
            columns=columns,
            materialized="table",
            unique_key=unique_columns,
            tests=tests,
            contract=self.contracts and entity.layer is Layer.MARTS and not history,
            description=entity.description,
            config=self.warehouse_config(entity),
        )
        model.extra["reads"] = list(dict.fromkeys(reads))
        self.apply_rows(entity, model, None)
        return model

    def mapping_sql(self, entity: Entity, mapping, aliases: dict[str, str]) -> str:
        """The mapping as SQL over the staged columns, in the target dialect."""
        sources = [ref.split(".", 1) for ref in mapping.sources]
        resolved: dict[str, tuple[str, str]] = {}  # lower column or entity.column -> (alias, column)
        for entity_name, column in sources:
            source_entity = self.model.entity(entity_name)
            _, names = self.relation(source_entity)
            if column.lower() not in names:
                self.plan.diagnostics.append(
                    error("MK207", f"mapping source column {entity_name}.{column} does not exist", self.file(entity))
                )
                raise _Skip
            target = (aliases[source_entity.name.lower()], names[column.lower()])
            resolved[f"{entity_name.lower()}.{column.lower()}"] = target
            resolved.setdefault(column.lower(), target)

        if not mapping.expression:
            if len(sources) != 1:
                self.plan.diagnostics.append(
                    error(
                        "MK502",
                        f"{entity.name}.{mapping.target} maps {len(sources)} columns; combine them with an expression",
                        self.file(entity),
                    )
                )
                raise _Skip
            alias, column = next(iter(resolved.values()))
            return f"{alias}.{self.quote(column)}"

        try:
            tree = sqlglot.parse_one(mapping.expression, read=EXPRESSION_DIALECT)
        except sqlglot.errors.ParseError as exc:
            self.plan.diagnostics.append(
                error("MK507", f"{entity.name}.{mapping.target}: cannot parse expression: {exc}", self.file(entity))
            )
            raise _Skip from None

        def rewrite(node: exp.Expression) -> exp.Expression:
            if not isinstance(node, exp.Column):
                return node
            key = f"{node.table.lower()}.{node.name.lower()}" if node.table else node.name.lower()
            if key not in resolved:
                return node  # a function argument or a column the user qualified themselves
            alias, column = resolved[key]
            return exp.column(column, table=alias, quoted=not re.fullmatch(r"[a-z_][a-z0-9_]*", column))

        tree = _bit_values(_text_concat_arguments(tree.transform(rewrite)), self.target.dialect)
        return tree.sql(dialect=self.target.dialect)

    def warehouse_config(self, entity: Entity) -> dict:
        config: dict = {}
        if self.target.dialect == "snowflake":
            from murakumo import masking

            columns = {m.column: m.rule for m in masking.masked_columns(self.project) if m.entity is entity}
            if columns:
                roles = [r.upper() for r in self.project.manifest.governance.unmasked_roles]
                config["post_hook"] = [f"{{{{ murakumo_masking({columns!r}, {roles!r}) }}}}"]
            from murakumo import row_access

            if any(e is entity for e in row_access.protected(self.project)):
                roles = self.project.manifest.governance.unmasked_roles
                condition = row_access.body(entity, roles).replace("'", "\\'")
                hook = (
                    f"{{{{ murakumo_row_access('{row_access.policy(entity)}', "
                    f"'{entity.row_access.column}', '{condition}') }}}}"
                )
                config["post_hook"] = config.get("post_hook", []) + [hook]
        if entity.partition_by and self.target.dialect in ("databricks", "bigquery"):
            config["partition_by"] = entity.partition_by
        if entity.cluster_by and self.target.dialect in ("snowflake", "databricks", "bigquery"):
            config["cluster_by"] = entity.cluster_by
        from murakumo.generate import lakehouse

        for key, value in lakehouse.model_config(
            self.project, self.target.warehouse, entity.layer.value, entity.name
        ).items():
            config[key] = config.get(key, []) + value if key == "post_hook" else value
        return config

    # relationships ----------------------------------------------------------------------------

    def relationship_tests(self) -> None:
        """A dbt relationships test for each single-column relationship between generated models."""
        built = {m.entity.name.lower(): m for m in self.plan.models if m.layer != "intermediate" and not is_history(m)}
        for rel in self.model.pointing:
            child, parent = built.get(rel.from_.lower()), built.get(rel.to.lower())
            if child is None or parent is None or len(rel.keys) != 1:
                continue
            key = rel.keys[0]
            child_names = self.relation(child.entity)[1]
            parent_names = self.relation(parent.entity)[1]
            column = child_names.get(key.from_.lower())
            parent_column = parent_names.get(key.to.lower())
            if column is None or parent_column is None:
                continue
            for target in child.columns:
                if target.name == column:
                    target.tests.append(
                        Test("relationships", column, {"to": f"ref('{parent.name}')", "field": parent_column})
                    )

    # sources ----------------------------------------------------------------------------------

    def plan_sources(self, raw: list[Entity]) -> None:
        by_source: dict[str, list[Entity]] = {}
        for entity in raw:
            by_source.setdefault(entity.source or "raw", []).append(entity)
        for name in sorted(by_source):
            system = self.model.source(name)
            freshness = None
            if system and system.freshness:
                freshness = freshness_config(system.freshness)
            tables = [
                SourceTable(
                    entity, [(self.quote(a.name), self.physical(a), a.description) for a in entity.stored_attributes]
                )
                for entity in sorted(by_source[name], key=lambda e: e.name.lower())
            ]
            self.plan.sources.append(
                SourceGroup(
                    name=snake(name),
                    schema=self.raw_schema(name),
                    description=system.description if system else None,
                    tables=tables,
                    freshness=freshness,
                )
            )

    # run --------------------------------------------------------------------------------------

    def run(self) -> Plan:
        entities = sorted(self.model.entities, key=lambda e: e.name.lower())
        raw = [e for e in entities if e.layer is Layer.RAW]
        self.plan_sources(raw)
        for entity in raw:
            staging = self.plan_staging(entity)
            self.plan.models.append(staging)
            if staging.extra.get("quarantine"):
                self.plan.models.append(self.plan_quarantine(staging))
        for entity in [e for e in entities if e.layer is not Layer.RAW]:
            try:
                self.plan.models.extend(self.plan_modelled(entity))
            except _Skip:
                continue
        self.relationship_tests()
        self.unknown_keys()
        return self.plan


def _text_concat_arguments(tree: exp.Expression) -> exp.Expression:
    """Cast concat and concat_ws arguments to text, as DuckDB does implicitly.

    Other warehouses need it explicit: SQLGlot keeps DuckDB's null handling by wrapping each
    argument in ``coalesce(x, '')``, and on Snowflake that fails for a number column.
    """
    for node in list(tree.find_all(exp.Concat, exp.ConcatWs)):
        arguments = node.expressions
        start = 1 if isinstance(node, exp.ConcatWs) else 0  # the separator stays as it is
        node.set(
            "expressions",
            arguments[:start]
            + [a if isinstance(a, exp.Literal) and a.is_string else exp.cast(a, "VARCHAR") for a in arguments[start:]],
        )
    return tree


T_SQL = ("fabric", "synapse", "tsql")


def _bit_values(tree: exp.Expression, dialect: str) -> exp.Expression:
    """On SQL Server's family (Fabric, Synapse), true and false are not values, only conditions:
    ``case when x then true else false end`` must give 1 and 0, and a condition given as a value
    (``a = b``) must become ``case when a = b then 1 else 0 end``. Elsewhere the tree is unchanged."""
    if dialect not in T_SQL:
        return tree

    def value(node: exp.Expression) -> exp.Expression:
        inner = node.unnest() if isinstance(node, exp.Paren) else node
        if isinstance(inner, exp.Boolean):
            return exp.Literal.number(1 if inner.this else 0)
        if isinstance(inner, (exp.Predicate, exp.Connector, exp.Not)):
            return exp.Case(ifs=[exp.If(this=inner.copy(), true=exp.Literal.number(1))], default=exp.Literal.number(0))
        return node

    for node in list(tree.find_all(exp.If, exp.Case, exp.Coalesce)):
        if isinstance(node, exp.If) and node.args.get("true") is not None:
            node.set("true", value(node.args["true"]))
        elif isinstance(node, exp.Case) and node.args.get("default") is not None:
            node.set("default", value(node.args["default"]))
        elif isinstance(node, exp.Coalesce):
            node.set("this", value(node.this))
            node.set("expressions", [value(e) for e in node.expressions])
    return value(tree)


def quote_identifier(name: str, dialect: str) -> str:
    """Quote identifiers that are not plain lower snake_case, in the target's dialect."""
    if re.fullmatch(r"[a-z_][a-z0-9_]*", name):
        return name
    return exp.to_identifier(name, quoted=True).sql(dialect=dialect)


def is_history(model: DbtModel) -> bool:
    """A side table of an entity's main model: an SCD4 dimension's history, or a raw table's
    quarantine. The same entity, a table of its own: never what a ref() to the entity means."""
    return bool(model.extra.get("history")) or model.extra.get("side") == "quarantined"


def build_plan(project: Project, target: Target) -> Plan:
    return Planner(project, target).run()


# Arrays differ by warehouse: making one, putting a value in front, its length, its first value.
_ARRAYS: dict[str, dict[str, str]] = {
    "duckdb": {"of": "list_value({x})", "prepend": "list_prepend({x}, {a})", "len": "len({a})", "first": "{a}[1]"},
    "snowflake": {
        "of": "array_construct({x})",
        "prepend": "array_prepend({a}, {x})",
        "len": "array_size({a})",
        "first": "{a}[0]",
    },
    "bigquery": {
        "of": "[{x}]",
        "prepend": "array_concat([{x}], {a})",
        "len": "array_length({a})",
        "first": "{a}[offset(0)]",
    },
    "databricks": {"of": "array({x})", "prepend": "concat(array({x}), {a})", "len": "size({a})", "first": "{a}[0]"},
    "postgres": {
        "of": "array[{x}]",
        "prepend": "array_prepend({x}, {a})",
        "len": "cardinality({a})",
        "first": "{a}[1]",
    },
    "redshift": {
        "of": "array({x})",
        "prepend": "array_concat(array({x}), {a})",
        "len": "get_array_length({a})",
        "first": "{a}[0]",
    },
}


def _connects(rel: Relationship, a: Entity, b: Entity) -> bool:
    pair = {rel.from_.lower(), rel.to.lower()}
    return pair == {a.name.lower(), b.name.lower()}


def _alias(name: str, taken: set[str]) -> str:
    base = snake(name)[:30] or "t"
    alias, n = base, 2
    while alias in taken:
        alias, n = f"{base}_{n}", n + 1
    return alias


def _dedupe(tests: list[Test]) -> list[Test]:
    seen, out = set(), []
    for test in tests:
        key = (test.name, test.column, repr(sorted(test.args.items())))
        if key not in seen:
            seen.add(key)
            out.append(test)
    return out


def _meta(attribute: Attribute) -> dict:
    meta: dict = {}
    if attribute.pii:
        meta["pii"] = True
    if attribute.classification:
        meta["classification"] = attribute.classification.value
    if attribute.unit:
        meta["unit"] = attribute.unit
    if attribute.business_term:
        meta["business_term"] = attribute.business_term
    return meta


def freshness_config(freshness) -> dict | None:
    out = {}
    if freshness.warn_after_hours:
        out["warn_after"] = {"count": freshness.warn_after_hours, "period": "hour"}
    if freshness.error_after_hours:
        out["error_after"] = {"count": freshness.error_after_hours, "period": "hour"}
    return out or None


def _quoted_list(planner: Planner, entity: Entity) -> str:
    return "[" + ", ".join(repr(planner.quote(a.name)) for a in entity.stored_attributes) + "]"
