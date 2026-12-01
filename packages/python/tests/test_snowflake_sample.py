"""Snowflake tables chosen like Dynamics ones (listed with their row counts, each column's fill from
a sample of its rows) and fetched as a sample (``murakumo ingest --rows``) that replaces the last
one instead of adding to it."""

import re
import sys
import types

import pytest
import yaml

from murakumo import ingest, secret_file, signin, source_tables
from murakumo.generate.ingestion import connected, settings
from murakumo.importers import snowflake
from murakumo.project import load_project
from murakumo.scaffold import init_project

ROWS = [(1, "open", None), (2, "closed", "late"), (3, "open", None)]
COLUMNS = ["ORDER_ID", "Status", "NOTE"]


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for name in list(__import__("os").environ):
        if name.startswith(("SALES_", "SNOWFLAKE_")):
            monkeypatch.delenv(name, raising=False)
    snowflake.forget()
    source_tables._SAMPLES.clear()
    yield
    snowflake.forget()
    source_tables._SAMPLES.clear()


class Cursor:
    def __init__(self, asked):
        self.asked, self.description, self.rows = asked, [], []

    def execute(self, sql, bind=()):
        self.asked.append(sql)
        if "from information_schema.tables" in sql and "lower(table_name)" in sql:
            self.rows = [("PUBLIC", "ORDERS")] if bind[0].lower() == "orders" else []
        elif "from information_schema.tables" in sql:
            self.rows = [
                ("PUBLIC", "ORDERS", "BASE TABLE", 748754, "Every order"),
                ("PUBLIC", "V_OPEN", "VIEW", None, None),
            ]
        elif "where 1 = 0" in sql:
            self.rows = []
        else:
            self.description = [(name,) for name in COLUMNS]
            found = re.search(r"limit (\d+)", sql)
            self.rows = ROWS[: int(found.group(1))] if found else list(ROWS)
        return self

    def fetchall(self):
        rows, self.rows = self.rows, []
        return rows

    def fetchmany(self, size):
        return self.fetchall()


class Connection:
    def __init__(self, asked):
        self.asked, self.closed = asked, False

    def cursor(self):
        return Cursor(self.asked)

    def is_closed(self):
        return self.closed

    def close(self):
        self.closed = True


@pytest.fixture
def fake(monkeypatch):
    calls, asked = [], []

    def connect(**params):
        calls.append(params)
        return Connection(asked)

    connector = types.SimpleNamespace(connect=connect, errors=types.SimpleNamespace(Error=RuntimeError))
    package = types.ModuleType("snowflake")
    package.connector = connector  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "snowflake", package)
    monkeypatch.setitem(sys.modules, "snowflake.connector", connector)
    return types.SimpleNamespace(calls=calls, asked=asked)


def signed_in(tmp_path, monkeypatch, with_table=True):
    project = init_project(tmp_path / "shop")
    url, keep = signin.build("sales", "snowflake", {"account": "ACC", "database": "DB", "user": "u", "password": "p"})
    for name, value in keep.items():
        secret_file.save(project.root, name, value)
        monkeypatch.setenv(name, value)
    manifest = yaml.safe_load((project.root / "murakumo.yaml").read_text())
    manifest.setdefault("sources", []).append({"name": "sales", "from": f"introspect:{url}"})
    (project.root / "murakumo.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False))
    if with_table:
        folder = project.root / "model" / "entities" / "raw"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "orders.yaml").write_text(
            "name: orders\nlayer: raw\nsource: sales\nattributes:\n"
            "  - {name: order_id, type: integer}\n  - {name: Status, type: string}\n  - {name: note, type: string}\n"
        )
    return load_project(project.root).project


def loaded_rows(project):
    from murakumo.generate.verify import build

    result = build(project, data=ingest.landed(project), load_only=True)
    assert result.error is None, result.error
    import duckdb

    database = project.root / project.manifest.targets.warehouse.database
    with duckdb.connect(str(database), read_only=True) as connection:
        schema = next(
            s
            for (s,) in connection.execute("select schema_name from information_schema.schemata").fetchall()
            if s.endswith("raw_sales") or s == "raw_sales"
        )
        return connection.execute(f'select count(*) from "{schema}".orders').fetchone()[0]


def test_a_sample_replaces_the_last_one_and_a_whole_fetch_replaces_the_sample(tmp_path, fake, monkeypatch):
    project = signed_in(tmp_path, monkeypatch)
    landing = project.root / "landing" / "sales" / "orders"

    for _ in range(2):  # the same sample twice: still two rows, not four
        [fetched] = ingest.run(project, "sales", rows=2)
        assert fetched.error is None and fetched.tables["orders"][0] == 2
        assert "limit 2" in fake.asked[-1]
        assert loaded_rows(load_project(project.root).project) == 2
    assert len(list(landing.glob("*.jsonl"))) == 1

    [fetched] = ingest.run(project, "sales")  # every row: replaces the sample
    assert fetched.tables["orders"][0] == 3 and "limit" not in fake.asked[-1]
    assert loaded_rows(load_project(project.root).project) == 3
    state = ingest._replaced(project, "sales")
    assert state == {"orders"}  # this run replaced the sample; the next adds what is new

    ingest.run(project, "sales")
    assert ingest._replaced(project, "sales") == set()


def test_snowflake_tables_are_chosen_from_a_sample_of_their_rows(tmp_path, fake, monkeypatch):
    project = signed_in(tmp_path, monkeypatch, with_table=False)

    tables = source_tables.available(project, "sales")
    orders = next(t for t in tables if t["table"] == "orders")
    assert orders["rows"] == 748754 and orders["schema"] == "PUBLIC" and orders["entity_set"] == "PUBLIC.ORDERS"
    assert next(t for t in tables if t["table"] == "v_open")["view"] is True

    info = source_tables.columns(project, "sales", "orders", "PUBLIC.ORDERS")
    assert info["rows"] == 3
    filled = {c["key"]: c["filled"] for c in info["columns"]}
    assert filled == {"order_id": 3, "Status": 3, "note": 1}  # ORDER_ID as it lands
    assert f"limit {source_tables.SNOWFLAKE_ROWS}" in fake.asked[-1]

    added = source_tables.add(project, "sales", "orders", ["order_id", "Status"], "PUBLIC.ORDERS")
    connection = added["connection"]
    assert connection["kind"] == "snowflake"
    assert connection["tables"] == [{"table": "orders", "source": 'select "ORDER_ID", "Status" from "PUBLIC"."ORDERS"'}]
    entity = project.model.entity("orders")
    assert [a.name for a in entity.attributes] == ["order_id", "Status"]
    assert entity.properties["schema"] == "PUBLIC" and entity.properties["table"] == "ORDERS"
    assert len(fake.calls) == 1  # one sign-in for listing, sampling and adding
    assert sum("limit" in sql for sql in fake.asked) == 1  # the sample was read once

    from murakumo.manifest import SourceDeclaration

    SourceDeclaration.model_validate({"name": "sales", "connection": connection})


def test_settings_name_the_schema_a_table_is_looked_for_in(tmp_path, fake, monkeypatch):
    project = signed_in(tmp_path, monkeypatch)
    entity = project.model.entity("orders")
    entity.properties = {"schema": "PUBLIC", "table": "ORDERS"}
    declaration = next(d for d in connected(project) if d.name == "sales")
    [spec] = settings(project, declaration)["connection"]["tables"]
    assert spec["schema"] == "PUBLIC"  # was written as schema_, which the extract code never read


def test_a_column_starting_with_an_underscore_keeps_it(tmp_path, fake, monkeypatch):
    """A table with its own audit columns (_MESSAGE_ID): the raw table's column is _message_id, as
    its rows land, so the load finds it. It was message_id, and the load failed."""
    monkeypatch.setattr(sys.modules[__name__], "COLUMNS", ["ORDER_ID", "_MESSAGE_ID", "NOTE"])
    project = signed_in(tmp_path, monkeypatch, with_table=False)
    info = source_tables.columns(project, "sales", "orders", "PUBLIC.ORDERS")
    assert [c["name"] for c in info["columns"]] == ["order_id", "_message_id", "note"]
    added = source_tables.add(project, "sales", "orders", ["order_id", "_message_id"], "PUBLIC.ORDERS")
    assert added["connection"]["tables"][0]["source"] == 'select "ORDER_ID", "_MESSAGE_ID" from "PUBLIC"."ORDERS"'
    assert [a.name for a in project.model.entity("orders").attributes] == ["order_id", "_message_id"]

    from murakumo.project import save_model

    save_model(project)
    manifest = yaml.safe_load((project.root / "murakumo.yaml").read_text())
    next(d for d in manifest["sources"] if d["name"] == "sales")["connection"] = added["connection"]
    (project.root / "murakumo.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False))
    project = load_project(project.root).project
    assert [a.name for a in project.model.entity("orders").attributes] == ["order_id", "_message_id"]
    [fetched] = ingest.run(project, "sales", rows=3)
    assert fetched.error is None, fetched.error
    assert loaded_rows(project) == 3


def test_a_column_made_without_its_underscore_is_renamed_when_added_again(tmp_path, fake, monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "COLUMNS", ["ORDER_ID", "_MESSAGE_ID", "NOTE"])
    project = signed_in(tmp_path, monkeypatch, with_table=False)
    folder = project.root / "model" / "entities" / "raw"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "orders.yaml").write_text(
        "name: orders\nlayer: raw\nsource: sales\nattributes:\n"
        "  - {name: order_id, type: integer, key: primary}\n  - {name: message_id, type: string}\n"
    )
    project = load_project(project.root).project
    ingest.run(project, "sales", rows=3)
    from murakumo.generate.verify import build

    result = build(project, data=ingest.landed(project), load_only=True)
    assert "murakumo rename column orders message_id _message_id" in (result.error or ""), result.error

    info = source_tables.columns(project, "sales", "orders", "PUBLIC.ORDERS")
    assert next(c for c in info["columns"] if c["key"] == "_message_id")["in_model"] is True
    source_tables.add(project, "sales", "orders", ["note"], "PUBLIC.ORDERS")
    assert [a.name for a in project.model.entity("orders").attributes] == ["order_id", "_message_id", "note"]


def test_only_databases_and_snowflake_keep_leading_underscores():
    from murakumo import extract
    from murakumo.importers.base import safe_name

    assert safe_name("_MESSAGE_ID", keep_leading=True) == "_MESSAGE_ID"
    assert safe_name("__ts col", keep_leading=True) == "__ts_col"
    assert safe_name("_message_id") == "message_id"  # files and APIs: as before
    assert extract.column_name("_vrp_productid_value") == "vrp_productid_value"  # Dynamics' lookups: as before
    assert extract.column_name("@odata.etag") == "odata_etag"
