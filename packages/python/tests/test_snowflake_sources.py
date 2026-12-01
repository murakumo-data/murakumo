"""Snowflake sources signed in from the canvas: PrivateLink accounts, one sign-in reused instead of
a browser or MFA push per request, a sign-in made elsewhere picked up, and rows fetched with the
same sign-in."""

import json
import sys
import types

import pytest
import yaml

from murakumo import extract, secret_file, signin
from murakumo.generate.ingestion import connected, settings
from murakumo.importers import snowflake
from murakumo.project import load_project
from murakumo.scaffold import init_project


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for name in list(__import__("os").environ):
        if name.startswith(("SALES_", "SNOWFLAKE_")):
            monkeypatch.delenv(name, raising=False)
    snowflake.forget()
    yield
    snowflake.forget()


class FakeCursor:
    def __init__(self, tables):
        self.tables, self.description, self.rows = tables, [], []

    def execute(self, sql, bind=()):
        if "information_schema.tables" in sql:
            self.rows = [("PUBLIC", t) for t in self.tables if t.lower() == bind[0].lower()]
        elif "where 1 = 0" in sql:
            self.rows = []
        else:
            self.description = [("ORDER_ID",), ("Status",)]
            self.rows = [(1, "open"), (2, "closed")]
        return self

    def fetchall(self):
        rows, self.rows = self.rows, []
        return rows

    def fetchmany(self, size):
        return self.fetchall()

    def fetchone(self):
        return ("AMA", "ANALYST", "WH")


class FakeConnection:
    def __init__(self):
        self.closed = False

    def cursor(self):
        return FakeCursor(["ORDERS"])

    def is_closed(self):
        return self.closed

    def close(self):
        self.closed = True


@pytest.fixture
def fake_snowflake(monkeypatch):
    calls = []

    def connect(**params):
        calls.append(params)
        return FakeConnection()

    connector = types.SimpleNamespace(connect=connect, errors=types.SimpleNamespace(Error=RuntimeError))
    package = types.ModuleType("snowflake")
    package.connector = connector  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "snowflake", package)
    monkeypatch.setitem(sys.modules, "snowflake.connector", connector)
    return calls


def test_a_privatelink_account_keeps_privatelink():
    for typed in (
        "xy12345.eu-west-2.privatelink",
        "xy12345.eu-west-2.privatelink.snowflakecomputing.com",
        "https://xy12345.eu-west-2.privatelink.snowflakecomputing.com/",
    ):
        url, _ = signin.build("sales", "snowflake", {"account": typed, "database": "DB", "user": "u", "password": "p"})
        assert url.startswith("snowflake://xy12345.eu-west-2.privatelink/DB?"), url


def test_one_sign_in_is_reused_until_signing_in_again(fake_snowflake, monkeypatch):
    url, keep = signin.build("sales", "snowflake", {"account": "ACC", "database": "DB", "user": "u", "auth": "sso"})
    for name, value in keep.items():
        monkeypatch.setenv(name, value)
    for _ in range(3):
        connection = snowflake.connect(url)
        connection.cursor().execute("select 1")
        connection.close()
    assert len(fake_snowflake) == 1
    assert fake_snowflake[0]["authenticator"] == "externalbrowser"
    assert fake_snowflake[0]["client_store_temporary_credential"] is True
    snowflake.forget()
    snowflake.connect(url)
    assert len(fake_snowflake) == 2


def test_a_sign_in_changed_in_env_is_picked_up_but_the_shell_still_wins(tmp_path, monkeypatch):
    monkeypatch.delenv("SALES_SNOWFLAKE_PASSWORD", raising=False)
    monkeypatch.delenv("SALES_SNOWFLAKE_USER", raising=False)
    (tmp_path / ".env").write_text("SALES_SNOWFLAKE_PASSWORD=old\nSALES_SNOWFLAKE_USER=ama\n")
    secret_file.load(tmp_path)
    (tmp_path / ".env").write_text("SALES_SNOWFLAKE_PASSWORD=new\nSALES_SNOWFLAKE_USER=ama\n")
    secret_file.load(tmp_path)
    assert __import__("os").environ["SALES_SNOWFLAKE_PASSWORD"] == "new"
    monkeypatch.setenv("SALES_SNOWFLAKE_USER", "from-the-shell")
    (tmp_path / ".env").write_text("SALES_SNOWFLAKE_PASSWORD=new\nSALES_SNOWFLAKE_USER=kofi\n")
    secret_file.load(tmp_path)
    assert __import__("os").environ["SALES_SNOWFLAKE_USER"] == "from-the-shell"


def test_a_signed_in_source_fetches_its_rows_with_the_same_sign_in(tmp_path, fake_snowflake, monkeypatch):
    project = init_project(tmp_path / "taxi")
    url, keep = signin.build("sales", "snowflake", {"account": "ACC", "database": "DB", "user": "u", "password": "p"})
    for name, value in keep.items():
        secret_file.save(project.root, name, value)
    manifest = yaml.safe_load((project.root / "murakumo.yaml").read_text())
    manifest.setdefault("sources", []).append({"name": "sales", "from": f"introspect:{url}"})
    (project.root / "murakumo.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False))
    folder = project.root / "model" / "entities" / "raw"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "orders.yaml").write_text(
        "name: orders\nlayer: raw\nsource: sales\nattributes:\n"
        "  - {name: order_id, type: integer}\n  - {name: Status, type: string}\n"
    )
    project = load_project(project.root).project
    declaration = next(d for d in connected(project) if d.name == "sales")
    written = settings(project, declaration)
    c = written["connection"]
    assert c["kind"] == "snowflake" and c["account"] == "ACC" and c["auth"] == "password"
    assert c["password_env"] == "SALES_SNOWFLAKE_PASSWORD" and "p" not in json.dumps(written).split('"')
    assert [t["table"] for t in c["tables"]] == ["orders"]
    from murakumo.ingest import SETTINGS_DIR

    done = extract.run(written, here=project.root / SETTINGS_DIR)
    assert done["orders"][0] == 2, done
    rows = [
        json.loads(line)
        for f in (project.root / "landing" / "sales" / "orders").glob("*.jsonl")
        for line in f.read_text().splitlines()
    ]
    assert rows[0] == {"order_id": 1, "Status": "open"}  # ORDER_ID as the import named it
    assert fake_snowflake[0]["client_request_mfa_token"] is True

    # Then loaded, as `murakumo ingest --load` does: generating the project (its guide included)
    # failed on a Snowflake source, so nothing fetched was ever loaded.
    from murakumo import ingest
    from murakumo.generate.verify import build

    result = build(project, data=ingest.landed(project), load_only=True)
    assert result.error is None, result.error
    from murakumo.generate import generate
    from murakumo.manifest import Warehouse

    files = generate(project, Warehouse.DUCKDB).files
    sources = next(text for path, text in files.items() if path.endswith("03-sources.md"))
    assert "snowflake.connector" in sources and "SALES_SNOWFLAKE_PASSWORD" in sources


def test_adding_a_source_keeps_the_other_sources_connections(tmp_path):
    """Adding a source rewrites the sources list; an existing connection kept its fields but lost
    its kind (a default), so the file could not be read: "unable to extract tag using 'kind'"."""
    from murakumo import sources, stack

    project = init_project(tmp_path / "taxi")
    api = {"kind": "rest", "base_url": "https://api.example.com", "endpoints": [{"table": "loans", "path": "/loans"}]}
    stack.set_connection(project, "crm", api)
    project = load_project(project.root).project

    sources.set_from(project, "sales", "introspect:snowflake://ACC/DB?user_env=SALES_USER")
    sources.add_source(project, "files", "csv", "data/files.csv")
    loaded = load_project(project.root)
    assert not [d for d in loaded.diagnostics if d.severity == "error"], loaded.diagnostics
    crm = next(s for s in loaded.project.manifest.sources if s.name == "crm")
    assert crm.connection is not None and crm.connection.kind == "rest"

    sources.remove_source(loaded.project, "files")
    written = yaml.safe_load((project.root / "murakumo.yaml").read_text())
    assert next(s for s in written["sources"] if s["name"] == "crm")["connection"]["kind"] == "rest"
