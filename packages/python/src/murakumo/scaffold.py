"""``murakumo init``: create a new project folder."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from murakumo.ir.model import (
    Attribute,
    Cardinality,
    Classification,
    Entity,
    EntityKind,
    History,
    JoinKey,
    KeyRole,
    Layer,
    LoadPattern,
    Mapping,
    Metric,
    Model,
    QualityRule,
    Relationship,
    RuleType,
    SourceSystem,
    SourceType,
)
from murakumo.manifest import MANIFEST_FILE, Manifest, ModellingPattern, Orchestrator, Warehouse
from murakumo.project import Project, save_model

MANIFEST_TEMPLATE = """\
# Murakumo project manifest. Every section is optional except project.name.
# Reference: https://github.com/murakumo-data/murakumo
version: 1

project:
  name: {name}
  domains: {domains}

targets:
  warehouse:
    type: {warehouse:<21} # snowflake | databricks | bigquery | redshift | fabric | synapse | postgres | duckdb
    database: {database:<20} # everyone's own builds; the shared environments have their own below
  environments:                # merging into an environment's branch deploys to it
    - name: dev
      database: {dev}
      branch: dev
    - name: stage
      database: {stage}
      branch: stage
    - name: prod
      database: {prod}
      branch: main
  # lakehouse:
  #   table_format: iceberg    # iceberg | delta | hudi | native
  #   catalog: polaris         # unity | polaris | glue | nessie
  #   storage: s3://my-lake/   # AWS S3. Google Cloud: gs://my-lake/  Azure: abfss://lake@account.dfs.core.windows.net/
  #                            # On this computer: ./lake/ (a folder laid out like a cloud bucket)

modelling:
  pattern: {pattern:<20} # kimball | datavault | obt | 3nf | mixed
  default_scd: 2
  surrogate_keys: hash
  unknown_members: true        # dimensions get an "unknown" row (-1) that facts point at when a key is missing

generation:
  transform: dbt
  orchestrator: {orchestrator:<15} # airflow | dagster | prefect | databricks_workflows | snowflake_tasks | ...

collaboration:
  base_branch: dev             # new branches (feature/..., fix/..., chore/...) start from dev
  personal_database: MURAKUMO  # on a shared warehouse, everyone builds into MURAKUMO.<their name>
"""

GITIGNORE = """\
# Local warehouse files and secrets
*.duckdb
*.duckdb.wal
.env
# Data fetched from the sources, waiting to be loaded (stack.landing)
landing/
"""

CUSTOM_README = """\
Hand-written code lives here. Murakumo never overwrites or deletes anything in this folder.
"""

GENERATED_README = """\
Everything in this folder is written by `murakumo generate`. Do not edit it by hand:
change the model under model/ instead, or put custom code in custom/.
"""


def _environment_database(project: str, environment: str, warehouse: Warehouse) -> str:
    """A shared environment's database: TAXI_PROD on a warehouse, taxi_prod.duckdb on DuckDB."""
    return f"{project}_{environment}.duckdb" if warehouse is Warehouse.DUCKDB else f"{project}_{environment}".upper()


_ENV_DATABASE = re.compile(r"^(      database: )(\S+)(.*)$", re.M)


class ProjectExistsError(Exception):
    pass


def project_name(path: Path) -> str:
    """A valid project name from a folder name: my-platform -> my_platform."""
    name = re.sub(r"[^A-Za-z0-9_]", "_", path.resolve().name).strip("_").lower() or "my_project"
    return f"p_{name}" if name[0].isdigit() else name


def init_project(
    path: Path,
    name: str | None = None,
    example: bool = True,
    warehouse: Warehouse = Warehouse.DUCKDB,
    orchestrator: Orchestrator = Orchestrator.AIRFLOW,
    pattern: ModellingPattern = ModellingPattern.KIMBALL,
) -> Project:
    """Create a project at ``path``. The folder may exist but must not already hold a manifest."""
    path = path.resolve()
    if (path / MANIFEST_FILE).exists():
        raise ProjectExistsError(f"{path / MANIFEST_FILE} already exists")
    name = name or project_name(path)
    # A DuckDB warehouse is a local file; elsewhere the database is named after the project.
    database = f"{name}.duckdb" if warehouse is Warehouse.DUCKDB else name.upper()
    text = MANIFEST_TEMPLATE.format(
        name=name,
        warehouse=Warehouse(warehouse).value,
        database=database,
        **{env: _environment_database(name, env, Warehouse(warehouse)) for env in ("dev", "stage", "prod")},
        pattern=ModellingPattern(pattern).value,
        orchestrator=Orchestrator(orchestrator).value,
        domains="[mobility]" if example else "[]",  # the example's domain only with the example
    )
    manifest = Manifest.model_validate(yaml.safe_load(text))

    path.mkdir(parents=True, exist_ok=True)
    (path / MANIFEST_FILE).write_text(text, encoding="utf-8")
    (path / ".gitignore").write_text(GITIGNORE, encoding="utf-8")
    for folder, readme in (("custom", CUSTOM_README), ("generated", GENERATED_README)):
        (path / folder).mkdir(exist_ok=True)
        (path / folder / "README.md").write_text(readme, encoding="utf-8")
    (path / "model").mkdir(exist_ok=True)

    project = Project(root=path, manifest=manifest, model=example_model() if example else Model())
    save_model(project)
    return project


_SETTINGS = {
    "warehouse": re.compile(r"^(    type: )(\S+)(\s*#.*)?$", re.M),
    "database": re.compile(r"^(    database: )(\S+)(\s*#.*)?$", re.M),
    "pattern": re.compile(r"^(  pattern: )(\S+)(\s*#.*)?$", re.M),
    "orchestrator": re.compile(r"^(  orchestrator: )(\S+)(\s*#.*)?$", re.M),
}


def _set(text: str, key: str, value: str) -> str:
    def replace(match: re.Match) -> str:
        comment = (match.group(3) or "").strip()
        # The comment stays where it was, or two spaces after a longer value.
        width = max(len(match.group(2)) + len(match.group(3) or "") - len(comment), len(value) + 2)
        return f"{match.group(1)}{value:<{width}}{comment}" if comment else f"{match.group(1)}{value}"

    text, count = _SETTINGS[key].subn(replace, text, count=1)
    if not count:
        raise ValueError(f"cannot find the {key} setting in {MANIFEST_FILE}; change it by hand")
    return text


def configure_project(
    root: Path,
    warehouse: Warehouse | None = None,
    orchestrator: Orchestrator | None = None,
    pattern: ModellingPattern | None = None,
) -> list[str]:
    """Change the answers given to ``murakumo init`` in murakumo.yaml, keeping its comments.

    Returns what changed. A warehouse change also renames the database when it still has the
    name ``init`` gave it (a .duckdb file for DuckDB, the project name elsewhere).
    """
    path = root / MANIFEST_FILE
    text = path.read_text(encoding="utf-8")
    current = Manifest.model_validate(yaml.safe_load(text))
    changed: list[str] = []
    if warehouse is not None and warehouse is not current.targets.warehouse.type:
        text = _set(text, "warehouse", warehouse.value)
        name = current.project.name
        defaults = {f"{name}.duckdb", name.upper()}
        if current.targets.warehouse.database in defaults:
            text = _set(text, "database", f"{name}.duckdb" if warehouse is Warehouse.DUCKDB else name.upper())
        # Environments still named as init named them follow: taxi_prod.duckdb <-> TAXI_PROD.
        for env in current.targets.environments:
            if env.database and env.database in {
                _environment_database(name, env.name, w) for w in (Warehouse.DUCKDB, current.targets.warehouse.type)
            }:
                new = _environment_database(name, env.name, warehouse)
                text = re.sub(
                    rf"^(      database: ){re.escape(env.database)}(\s*(#.*)?)$", rf"\g<1>{new}\2", text, flags=re.M
                )
        changed.append(f"warehouse: {current.targets.warehouse.type.value} → {warehouse.value}")
    if orchestrator is not None and orchestrator is not current.generation.orchestrator:
        text = _set(text, "orchestrator", orchestrator.value)
        changed.append(f"orchestrator: {current.generation.orchestrator.value} → {orchestrator.value}")
    if pattern is not None and pattern is not current.modelling.pattern:
        text = _set(text, "pattern", pattern.value)
        changed.append(f"modelling pattern: {current.modelling.pattern.value} → {pattern.value}")
    if changed:
        Manifest.model_validate(yaml.safe_load(text))  # never write a manifest that does not load
        path.write_text(text, encoding="utf-8")
    return changed


def example_model() -> Model:
    """A small NYC taxi model: two raw tables, a dimension, a fact and a metric."""
    nyc_tlc = SourceSystem(
        name="nyc_tlc",
        type=SourceType.FILE,
        description="NYC Taxi & Limousine Commission trip records, published monthly as Parquet.",
        connection="https://d37ci6vzurychx.cloudfront.net/trip-data/",
        schedule="monthly",
    )
    money = {"unit": "USD", "classification": Classification.CONFIDENTIAL}

    trips = Entity(
        name="yellow_tripdata",
        source="nyc_tlc",
        domain="mobility",
        description="One row per completed yellow taxi trip.",
        load=LoadPattern.APPEND,
        attributes=[
            Attribute(
                name="VendorID",
                type="integer",
                description="TPEP provider that supplied the record.",
                accepted_values={
                    "1": "Creative Mobile Technologies",
                    "2": "Curb Mobility",
                    "6": "Myle Technologies",
                    "7": "Helix",
                },
            ),
            Attribute(name="tpep_pickup_datetime", type="timestamp", nullable=False, description="Meter engaged."),
            Attribute(name="tpep_dropoff_datetime", type="timestamp", nullable=False, description="Meter disengaged."),
            Attribute(name="PULocationID", type="integer", description="Pickup taxi zone."),
            Attribute(name="DOLocationID", type="integer", description="Drop-off taxi zone."),
            Attribute(name="trip_distance", type="decimal(10,2)", unit="miles", description="Trip distance."),
            Attribute(
                name="total_amount", type="decimal(10,2)", description="Total charged to the passenger.", **money
            ),
        ],
    )
    zones = Entity(
        name="taxi_zone_lookup",
        source="nyc_tlc",
        domain="mobility",
        description="The 265 TLC taxi zones.",
        attributes=[
            Attribute(name="LocationID", type="integer", nullable=False, key=KeyRole.PRIMARY),
            Attribute(name="Borough", type="string"),
            Attribute(name="Zone", type="string"),
            Attribute(name="service_zone", type="string"),
        ],
    )
    dim_zone = Entity(
        name="dim_taxi_zone",
        layer=Layer.MARTS,
        kind=EntityKind.DIMENSION,
        domain="mobility",
        history=History.SCD1,
        description="Taxi zones with their borough and service area.",
        attributes=[
            Attribute(
                name="zone_id", type="integer", nullable=False, key=KeyRole.PRIMARY, tests=["unique", "not_null"]
            ),
            Attribute(name="borough", type="string"),
            Attribute(name="zone_name", type="string"),
            Attribute(name="service_zone", type="string"),
        ],
        mappings=[
            Mapping(target="zone_id", sources=["taxi_zone_lookup.LocationID"]),
            Mapping(target="borough", sources=["taxi_zone_lookup.Borough"]),
            Mapping(target="zone_name", sources=["taxi_zone_lookup.Zone"]),
            Mapping(target="service_zone", sources=["taxi_zone_lookup.service_zone"]),
        ],
    )
    # Corrections arrive as extra rows with the same times and zones and a negative amount, so the
    # distance and amount are part of what makes a trip unique (checked on the January 2024 file).
    trip_columns = [
        "VendorID",
        "tpep_pickup_datetime",
        "tpep_dropoff_datetime",
        "PULocationID",
        "DOLocationID",
        "trip_distance",
        "total_amount",
    ]
    fct_trip = Entity(
        name="fct_trip",
        layer=Layer.MARTS,
        kind=EntityKind.FACT,
        domain="mobility",
        description="One row per yellow taxi trip, linked to its pickup and drop-off zones.",
        grain=["trip_id"],
        load=LoadPattern.INCREMENTAL,
        watermark="pickup_at",
        partition_by=["day(pickup_at)"],
        attributes=[
            Attribute(
                name="trip_id", type="string", nullable=False, key=KeyRole.SURROGATE, tests=["unique", "not_null"]
            ),
            Attribute(name="pickup_at", type="timestamp", nullable=False),
            Attribute(name="dropoff_at", type="timestamp", nullable=False),
            Attribute(name="pickup_zone_id", type="integer"),
            Attribute(name="dropoff_zone_id", type="integer"),
            Attribute(
                name="trip_distance_miles",
                type="decimal(10,2)",
                unit="miles",
                tests=[QualityRule(type=RuleType.RANGE, min=0, severity="warn")],
            ),
            Attribute(name="total_amount", type="money", **money),
        ],
        mappings=[
            Mapping(
                target="trip_id",
                sources=[f"yellow_tripdata.{c}" for c in trip_columns],
                expression="md5(concat_ws('|', " + ", ".join(trip_columns) + "))",
            ),
            Mapping(target="pickup_at", sources=["yellow_tripdata.tpep_pickup_datetime"]),
            Mapping(target="dropoff_at", sources=["yellow_tripdata.tpep_dropoff_datetime"]),
            Mapping(target="pickup_zone_id", sources=["yellow_tripdata.PULocationID"]),
            Mapping(target="dropoff_zone_id", sources=["yellow_tripdata.DOLocationID"]),
            Mapping(target="trip_distance_miles", sources=["yellow_tripdata.trip_distance"]),
            Mapping(target="total_amount", sources=["yellow_tripdata.total_amount"]),
        ],
    )

    def zone_link(name: str, source: str, column: str, target: str, key: str, role: str) -> Relationship:
        return Relationship(
            name=name,
            from_=source,
            to=target,
            cardinality=Cardinality.MANY_TO_ONE,
            optional=True,
            role=role,
            keys=[JoinKey(from_=column, to=key)],
        )

    return Model(
        sources=[nyc_tlc],
        entities=[trips, zones, dim_zone, fct_trip],
        relationships=[
            zone_link(
                "trip_pickup_zone", "yellow_tripdata", "PULocationID", "taxi_zone_lookup", "LocationID", "pickup"
            ),
            zone_link(
                "trip_dropoff_zone", "yellow_tripdata", "DOLocationID", "taxi_zone_lookup", "LocationID", "dropoff"
            ),
            zone_link("fct_trip_pickup_zone", "fct_trip", "pickup_zone_id", "dim_taxi_zone", "zone_id", "pickup"),
            zone_link("fct_trip_dropoff_zone", "fct_trip", "dropoff_zone_id", "dim_taxi_zone", "zone_id", "dropoff"),
        ],
        metrics=[
            Metric(
                name="total_revenue",
                entity="fct_trip",
                expression="sum(total_amount)",
                grain="day",
                dimensions=["dim_taxi_zone.borough"],
                description="Total charged to passengers, excluding cash tips.",
            )
        ],
    )
