"""Signing a source in to a database from the canvas: shared settings in murakumo.yaml, your user
and secrets in .env under the source's own names, and nothing from the shell's variables."""

import sys
import types

import pytest

from murakumo import secret_file, signin
from murakumo.importers import database, snowflake
from murakumo.scaffold import init_project


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch, tmp_path):
    home = tmp_path / "home"  # key files the tests name, in a home folder of their own
    home.mkdir()
    (home / "k.p8").write_text("-----BEGIN PRIVATE KEY-----\n")
    (home / "sa.json").write_text("{}")
    monkeypatch.setenv("HOME", str(home))
    for name in list(__import__("os").environ):
        if name.startswith(("CRM_", "SNOWFLAKE_")):
            monkeypatch.delenv(name, raising=False)


def test_each_kind_keeps_shared_settings_in_the_url_and_yours_in_env(monkeypatch):
    cases = {
        "snowflake": (
            {
                "account": "https://MYORG-ACC.snowflakecomputing.com/",
                "database": "ANALYTICS",
                "warehouse": "WH",
                "auth": "key_pair",
                "user": "ama",
                "private_key_path": "~/k.p8",
            },
            "snowflake://MYORG-ACC/ANALYTICS?",
        ),
        "postgres": (
            {"host": "db.internal:6543/erp", "user": "reader", "password": "pw"},
            "postgresql://db.internal/erp?port=6543",
        ),
        "redshift": (
            {"host": "c1.abc.eu-west-2.redshift.amazonaws.com:5439/dev", "user": "awsuser", "password": "pw"},
            "redshift://c1.abc.eu-west-2.redshift.amazonaws.com/dev?",
        ),
        "bigquery": ({"project": "my-proj", "auth": "service_account", "key_file": "~/sa.json"}, "bigquery://my-proj?"),
        "databricks": (
            {
                "host": "https://adb-1.7.azuredatabricks.net/",
                "http_path": "/sql/1.0/warehouses/abc",
                "catalog": "main",
                "token": "dapi-secret",
            },
            "databricks://adb-1.7.azuredatabricks.net/main?",
        ),
    }
    for kind, (given, start) in cases.items():
        url, keep = signin.build("crm", kind, given)
        assert url.startswith(start), url
        for secret in ("pw", "dapi-secret", "ama", "reader", "awsuser"):
            assert f"={secret}" not in url and secret not in url.split("?")[1]
        assert all(name.startswith(f"CRM_{kind.upper()}_") for name in keep)
        for name, value in keep.items():
            monkeypatch.setenv(name, value)
        got = signin.values(url)
        for key, value in given.items():
            if key not in ("account", "host"):
                if key in signin.KEY_FILES:  # kept as the full path to it
                    assert got[key].endswith(value.removeprefix("~/")), (kind, key)
                else:
                    assert got[key] == value, (kind, key)


def test_a_snowflake_sign_in_never_reads_the_shells_variables(monkeypatch):
    monkeypatch.setenv("SNOWFLAKE_ROLE", "SOMEONE_ELSES")
    monkeypatch.setenv("SNOWFLAKE_PASSWORD", "not-this-one")
    monkeypatch.setenv("SNOWFLAKE_WAREHOUSE", "OTHER")
    url, keep = signin.build(
        "crm", "snowflake", {"account": "ACC", "database": "DB", "user": "ama", "password": "mine"}
    )
    for name, value in keep.items():
        monkeypatch.setenv(name, value)
    settings = snowflake.settings(url)
    assert settings == {
        "account": "ACC",
        "user": "ama",
        "database": "DB",
        "password": "mine",
        "client_request_mfa_token": True,
    }
    monkeypatch.delenv("CRM_SNOWFLAKE_PASSWORD")
    with pytest.raises(snowflake.SnowflakeUnavailable, match="CRM_SNOWFLAKE_PASSWORD"):
        snowflake.settings(url)


def test_missing_and_wrong_answers_are_named():
    with pytest.raises(signin.SignInError, match="database"):
        signin.build("crm", "snowflake", {"account": "ACC", "user": "u", "password": "p"})
    with pytest.raises(signin.SignInError, match="password"):
        signin.build("crm", "postgres", {"host": "h", "database": "d", "user": "u"})
    with pytest.raises(signin.SignInError, match="one of"):
        signin.build("crm", "oracle", {})


@pytest.fixture
def client(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from murakumo.server import create_app

    project = init_project(tmp_path / "shop")
    return TestClient(create_app(project.root), base_url="http://localhost"), project.root


def test_signing_in_keeps_secrets_in_env_and_a_wrong_one_is_typed_again(client, monkeypatch):
    client, root = client
    tries = []

    def check(url):
        tries.append(snowflake.settings(url)["password"])
        if tries[-1] != "right":
            raise database.SourceUnavailable("cannot connect to Snowflake account ACC: Incorrect username or password")
        return {"user": "AMA", "role": "ANALYST", "warehouse": "WH", "database": "DB", "schemas": ["SALES"]}

    monkeypatch.setattr(database, "check", check)
    values = {"account": "ACC", "database": "DB", "auth": "password", "user": "ama", "password": "wrong"}
    first = client.post("/api/sources/crm/signin", json={"kind": "snowflake", "values": values})
    assert first.status_code == 400 and "Incorrect username or password" in first.json()["message"]
    form = client.get("/api/sources/crm/signin?kind=snowflake").json()
    assert form["values"]["user"] == "ama" and form["secrets"]["password"]["set"] and form["values"]["password"] == ""

    second = client.post(
        "/api/sources/crm/signin", json={"kind": "snowflake", "values": {**values, "password": "right"}}
    )
    assert second.status_code == 200, second.text
    assert second.json()["signed_in"]["schemas"] == ["SALES"]
    manifest = (root / "murakumo.yaml").read_text()
    assert "introspect:snowflake://ACC/DB?" in manifest and "right" not in manifest and "ama" not in manifest
    assert secret_file.read(root)["CRM_SNOWFLAKE_PASSWORD"] == "right"
    source = next(s for s in client.get("/api/state").json()["sources"] if s["name"] == "crm")
    assert source["kind"] == "snowflake"

    # Signing in again with the password left blank keeps the one that is kept.
    third = client.post("/api/sources/crm/signin", json={"kind": "snowflake", "values": {**values, "password": ""}})
    assert third.status_code == 200 and tries[-1] == "right"
    again = client.get("/api/sources/crm/signin").json()
    assert again["signed_in"] and again["kind"] == "snowflake" and again["values"]["account"] == "ACC"


def _fake_databricks(monkeypatch, rows):
    class Cursor:
        def execute(self, sql):
            self.sql = sql

        def fetchall(self):
            for key, value in rows.items():
                if key in self.sql:
                    return value
            return []

    class Connection:
        def cursor(self):
            return Cursor()

        def close(self):
            pass

    package = types.ModuleType("databricks")
    package.sql = types.SimpleNamespace(connect=lambda **kw: Connection())
    monkeypatch.setitem(sys.modules, "databricks", package)


def test_databricks_tables_columns_keys_and_comments_come_from_unity_catalog(monkeypatch):
    _fake_databricks(
        monkeypatch,
        {
            "from `main`.information_schema.columns": [
                ("sales", "orders", "order_id", 1, "bigint", "NO", "The order"),
                ("sales", "orders", "placed_at", 2, "timestamp", "YES", None),
                ("sales", "orders", "customer_id", 3, "bigint", "YES", None),
                ("sales", "customers", "customer_id", 1, "bigint", "NO", None),
            ],
            "information_schema.tables": [("sales", "orders", "One row per order")],
            "information_schema.table_constraints": [
                ("sales", "orders_pk", "PRIMARY KEY", "sales", "orders", "order_id"),
                ("sales", "customers_pk", "PRIMARY KEY", "sales", "customers", "customer_id"),
                ("sales", "orders_customer", "FOREIGN KEY", "sales", "orders", "customer_id"),
            ],
            "referential_constraints": [("sales", "orders_customer", "sales", "customers_pk")],
            "current_user()": [("ama@example.com",)],
            "show schemas": [("sales",), ("information_schema",)],
        },
    )
    url, keep = signin.build(
        "crm",
        "databricks",
        {"host": "adb-1.azuredatabricks.net", "http_path": "/sql/1", "catalog": "main", "token": "t"},
    )
    monkeypatch.setenv(*next(iter(keep.items())))
    columns, primary, foreign, tables, described = database.catalogue(url)
    assert [(c.table, c.name, c.data_type) for c in columns][:2] == [
        ("orders", "order_id", "bigint"),
        ("orders", "placed_at", "TIMESTAMPTZ"),
    ]
    assert primary[("sales", "orders")] == ["order_id"]
    assert foreign == [("sales", "orders", ["customer_id"], "sales", "customers", ["customer_id"])]
    assert tables[("sales", "orders")] == "One row per order"
    assert described[("sales", "orders", "order_id")] == "The order"
    assert database.check(url) == {"user": "ama@example.com", "database": "main", "schemas": ["sales"]}


def test_bigquery_datasets_are_read_from_information_schema(monkeypatch):
    class Job:
        def __init__(self, rows):
            self.rows = rows

        def result(self):
            return self.rows

    class Client:
        _credentials = types.SimpleNamespace(service_account_email="reader@my-proj.iam.gserviceaccount.com")

        def __init__(self, project=None, location=None):
            self.project = project

        @classmethod
        def from_service_account_json(cls, path, project=None, location=None):
            assert path.endswith("sa.json")
            return cls(project)

        def list_datasets(self):
            return [types.SimpleNamespace(dataset_id="sales")]

        def get_dataset(self, name):
            return name

        def query(self, sql):
            if ".COLUMNS" in sql:
                return Job(
                    [
                        ("sales", "orders", "order_id", 1, "INT64", "NO"),
                        ("sales", "orders", "at", 2, "TIMESTAMP", "YES"),
                    ]
                )
            if "TABLE_OPTIONS" in sql:
                return Job([("sales", "orders", '"Orders placed"')])
            return Job([])

    google = types.ModuleType("google")
    cloud = types.ModuleType("google.cloud")
    cloud.bigquery = types.SimpleNamespace(Client=Client)
    google.cloud = cloud
    monkeypatch.setitem(sys.modules, "google", google)
    monkeypatch.setitem(sys.modules, "google.cloud", cloud)
    url, keep = signin.build(
        "crm", "bigquery", {"project": "my-proj", "auth": "service_account", "key_file": "~/sa.json"}
    )
    monkeypatch.setenv(*next(iter(keep.items())))
    columns, _, _, tables, _ = database.catalogue(url)
    assert [(c.name, c.data_type) for c in columns] == [("order_id", "INT64"), ("at", "TIMESTAMPTZ")]
    assert tables == {("sales", "orders"): "Orders placed"}
    assert database.check(url)["user"] == "reader@my-proj.iam.gserviceaccount.com"


# AWS: a sign-in on the source's connection (S3 folders, Amazon MSK) ---------------------------------


class FakeSession:
    """boto3.Session, signed in as whatever it was given; records what it was given."""

    made: list[dict] = []

    def __init__(self, **options):
        self.options = options
        FakeSession.made.append(options)

    def client(self, name):
        session = self

        class Client:
            def get_caller_identity(self):
                who = session.options.get("profile_name") or session.options.get("aws_access_key_id") or "role"
                return {"Arn": f"arn:aws:sts::123456789012:assumed-role/{who}"}

            def assume_role(self, RoleArn, RoleSessionName):
                return {"Credentials": {"AccessKeyId": "ASIAROLE", "SecretAccessKey": "s", "SessionToken": "t"}}

            def list_objects_v2(self, Bucket, Prefix, MaxKeys=1000, **kw):
                return {
                    "Contents": [
                        {
                            "Key": f"{Prefix}/events_1.bin",
                            "Size": 3,
                            "LastModified": __import__("datetime").datetime(2026, 1, 1),
                        }
                    ]
                }

            def get_paginator(self, _):
                return types.SimpleNamespace(paginate=lambda **kw: [self.list_objects_v2(**kw)])

        return Client()

    def get_credentials(self):
        return types.SimpleNamespace(access_key=self.options.get("aws_access_key_id"), secret_key="s", token=None)


@pytest.fixture
def fake_aws(monkeypatch):
    import boto3

    FakeSession.made = []
    monkeypatch.setattr(boto3, "Session", FakeSession)
    return FakeSession


def test_aws_sign_in_keeps_keys_in_env_and_names_only_in_the_connection(monkeypatch):
    section, keep = signin.aws_build(
        "events", {"auth": "keys", "access_key_id": "AKIA1", "secret_access_key": "sk", "region": "eu-west-2"}
    )
    assert section == {
        "auth": "keys",
        "access_key_id_env": "EVENTS_AWS_ACCESS_KEY_ID",
        "secret_access_key_env": "EVENTS_AWS_SECRET_ACCESS_KEY",
        "region": "eu-west-2",
    }
    assert keep == {"EVENTS_AWS_ACCESS_KEY_ID": "AKIA1", "EVENTS_AWS_SECRET_ACCESS_KEY": "sk"}
    section, keep = signin.aws_build("events", {"auth": "profile", "profile": "veripark-dev"})
    assert section == {"auth": "profile", "profile_env": "EVENTS_AWS_PROFILE"} and keep == {
        "EVENTS_AWS_PROFILE": "veripark-dev"
    }
    assert signin.aws_build("events", {"auth": "default"}) == ({"auth": "default"}, {})
    with pytest.raises(signin.SignInError, match="ARN"):
        signin.aws_build("events", {"auth": "default", "role_arn": "reader"})


def test_extract_signs_in_as_the_source_says(fake_aws, monkeypatch):
    from murakumo import extract

    monkeypatch.setenv("EVENTS_AWS_PROFILE", "veripark-dev")
    extract.aws_session({"aws": {"auth": "profile", "profile_env": "EVENTS_AWS_PROFILE", "region": "eu-west-2"}})
    assert fake_aws.made[-1] == {"region_name": "eu-west-2", "profile_name": "veripark-dev"}
    monkeypatch.setenv("K", "AKIA1")
    monkeypatch.setenv("S", "sk")
    extract.aws_session(
        {
            "aws": {
                "auth": "keys",
                "access_key_id_env": "K",
                "secret_access_key_env": "S",
                "role_arn": "arn:aws:iam::123456789012:role/reader",
            }
        }
    )
    assert fake_aws.made[-2]["aws_access_key_id"] == "AKIA1"
    assert fake_aws.made[-1]["aws_access_key_id"] == "ASIAROLE"  # then as the role
    monkeypatch.delenv("S")
    with pytest.raises(extract.ExtractError, match="S is not set"):
        extract.aws_session({"aws": {"auth": "keys", "access_key_id_env": "K", "secret_access_key_env": "S"}})


def test_msk_tokens_are_signed_with_the_sources_own_credentials(fake_aws, monkeypatch):
    from murakumo import extract

    signed = {}
    signer = types.ModuleType("aws_msk_iam_sasl_signer")
    signer.MSKAuthTokenProvider = types.SimpleNamespace(
        generate_auth_token=lambda region: ("machine", 0),
        generate_auth_token_from_credentials_provider=lambda region, provider: (
            signed.update(region=region, key=provider.load().access_key) or "own",
            0,
        ),
    )
    monkeypatch.setitem(sys.modules, "aws_msk_iam_sasl_signer", signer)
    monkeypatch.setenv("K", "AKIA1")
    monkeypatch.setenv("S", "sk")
    own = extract._MskToken(
        {"aws": {"auth": "keys", "access_key_id_env": "K", "secret_access_key_env": "S", "region": "eu-west-2"}}
    )
    assert own.token() == "own" and signed == {"region": "eu-west-2", "key": "AKIA1"}
    assert extract._MskToken({"region": "eu-west-2"}).token() == "machine"


def test_canvas_aws_sign_in_checks_the_bucket_and_survives_saving_the_form(client, fake_aws):
    client, root = client
    files = {"kind": "files", "location": "s3://drops/partner", "files": [{"table": "trips", "pattern": "*.csv"}]}
    assert client.put("/api/sources/drops/connection", json={"connection": files}).status_code == 200
    answer = client.post(
        "/api/sources/drops/aws",
        json={"kind": "aws", "values": {"auth": "keys", "access_key_id": "AKIA1", "secret_access_key": "sk-test-9f2"}},
    )
    assert answer.status_code == 200, answer.text
    assert answer.json()["signed_in"]["user"].endswith("/AKIA1")
    assert answer.json()["signed_in"]["schemas"] == ["s3://drops/partner".split("/", 3)[3] + "/events_1.bin"]
    manifest = (root / "murakumo.yaml").read_text()
    assert "DROPS_AWS_SECRET_ACCESS_KEY" in manifest and "sk-test-9f2" not in manifest and "AKIA1" not in manifest
    assert secret_file.read(root)["DROPS_AWS_SECRET_ACCESS_KEY"] == "sk-test-9f2"
    form = client.get("/api/sources/drops/aws").json()
    assert form["values"]["access_key_id"] == "AKIA1" and form["secrets"]["secret_access_key"]["set"]
    # Saving the connection form again (it does not send the AWS sign-in) keeps it.
    files["files"][0]["pattern"] = "trips_*.csv"
    assert client.put("/api/sources/drops/connection", json={"connection": files}).status_code == 200
    assert "DROPS_AWS_SECRET_ACCESS_KEY" in (root / "murakumo.yaml").read_text()


def test_a_key_path_is_found_however_it_is_typed(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    home = tmp_path / "home"
    (home / ".snowflake").mkdir(parents=True, exist_ok=True)
    key = home / "rsa_key.p8"
    key.write_text("-----BEGIN PRIVATE KEY-----\n...\n")
    (home / "rsa_key.pub").write_text("public")
    project = tmp_path / "project"
    project.mkdir()
    for typed in ("~/rsa_key.p8", f'"{key}"', f"'{key}'", "rsa_key.p8", "$HOME/rsa_key.p8", f"  {key}  "):
        assert signin.key_file(typed, project) == str(key.resolve()), typed
    (project / "local.p8").write_text("k")
    assert signin.key_file("local.p8", project) == str((project / "local.p8").resolve())
    with pytest.raises(signin.SignInError, match="public key"):
        signin.key_file("~/rsa_key.pub", project)
    with pytest.raises(signin.SignInError, match="the key itself"):
        signin.key_file("-----BEGIN PRIVATE KEY-----", project)
    with pytest.raises(signin.SignInError, match=r"no file at .*Key files on this computer: .*~/rsa_key\.p8"):
        signin.key_file("~/missing.p8", project)
    # The sign-in keeps the full path, so it works from anywhere later.
    _, keep = signin.build(
        "crm",
        "snowflake",
        {"account": "ACC", "database": "DB", "auth": "key_pair", "user": "u", "private_key_path": "~/rsa_key.p8"},
        project,
    )
    assert keep["CRM_SNOWFLAKE_PRIVATE_KEY_PATH"] == str(key.resolve())
