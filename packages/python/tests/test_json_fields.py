"""Columns unpacked from a JSON column in staging: built for real on DuckDB, and written for each
warehouse."""

import json

import duckdb
import pytest
import yaml

from murakumo.generate import generate
from murakumo.generate.json_fields import JsonFieldError, extract
from murakumo.generate.verify import verify
from murakumo.ir.model import FromJson
from murakumo.project import load_project
from murakumo.scaffold import init_project
from murakumo.validate import validate_project

APPLICATIONS = {
    "name": "applications",
    "source": "nyc_tlc",
    "load": "full",
    "attributes": [
        {"name": "application_id", "type": "string", "key": "primary", "nullable": False},
        {"name": "json_data", "type": "json"},
        {"name": "answers", "type": "json"},
        {"name": "loan_amount", "type": "decimal(18,2)", "from_json": {"column": "json_data", "path": ["Loan Amount"]}},
        {"name": "customer_id", "type": "string", "from_json": {"column": "json_data", "path": ["customer", "id"]}},
        {"name": "opened_on", "type": "date", "from_json": {"column": "json_data", "path": ["opened"]}},
        {
            "name": "employment_status",
            "type": "string",
            "from_json": {"column": "answers", "path": ["Employment Status"], "pairs": ["name", "value"]},
        },
    ],
}


def _project(tmp_path, entity=APPLICATIONS):
    project = init_project(tmp_path / "taxi")
    folder = project.root / "model" / "entities" / "nyc_tlc"
    (folder / "applications.yaml").write_text(yaml.safe_dump(entity, sort_keys=False))
    return load_project(project.root).project


def test_unpacked_columns_are_built_in_staging_from_real_rows(tmp_path):
    project = _project(tmp_path)
    assert not [d for d in validate_project(project) if d.level.value == "error"]
    rows = [
        {
            "application_id": "A1",
            "json_data": {"Loan Amount": 250000.5, "customer": {"id": "C9"}, "opened": "2026-03-01"},
            "answers": [{"name": "Employment Status", "value": "Employed"}, {"name": "Other", "value": "x"}],
        },
        {"application_id": "A2", "json_data": {"Loan Amount": "not a number"}, "answers": []},
    ]
    data = tmp_path / "applications.jsonl"
    data.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    keep = tmp_path / "build"
    result = verify(
        project, rows=20, data={"applications": str(data)}, keep=keep, rerun=False, select="stg_nyc_tlc__applications"
    )
    assert result.error is None, result.error
    connection = duckdb.connect(str(keep / "verify.duckdb"), read_only=True)
    got = connection.execute(
        "select application_id, loan_amount, customer_id, opened_on, employment_status"
        " from staging.stg_nyc_tlc__applications order by application_id"
    ).fetchall()
    connection.close()
    import datetime
    from decimal import Decimal

    assert got == [
        ("A1", Decimal("250000.50"), "C9", datetime.date(2026, 3, 1), "Employed"),
        ("A2", None, None, None, None),  # not a number: null, not a failed build
    ]


def test_the_raw_table_keeps_only_what_it_stores(tmp_path):
    project = _project(tmp_path)
    files = generate(project).files
    sources = next(v for k, v in files.items() if k.endswith("_sources.yml") and "nyc_tlc" in k)
    table = next(t for t in yaml.safe_load(sources)["sources"][0]["tables"] if t["name"] == "applications")
    assert [c["name"] for c in table["columns"]] == ["application_id", "json_data", "answers"]


def test_each_warehouse_reads_a_key_and_a_pair():
    by_key = FromJson(column="json_data", path=["Loan Amount"])
    by_pair = FromJson(column="answers", path=["Status"], pairs=["name", "value"])
    expected = {
        "snowflake": ("get(source.json_data, 'Loan Amount')", "filter("),
        "postgres": ("jsonb_extract_path_text(cast(source.json_data as jsonb), 'Loan Amount')", "jsonb_array_elements"),
        "bigquery": ("json_value(source.json_data, '$.\"Loan Amount\"')", "json_query_array"),
        "databricks": ("get_json_object(source.json_data, '$[\\'Loan Amount\\']')", "from_json("),
        "tsql": ("json_value(source.json_data, '$.\"Loan Amount\"')", "openjson("),
        "redshift": ("json_extract_path_text(json_serialize(source.json_data), 'Loan Amount', true)", None),
    }
    for dialect, (key_sql, pair_sql) in expected.items():
        physical = "VARIANT" if dialect == "snowflake" else "SUPER" if dialect == "redshift" else "JSON"
        assert key_sql in extract("source.json_data", physical, by_key, dialect), dialect
        if pair_sql:
            assert pair_sql in extract("source.answers", physical, by_pair, dialect), dialect
        else:
            with pytest.raises(JsonFieldError):
                extract("source.answers", physical, by_pair, dialect)


def test_unpacking_from_a_missing_or_unpacked_column_is_an_error(tmp_path):
    entity = json.loads(json.dumps(APPLICATIONS))
    entity["attributes"][3]["from_json"]["column"] = "jsondata"
    entity["attributes"][4]["from_json"]["column"] = "loan_amount"
    problems = [d.message for d in validate_project(_project(tmp_path, entity)) if d.code == "MK332"]
    assert any("no column 'jsondata'" in p for p in problems)
    assert any("itself unpacked" in p for p in problems)


def test_keys_are_read_from_objects_and_from_name_value_pairs():
    from murakumo.unpack import read

    objects = read(
        [
            '{"Loan Amount": 250000.5, "customer": {"id": "C9"}, "opened": "2026-03-01", "flag": true}',
            '{"Loan Amount": 120000, "customer": {"id": "C3"}, "opened": "2026-04-11"}',
            None,
        ]
    )
    assert objects["shape"] == "object" and objects["rows"] == 2
    found = {tuple(k["path"]): (k["name"], k["type"], k["filled"]) for k in objects["keys"]}
    assert found[("Loan Amount",)] == ("loan_amount", "double", 1.0)
    assert found[("customer", "id")] == ("customer_id", "string", 1.0)
    assert found[("opened",)] == ("opened", "date", 1.0)
    assert found[("flag",)][1:] == ("boolean", 0.5)
    pairs = read(['[{"Name": "Employment Status", "Value": "Employed"}, {"Name": "Income", "Value": 52000}]'])
    assert pairs["shape"] == "pairs" and pairs["pairs"] == ["Name", "Value"]
    assert [(k["path"], k["type"]) for k in pairs["keys"]] == [
        (["Employment Status"], "string"),
        (["Income"], "bigint"),
    ]


def test_added_columns_follow_their_json_column_and_its_renames(tmp_path):
    from murakumo import edit
    from murakumo.unpack import UnpackError, add

    project = _project(tmp_path)
    names = add(project, "applications", "answers", [{"path": ["Income"], "type": "bigint"}], ["name", "value"])
    assert names == ["income"]
    entity = project.model.entity("applications")
    assert [a.name for a in entity.attributes][-2:] == ["employment_status", "income"]
    with pytest.raises(UnpackError, match="already has a column income"):
        add(project, "applications", "answers", [{"path": ["Income"]}], ["name", "value"])
    edit.rename_column(project, "applications", "answers", "survey")
    assert entity.attribute("income").from_json.column == "survey"
    with pytest.raises(edit.EditError, match="remove them first"):
        edit.remove_column(project, "applications", "survey")
