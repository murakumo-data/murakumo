"""The extract code: REST paging, auth and increments, folders, protobuf framing, and the landing area."""

import base64
import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from murakumo import extract

ROWS = [{"id": i, "city": "Oslo" if i % 2 else "Lima", "updated_at": f"2026-11-01T{i:02d}:00:00"} for i in range(25)]


class Api(BaseHTTPRequestHandler):
    """A small API: bearer, API key or basic auth; page, offset, cursor or link paging; since=."""

    calls: list[str] = []
    fail_first = 0

    def do_GET(self):  # noqa: N802
        url = urllib.parse.urlparse(self.path)
        query = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        Api.calls.append(self.path)
        if Api.fail_first:
            Api.fail_first -= 1
            self.send_response(429)
            self.send_header("Retry-After", "0")
            self.end_headers()
            return
        ok = {
            "/bearer": self.headers.get("Authorization") == "Bearer t0ken",
            "/key": query.get("api_key") == "k3y",
            "/basic": self.headers.get("Authorization") == "Basic " + base64.b64encode(b"ann:pw").decode(),
        }.get(url.path.rsplit("/", 1)[0] if url.path.count("/") > 1 else url.path, True)
        if not ok:
            self.send_response(401)
            self.end_headers()
            self.wfile.write(b'{"error": "who?"}')
            return
        rows = [r for r in ROWS if r["updated_at"] > query.get("since", "")]
        size = int(query.get("size", 10))
        kind = url.path.rsplit("/", 1)[-1]
        headers = {}
        if kind == "page":
            start = (int(query.get("page", 1)) - 1) * size
        elif kind == "offset":
            start = int(query.get("offset", 0))
        else:  # cursor and link: the cursor is the next row's index
            start = int(query.get("cursor", 0))
        chunk = rows[start : start + size]
        body: dict = {"data": {"items": chunk}}
        following = start + size if start + size < len(rows) else None
        if kind == "cursor":
            body["meta"] = {"next": following}
        if kind == "link" and following is not None:
            host = f"http://127.0.0.1:{self.server.server_address[1]}"
            headers["Link"] = f'<{host}/link?cursor={following}&size={size}>; rel="next"'
        payload = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def api():
    server = HTTPServer(("127.0.0.1", 0), Api)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def rest(base, path, paging, auth=None, since=None):
    return {
        "source": "weather",
        "landing": "landing",
        "connection": {
            "kind": "rest",
            "base_url": base,
            "auth": auth or {"type": "none"},
            "paging": paging,
            "endpoints": [
                {
                    "table": "readings",
                    "path": path,
                    "records": "data.items",
                    **({"since_param": since} if since else {}),
                }
            ],
        },
        "watermarks": {"readings": "updated_at"},
    }


def landed(tmp_path):
    return [
        json.loads(line)
        for f in sorted((tmp_path / "landing" / "weather" / "readings").glob("*.jsonl"))
        for line in f.read_text().splitlines()
    ]


@pytest.mark.parametrize(
    "path,paging",
    [
        ("/page", {"type": "page", "size_param": "size", "size": 10}),
        ("/offset", {"type": "offset", "size_param": "size", "size": 10}),
        ("/cursor", {"type": "cursor", "cursor_path": "meta.next", "size_param": "size", "size": 10}),
        ("/link", {"type": "link", "size_param": "size", "size": 10}),
    ],
)
def test_every_paging_kind_fetches_every_record(api, tmp_path, path, paging):
    done = extract.run(rest(api, path, paging), here=tmp_path)
    assert done["readings"][0] == 25
    assert [r["id"] for r in landed(tmp_path)] == list(range(25))


def test_auth_kinds_and_secrets_from_the_environment(api, tmp_path, monkeypatch):
    paging = {"type": "none"}
    with pytest.raises(extract.ExtractError, match="API_TOKEN is not set"):
        extract.run(rest(api, "/bearer/x", paging, {"type": "bearer", "env": "API_TOKEN"}), here=tmp_path)
    monkeypatch.setenv("API_TOKEN", "t0ken")
    assert (
        extract.run(rest(api, "/bearer/x", paging, {"type": "bearer", "env": "API_TOKEN"}), here=tmp_path)["readings"][
            0
        ]
        == 10
    )
    monkeypatch.setenv("API_KEY", "k3y")
    key = {"type": "api_key", "env": "API_KEY", "name": "api_key", "location": "query"}
    assert extract.run(rest(api, "/key/x", paging, key), here=tmp_path)["readings"][0] == 10
    monkeypatch.setenv("API_USER", "ann")
    monkeypatch.setenv("API_PASSWORD", "wrong")
    basic = {"type": "basic", "user_env": "API_USER", "password_env": "API_PASSWORD"}
    with pytest.raises(extract.ExtractError, match="401"):
        extract.run(rest(api, "/basic/x", paging, basic), here=tmp_path)


def test_increments_ask_only_for_what_is_newer(api, tmp_path):
    settings = rest(api, "/page", {"type": "page", "size_param": "size", "size": 10}, since="since")
    assert extract.run(settings, here=tmp_path)["readings"][0] == 25
    state = json.loads((tmp_path / "landing" / "weather" / "_state.json").read_text())
    assert state["readings"]["watermark"] == max(r["updated_at"] for r in ROWS)
    again = extract.run(settings, here=tmp_path)
    assert again["readings"] == (0, [])  # nothing newer: no file written


def test_rate_limits_are_waited_out(api, tmp_path, monkeypatch):
    monkeypatch.setattr(extract.time, "sleep", lambda s: None)
    Api.fail_first = 2
    assert extract.run(rest(api, "/page", {"type": "none"}), here=tmp_path)["readings"][0] == 10


def test_preview_is_the_first_page(api):
    settings = rest(api, "/page", {"type": "page", "size_param": "size", "size": 5})
    result = extract.preview(settings["connection"], settings["connection"]["endpoints"][0])
    assert result["status"] == 200 and result["records"] == 5 and result["sample"][0]["id"] == 0


def test_folders_copy_each_new_file_once(tmp_path):
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    (incoming / "trips_1.csv").write_text("a\n1\n")
    (incoming / "other.csv").write_text("a\n9\n")
    settings = {
        "source": "partner",
        "root": "..",
        "landing": "landing",
        "connection": {
            "kind": "files",
            "location": "incoming",
            "files": [{"table": "trips", "pattern": "trips_*.csv"}],
        },
    }
    here = tmp_path / "settings"  # relative paths start from root, from the settings file's folder
    first = extract.run(settings, here=here)
    assert first["trips"][0] == 1
    assert extract.run(settings, here=here)["trips"][0] == 0
    (incoming / "trips_2.csv").write_text("a\n2\n")
    assert extract.run(settings, here=here)["trips"][0] == 1
    names = sorted(p.name for p in (tmp_path / "landing" / "partner" / "trips").iterdir())
    assert len(names) == 2 and all(n.startswith("trips_") and n.endswith(".csv") for n in names)


def test_length_delimited_messages_are_split():
    def frame(payload: bytes) -> bytes:
        size, out = len(payload), b""
        while True:
            byte = size & 0x7F
            size >>= 7
            out += bytes([byte | (0x80 if size else 0)])
            if not size:
                return out + payload

    big = b"x" * 300  # a two-byte length
    data = frame(b"one") + frame(big) + frame(b"")
    assert list(extract._delimited(data)) == [b"one", big, b""]


def test_runs_standalone_from_its_settings_file(api, tmp_path):
    import subprocess
    import sys

    folder = tmp_path / "generated" / "ingestion" / "python"
    (folder / "sources").mkdir(parents=True)
    script = folder / "extract.py"
    script.write_text(Path(extract.__file__).read_text())
    settings = {**rest(api, "/page", {"type": "page", "size_param": "size", "size": 10}), "root": "../../../.."}
    (folder / "sources" / "weather.json").write_text(json.dumps(settings))
    done = subprocess.run(
        [sys.executable, str(script), str(folder / "sources" / "weather.json")], capture_output=True, text=True, cwd="/"
    )
    assert done.returncode == 0, done.stderr
    assert "weather.readings: 25 new row(s)" in done.stdout
    assert len(landed(tmp_path)) == 25


class Zones(BaseHTTPRequestHandler):
    rows = [{"LocationID": i, "Borough": "Queens", "Zone": f"Zone {i}", "service_zone": "Boro Zone"} for i in (1, 2, 3)]

    def do_GET(self):  # noqa: N802
        payload = json.dumps({"data": Zones.rows}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


def test_ingest_then_load_then_build(tmp_path):
    pytest.importorskip("dbt.adapters.duckdb")
    import duckdb
    from typer.testing import CliRunner

    from murakumo import stack
    from murakumo.cli import app
    from murakumo.scaffold import init_project

    server = HTTPServer(("127.0.0.1", 0), Zones)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        project = init_project(tmp_path / "taxi")
        connection = {
            "kind": "rest",
            "base_url": f"http://127.0.0.1:{server.server_address[1]}",
            "endpoints": [{"table": "taxi_zone_lookup", "path": "/zones", "records": "data"}],
        }
        stack.set_connection(project, "nyc_tlc", connection)
        runner = CliRunner()
        fetched = runner.invoke(app, ["ingest", "-p", str(project.root)])
        assert fetched.exit_code == 0, fetched.output
        assert "nyc_tlc.taxi_zone_lookup: 3 new" in fetched.output
        loaded = runner.invoke(app, ["load", "-p", str(project.root)])
        assert loaded.exit_code == 0, loaded.output
        assert "loaded taxi_zone_lookup: 3 rows" in loaded.output

        Zones.rows = Zones.rows + [{"LocationID": 4, "Borough": "Bronx", "Zone": "Zone 4", "service_zone": "Boro Zone"}]
        built = runner.invoke(app, ["build", "--ingest", "-p", str(project.root)])
        assert built.exit_code == 0, built.output
        assert "fetched nyc_tlc.taxi_zone_lookup: 4 new" in built.output
        con = duckdb.connect(str(project.root / "taxi.duckdb"), read_only=True)
        try:  # the zones table loads in full: the latest fetch replaces it
            assert con.execute("select count(*) from raw_nyc_tlc.taxi_zone_lookup").fetchone() == (4,)
        finally:
            con.close()
    finally:
        server.shutdown()


ENVELOPE = """syntax = "proto3";
package com.example.payment;
import "google/protobuf/timestamp.proto";

message PaymentEvent {
  optional string idempotency_key = 1;
  oneof body {
    SettledV1 settled_v1 = 2;
    FailedV1 failed_v1 = 3;
  }
  message SettledV1 {
    string payment_id = 1;
    google.protobuf.Timestamp settled_at = 2;
    int64 amount = 3;
  }
  message FailedV1 {
    string payment_id = 1;
    string reason = 2;
  }
}
"""


def _landed(root: Path, source: str, table: str) -> list[dict]:
    folder = root / "landing" / source / table
    return [json.loads(line) for f in sorted(folder.glob("*.jsonl")) for line in f.read_text().splitlines()]


def _payments(tmp_path: Path):
    pytest.importorskip("google.protobuf")
    pytest.importorskip("grpc_tools")
    proto = tmp_path / "protos" / "payment_event.proto"
    proto.parent.mkdir()
    proto.write_text(ENVELOPE)
    module = extract._messages_module(str(proto))
    settled = module.PaymentEvent(idempotency_key="k1")
    settled.settled_v1.payment_id = "p1"
    settled.settled_v1.settled_at.FromJsonString("2026-11-01T09:30:00Z")
    settled.settled_v1.amount = 1250
    failed = module.PaymentEvent(idempotency_key="k2")
    failed.failed_v1.payment_id = "p2"
    failed.failed_v1.reason = "insufficient funds"
    return settled.SerializeToString(), failed.SerializeToString()


def _delimit(*messages: bytes) -> bytes:
    out = b""
    for m in messages:
        size = len(m)
        while True:
            byte = size & 0x7F
            size >>= 7
            out += bytes([byte | (0x80 if size else 0)])
            if not size:
                break
        out += m
    return out


def test_an_envelope_lands_each_choice_in_its_own_table(tmp_path):
    settled, failed = _payments(tmp_path)
    (tmp_path / "events").mkdir()
    (tmp_path / "events" / "payments_1.bin").write_bytes(_delimit(settled, failed, settled))
    settings = {
        "source": "bank",
        "landing": "landing",
        "connection": {
            "kind": "protobuf",
            "location": "events",
            "messages": [
                {
                    "table": table,
                    "pattern": "payments_*.bin",
                    "proto": "protos/payment_event.proto",
                    "message": "PaymentEvent",
                    "variant": table,
                }
                for table in ("settled_v1", "failed_v1")
            ],
        },
    }
    done = extract.run(settings, here=tmp_path)
    assert done["settled_v1"][0] == 2 and done["failed_v1"][0] == 1
    rows = _landed(tmp_path, "bank", "settled_v1")
    assert rows[0] == {
        "idempotency_key": "k1",
        "payment_id": "p1",
        "settled_at": "2026-11-01T09:30:00Z",
        "amount": "1250",
    }
    assert _landed(tmp_path, "bank", "failed_v1") == [
        {"idempotency_key": "k2", "payment_id": "p2", "reason": "insufficient funds"}
    ]


def test_schema_registry_headers_are_taken_off():
    body = b"\x0a\x02p1"  # field 1, a 2-byte string
    assert extract.unframe(body) == body
    assert extract.unframe(b"\x00\x00\x00\x00\x07\x00" + body) == body  # Confluent, first message type
    assert extract.unframe(b"\x00\x00\x00\x00\x07\x04\x02\x04" + body) == body  # Confluent, indexes [1, 2]
    import zlib

    assert extract.unframe(b"\x03\x00" + bytes(16) + body) == body  # AWS Glue, uncompressed
    assert extract.unframe(b"\x03\x05" + bytes(16) + zlib.compress(body)) == body  # AWS Glue, zlib


def test_kafka_topics_of_protobuf_are_decoded(tmp_path, monkeypatch):
    settled, failed = _payments(tmp_path)

    class Message:
        def __init__(self, value: bytes, offset: int):
            self.value, self.offset = value, offset

    class Consumer:
        committed = False

        def subscribe(self, topics):
            assert topics == ["payments"]

        def __iter__(self):
            framed = b"\x03\x00" + bytes(16) + settled  # through AWS Glue Schema Registry
            return iter([Message(framed, 0), Message(failed, 1), Message(b"\x00\x00\x00\x00\x01\x00" + settled, 2)])

        def commit(self):
            Consumer.committed = True

        def close(self):
            pass

    monkeypatch.setattr(extract, "kafka_consumer", lambda *a, **k: Consumer())
    settings = {
        "source": "bank",
        "landing": "landing",
        "connection": {
            "kind": "kafka",
            "bootstrap_servers": "b-1.msk:9098",
            "topics": [
                {
                    "table": "settled_v1",
                    "topic": "payments",
                    "proto": "protos/payment_event.proto",
                    "message": "PaymentEvent",
                    "variant": "settled_v1",
                }
            ],
        },
    }
    assert extract.run(settings, here=tmp_path)["settled_v1"][0] == 2
    assert [r["payment_id"] for r in _landed(tmp_path, "bank", "settled_v1")] == ["p1", "p1"]
    assert Consumer.committed


def test_msk_iam_signs_in_with_an_aws_token(monkeypatch):
    import sys
    import types

    signer = types.ModuleType("aws_msk_iam_sasl_signer")
    signer.MSKAuthTokenProvider = types.SimpleNamespace(generate_auth_token=lambda region: (f"token-{region}", 0))
    monkeypatch.setitem(sys.modules, "aws_msk_iam_sasl_signer", signer)
    seen = {}
    kafka = types.ModuleType("kafka")
    kafka.KafkaConsumer = lambda **settings: seen.update(settings)
    monkeypatch.setitem(sys.modules, "kafka", kafka)
    extract.kafka_consumer(
        {
            "bootstrap_servers": "b-1.msk:9098",
            "security_protocol": "SASL_SSL",
            "sasl_mechanism": "AWS_MSK_IAM",
            "region": "eu-west-2",
        },
        "murakumo-bank",
    )
    assert seen["sasl_mechanism"] == "OAUTHBEARER"
    assert seen["sasl_oauth_token_provider"].token() == "token-eu-west-2"


def test_protobuf_files_are_read_from_s3(tmp_path, monkeypatch):
    import datetime
    import io
    import types

    settled, failed = _payments(tmp_path)
    objects = {"events/payments_1.bin": _delimit(settled, failed)}
    seen = {}

    class Client:
        def get_paginator(self, _):
            def paginate(Bucket, Prefix):
                seen["bucket"] = Bucket
                return [
                    {
                        "Contents": [
                            {"Key": k, "Size": len(v), "LastModified": datetime.datetime(2026, 1, 1)}
                            for k, v in objects.items()
                        ]
                    }
                ]

            return types.SimpleNamespace(paginate=paginate)

        def get_object(self, Bucket, Key):
            return {"Body": io.BytesIO(objects[Key])}

    monkeypatch.setattr(
        extract,
        "aws_session",
        lambda c: seen.update(aws=c.get("aws")) or types.SimpleNamespace(client=lambda _: Client()),
    )
    settings = {
        "source": "bank",
        "landing": "landing",
        "connection": {
            "kind": "protobuf",
            "location": "s3://bank-events/events",
            "aws": {"auth": "profile", "profile_env": "BANK_AWS_PROFILE"},
            "messages": [
                {
                    "table": "failed_v1",
                    "pattern": "payments_*.bin",
                    "proto": "protos/payment_event.proto",
                    "message": "PaymentEvent",
                    "variant": "failed_v1",
                }
            ],
        },
    }
    assert extract.run(settings, here=tmp_path)["failed_v1"][0] == 1
    assert seen == {"bucket": "bank-events", "aws": {"auth": "profile", "profile_env": "BANK_AWS_PROFILE"}}
    assert _landed(tmp_path, "bank", "failed_v1")[0]["reason"] == "insufficient funds"
