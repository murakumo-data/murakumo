"""The canonical metadata model (IR v1).

Every generator compiles from these objects. The canvas edits them, importers create them,
and the project stores them as YAML under ``model/``.

Rules carried over from the brief:
- every object has a stable UUID, so a rename is a rename, not a drop and an add;
- logical types are separate from physical types;
- references between objects use names, which are what people read and write in YAML;
- every object accepts custom ``properties`` for team-specific metadata.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Annotated, Any
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from murakumo.ir.types import LogicalType, parse_type

IR_VERSION = 1

Name = Annotated[str, Field(min_length=1, max_length=255, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]


class IRModel(BaseModel):
    """Base for every IR object: unknown keys are errors, so typos in YAML never pass silently."""

    model_config = ConfigDict(extra="forbid", validate_assignment=True, use_enum_values=False)


class Node(IRModel):
    """An IR object with a stable identity."""

    id: UUID = Field(default_factory=uuid4)
    description: str | None = None
    properties: dict[str, Any] = Field(default_factory=dict)


# Enumerations -----------------------------------------------------------------------------------


class Layer(StrEnum):
    RAW = "raw"
    STAGING = "staging"
    INTERMEDIATE = "intermediate"
    MARTS = "marts"
    SEMANTIC = "semantic"


class EntityKind(StrEnum):
    TABLE = "table"
    FACT = "fact"
    DIMENSION = "dimension"
    BRIDGE = "bridge"
    HUB = "hub"
    LINK = "link"
    SATELLITE = "satellite"
    EVENT = "event"
    CUMULATIVE = "cumulative"
    ACCUMULATING = "accumulating"
    REFERENCE = "reference"


class History(StrEnum):
    NONE = "none"
    SCD1 = "scd1"
    SCD2 = "scd2"
    SCD3 = "scd3"
    SCD4 = "scd4"
    SCD6 = "scd6"
    SNAPSHOT = "snapshot"


class LoadPattern(StrEnum):
    FULL = "full"
    APPEND = "append"
    INCREMENTAL = "incremental"
    CDC = "cdc"
    STREAMING = "streaming"


class KeyRole(StrEnum):
    PRIMARY = "primary"
    NATURAL = "natural"
    SURROGATE = "surrogate"


class Classification(StrEnum):
    PUBLIC = "public"
    INTERNAL = "internal"
    CONFIDENTIAL = "confidential"
    RESTRICTED = "restricted"


class Cardinality(StrEnum):
    ONE_TO_ONE = "one_to_one"
    ONE_TO_MANY = "one_to_many"
    MANY_TO_ONE = "many_to_one"
    MANY_TO_MANY = "many_to_many"


class RuleType(StrEnum):
    UNIQUE = "unique"
    NOT_NULL = "not_null"
    ACCEPTED_VALUES = "accepted_values"
    RANGE = "range"
    UNIQUE_COMBINATION = "unique_combination"
    FRESHNESS = "freshness"
    CUSTOM_SQL = "custom_sql"  # an expression every row must satisfy
    REGEX = "regex"  # values match a pattern
    LENGTH = "length"  # text length between min and max
    ROW_COUNT = "row_count"  # the table has between min and max rows
    NULL_SHARE = "null_share"  # at most `max` (0 to 1) of the column's values are null
    DISTINCT_COUNT = "distinct_count"  # the column has between min and max distinct values
    RECENT = "recent"  # the newest value of a date or timestamp column is at most max_age_hours old


# Rules that judge each row on its own: only these can set rows aside (action: quarantine).
ROW_RULES = {
    "not_null",
    "accepted_values",
    "range",
    "custom_sql",
    "regex",
    "length",
}


class RuleAction(StrEnum):
    FAIL = "fail"  # the run stops
    WARN = "warn"  # recorded, the run carries on
    QUARANTINE = "quarantine"  # failing rows are set aside in <table>_quarantine; the rest carry on


class Severity(StrEnum):
    ERROR = "error"
    WARN = "warn"


class SourceType(StrEnum):
    DATABASE = "database"
    FILE = "file"
    API = "api"
    STREAM = "stream"
    MANUAL = "manual"


# Objects ----------------------------------------------------------------------------------------


class QualityRule(IRModel):
    """A data test. Column-level rules sit on an attribute; table-level rules sit on an entity."""

    type: RuleType
    columns: list[Name] = Field(default_factory=list)
    severity: Severity = Severity.ERROR
    values: list[str] | None = None
    min: float | None = None
    max: float | None = None
    sql: str | None = None
    max_age_hours: float | None = None
    pattern: str | None = None  # regex
    action: RuleAction | None = None  # fail | warn | quarantine; from severity when not given
    description: str | None = None

    @property
    def effective_action(self) -> RuleAction:
        if self.action is not None:
            return self.action
        return RuleAction.WARN if self.severity is Severity.WARN else RuleAction.FAIL

    @property
    def row_level(self) -> bool:
        return self.type.value in ROW_RULES

    @model_validator(mode="before")
    @classmethod
    def _severity_from_action(cls, data: Any) -> Any:
        # The action decides the severity: fail is an error, warn a warning.
        if isinstance(data, dict) and data.get("action") in ("warn", "fail"):
            data = {**data, "severity": "warn" if data["action"] == "warn" else "error"}
        return data

    @model_validator(mode="after")
    def _check_arguments(self) -> QualityRule:
        if self.type is RuleType.REGEX and not self.pattern:
            raise ValueError("a regex rule needs pattern")
        if self.type in (RuleType.LENGTH, RuleType.ROW_COUNT, RuleType.DISTINCT_COUNT) and (
            self.min is None and self.max is None
        ):
            raise ValueError(f"a {self.type.value} rule needs min, max or both")
        if self.type is RuleType.NULL_SHARE and (self.max is None or not 0 <= self.max <= 1):
            raise ValueError("a null_share rule needs max, a share from 0 to 1")
        if self.type is RuleType.RECENT and self.max_age_hours is None:
            raise ValueError("a recent rule needs max_age_hours")
        if self.type is RuleType.RANGE and self.min is None and self.max is None:
            raise ValueError("a range rule needs min, max or both")
        if self.type is RuleType.CUSTOM_SQL and not self.sql:
            raise ValueError("a custom_sql rule needs sql")
        if self.type is RuleType.FRESHNESS and self.max_age_hours is None:
            raise ValueError("a freshness rule needs max_age_hours")
        if self.type is RuleType.UNIQUE_COMBINATION and len(self.columns) < 2:
            raise ValueError("a unique_combination rule needs two or more columns")
        return self


def _shorthand_rule(value: Any) -> Any:
    """Allow ``tests: [unique, not_null]`` as well as full rule objects."""
    return {"type": value} if isinstance(value, str) else value


class FromJson(IRModel):
    """A column unpacked from a JSON column of the same raw table, in its staging view. The raw
    table keeps the JSON as it came; staging reads one value out of it.

    ``path`` is the keys down to the value: ``[Loan Amount]``, or ``[customer, id]`` for nested
    objects. For a list of name/value pairs (``[{"name": "Loan Amount", "value": 100}, ...]``),
    ``pairs`` names the two fields, and ``path`` holds the one name to pick."""

    column: Name
    path: list[str] = Field(min_length=1)
    pairs: list[str] | None = Field(default=None, min_length=2, max_length=2)  # [name field, value field]


class Attribute(Node):
    """A column of an entity."""

    name: Name
    type: str
    nullable: bool = True
    key: KeyRole | None = None
    default: str | None = None
    physical_types: dict[str, str] = Field(default_factory=dict)
    source_type: str | None = None
    classification: Classification | None = None
    pii: bool = False
    accepted_values: dict[str, str | None] | None = None
    unit: str | None = None
    example: str | None = None
    business_term: str | None = None
    tests: list[QualityRule] = Field(default_factory=list)
    from_json: FromJson | None = None  # unpacked in staging from a JSON column: not stored in raw

    @field_validator("type")
    @classmethod
    def _check_type(cls, value: str) -> str:
        return str(parse_type(value))

    @field_validator("accepted_values", mode="before")
    @classmethod
    def _normalise_accepted_values(cls, value: Any) -> Any:
        """Accept a list of codes or a mapping of code to label; keys become strings."""
        if value is None:
            return None
        if isinstance(value, list):
            return {str(v): None for v in value}
        if isinstance(value, dict):
            return {str(k): (None if v is None else str(v)) for k, v in value.items()}
        return value

    @field_validator("tests", mode="before")
    @classmethod
    def _expand_tests(cls, value: Any) -> Any:
        return [_shorthand_rule(v) for v in value] if isinstance(value, list) else value

    @property
    def logical_type(self) -> LogicalType:
        return parse_type(self.type)


class Mapping(IRModel):
    """How one target attribute is derived: from source columns, an expression, or both.

    Source columns are written ``entity.column``. The expression is SQL in the generic dialect.
    """

    target: Name
    sources: list[str] = Field(default_factory=list)
    expression: str | None = None

    @field_validator("sources")
    @classmethod
    def _check_sources(cls, value: list[str]) -> list[str]:
        for ref in value:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_]*", ref):
                raise ValueError(f"source {ref!r} must be written entity.column")
        return value

    @model_validator(mode="after")
    def _needs_input(self) -> Mapping:
        if not self.sources and not self.expression:
            raise ValueError(f"mapping for {self.target!r} needs sources, an expression or both")
        return self


class Freshness(IRModel):
    warn_after_hours: float | None = None
    error_after_hours: float | None = None


class Cdc(IRModel):
    """How a change feed (``load: cdc``) is read: Debezium, a database's log, DMS, Fivetran history.

    The raw table keeps every change as it arrived. Staging gives the table as it is now: each
    key's latest change, without the keys whose latest change is a delete.
    """

    operation: Name | None = None  # the column that says what happened to the row (op, __op, Op)
    deletes: list[str] = Field(default_factory=lambda: ["d", "delete", "deleted"])  # its values that mean deleted
    order: Name | None = None  # which change is the latest: default the watermark, then load time


class RowAccess(IRModel):
    """Which rows of a mart each role may see: the column that decides, and each role's values.
    Roles in governance.unmasked_roles see every row."""

    column: Name
    allow: dict[str, list[str]] = Field(default_factory=dict)  # role -> the values of the column it may see


class Cumulative(IRModel):
    """How a cumulative table accumulates: one row per key per day, carrying its whole history.

    ``date`` is the source column whose day a row counts for (``fct_trip.pickup_at``); each
    measure is an aggregate over that day's rows (``count(*)``, ``sum(fct_trip.total_amount)``),
    kept as an array with one value per active day, most recent first.
    """

    date: str
    measures: dict[Name, str] = Field(default_factory=dict)

    @field_validator("date")
    @classmethod
    def _qualified(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_]*", value):
            raise ValueError(f"cumulative date {value!r} must be written entity.column")
        return value


class Accumulating(IRModel):
    """How an accumulating snapshot tracks a process: one row per key, a date column per milestone.

    ``milestones`` are the entity's date or timestamp columns, in the order the process passes
    them (``placed_at``, ``shipped_at``, ``delivered_at``). Each run updates the row: a milestone
    once reached keeps its date, and the time between consecutive milestones is computed, in
    ``unit``s, as ``<from>_to_<to>_<unit>s``.
    """

    milestones: list[Name] = Field(min_length=2)
    unit: str = Field(default="day", pattern="^(day|hour|minute)$")


class ContractTerms(IRModel):
    """The table's data contract (ODCS): its version and status, and what a load that breaks it does."""

    version: str = "1.0.0"
    status: str = Field(default="active", pattern="^(proposed|draft|active|deprecated|retired)$")
    enforce: str = Field(default="block", pattern="^(block|warn)$")  # block: the build stops


class Rows(IRModel):
    """Which rows a modelled table keeps.

    ``where``: conditions every row must meet, written like a calculated column's expression, over
    the columns its mappings read (``companies.company_status = 'active'``).
    ``one_per``: this table's columns, to keep one row for each of their values (a lookup from a
    table with a row per company, say). Which row: the newest by ``latest_by`` (this table's
    columns, newest first), or by when it was loaded.
    ``distinct``: drop rows that repeat another in every column (SELECT DISTINCT); ``one_per``,
    when set, already keeps one row per key."""

    where: list[str] = Field(default_factory=list)
    one_per: list[Name] = Field(default_factory=list)
    latest_by: list[Name] = Field(default_factory=list)
    distinct: bool = False


class Entity(Node):
    """A table in the logical model: a source table, a staging model, a dimension, a fact..."""

    name: Name
    layer: Layer = Layer.RAW
    kind: EntityKind = EntityKind.TABLE
    source: Name | None = None
    domain: Name | None = None
    owner: str | None = None
    grain: list[Name] = Field(default_factory=list)
    history: History = History.NONE
    # The columns whose changes it keeps: their previous value (scd3), or their current value on
    # every version (scd6). Empty: every column that is not a key.
    tracked: list[Name] = Field(default_factory=list)
    load: LoadPattern = LoadPattern.FULL
    watermark: Name | None = None
    # An incremental table picks up what was loaded since its last run (load_time, the default:
    # late-arriving rows are not missed), or what is newer by its watermark column.
    incremental_by: str = Field(default="load_time", pattern="^(load_time|watermark)$")
    lookback_hours: int = Field(default=0, ge=0, le=24 * 31)  # look again this far back, for stragglers
    partition_by: list[str] = Field(default_factory=list)
    cluster_by: list[Name] = Field(default_factory=list)
    freshness: Freshness | None = None
    cdc: Cdc | None = None  # for load: cdc
    cumulative: Cumulative | None = None  # for kind: cumulative
    accumulating: Accumulating | None = None  # for kind: accumulating
    # A dimension gets a row for "unknown" (key -1), and facts point at it instead of a missing key;
    # None follows modelling.unknown_members.
    unknown_member: bool | None = None
    conformed: bool = False  # a dimension shared by every domain: facts use it, not copies of it
    access: str | None = Field(default=None, pattern="^(private|protected|public)$")  # dbt model access
    row_access: RowAccess | None = None  # which rows each role may see (Snowflake)
    contract: ContractTerms | None = None  # its data contract's version and status (ODCS)
    tags: list[str] = Field(default_factory=list)
    attributes: list[Attribute] = Field(default_factory=list)
    mappings: list[Mapping] = Field(default_factory=list)
    rows: Rows | None = None  # which rows it keeps: conditions, and one row per key
    # Built from a query instead of mappings: one SELECT in DuckDB's SQL over other tables by name,
    # written for each warehouse, its columns the table's own.
    sql: str | None = None
    tests: list[QualityRule] = Field(default_factory=list)

    @field_validator("tests", mode="before")
    @classmethod
    def _expand_tests(cls, value: Any) -> Any:
        return [_shorthand_rule(v) for v in value] if isinstance(value, list) else value

    def attribute(self, name: str) -> Attribute | None:
        lowered = name.lower()
        return next((a for a in self.attributes if a.name.lower() == lowered), None)

    @property
    def primary_key(self) -> list[Attribute]:
        return [a for a in self.attributes if a.key is KeyRole.PRIMARY]

    @property
    def stored_attributes(self) -> list[Attribute]:
        """The columns the raw table itself holds: all but those staging unpacks from JSON."""
        return [a for a in self.attributes if a.from_json is None]


class JoinKey(IRModel):
    from_: Name = Field(alias="from")
    to: Name

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class Relationship(Node):
    """A link between two entities. ``from`` is usually the many side (the foreign key holder)."""

    name: Name | None = None
    from_: Name = Field(alias="from")
    to: Name
    cardinality: Cardinality = Cardinality.MANY_TO_ONE
    optional: bool = False
    role: str | None = None
    keys: list[JoinKey] = Field(min_length=1)

    model_config = ConfigDict(extra="forbid", validate_assignment=True, populate_by_name=True)


class SourceSystem(Node):
    """Where raw data comes from, and how it is loaded."""

    name: Name
    type: SourceType = SourceType.DATABASE
    connection: str | None = None
    owner: str | None = None
    load_tool: str | None = None
    schedule: str | None = None
    freshness: Freshness | None = None
    tags: list[str] = Field(default_factory=list)


class Metric(Node):
    """A number defined once: an aggregate over a table, by time and by its dimensions' columns.

    ``expression`` is one or more aggregates (``sum(net_amount)``, ``sum(a) / count(*)``);
    ``time`` is the date or timestamp column it is counted by (the table's first one when left
    out); ``dimensions`` are the columns it can be broken down by (``dim_customer.market_segment``);
    ``filters`` are conditions on the table's own columns that a row must meet to count.
    """

    name: Name
    label: str | None = None
    entity: Name
    expression: str
    time: Name | None = None
    grain: str | None = Field(default=None, pattern="^(hour|day|week|month|quarter|year)$")
    dimensions: list[str] = Field(default_factory=list)
    filters: list[str] = Field(default_factory=list)


class Exposure(Node):
    """Something outside the warehouse that reads the model: a dashboard, a notebook, an app."""

    name: Name
    type: str = Field(default="dashboard", pattern="^(dashboard|notebook|analysis|ml|application)$")
    owner: str | None = None
    email: str | None = None
    url: str | None = None
    maturity: str | None = Field(default=None, pattern="^(high|medium|low)$")
    depends_on: list[Name] = Field(default_factory=list)  # the entities it reads


def pointing(rel: Relationship) -> Relationship:
    """``rel`` from its pointing side: one to many turned round to many to one; others as drawn."""
    if rel.cardinality is not Cardinality.ONE_TO_MANY:
        return rel
    return rel.model_copy(
        update={
            "from_": rel.to,
            "to": rel.from_,
            "keys": [JoinKey.model_validate({"from": k.to, "to": k.from_}) for k in rel.keys],
            "cardinality": Cardinality.MANY_TO_ONE,
        }
    )


class Model(IRModel):
    """The whole logical model of a project."""

    sources: list[SourceSystem] = Field(default_factory=list)
    entities: list[Entity] = Field(default_factory=list)
    relationships: list[Relationship] = Field(default_factory=list)
    metrics: list[Metric] = Field(default_factory=list)
    exposures: list[Exposure] = Field(default_factory=list)

    def entity(self, name: str) -> Entity | None:
        lowered = name.lower()
        return next((e for e in self.entities if e.name.lower() == lowered), None)

    @property
    def pointing(self) -> list[Relationship]:
        """The relationships, each drawn from the side that points (holds the other's key) to the
        side pointed at: a one-to-many one is turned round to many-to-one. What checks, foreign
        keys and made-up rows are written from, so that the way a relationship is drawn does not
        change what it means."""
        return [pointing(r) for r in self.relationships]

    def source(self, name: str) -> SourceSystem | None:
        lowered = name.lower()
        return next((s for s in self.sources if s.name.lower() == lowered), None)
