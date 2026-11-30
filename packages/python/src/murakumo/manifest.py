"""The project manifest, ``murakumo.yaml``: one file that says where to build and how.

Every section has defaults, so a minimal manifest is just ``version`` and ``project.name``.
Unknown keys are errors, so a typo such as ``orchestartor`` is caught by ``murakumo validate``.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from murakumo.ir.model import Name

MANIFEST_FILE = "murakumo.yaml"
MANIFEST_VERSION = 1


class Section(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)


class Warehouse(StrEnum):
    SNOWFLAKE = "snowflake"
    DATABRICKS = "databricks"
    BIGQUERY = "bigquery"
    REDSHIFT = "redshift"
    FABRIC = "fabric"
    SYNAPSE = "synapse"
    POSTGRES = "postgres"
    DUCKDB = "duckdb"


class TableFormat(StrEnum):
    ICEBERG = "iceberg"
    DELTA = "delta"
    HUDI = "hudi"
    NATIVE = "native"


class Catalog(StrEnum):
    POLARIS = "polaris"
    UNITY = "unity"
    GLUE = "glue"
    NESSIE = "nessie"
    NONE = "none"


class Orchestrator(StrEnum):
    AIRFLOW = "airflow"
    DAGSTER = "dagster"
    PREFECT = "prefect"
    DATABRICKS_WORKFLOWS = "databricks_workflows"
    SNOWFLAKE_TASKS = "snowflake_tasks"
    AWS_GLUE = "aws_glue"
    AWS_STEP_FUNCTIONS = "aws_step_functions"
    GCP_COMPOSER = "gcp_composer"
    GCP_WORKFLOWS = "gcp_workflows"
    AZURE_DATA_FACTORY = "azure_data_factory"


class ModellingPattern(StrEnum):
    KIMBALL = "kimball"
    DATAVAULT = "datavault"
    OBT = "obt"
    THIRD_NORMAL_FORM = "3nf"
    MIXED = "mixed"


class Domain(Section):
    name: Name
    owner: str | None = None
    description: str | None = None


class ProjectInfo(Section):
    name: Name
    owner: str | None = None
    description: str | None = None
    domains: list[Domain] = Field(default_factory=list)

    @field_validator("domains", mode="before")
    @classmethod
    def _domain_shorthand(cls, value: Any) -> Any:
        """``domains: [sales, finance]`` is shorthand for a list of domain objects."""
        if isinstance(value, list):
            return [{"name": v} if isinstance(v, str) else v for v in value]
        return value


class WarehouseTarget(Section):
    type: Warehouse = Warehouse.DUCKDB
    database: str | None = None
    connection: str | None = None
    # Snowflake platform settings. Tables in these layers can be rebuilt from raw, so they are transient:
    # no fail-safe, and so no storage paid for it.
    transient_layers: list[str] = Field(default_factory=lambda: ["staging", "intermediate"])
    # Days of time travel per layer (raw: 7, marts: 30); a layer not listed keeps Snowflake's default of 1.
    time_travel_days: dict[str, int] = Field(default_factory=dict)
    # Credits the compute warehouse may use a month: notified at 75% and 90%, suspended at 100%.
    monthly_credits: int | None = Field(default=None, ge=1)

    @field_validator("time_travel_days")
    @classmethod
    def _days(cls, value: dict[str, int]) -> dict[str, int]:
        for layer, days in value.items():
            if not 0 <= days <= 90:
                raise ValueError(f"time travel for {layer} is between 0 and 90 days, not {days}")
        return value


class Partitioning(Section):
    min_table_size_gb: float = 1
    default_grain: str = "day"
    target_file_mb: int = 512


class Maintenance(Section):
    compaction: str = "daily"
    expire_snapshots_days: int = 7
    orphan_cleanup: str = "weekly"


class LakehouseTarget(Section):
    table_format: TableFormat = TableFormat.ICEBERG
    catalog: Catalog = Catalog.NONE
    storage: str | None = None
    layers: list[str] = Field(default_factory=lambda: ["marts"])  # the layers written as open tables
    catalog_uri: str | None = None  # an Iceberg REST catalog's address (Polaris, Nessie)
    warehouse: str | None = None  # the catalog's warehouse (its name in Polaris)
    external_volume: str | None = None  # Snowflake: where its Iceberg tables' files go
    system_of_record: str = Field(default="lakehouse", pattern="^(lakehouse|warehouse)$")
    zones: list[str] = Field(default_factory=lambda: ["landing", "bronze", "silver", "gold"])
    path_template: str = "{zone}/{domain}/{entity}/"
    partitioning: Partitioning = Field(default_factory=Partitioning)
    maintenance: Maintenance = Field(default_factory=Maintenance)
    native_warehouse_tables: list[str] = Field(default_factory=list)


class Environment(Section):
    """A place the project is built: dev, stage, prod. Each can have a database of its own (a
    Snowflake database, a DuckDB file) and the git branch that deploys to it."""

    name: Name
    database: str | None = None  # default: the warehouse's database (one database for every environment)
    branch: str | None = None  # merging into this branch deploys to this environment

    @field_validator("name")
    @classmethod
    def _not_personal(cls, value: str) -> str:
        if value.lower() == "personal":
            raise ValueError("'personal' is everyone's own environment; name a shared one dev, stage or prod")
        return value


class Targets(Section):
    warehouse: WarehouseTarget = Field(default_factory=WarehouseTarget)
    lakehouse: LakehouseTarget | None = None
    environments: list[Environment] = Field(default_factory=lambda: [Environment(name="dev"), Environment(name="prod")])

    @field_validator("environments", mode="before")
    @classmethod
    def _names_alone(cls, value: Any) -> Any:
        """Before 0.7 environments were names only (environments: [dev, prod]); those still load."""
        if isinstance(value, list):
            return [{"name": v} if isinstance(v, str) else v for v in value]
        return value

    @property
    def names(self) -> list[str]:
        return [e.name for e in self.environments] or ["dev"]

    def environment(self, name: str) -> Environment | None:
        return next((e for e in self.environments if e.name.lower() == name.lower()), None)


class Ingestion(Section):
    tool: str | None = None
    load: str | None = None
    watermark: str | None = None
    schedule: str | None = None


# Connections: how a source's data is fetched -----------------------------------------------------
# Secrets are never written here: each is the name of an environment variable that holds it.


class Auth(Section):
    """How a REST API knows who is asking."""

    type: str = Field(default="none", pattern="^(none|api_key|bearer|basic|oauth2)$")
    env: str | None = None  # api_key, bearer: the variable holding the key or token
    name: str = "Authorization"  # api_key: the header or query parameter it goes in
    location: str = Field(default="header", pattern="^(header|query)$")  # api_key: where it goes
    user_env: str | None = None  # basic
    password_env: str | None = None  # basic
    token_url: str | None = None  # oauth2 client credentials
    client_id_env: str | None = None
    client_secret_env: str | None = None
    scope: str | None = None


class Paging(Section):
    """How a REST API hands over a long list a page at a time."""

    type: str = Field(default="none", pattern="^(none|page|offset|cursor|link|next_url)$")
    param: str | None = None  # the page, offset or cursor parameter (page, offset, cursor)
    size_param: str | None = None  # the page-size parameter (per_page, limit)
    size: int = Field(default=100, ge=1, le=10000)
    start: int = 1  # page: the first page's number; offset starts at 0
    cursor_path: str | None = None  # cursor: where the next cursor is in the response (meta.next_cursor)
    next_path: str | None = None  # next_url: where the next page's URL is in the response (@odata.nextLink)
    max_pages: int | None = Field(default=None, ge=1)  # a safety stop


class ForEach(Section):
    """Call an endpoint once per value of another table's column: its path has {column} in it,
    such as /company/{company_number}/officers. The values are those the other table has landed."""

    table: Name
    column: str
    as_: str | None = Field(default=None, alias="as")  # the column each record gets the value in; default: column
    every_time: bool = False  # call it for every value each run, not only for values not fetched before


class Endpoint(Section):
    """One request, whose records become one raw table."""

    table: Name
    path: str = ""
    method: str = Field(default="GET", pattern="^(GET|POST)$")
    params: dict[str, str | int | float | bool] = Field(default_factory=dict)
    body: dict[str, Any] | None = None
    records: str | None = None  # where the list of records is in the response (data.items); default: all of it
    since_param: str | None = None  # incremental: this parameter gets the latest watermark already fetched
    since_format: str | None = None  # how the parameter is written, {since} being the watermark: modifiedon ge {since}
    paging: Paging | None = None  # this endpoint's own paging, when it differs from the connection's
    for_each: ForEach | None = None  # once per value of another table's column


class RestConnection(Section):
    kind: Literal["rest"] = "rest"
    base_url: str
    headers: dict[str, str] = Field(default_factory=dict)
    auth: Auth = Field(default_factory=Auth)
    paging: Paging = Field(default_factory=Paging)
    requests_per_second: float | None = Field(default=None, gt=0)
    endpoints: list[Endpoint] = Field(default_factory=list)

    @field_validator("base_url")
    @classmethod
    def _http(cls, value: str) -> str:
        if not value.startswith(("http://", "https://")):
            raise ValueError("a REST API's base_url starts with https:// (or http://)")
        return value.rstrip("/")


class FileSet(Section):
    """Files whose rows become one raw table."""

    table: Name
    pattern: str  # a glob under the connection's path: trips_*.csv
    format: str | None = Field(
        default=None, pattern="^(csv|tsv|json|jsonl|parquet|xlsx|yaml)$"
    )  # default: by extension
    # YAML: where the rows are in the document (company_type), and, when they are a mapping of
    # code to label rather than a list, the two columns they become
    records: str | None = None
    key_column: str = "code"
    value_column: str = "label"


class SftpConnection(Section):
    kind: Literal["sftp"] = "sftp"
    host: str
    port: int = 22
    user_env: str
    key_file_env: str | None = None  # the variable holding the private key file's path
    password_env: str | None = None
    path: str = "/"
    files: list[FileSet] = Field(default_factory=list)


class Query(Section):
    """A table (or a query) in a source database, copied into one raw table."""

    table: Name
    source: str  # schema.table in the source database, or a SELECT
    incremental_column: str | None = None  # fetch only rows where this is past the latest fetched


class DatabaseConnection(Section):
    kind: Literal["database"] = "database"
    url_env: str  # the variable holding the SQLAlchemy URL: postgresql+psycopg://user:pass@host/db
    tables: list[Query] = Field(default_factory=list)


class SnowflakeTable(Section):
    table: Name  # the raw table it fills
    source: str | None = None  # schema.table, or a SELECT; by default found by the table's name
    schema_: str | None = Field(default=None, alias="schema")  # where to look for it by name
    name: str | None = None  # its name in Snowflake, when it differs from the table's
    incremental_column: str | None = None
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class SnowflakeConnection(Section):
    """Rows from Snowflake, signed in as the source was in the canvas (its ``from:`` line): no
    second URL to keep. Written by Murakumo for a signed-in source; listed by hand to choose tables
    or give a SELECT."""

    kind: Literal["snowflake"] = "snowflake"
    tables: list[SnowflakeTable] = Field(default_factory=list)


class AwsSignIn(Section):
    """How a source signs in to AWS (its S3 folder, its MSK cluster): only names of variables in
    .env, and what is shared. Without one, whatever the machine is signed in with is used."""

    auth: str = Field(default="profile", pattern="^(profile|keys|default)$")
    profile_env: str | None = None
    access_key_id_env: str | None = None
    secret_access_key_env: str | None = None
    session_token_env: str | None = None
    region: str | None = None
    role_arn: str | None = None


class FilesConnection(Section):
    kind: Literal["files"] = "files"
    location: str  # a folder, or s3://bucket/prefix
    files: list[FileSet] = Field(default_factory=list)
    aws: AwsSignIn | None = None


class Message(Section):
    """A protobuf message type whose messages become one raw table."""

    table: Name
    message: str | None = None  # the message's name in the .proto file; default: the table's
    pattern: str  # where files of length-delimited messages arrive: events/orders_*.bin
    proto: str | None = None  # this message's .proto file, when not the connection's
    variant: str | None = None  # of an envelope, the oneof choice this table keeps


class ProtobufConnection(Section):
    kind: Literal["protobuf"] = "protobuf"
    proto: str | None = None  # the .proto file, relative to the project; or one per message
    location: str  # a folder, or s3://bucket/prefix, where the message files arrive
    messages: list[Message] = Field(default_factory=list)
    aws: AwsSignIn | None = None


class Topic(Section):
    """A Kafka topic whose messages become one raw table: JSON objects, or protobuf messages when the
    table (or this) names a .proto file."""

    table: Name
    topic: str
    proto: str | None = None  # the .proto file; default: the one the table was imported from
    message: str | None = None
    variant: str | None = None


class KafkaConnection(Section):
    """Kafka, or anything that speaks its protocol (Redpanda, Amazon MSK, Confluent Cloud)."""

    kind: Literal["kafka"] = "kafka"
    bootstrap_servers: str  # host:port, comma-separated
    security_protocol: str = Field(default="PLAINTEXT", pattern="^(PLAINTEXT|SSL|SASL_PLAINTEXT|SASL_SSL)$")
    sasl_mechanism: str | None = Field(default=None, pattern="^(PLAIN|SCRAM-SHA-256|SCRAM-SHA-512|AWS_MSK_IAM)$")
    region: str | None = None  # Amazon MSK with IAM: the cluster's region
    username_env: str | None = None
    password_env: str | None = None
    group: str | None = None  # the consumer group; default murakumo-<source>
    topics: list[Topic] = Field(default_factory=list)
    aws: AwsSignIn | None = None  # Amazon MSK with IAM


Connection = Annotated[
    RestConnection
    | SftpConnection
    | DatabaseConnection
    | SnowflakeConnection
    | FilesConnection
    | ProtobufConnection
    | KafkaConnection,
    Field(discriminator="kind"),
]


class SourceDeclaration(Section):
    """A source: where to import its metadata from (``csv:path``, ``openapi:url``...), and how its
    data is fetched (``connection``)."""

    name: Name
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    from_: str | None = Field(default=None, alias="from")
    ingestion: Ingestion = Field(default_factory=Ingestion)
    connection: Connection | None = None

    def entry(self) -> dict[str, Any]:
        """This source as murakumo.yaml writes it: no default values, but always the connection's
        ``kind``, which is a default too, and without which the connection cannot be read back."""
        data = self.model_dump(mode="json", by_alias=True, exclude_defaults=True)
        if self.connection is not None:
            data["connection"] = {"kind": self.connection.kind, **data.get("connection", {})}
        return data

    def tables(self) -> list[str]:
        """The raw tables the connection fills."""
        c = self.connection
        if c is None:
            return []
        items = {
            "rest": lambda: c.endpoints,
            "sftp": lambda: c.files,
            "database": lambda: c.tables,
            "snowflake": lambda: c.tables,
            "files": lambda: c.files,
            "protobuf": lambda: c.messages,
            "kafka": lambda: c.topics,
        }[c.kind]()
        return [i.table for i in items]


class Modelling(Section):
    pattern: ModellingPattern = ModellingPattern.KIMBALL
    layers: list[str] = Field(default_factory=lambda: ["raw", "staging", "intermediate", "marts"])
    default_scd: int = Field(default=2, ge=0, le=6)
    surrogate_keys: str = Field(default="hash", pattern="^(hash|sequence)$")
    cumulative_tables: bool = False
    # text: raw tables keep every column as text, exactly as it arrived; staging converts the types,
    # and a value that does not convert becomes null and is counted (a warning) instead of failing the load.
    raw_columns: str = Field(default="typed", pattern="^(typed|text)$")
    # Dimensions get an "unknown" row (key -1) that facts point at when their key is missing.
    unknown_members: bool = False


class Conventions(Section):
    naming: dict[str, str] = Field(
        default_factory=lambda: {
            "staging": "stg_{source}__{entity}",
            "intermediate": "int_{name}",
            "fact": "fct_{name}",
            "dimension": "dim_{name}",
        }
    )
    case: str = Field(default="snake", pattern="^(snake|preserve)$")
    audit_columns: list[str] = Field(
        default_factory=lambda: ["_ingested_at", "_batch_id", "_source_system", "_record_hash", "_updated_at"]
    )
    # The names of the two columns Murakumo adds to every modelled table, when not its own:
    # {_loaded_at: LoadedAt, _updated_at: UpdatedAt}
    audit_names: dict[str, str] = Field(default_factory=dict)

    @field_validator("audit_names")
    @classmethod
    def _only_modelled_columns(cls, value: dict[str, str]) -> dict[str, str]:
        unknown = sorted(set(value) - {"_loaded_at", "_updated_at"})
        if unknown:
            raise ValueError(f"audit_names renames _loaded_at and _updated_at, not {', '.join(unknown)}")
        for name in value.values():
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                raise ValueError(f"{name!r} is not a column name")
        return value


class Streaming(Section):
    # What reads the Kafka sources: the extract script on each schedule (consumer), or continuously
    # (Flink, Spark Structured Streaming, or Snowflake's Kafka connector through Snowpipe Streaming).
    engine: str = Field(default="consumer", pattern="^(consumer|flink|spark|snowpipe_streaming)$")
    registry_compatibility: str = "backward"


class Schedule(Section):
    """When a part of the project is refreshed. With no ``select``, it runs everything no other
    schedule picks."""

    name: Name
    cron: str
    select: list[str] = Field(default_factory=list)
    description: str | None = None

    @field_validator("cron")
    @classmethod
    def _valid_cron(cls, value: str) -> str:
        from murakumo.cron import CronError, check

        try:
            return check(value)
        except CronError as exc:
            raise ValueError(str(exc)) from None

    @field_validator("select", mode="before")
    @classmethod
    def _one_or_many(cls, value: Any) -> Any:
        return [value] if isinstance(value, str) else value


class Orchestration(Section):
    timezone: str = "UTC"
    schedules: list[Schedule] = Field(default_factory=list)

    @field_validator("timezone")
    @classmethod
    def _valid_zone(cls, value: str) -> str:
        from murakumo.cron import CronError, zone

        try:
            zone(value)
        except CronError as exc:
            raise ValueError(str(exc)) from None
        return value

    def schedule(self, name: str) -> Schedule | None:
        return next((s for s in self.schedules if s.name.lower() == name.lower()), None)


class Collaboration(Section):
    base_branch: str = "main"  # the branch people branch from and bring in with `murakumo sync`
    remote: str = "origin"
    personal_schemas: bool = True  # on a shared warehouse, everyone's own builds go to a schema of their own
    personal_database: str | None = None  # where those schemas live (MURAKUMO); default: the warehouse's database
    personal_environment: str = "personal"  # what `murakumo build` builds when no --env is given


class Generation(Section):
    transform: str = Field(default="dbt", pattern="^(dbt|sqlmesh|spark)$")
    python_engine: str = Field(default="none", pattern="^(pyspark|polars|none)$")
    orchestrator: Orchestrator = Orchestrator.AIRFLOW
    plain_sql: bool = False  # also write the project as plain SQL scripts, under generated/sql/
    guide: bool = True  # the replication guide, under generated/guide/: how to rebuild it all by hand
    streaming: Streaming = Field(default_factory=Streaming)
    infrastructure: str | None = None
    semantic_layer: str | None = None


class Stack(Section):
    """The tools the data platform is built from, beyond the warehouse, transform and orchestrator
    (in targets and generation): how data is fetched from the sources, how it is loaded, and CI."""

    extract: str = Field(default="python", pattern="^(python|glue|lambda|dlt|airbyte|fivetran|none)$")
    load: str = Field(default="build", pattern="^(build|snowpipe|autoloader)$")
    landing: str = "landing"  # where fetched files land: a folder in the project, or s3://bucket/prefix
    region: str | None = None  # the cloud region, for Glue, Lambda and S3 (default: AWS_REGION)
    ci: str = Field(default="github", pattern="^(github|gitlab|none)$")
    iac: str = Field(default="none", pattern="^(none|terraform)$")  # the platform as code, beside the SQL


class Alert(Section):
    """Where `murakumo monitor --notify` sends what it finds. The address is a secret: it is read
    from an environment variable."""

    kind: str = Field(default="slack", pattern="^(slack|teams|webhook)$")
    url_env: str  # the variable holding the webhook's address
    on: list[str] = Field(default_factory=lambda: ["error"])  # error, warn

    @model_validator(mode="before")
    @classmethod
    def _yaml_reads_on_as_true(cls, data: Any) -> Any:
        # YAML 1.1 reads the bare key `on` as the boolean true.
        if isinstance(data, dict) and True in data:
            data = {("on" if key is True else key): value for key, value in data.items()}
        return data


class Monitoring(Section):
    """What counts as unusual. A table's loads are compared with its own recent loads."""

    volume_tolerance: float = Field(default=0.5, gt=0)  # a load this far from the usual size is reported
    rejected_tolerance: float = Field(default=0.05, ge=0, le=1)  # a load refusing more than this share
    history: int = Field(default=30, ge=4, le=500)  # how many earlier loads "usual" is taken from
    late_after: float = Field(default=3.0, gt=1)  # late: this many times the usual gap between loads


class Quality(Section):
    # Where the rules are written: dbt tests (and the Python jobs) always; also great_expectations, soda.
    framework: list[str] = Field(default_factory=lambda: ["dbt_tests"])
    default_tests: list[str] = Field(default_factory=lambda: ["unique_pk", "not_null_pk", "relationships"])
    reconciliation: bool = False
    write_audit_publish: bool = False
    run_log: bool = True  # every run records itself, its models, tests and loads in the audit schema
    monitoring: Monitoring = Field(default_factory=Monitoring)
    alerts: list[Alert] = Field(default_factory=list)


class Contracts(Section):
    standard: str = "odcs"
    enforce_on: list[str] = Field(default_factory=lambda: ["marts"])
    breaking_change: str = Field(default="block", pattern="^(block|warn|version)$")


class Governance(Section):
    classification_tags: list[str] = Field(default_factory=lambda: ["pii", "confidential"])
    # Masking policies (Snowflake): what a column marked pii, or with a classification, shows to
    # roles not in unmasked_roles: {pii: redact, restricted: hash, confidential: partial}.
    masking: dict[str, str] = Field(default_factory=dict)
    unmasked_roles: list[str] = Field(default_factory=list)
    retention_days: dict[str, int] = Field(default_factory=dict)
    lineage: str | None = "openlineage"
    catalog_sync: str | None = None


class Assistant(Section):
    """Suggestions from a language model. Off until the project turns it on; it uses the project's
    own key with the provider, and is sent the model (names, types, descriptions), never data."""

    enabled: bool = False
    provider: str = Field(default="anthropic", pattern="^(anthropic)$")
    model: str = "claude-opus-5-5"
    key_env: str = "ANTHROPIC_API_KEY"  # the variable holding the provider's key
    effort: str | None = Field(default=None, pattern="^(low|medium|high|xhigh|max)$")


class Costs(Section):
    """What `murakumo cost` assumes. Leave a value out to use the warehouse's starting figure, and
    put your own contract's numbers here: list prices differ by region, edition and discount."""

    currency: str = "USD"
    unit_price: float | None = Field(default=None, ge=0)  # what one unit costs: a credit, a DBU, an RPU-hour
    units_per_hour: float | None = Field(default=None, ge=0)  # what the compute uses in an hour of running
    minutes_per_run: float | None = Field(default=None, gt=0)  # when no run has been recorded to measure
    gb_scanned_per_run: float | None = Field(default=None, ge=0)  # warehouses that bill by data read


class ChangePropagation(Section):
    staging: str = Field(default="auto", pattern="^(auto|suggest|locked)$")
    intermediate: str = Field(default="suggest", pattern="^(auto|suggest|locked)$")
    marts: str = Field(default="suggest", pattern="^(auto|suggest|locked)$")
    contracted: str = Field(default="locked", pattern="^(auto|suggest|locked)$")
    source_drift: str = Field(default="quarantine", pattern="^(quarantine|auto_add|fail)$")


class Manifest(Section):
    version: int = MANIFEST_VERSION
    project: ProjectInfo
    targets: Targets = Field(default_factory=Targets)
    sources: list[SourceDeclaration] = Field(default_factory=list)
    modelling: Modelling = Field(default_factory=Modelling)
    conventions: Conventions = Field(default_factory=Conventions)
    generation: Generation = Field(default_factory=Generation)
    stack: Stack = Field(default_factory=Stack)
    orchestration: Orchestration = Field(default_factory=Orchestration)
    collaboration: Collaboration = Field(default_factory=Collaboration)
    quality: Quality = Field(default_factory=Quality)
    contracts: Contracts = Field(default_factory=Contracts)
    governance: Governance = Field(default_factory=Governance)
    change_propagation: ChangePropagation = Field(default_factory=ChangePropagation)
    assistant: Assistant = Field(default_factory=Assistant)
    costs: Costs = Field(default_factory=Costs)
    packs: list[str] = Field(default_factory=list)

    @field_validator("version")
    @classmethod
    def _supported_version(cls, value: int) -> int:
        if value != MANIFEST_VERSION:
            raise ValueError(f"this version of murakumo reads manifest version {MANIFEST_VERSION}, not {value}")
        return value

    def domain(self, name: str) -> Domain | None:
        return next((d for d in self.project.domains if d.name.lower() == name.lower()), None)
