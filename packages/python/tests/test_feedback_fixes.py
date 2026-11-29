"""What a first-run test of Murakumo against Companies House found, each put right."""

import base64
import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import duckdb
import pytest
import yaml
from typer.testing import CliRunner

from murakumo import extract, secret_file, source_tables, stack
from murakumo.cli import app
from murakumo.project import load_project
from murakumo.scaffold import init_project

runner = CliRunner()
COMPANIES = [{"company_number": f"0{i}", "company_name": f"Company {i}"} for i in range(1, 6)]


class House(BaseHTTPRequestHandler):
    """Companies House, as far as these tests need it: a key as the user name, no password."""

    def do_GET(self):  # noqa: N802
        url = urllib.parse.urlparse(self.path)
        query = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        if self.headers.get("Authorization") != "Basic " + base64.b64encode(b"k3y:").decode():
            self.send_response(401)
            self.end_headers()
            return
        if url.path == "/search":
            start, size = int(query.get("start_index", 0)), int(query.get("items_per_page", 2))
            body = {"items": COMPANIES[start : start + size]}
        elif url.path == "/advanced":  # pages with size, not items_per_page
            start, size = int(query.get("start_index", 0)), int(query.get("size", 2))
            body = {"items": COMPANIES[start : start + size]}
        elif url.path.startswith("/company/") and url.path.endswith("/officers"):
            number = url.path.split("/")[2]
            body = {"items": [{"name": f"Officer of {number}"}]}
        else:
            self.send_response(404)
            self.end_headers()
            return
        payload = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


@pytest.fixture
def house():
    server = HTTPServer(("127.0.0.1", 0), House)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def test_a_key_as_user_name_with_no_password_paging_per_endpoint_and_once_per_company(house, tmp_path, monkeypatch):
    monkeypatch.setenv("CH_KEY", "k3y")
    settings = {
        "source": "ch",
        "landing": "landing",
        "connection": {
            "kind": "rest",
            "base_url": house,
            "auth": {"type": "basic", "user_env": "CH_KEY"},
            "paging": {"type": "offset", "param": "start_index", "size_param": "items_per_page", "size": 2},
            "endpoints": [
                # listed first, but it reads companies: it runs after them
                {
                    "table": "officers",
                    "path": "/company/{company_number}/officers",
                    "records": "items",
                    "for_each": {"table": "companies", "column": "company_number"},
                },
                {"table": "companies", "path": "/search", "records": "items"},
                {
                    "table": "advanced",
                    "path": "/advanced",
                    "records": "items",
                    "paging": {"type": "offset", "param": "start_index", "size_param": "size", "size": 2},
                },
            ],
        },
    }
    done = extract.run(settings, here=tmp_path)
    assert done["companies"][0] == 5 and done["advanced"][0] == 5
    assert done["officers"][0] == 5
    officers = [
        json.loads(line)
        for f in sorted((tmp_path / "landing" / "ch" / "officers").glob("*.jsonl"))
        for line in f.read_text().splitlines()
    ]
    assert officers[0] == {"company_number": "01", "name": "Officer of 01"}
    # Next run: only companies not fetched before
    assert extract.run(settings, here=tmp_path)["officers"][0] == 0


def test_connect_merges_into_the_connection(tmp_path):
    project = init_project(tmp_path / "taxi")
    stack.set_connection(
        project, "ch", {"kind": "rest", "base_url": "https://api.example", "endpoints": [{"table": "a", "path": "/a"}]}
    )
    result = runner.invoke(
        app,
        ["source", "connect", "ch", "rest", "endpoints.1.table=b", "endpoints.1.path=/b", "-p", str(project.root)],
    )
    assert result.exit_code == 0, result.output
    connection = next(s for s in load_project(project.root).project.manifest.sources if s.name == "ch").connection
    assert connection.base_url == "https://api.example" and [e.table for e in connection.endpoints] == ["a", "b"]
    assert "for_each" in runner.invoke(app, ["source", "connect", "--help"]).output


def _landed(project, source, table, rows):
    folder = project.root / "landing" / source / table
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{table}_20260101T000000_0001.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")


def test_types_are_checked_against_everything_landed(tmp_path):
    project = init_project(tmp_path / "taxi")
    entity = project.model.entity("taxi_zone_lookup")
    entity.attribute("Zone").type = "date"  # guessed from a sample of dates
    rows = [{"LocationID": i, "Borough": "B", "Zone": "2026-01-01", "service_zone": "x"} for i in range(30)]
    rows.append({"LocationID": "N/A", "Borough": "B", "Zone": "Unknown", "service_zone": "x"})
    _landed(project, "nyc_tlc", "taxi_zone_lookup", rows)
    changes = source_tables.check_types(project, "taxi_zone_lookup", apply=True)
    assert {(c["column"], c["was"], c["now"]) for c in changes} == {
        ("Zone", "date", "string"),
        ("LocationID", "integer", "string"),
    }
    assert "Unknown" in next(c["because"] for c in changes if c["column"] == "Zone")
    assert entity.attribute("Zone").type == "string"


def test_yaml_code_lists_land_as_rows():
    text = "company_type:\n  ltd: Private limited company\n  plc: Public limited company\nother: {}\n"
    rows = extract.yaml_rows(text, {"records": "company_type", "key_column": "code", "value_column": "label"})
    assert rows == [
        {"code": "ltd", "label": "Private limited company"},
        {"code": "plc", "label": "Public limited company"},
    ]


def test_columns_can_be_picked_from_a_landed_csv(tmp_path):
    project = init_project(tmp_path / "taxi")
    stack.set_connection(
        project,
        "partner",
        {"kind": "files", "location": "incoming", "files": [{"table": "statuses", "pattern": "statuses*.csv"}]},
    )
    project = load_project(project.root).project
    folder = project.root / "landing" / "partner" / "statuses"
    folder.mkdir(parents=True)
    (folder / "statuses_20260101_statuses.csv").write_text(
        "code,label,is_active\nactive,Active,true\ndissolved,Dissolved,false\n"
    )
    found = source_tables.columns(project, "partner", "statuses")
    assert [c["name"] for c in found["columns"]][:3] == ["code", "label", "is_active"]


def test_a_secret_that_looks_wrong_is_stopped(tmp_path):
    assert secret_file.problems("abc123") == []
    assert any("tabs" in p for p in secret_file.problems("key1\tkey2\tkey3"))
    assert any("quotes" in p for p in secret_file.problems('"abc"'))
    assert any("command" in p for p in secret_file.problems("murakumo ingest --load"))
    project = init_project(tmp_path / "taxi")
    refused = runner.invoke(
        app, ["secret", "set", "CH_KEY", "--value", "uv run murakumo ingest", "-p", str(project.root)], input="n\n"
    )
    assert refused.exit_code == 1 and "CH_KEY" not in secret_file.read(project.root)
    kept = runner.invoke(app, ["secret", "set", "CH_KEY", "--value", "abc123", "-p", str(project.root)])
    assert "6 characters" in kept.output and "shell history" in kept.output


def test_queries_name_tables_without_their_schema(tmp_path):
    from murakumo.generate.verify import build
    from murakumo.query import run

    project = init_project(tmp_path / "taxi")
    zones = tmp_path / "zones.csv"
    zones.write_text("LocationID,Borough,Zone,service_zone\n1,EWR,Newark Airport,EWR\n")
    assert build(project, data={"taxi_zone_lookup": str(zones)}, load_only=True).error is None
    result = run(project, "select Borough from taxi_zone_lookup")
    assert result.rows == [["EWR"]]


def test_init_in_an_empty_folder_and_without_the_example(tmp_path, monkeypatch):
    folder = tmp_path / "crm"
    folder.mkdir()
    monkeypatch.chdir(folder)
    result = runner.invoke(app, ["init", "crm", "--empty", "--yes"])
    assert result.exit_code == 0, result.output
    assert (folder / "murakumo.yaml").exists() and not (folder / "crm").exists()
    assert yaml.safe_load((folder / "murakumo.yaml").read_text())["project"]["domains"] == []
    tables = runner.invoke(app, ["source", "tables", "nope", "a_table", "-p", str(folder)])
    assert "Got unexpected extra argument" not in tables.output


def test_murakumos_own_columns_can_be_renamed(tmp_path):
    from murakumo.generate import generate

    project = init_project(tmp_path / "taxi")
    text = (
        project.root / "murakumo.yaml"
    ).read_text() + "\nconventions:\n  audit_names: {_loaded_at: LoadedAt, _updated_at: UpdatedAt}\n"
    (project.root / "murakumo.yaml").write_text(text)
    project = load_project(project.root).project
    sql = next(v for k, v in generate(project).files.items() if k.endswith("fct_trip.sql"))
    assert '"LoadedAt"' in sql and '"UpdatedAt"' in sql and "_loaded_at" not in sql
    assert "test" in runner.invoke(app, ["--help"]).output


def test_a_reference_file_source_loads_on_build(tmp_path):
    from murakumo.generate.verify import build
    from murakumo.ingest import reference_files

    project = init_project(tmp_path / "taxi")
    data = project.root / "data"
    data.mkdir()
    (data / "statuses.csv").write_text("code,label\nactive,Active\n")
    result = runner.invoke(app, ["import", "file", "data/statuses.csv", "--source", "ref", "-p", str(project.root)])
    assert result.exit_code == 0, result.output
    assert "from: file:data/statuses.csv" in (project.root / "murakumo.yaml").read_text()
    project = load_project(project.root).project
    found = reference_files(project)
    assert found and Path(next(iter(found.values()))).name == "statuses.csv"
    assert build(project, data=found, load_only=True).error is None
    database = project.root / project.manifest.targets.warehouse.database
    connection = duckdb.connect(str(database), read_only=True)
    assert (
        connection.execute(
            f"select count(*) from information_schema.tables where table_name = '{next(iter(found))}'"
        ).fetchone()[0]
        == 1
    )
    connection.close()
