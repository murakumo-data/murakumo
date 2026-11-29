"""Which rows a modelled table keeps (conditions, one row per key), and tables written as SQL:
built for real on DuckDB."""

import duckdb
import yaml

from murakumo.generate import generate
from murakumo.generate.verify import verify
from murakumo.project import load_project
from murakumo.scaffold import init_project
from murakumo.validate import validate_project

ZONES = (
    "LocationID,Borough,Zone,service_zone\n"
    "1,EWR,Newark Airport,EWR\n"
    "2,Queens,Jamaica Bay,Boro Zone\n"
    "3,Bronx,Allerton,Boro Zone\n"
    "4,Manhattan,Alphabet City,Yellow Zone\n"
    "5,Queens,Arden Heights,Boro Zone\n"
    "6,Queens,Astoria,Boro Zone\n"
)


def _project(tmp_path, *entities):
    project = init_project(tmp_path / "taxi")
    folder = project.root / "model" / "entities" / "marts"
    folder.mkdir(parents=True, exist_ok=True)
    for entity in entities:
        (folder / f"{entity['name']}.yaml").write_text(yaml.safe_dump(entity, sort_keys=False))
    return load_project(project.root).project


BOROUGHS = {
    "name": "dim_borough",
    "layer": "marts",
    "kind": "dimension",
    "unknown_member": False,
    "attributes": [
        {"name": "borough", "type": "string", "key": "primary", "nullable": False},
        {"name": "service_zone", "type": "string"},
    ],
    "mappings": [
        {"target": "borough", "sources": ["taxi_zone_lookup.Borough"]},
        {"target": "service_zone", "sources": ["taxi_zone_lookup.service_zone"]},
    ],
    "rows": {"where": ["taxi_zone_lookup.service_zone <> 'EWR'"], "one_per": ["borough"]},
}

COUNTS = {
    "name": "zones_per_borough",
    "layer": "marts",
    "attributes": [
        {"name": "borough", "type": "string", "key": "primary", "nullable": False},
        {"name": "zones", "type": "bigint"},
    ],
    "sql": (
        "with z as (select * from taxi_zone_lookup)\n"
        "select Borough as borough, count(*) as zones from z where Zone is not null group by Borough"
    ),
}


def test_conditions_and_one_row_per_key_build_on_real_rows(tmp_path):
    project = _project(tmp_path, BOROUGHS, COUNTS)
    assert not [d for d in validate_project(project) if d.level.value == "error"]
    zones = tmp_path / "zones.csv"
    zones.write_text(ZONES)
    keep = tmp_path / "build"
    result = verify(project, rows=20, data={"taxi_zone_lookup": str(zones)}, keep=keep, rerun=False)
    failed = [(n.name, n.message) for n in result.nodes if n.status not in ("success", "pass", "warn")]
    assert result.error is None and not [f for f in failed if "borough" in f[0]], failed
    connection = duckdb.connect(str(keep / "verify.duckdb"), read_only=True)
    boroughs = connection.execute("select borough from marts.dim_borough order by 1").fetchall()
    counts = connection.execute("select borough, zones from marts.zones_per_borough order by 1").fetchall()
    connection.close()
    assert boroughs == [("Bronx",), ("Manhattan",), ("Queens",)]  # EWR left out, Queens once
    assert counts == [("Bronx", 1), ("EWR", 1), ("Manhattan", 1), ("Queens", 3)]


def test_distinct_rows_drop_exact_repeats(tmp_path):
    zones_seen = {
        "name": "service_zones",
        "layer": "marts",
        "attributes": [
            {"name": "borough", "type": "string", "key": "primary", "nullable": False},
            {"name": "service_zone", "type": "string", "key": "primary", "nullable": False},
        ],
        "mappings": [
            {"target": "borough", "sources": ["taxi_zone_lookup.Borough"]},
            {"target": "service_zone", "sources": ["taxi_zone_lookup.service_zone"]},
        ],
        "rows": {"distinct": True},
    }
    project = _project(tmp_path, zones_seen)
    sql = next(v for k, v in generate(project).files.items() if k.endswith("service_zones.sql"))
    assert "-- Rows that repeat another in every column, once." in sql and "murakumo_row = 1" in sql
    zones = tmp_path / "zones.csv"
    zones.write_text(ZONES)
    keep = tmp_path / "build"
    verify(project, rows=20, data={"taxi_zone_lookup": str(zones)}, keep=keep, rerun=False)
    connection = duckdb.connect(str(keep / "verify.duckdb"), read_only=True)
    found = connection.execute("select borough, service_zone from marts.service_zones order by 1").fetchall()
    connection.close()
    assert found == [
        ("Bronx", "Boro Zone"),
        ("EWR", "EWR"),
        ("Manhattan", "Yellow Zone"),
        ("Queens", "Boro Zone"),
    ]


def test_conditions_on_a_sql_table_are_flagged(tmp_path):
    project = _project(tmp_path, {**COUNTS, "rows": {"where": ["zones > 1"]}})
    assert any(d.code == "MK335" and "WHERE" in d.message for d in validate_project(project))


def test_case_when_columns_are_written_for_each_warehouse(tmp_path):
    band = (
        "case\n"
        "  when taxi_zone_lookup.service_zone = 'Yellow Zone' then 'Core'\n"
        "  when taxi_zone_lookup.Borough in ('Queens', 'Bronx') then 'Outer'\n"
        "  else 'Other'\n"
        "end"
    )
    zones = {
        "name": "zone_band",
        "layer": "marts",
        "attributes": [
            {"name": "zone", "type": "string"},
            {"name": "band", "type": "string"},
            {"name": "core", "type": "boolean"},
            {"name": "is_ewr", "type": "boolean"},
        ],
        "mappings": [
            {"target": "zone", "sources": ["taxi_zone_lookup.Zone"]},
            {
                "target": "band",
                "sources": ["taxi_zone_lookup.service_zone", "taxi_zone_lookup.Borough"],
                "expression": band,
            },
            {
                "target": "core",
                "sources": ["taxi_zone_lookup.service_zone"],
                "expression": "case when taxi_zone_lookup.service_zone = 'Yellow Zone' then true else false end",
            },
            {
                "target": "is_ewr",
                "sources": ["taxi_zone_lookup.Borough"],
                "expression": "taxi_zone_lookup.Borough = 'EWR'",
            },
        ],
    }
    query = {
        **COUNTS,
        "attributes": [*COUNTS["attributes"], {"name": "big", "type": "boolean"}],
        "sql": (
            "select Borough as borough, count(*) as zones, count(*) > 1 as big "
            "from taxi_zone_lookup group by Borough"
        ),
    }
    project = _project(tmp_path, zones, query)
    for warehouse in ("fabric", "synapse"):
        files = generate(project, warehouse).files
        sql = next(v for k, v in files.items() if k.endswith("zone_band.sql"))
        assert "(1 = 1)" not in sql and "THEN 1 ELSE 0 END" in sql
        assert "CASE WHEN taxi_zone_lookup.borough = 'EWR' THEN 1 ELSE 0 END" in sql
        counts = next(v for k, v in files.items() if k.endswith("zones_per_borough.sql"))
        assert "THEN 1 ELSE 0 END AS big" in counts
    snowflake = next(v for k, v in generate(project, "snowflake").files.items() if k.endswith("zone_band.sql"))
    assert "THEN TRUE ELSE FALSE END" in snowflake
    data = tmp_path / "zones.csv"
    data.write_text(ZONES)
    keep = tmp_path / "build"
    verify(project, rows=20, data={"taxi_zone_lookup": str(data)}, keep=keep, rerun=False)
    connection = duckdb.connect(str(keep / "verify.duckdb"), read_only=True)
    found = connection.execute("select zone, band, core from marts.zone_band order by 1").fetchall()
    connection.close()
    assert found[:2] == [("Allerton", "Outer", False), ("Alphabet City", "Core", True)]
    assert found[-1] == ("Newark Airport", "Other", False)


def test_queries_are_written_for_each_warehouse_and_read_other_tables_by_ref(tmp_path):
    project = _project(tmp_path, COUNTS)
    sql = next(v for k, v in generate(project, "snowflake").files.items() if k.endswith("zones_per_borough.sql"))
    assert "{{ ref('stg_nyc_tlc__taxi_zone_lookup') }}" in sql
    assert "cast(query.zones as NUMBER" in sql.replace('"', "") or "query.zones" in sql


def test_a_bad_condition_or_query_is_named(tmp_path):
    bad = {**BOROUGHS, "rows": {"where": ["nope.column = 1"], "one_per": ["borough"]}}
    query = {**COUNTS, "sql": "select Borough as borough from taxi_zone_lookup"}
    found = generate(_project(tmp_path, bad, query)).diagnostics
    messages = " ".join(d.message for d in found)
    assert "reads nope.column" in messages and "gives no zones" in messages


def test_a_surrogate_key_is_a_hash_and_joins_without_a_warning(tmp_path):
    zone = {
        "name": "dim_zone",
        "layer": "marts",
        "kind": "dimension",
        "attributes": [
            {"name": "zone_key", "type": "string", "key": "surrogate", "nullable": False},
            {"name": "location_id", "type": "integer", "key": "natural", "nullable": False},
            {"name": "zone", "type": "string"},
        ],
        "mappings": [
            {"target": "location_id", "sources": ["taxi_zone_lookup.LocationID"]},
            {"target": "zone", "sources": ["taxi_zone_lookup.Zone"]},
        ],
    }
    project = _project(tmp_path, zone)
    sql = next(v for k, v in generate(project).files.items() if k.endswith("dim_zone.sql"))
    assert "MD5(COALESCE(CAST(" in sql and 'as "zone_key"' in sql or "as zone_key" in sql
    assert not [d for d in validate_project(project) if d.code == "MK503"]
    zones = tmp_path / "zones.csv"
    zones.write_text(ZONES)
    keep = tmp_path / "build"
    verify(project, rows=20, data={"taxi_zone_lookup": str(zones)}, keep=keep, rerun=False)
    connection = duckdb.connect(str(keep / "verify.duckdb"), read_only=True)
    rows = connection.execute("select zone_key, location_id, zone from marts.dim_zone order by location_id").fetchall()
    connection.close()
    assert rows[0] == ("-1", -1, "Unknown")  # the unknown member: -1 in every key, surrogate too
    assert len({r[0] for r in rows}) == len(rows) and all(len(r[0]) == 32 for r in rows[1:])


def test_rows_and_sql_are_checked(tmp_path):
    raw = yaml.safe_load(
        (init_project(tmp_path / "a").root / "model/entities/nyc_tlc/taxi_zone_lookup.yaml").read_text()
    )
    bad = {**BOROUGHS, "rows": {"one_per": ["nope"], "where": ["borough = ("]}}
    both = {**COUNTS, "mappings": [{"target": "borough", "sources": ["taxi_zone_lookup.Borough"]}]}
    codes = [(d.code, d.message) for d in validate_project(_project(tmp_path / "b", bad, both))]
    assert any(c == "MK334" and "no column 'nope'" in m for c, m in codes)
    assert any(c == "MK334" and "cannot read" in m for c, m in codes)
    assert any(c == "MK335" for c, _ in codes)
    assert raw["name"] == "taxi_zone_lookup"


def _set_type(project, column, kind):
    path = project.root / "model" / "entities" / "nyc_tlc" / "taxi_zone_lookup.yaml"
    data = yaml.safe_load(path.read_text())
    for attribute in data["attributes"]:
        if attribute["name"] == column:
            attribute["type"] = kind
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    return load_project(project.root).project


def test_a_type_changed_in_the_model_changes_the_raw_table(tmp_path):
    from murakumo.generate.verify import build

    project = init_project(tmp_path / "taxi")
    zones = tmp_path / "zones.csv"
    zones.write_text(ZONES)
    first = build(project, data={"taxi_zone_lookup": str(zones)}, load_only=True)
    assert first.error is None, first.error
    project = _set_type(project, "LocationID", "string")
    again = build(project, data={"taxi_zone_lookup": str(zones)}, load_only=True)
    assert again.error is None, again.error
    database = project.root / project.manifest.targets.warehouse.database
    connection = duckdb.connect(str(database), read_only=True)
    kind = connection.execute(
        "select data_type from information_schema.columns"
        " where table_name = 'taxi_zone_lookup' and column_name = 'LocationID'"
    ).fetchone()[0]
    connection.close()
    assert kind == "VARCHAR"
    project = _set_type(project, "Zone", "date")
    broken = build(project, data={"taxi_zone_lookup": str(zones)}, load_only=True)
    assert "taxi_zone_lookup.Zone is VARCHAR in the table but date in the model" in broken.error
    assert "Nothing fetched is lost" in broken.error and "murakumo load" in broken.error


def test_a_new_raw_table_whose_load_fails_is_not_left_empty(tmp_path):
    from murakumo.generate.verify import build

    project = init_project(tmp_path / "taxi")
    zones = tmp_path / "zones.csv"
    zones.write_text("LocationID,Borough\n1,EWR\n")  # no Zone or service_zone: it cannot load
    failed = build(project, data={"taxi_zone_lookup": str(zones)}, load_only=True)
    assert failed.error and "Nothing fetched is lost" in failed.error
    database = project.root / project.manifest.targets.warehouse.database
    connection = duckdb.connect(str(database), read_only=True)
    left = connection.execute(
        "select count(*) from information_schema.tables where table_name = 'taxi_zone_lookup'"
    ).fetchone()[0]
    connection.close()
    assert left == 0


def test_adding_from_a_sample_keeps_the_columns_you_changed(tmp_path):
    from murakumo.importers.api import import_records
    from murakumo.importers.base import merge
    from murakumo.source_tables import keeping_columns

    project = init_project(tmp_path / "taxi")
    entity = project.model.entity("taxi_zone_lookup")
    zone = entity.attribute("Zone")
    zone.type, zone.nullable, zone.description = "string", True, "set by hand"
    rows = [{"LocationID": 1, "Borough": "EWR", "Zone": "2026-01-01", "service_zone": "EWR", "new_col": 5}]
    with keeping_columns(project, "taxi_zone_lookup"):
        merge(project, import_records(rows, "nyc_tlc", "taxi_zone_lookup"))
    after = project.model.entity("taxi_zone_lookup")
    kept = after.attribute("Zone")
    assert (kept.type, kept.description) == ("string", "set by hand")
    assert [a.name for a in after.attributes][-1] == "new_col"


def test_a_querys_columns_are_read_from_the_query(tmp_path):
    from murakumo.queries import QueryError, columns, take_columns

    project = _project(tmp_path, {**COUNTS, "attributes": [{"name": "borough", "type": "string"}]})
    found = columns(project, COUNTS["sql"], "zones_per_borough")
    assert found == [{"name": "borough", "type": "string"}, {"name": "zones", "type": "bigint"}]
    entity = project.model.entity("zones_per_borough")
    assert take_columns(project, entity) == ["zones"]
    try:
        columns(project, "select * from nowhere")
        raise AssertionError("should not read")
    except QueryError as exc:
        assert "nowhere" in str(exc)
