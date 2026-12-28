"""Fetch new data from a source into the landing area, as files the load picks up.

This file stands on its own: it needs nothing from Murakumo, so it runs wherever the platform
runs (a laptop, an Airflow worker, AWS Lambda, a Glue Python shell job). Murakumo copies it into
``generated/ingestion/python/extract.py`` with one settings file per source beside it
(``sources/<source>.json``, written from murakumo.yaml), and runs it for ``murakumo ingest``.

    python extract.py sources/weather_api.json                 # every table of the source
    python extract.py sources/weather_api.json --table hourly  # one table
    python extract.py sources/weather_api.json --landing s3://my-bucket/landing

Each run writes new files under ``<landing>/<source>/<table>/``, named
``<table>_<when it ran>_...``, and remembers where it got to in
``<landing>/<source>/_state.json``: the latest watermark per table (for ``since_param`` and
``incremental_column``) and the files already copied (SFTP, folders). A run that finds nothing new
writes nothing. Secrets come from environment variables named in the settings, never the file.

It runs on Python 3.9 and later (AWS Glue's Python shell jobs are 3.9). Only the standard library
is needed for REST APIs and local folders. SFTP needs ``paramiko``,
databases ``sqlalchemy`` (and the database's driver), S3 ``boto3``, protobuf ``protobuf`` and
``grpcio-tools``.
"""

# ruff: noqa: UP017, B905 - runs on Python 3.9 too (no datetime.UTC, no zip(strict=))
from __future__ import annotations

import argparse
import base64
import fnmatch
import json
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import quote

TIMEOUT_SECONDS = 60
RETRIES = 4
ROWS_PER_FILE = 50_000
USER_AGENT = "murakumo-extract/1"


class ExtractError(Exception):
    pass


def _missing(what: str, *packages: str, extra: str | None = None) -> ExtractError:
    """The error for a package that is not installed, with the command that adds it. In the copy
    that runs on its own that is pip; inside Murakumo it is the one that fits how Murakumo was
    installed (pip cannot add to a ``uv tool`` environment)."""
    command = f"pip install {' '.join(packages)}"
    if __name__ == "murakumo.extract":
        from murakumo import install

        command = install.hint(extra) if extra else install.install_command([], list(packages))
    return ExtractError(f"{what}: {command}")


def secret(name: str | None, what: str) -> str:
    if not name:
        raise ExtractError(f"{what}: name the environment variable that holds it")
    value = os.environ.get(name)
    if not value:
        raise ExtractError(f"{what}: {name} is not set. Add it in the canvas, or put {name}=... in the project's .env")
    return value


def read_env_file(folder: Path) -> None:
    """The project's .env (NAME=value lines): its variables, for those not already set here."""
    try:
        text = (folder / ".env").read_text(encoding="utf-8")
    except OSError:
        return
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        name, value = (part.strip() for part in line.split("=", 1))
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            quote, value = value[0], value[1:-1]
            if quote == '"':
                value = value.replace('\\"', '"').replace("\\n", "\n").replace("\\\\", "\\")
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        if name and name not in os.environ:
            os.environ[name] = value


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def _json_default(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, bytes):
        return base64.b64encode(value).decode()
    return str(value)


# The landing area: a local folder, or S3 --------------------------------------------------------


class Landing:
    def __init__(self, location: str, source: str):
        self.location = location.rstrip("/")
        self.source = source
        self.stamp = _stamp()  # one per run: a run's files share it, so the latest run's are known
        self.s3 = self.location.startswith("s3://")
        if self.s3:
            try:
                import boto3  # type: ignore[import-not-found]
            except ImportError:
                raise _missing("landing in S3 needs boto3", "boto3", extra="aws") from None
            self.client = boto3.client("s3", region_name=os.environ.get("AWS_REGION"))
            self.bucket, _, self.prefix = self.location.removeprefix("s3://").partition("/")

    def path(self, *parts: str) -> str:
        return "/".join([self.location, self.source, *parts])

    def _key(self, *parts: str) -> str:
        return "/".join(p for p in [self.prefix, self.source, *parts] if p)

    def write(self, table: str, name: str, data: bytes) -> str:
        if self.s3:
            self.client.put_object(Bucket=self.bucket, Key=self._key(table, name), Body=data)
        else:
            folder = Path(self.path(table))
            folder.mkdir(parents=True, exist_ok=True)
            tmp = folder / f".{name}.part"
            tmp.write_bytes(data)
            tmp.replace(folder / name)  # the load never sees half a file
        return self.path(table, name)

    def copy_in(self, table: str, name: str, local: Path) -> str:
        if self.s3:
            self.client.upload_file(str(local), self.bucket, self._key(table, name))
        else:
            folder = Path(self.path(table))
            folder.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(local, folder / f".{name}.part")
            (folder / f".{name}.part").replace(folder / name)
        return self.path(table, name)

    def clear(self, table: str) -> None:
        """Forget what a table landed before: a sample replaces the last one, and so does the first
        whole fetch after a sample."""
        if self.s3:
            paginator = self.client.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=self.bucket, Prefix=self._key(table) + "/"):
                for item in page.get("Contents", []):
                    self.client.delete_object(Bucket=self.bucket, Key=item["Key"])
            return
        folder = Path(self.path(table))
        if folder.is_dir():
            for path in folder.iterdir():
                if path.is_file() and not path.name.startswith("."):
                    path.unlink()

    def values(self, table: str, column: str) -> list[Any]:
        """The distinct values of one column in everything a table has landed (JSON lines), in the
        order first seen: what an endpoint called once per row reads."""
        seen: dict[str, Any] = {}

        def take(text: str) -> None:
            for line in text.splitlines():
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                value = record.get(column) if isinstance(record, dict) else None
                if value not in (None, ""):
                    seen.setdefault(json.dumps(value, default=str), value)

        if self.s3:
            paginator = self.client.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=self.bucket, Prefix=self._key(table) + "/"):
                for item in page.get("Contents", []):
                    if item["Key"].endswith((".jsonl", ".json")):
                        body = self.client.get_object(Bucket=self.bucket, Key=item["Key"])["Body"].read()
                        take(body.decode("utf-8", "replace"))
        else:
            for path in sorted(Path(self.path(table)).glob("*.jsonl")):
                take(path.read_text(encoding="utf-8", errors="replace"))
        return list(seen.values())

    def read_state(self) -> dict[str, Any]:
        try:
            if self.s3:
                body = self.client.get_object(Bucket=self.bucket, Key=self._key("_state.json"))["Body"].read()
                return json.loads(body)
            return json.loads(Path(self.path("_state.json")).read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - no state yet: start from the beginning
            return {}

    def write_state(self, state: dict[str, Any]) -> None:
        data = json.dumps(state, indent=2, sort_keys=True, default=_json_default).encode()
        if self.s3:
            self.client.put_object(Bucket=self.bucket, Key=self._key("_state.json"), Body=data)
        else:
            Path(self.path()).mkdir(parents=True, exist_ok=True)
            Path(self.path("_state.json")).write_bytes(data)


_PLAIN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


LABEL = "@OData.Community.Display.V1.FormattedValue"  # Dynamics' label of a value, when asked for


def column_name(key: str, keep_leading: bool = False) -> str:
    """A field's name as its raw table's column is named (Murakumo's safe_name): @odata.etag is
    odata_etag, Trip Distance (mi) is Trip_Distance_mi. The label Dynamics sends beside a value
    (statuscode@OData.Community.Display.V1.FormattedValue) is that column's name and _label.
    ``keep_leading``: a database's or Snowflake's _message_id stays _message_id."""
    if key.endswith(LABEL) and len(key) > len(LABEL):
        return column_name(key[: -len(LABEL)]) + "_label"
    text = key.strip()
    lead = re.match(r"_*", text).group(0) if keep_leading else ""  # type: ignore[union-attr]
    name = re.sub(r"[^A-Za-z0-9_]+", "_", text).strip("_")
    if not name:
        return "column"
    return f"{lead}{name}"[:255] if lead else (f"_{name}" if name[0].isdigit() else name[:255])


def _table_names(names: list[str]) -> list[str]:
    """A database's or Snowflake's columns, named as their raw table's columns are: leading
    underscores kept (_message_id), anything else a name cannot hold made an underscore."""
    return [column_name(n, keep_leading=True) for n in names]


class Writer:
    """Records written as JSON lines, a file per ROWS_PER_FILE records."""

    def __init__(self, landing: Landing, table: str):
        self.landing, self.table = landing, table
        self.stamp = landing.stamp
        self.rows: list[bytes] = []
        self.files: list[str] = []
        self.count = 0

    def add(self, record: dict[str, Any]) -> None:
        if isinstance(record, dict) and any(not _PLAIN.match(str(k)) for k in record):
            named: dict[str, Any] = {}
            for key, value in record.items():
                named.setdefault(column_name(str(key)), value)
            record = named
        self.rows.append(json.dumps(record, default=_json_default, ensure_ascii=False).encode())
        self.count += 1
        if len(self.rows) >= ROWS_PER_FILE:
            self.flush()

    def flush(self) -> None:
        if self.rows:
            name = f"{self.table}_{self.stamp}_{len(self.files) + 1:04d}.jsonl"
            self.files.append(self.landing.write(self.table, name, b"\n".join(self.rows) + b"\n"))
            self.rows = []


def _latest(current: Any, value: Any) -> Any:
    if value is None:
        return current
    return value if current is None or str(value) > str(current) else current


# REST APIs ----------------------------------------------------------------------------------------


def records_at(data: Any, path: str | None) -> list[dict[str, Any]]:
    """The records in a response: at a dotted path (data.items), a list, one object, or columnar arrays."""
    for part in [p for p in (path or "").split(".") if p]:
        if not isinstance(data, dict) or part not in data:
            raise ExtractError(f"no {part!r} in the response at {path!r}")
        data = data[part]
    if isinstance(data, list):
        return [r if isinstance(r, dict) else {"value": r} for r in data]
    if isinstance(data, dict):
        values = list(data.values())
        if values and all(isinstance(v, list) for v in values) and len({len(v) for v in values}) == 1:
            return [dict(zip(data, row)) for row in zip(*values)]
        return [data]
    return []


LIKELY_RECORDS = ("value", "data", "items", "results", "records", "rows", "entries", "list")


def guess_records(data: Any) -> str | None:
    """Where the records probably are in a response: the top-level (or data.<key>) list of objects,
    preferring the usual names. None when the response is itself the list, or has no such list."""
    if not isinstance(data, dict):
        return None

    def lists(obj: dict[str, Any], prefix: str = "") -> list[str]:
        return [
            prefix + key
            for key, value in obj.items()
            if isinstance(value, list) and value and all(isinstance(v, dict) for v in value)
        ]

    found = lists(data)
    for key, value in data.items():
        if not found and isinstance(value, dict):
            found += lists(value, f"{key}.")
    if not found:  # columns side by side, as Open-Meteo sends them: {"hourly": {"time": [...], ...}}
        found = [
            key
            for key, value in data.items()
            if isinstance(value, dict)
            and len(value) > 1
            and all(isinstance(v, list) for v in value.values())
            and len({len(v) for v in value.values()}) == 1
            and any(value.values())
        ]
    if not found:
        return None
    return min(found, key=lambda path: (path.split(".")[-1] not in LIKELY_RECORDS, path.count("."), path))


def _at(data: Any, path: str | None) -> Any:
    if isinstance(data, dict) and path and path in data:  # a key with dots in it: @odata.nextLink
        return data[path]
    for part in [p for p in (path or "").split(".") if p]:
        data = data.get(part) if isinstance(data, dict) else None
    return data


class Rest:
    def __init__(self, connection: dict[str, Any]):
        self.c = connection
        self.auth = connection.get("auth") or {}
        self.paging = connection.get("paging") or {}
        self.token: str | None = None
        self.token_until = 0.0
        self.last_call = 0.0

    def _oauth_token(self) -> str:
        if self.token is None or time.monotonic() > self.token_until:
            form = {"grant_type": "client_credentials"}
            if self.auth.get("scope"):
                form["scope"] = self.auth["scope"]
            client = secret(self.auth.get("client_id_env"), "the OAuth client id")
            password = secret(self.auth.get("client_secret_env"), "the OAuth client secret")
            request = urllib.request.Request(
                self.auth.get("token_url") or "",
                data=urllib.parse.urlencode(form).encode(),
                headers={
                    "Authorization": "Basic " + base64.b64encode(f"{client}:{password}".encode()).decode(),
                    "Content-Type": "application/x-www-form-urlencoded",
                    "User-Agent": USER_AGENT,
                },
            )
            try:
                with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:  # noqa: S310
                    answer = json.loads(response.read())
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", "replace")
                try:
                    detail = json.loads(detail).get("error_description") or detail
                except ValueError:
                    pass
                raise ExtractError(f"signing in at {self.auth.get('token_url')}: {exc.code} {detail[:300]}") from None
            except urllib.error.URLError as exc:
                raise ExtractError(f"signing in at {self.auth.get('token_url')}: {exc.reason}") from None
            except ValueError:
                raise ExtractError(f"signing in at {self.auth.get('token_url')}: the answer is not JSON") from None
            self.token = answer["access_token"]
            # Ask again a minute before it runs out, so long fetches keep going.
            self.token_until = time.monotonic() + max(60, int(answer.get("expires_in") or 3600) - 60)
        return self.token

    def _authorise(self, headers: dict[str, str], params: dict[str, str]) -> None:
        kind = self.auth.get("type", "none")
        if kind == "api_key":
            key = secret(self.auth.get("env"), "the API key")
            (params if self.auth.get("location") == "query" else headers)[self.auth.get("name", "Authorization")] = key
        elif kind == "bearer":
            headers["Authorization"] = "Bearer " + secret(self.auth.get("env"), "the token")
        elif kind == "basic":
            user = secret(self.auth.get("user_env"), "the user name")
            # Some APIs sign in with a key as the user name and no password (Companies House)
            name = self.auth.get("password_env")
            password = os.environ.get(name, "") if name else ""
            headers["Authorization"] = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
        elif kind == "oauth2":
            headers["Authorization"] = "Bearer " + self._oauth_token()

    def call(self, url: str, method: str = "GET", params: dict[str, Any] | None = None, body: Any = None):
        """One request, retried on 429 and 5xx with a growing wait. Returns (status, headers, JSON)."""
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT, **(self.c.get("headers") or {})}
        query = {k: str(v) for k, v in (params or {}).items() if v is not None}
        self._authorise(headers, query)
        if query:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(query)
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        rate = self.c.get("requests_per_second")
        for attempt in range(RETRIES + 1):
            if rate:
                time.sleep(max(0.0, self.last_call + 1 / rate - time.monotonic()))
            self.last_call = time.monotonic()
            request = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:  # noqa: S310
                    text = response.read().decode("utf-8", "replace")
                    return response.status, dict(response.headers), json.loads(text) if text.strip() else None
            except urllib.error.HTTPError as exc:
                if (exc.code == 429 or exc.code >= 500) and attempt < RETRIES:
                    wait = exc.headers.get("Retry-After")
                    time.sleep(float(wait) if wait and wait.isdigit() else 2**attempt)
                    continue
                detail = exc.read().decode("utf-8", "replace")[:500]
                raise ExtractError(f"{method} {url.split('?')[0]}: {exc.code} {exc.reason} {detail}".strip()) from None
            except urllib.error.URLError as exc:
                if attempt < RETRIES:
                    time.sleep(2**attempt)
                    continue
                raise ExtractError(f"{method} {url.split('?')[0]}: {exc.reason}") from None
            except json.JSONDecodeError:
                raise ExtractError(f"{method} {url.split('?')[0]}: the response is not JSON") from None
        raise ExtractError("unreachable")  # pragma: no cover

    def pages(self, endpoint: dict[str, Any], since: Any = None, max_pages: int | None = None):
        """Each page's (status, headers, records, response), following the paging."""
        p = endpoint.get("paging") or self.paging  # an endpoint may page its own way
        kind = p.get("type", "none")
        url = self.c["base_url"].rstrip("/") + "/" + endpoint.get("path", "").lstrip("/")
        params = dict(endpoint.get("params") or {})
        if since is not None and endpoint.get("since_param"):
            template = endpoint.get("since_format") or "{since}"
            params[endpoint["since_param"]] = template.replace("{since}", str(since))
        if kind != "none" and p.get("size_param"):
            params[p["size_param"]] = p.get("size", 100)
        number = p.get("start", 1) if kind == "page" else 0
        limit = min(x for x in (max_pages, p.get("max_pages"), 10**9) if x)
        for _ in range(limit):
            if kind == "page":
                params[p.get("param") or "page"] = number
            elif kind == "offset":
                params[p.get("param") or "offset"] = number
            status, headers, data = self.call(url, endpoint.get("method", "GET"), params, endpoint.get("body"))
            records = records_at(data, endpoint.get("records")) if data is not None else []
            yield status, headers, records, data
            if kind == "none" or not records:
                return
            if kind == "page":
                number += 1
            elif kind == "offset":
                number += len(records)
            elif kind == "cursor":
                cursor = _at(data, p.get("cursor_path"))
                if not cursor:
                    return
                params[p.get("param") or "cursor"] = cursor
            elif kind == "link":
                following = _next_link(headers.get("Link") or headers.get("link") or "")
                if not following:
                    return
                url, params = following, {}
            elif kind == "next_url":  # the next page's whole URL is in the response: @odata.nextLink
                following = _at(data, p.get("next_path") or "next")
                if not following:
                    return
                url, params = str(following), {}
            if kind in {"page", "offset"} and len(records) < int(p.get("size", 100)):
                return


def _next_link(header: str) -> str | None:
    for part in header.split(","):
        if 'rel="next"' in part:
            return part.split(";")[0].strip().strip("<>")
    return None


def extract_rest(settings: dict[str, Any], landing: Landing, state: dict[str, Any], only: str | None):
    rest = Rest(settings["connection"])
    done = {}
    # Endpoints called once per row of another table run after the tables they read
    for endpoint in sorted(settings["connection"].get("endpoints") or [], key=lambda e: bool(e.get("for_each"))):
        table = endpoint["table"]
        if only and table != only:
            continue
        watermark = (settings.get("watermarks") or {}).get(table)
        table_state = state.setdefault(table, {})
        writer, latest = Writer(landing, table), table_state.get("watermark")
        each = endpoint.get("for_each")
        if each:
            # Once per value of another table's column: /company/{company_number}/officers. Only
            # values not fetched before, unless it says to fetch them all every time.
            done_before = set(table_state.get("done") or []) if not each.get("every_time") else set()
            values = landing.values(each["table"], each["column"])
            key = each.get("as") or each.get("as_") or each["column"]
            fetched = []
            for value in values:
                mark = json.dumps(value, default=str)
                if mark in done_before:
                    continue
                one = {
                    **endpoint,
                    "path": str(endpoint.get("path", "")).replace(
                        "{" + each["column"] + "}", quote(str(value), safe="")
                    ),
                }
                for _status, _headers, records, _data in rest.pages(one):
                    for record in records:
                        if isinstance(record, dict) and key not in record:
                            record = {key: value, **record}  # which row it was fetched for
                        writer.add(record)
                fetched.append(mark)
            if not each.get("every_time"):
                table_state["done"] = sorted(done_before | set(fetched))
            writer.flush()
            done[table] = (writer.count, writer.files)
            continue
        for _status, _headers, records, _data in rest.pages(endpoint, since=latest):
            for record in records:
                writer.add(record)
                if watermark:
                    latest = _latest(latest, record.get(watermark))
        writer.flush()
        if latest is not None:
            table_state["watermark"] = latest
        done[table] = (writer.count, writer.files)
    return done


# Files: a folder, S3, or SFTP --------------------------------------------------------------------


def _list_local(location: str, pattern: str) -> list[tuple[str, int, float]]:
    root = Path(location)
    found = []
    for path in sorted(root.glob(pattern)):
        if path.is_file():
            stat = path.stat()
            found.append((str(path.relative_to(root)), stat.st_size, stat.st_mtime))
    return found


def aws_session(c: dict[str, Any]):
    """A boto3 session signed in the way the connection's ``aws`` section says: a profile, access
    keys from the variables it names, or (with no section) whatever this machine is signed in with;
    then, with ``role_arn``, as that role."""
    try:
        import boto3  # type: ignore[import-not-found]
    except ImportError:
        raise _missing("AWS needs boto3", "boto3", extra="aws") from None
    a = c.get("aws") or {}
    region = a.get("region") or c.get("region") or os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
    options: dict[str, Any] = {"region_name": region} if region else {}
    if a.get("auth") == "profile" and a.get("profile_env"):
        options["profile_name"] = secret(a["profile_env"], "the AWS profile")
    elif a.get("auth") == "keys":
        options["aws_access_key_id"] = secret(a.get("access_key_id_env"), "the AWS access key id")
        options["aws_secret_access_key"] = secret(a.get("secret_access_key_env"), "the AWS secret access key")
        if a.get("session_token_env") and os.environ.get(a["session_token_env"]):
            options["aws_session_token"] = os.environ[a["session_token_env"]]
    try:
        session = boto3.Session(**options)
        if a.get("role_arn"):
            granted = session.client("sts").assume_role(RoleArn=a["role_arn"], RoleSessionName="murakumo")[
                "Credentials"
            ]
            session = boto3.Session(
                aws_access_key_id=granted["AccessKeyId"],
                aws_secret_access_key=granted["SecretAccessKey"],
                aws_session_token=granted["SessionToken"],
                **({"region_name": region} if region else {}),
            )
    except Exception as exc:  # noqa: BLE001 - botocore's ProfileNotFound, ClientError...
        raise ExtractError(f"cannot sign in to AWS: {exc}") from None
    return session


def _list_s3(location: str, pattern: str, session=None):
    bucket, _, prefix = location.removeprefix("s3://").partition("/")
    client = (session or aws_session({})).client("s3")
    found = []
    for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix.rstrip("/") + "/"):
        for item in page.get("Contents", []):
            name = item["Key"][len(prefix.rstrip("/")) + 1 :]
            if fnmatch.fnmatch(name, pattern):
                found.append((name, item["Size"], item["LastModified"].timestamp()))
    return client, bucket, prefix, found


def yaml_rows(text: str, fileset: dict[str, Any]) -> list[dict[str, Any]]:
    """The rows in a YAML document: a list of mappings at ``records`` (a dotted path), or a mapping
    of code to label there, as two columns."""
    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError:
        raise _missing("YAML files need PyYAML", "pyyaml") from None
    data = yaml.safe_load(text)
    found = _at(data, fileset["records"]) if fileset.get("records") else data
    if isinstance(found, dict):
        key, value = fileset.get("key_column") or "code", fileset.get("value_column") or "label"
        if all(not isinstance(v, dict | list) for v in found.values()):
            return [{key: k, value: v} for k, v in found.items()]
        return [{key: k, **v} if isinstance(v, dict) else {key: k, value: v} for k, v in found.items()]
    if isinstance(found, list):
        return [r if isinstance(r, dict) else {"value": r} for r in found]
    raise ExtractError(f"no rows at {fileset.get('records') or 'the top'} of the YAML: give records: its path")


def _copy_new(
    table_state: dict[str, Any], found, fetch, landing: Landing, table: str, fileset: dict[str, Any] | None = None
) -> tuple[int, list[str]]:
    """Copy the files not copied before (by name, size and time), oldest first. YAML files land as
    JSON lines, a row per record."""
    seen = table_state.setdefault("files", {})
    files = []
    as_yaml = bool(fileset) and (
        fileset.get("format") == "yaml" or str(fileset.get("pattern", "")).lower().endswith((".yml", ".yaml"))
    )
    for name, size, mtime in sorted(found, key=lambda f: f[2]):
        mark = f"{size}:{int(mtime)}"
        if seen.get(name) == mark:
            continue
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / Path(name).name
            fetch(name, local)
            if as_yaml:
                rows = yaml_rows(local.read_text(encoding="utf-8"), fileset or {})
                body = "\n".join(json.dumps(r, default=_json_default, ensure_ascii=False) for r in rows) + "\n"
                files.append(landing.write(table, f"{table}_{landing.stamp}_{Path(name).stem}.jsonl", body.encode()))
                seen[name] = mark
                continue
            files.append(landing.copy_in(table, f"{table}_{landing.stamp}_{Path(name).name}", local))
        seen[name] = mark
    return len(files), files


def extract_files(settings: dict[str, Any], landing: Landing, state: dict[str, Any], only: str | None):
    c = settings["connection"]
    done = {}
    for fileset in c.get("files") or []:
        table = fileset["table"]
        if only and table != only:
            continue
        location = c["location"].rstrip("/")
        if location.startswith("s3://"):
            client, bucket, prefix, found = _list_s3(location, fileset["pattern"], aws_session(c))

            def fetch(name: str, local: Path, client=client, bucket=bucket, prefix=prefix) -> None:
                client.download_file(bucket, f"{prefix.rstrip('/')}/{name}", str(local))
        else:
            found = _list_local(location, fileset["pattern"])

            def fetch(name: str, local: Path, location=location) -> None:
                shutil.copyfile(Path(location) / name, local)

        done[table] = _copy_new(state.setdefault(table, {}), found, fetch, landing, table, fileset)
    return done


def extract_sftp(settings: dict[str, Any], landing: Landing, state: dict[str, Any], only: str | None):
    try:
        import paramiko  # type: ignore[import-not-found]
    except ImportError:
        raise _missing("SFTP needs paramiko", "paramiko", extra="sftp") from None
    c = settings["connection"]
    transport = paramiko.Transport((c["host"], int(c.get("port", 22))))
    user = secret(c.get("user_env"), "the SFTP user")
    if c.get("key_file_env"):
        key = paramiko.PKey.from_path(secret(c["key_file_env"], "the SFTP key file"))
        transport.connect(username=user, pkey=key)
    else:
        transport.connect(username=user, password=secret(c.get("password_env"), "the SFTP password"))
    sftp = paramiko.SFTPClient.from_transport(transport)
    done = {}
    try:
        root = c.get("path", "/").rstrip("/") or "/"
        listing = sftp.listdir_attr(root)
        for fileset in c.get("files") or []:
            table = fileset["table"]
            if only and table != only:
                continue
            found = [
                (f.filename, f.st_size or 0, f.st_mtime or 0)
                for f in listing
                if fnmatch.fnmatch(f.filename, fileset["pattern"])
            ]

            def fetch(name: str, local: Path) -> None:
                sftp.get(f"{root.rstrip('/')}/{name}", str(local))

            done[table] = _copy_new(state.setdefault(table, {}), found, fetch, landing, table)
    finally:
        sftp.close()
        transport.close()
    return done


# Databases ----------------------------------------------------------------------------------------


def _sample(settings: dict[str, Any], landing: Landing, table: str, table_state: dict[str, Any]) -> int | None:
    """With a limit (``murakumo ingest --rows 1000``): only that many rows of the table, to look at
    and model from. A sample replaces what the table landed before, and so does the first whole
    fetch after a sample; either way the load replaces the raw table (``replace`` in the state)
    instead of adding to it. A sample keeps no watermark, so the next whole fetch reads every row."""
    limit = settings.get("limit")
    limit = int(limit) if limit else None
    replace = bool(limit) or bool(table_state.pop("sample", None))
    if replace:
        landing.clear(table)
        table_state.pop("watermark", None)
        table_state["replace"] = True
    else:
        table_state.pop("replace", None)
    if limit:
        table_state["sample"] = limit
    return limit


def extract_database(settings: dict[str, Any], landing: Landing, state: dict[str, Any], only: str | None):
    try:
        import sqlalchemy  # type: ignore[import-not-found]
    except ImportError:
        raise _missing("databases need sqlalchemy and the database's driver", "sqlalchemy") from None
    c = settings["connection"]
    engine = sqlalchemy.create_engine(secret(c.get("url_env"), "the database URL"))
    done = {}
    with engine.connect() as connection:
        for query in c.get("tables") or []:
            table = query["table"]
            if only and table != only:
                continue
            table_state = state.setdefault(table, {})
            limit = _sample(settings, landing, table, table_state)
            source = query["source"]
            sql = source if source.lstrip().lower().startswith("select") else f"select * from {source}"
            column, latest, bind = query.get("incremental_column"), table_state.get("watermark"), {}
            if limit:
                sql, column = f"select * from ({sql}) as source limit {limit}", None
            elif column and latest is not None:
                sql = f"select * from ({sql}) as source where {column} > :since order by {column}"
                bind["since"] = latest
            writer = Writer(landing, table)
            result = connection.execution_options(stream_results=True).execute(sqlalchemy.text(sql), bind)
            names = _table_names(list(result.keys()))
            for row in result:
                record = dict(zip(names, row, strict=True))
                writer.add(record)
                if column:
                    latest = _latest(latest, record.get(column, record.get(column_name(column, keep_leading=True))))
            writer.flush()
            if latest is not None:
                table_state["watermark"] = latest
            done[table] = (writer.count, writer.files)
    return done


def _snowflake_connection(c: dict[str, Any]):
    """A Snowflake connection signed in the way the source was in the canvas: password, key pair or
    browser (SSO). Shared values are in the settings; your user and secrets in the variables they
    name. SSO and MFA tokens are cached, so a browser opens once, not on every run."""
    try:
        import snowflake.connector  # type: ignore[import-not-found]
    except ImportError:
        raise _missing("Snowflake needs its connector", "snowflake-connector-python", extra="snowflake") from None
    import warnings

    # Newer connectors warn that a logout default will change; it does not affect reading rows.
    warnings.filterwarnings("ignore", message=".*enable_server_session_keep_alive_auto_detection.*")
    params: dict[str, Any] = {
        "account": c["account"],
        "user": secret(c.get("user_env"), "the Snowflake user"),
        "database": c.get("database"),
        "warehouse": c.get("warehouse"),
        "role": c.get("role"),
        "login_timeout": 60,
        "network_timeout": 600,
        "client_session_keep_alive": True,
    }
    auth = c.get("auth") or "password"
    if auth == "key_pair":
        params["authenticator"] = "SNOWFLAKE_JWT"
        params["private_key_file"] = os.path.expanduser(secret(c.get("private_key_path_env"), "the private key file"))
        if c.get("passphrase_env") and os.environ.get(c["passphrase_env"]):
            params["private_key_file_pwd"] = os.environ[c["passphrase_env"]]
    elif auth == "sso":
        params["authenticator"] = "externalbrowser"
        params["client_store_temporary_credential"] = True
    else:
        params["password"] = secret(c.get("password_env"), "the Snowflake password")
        params["client_request_mfa_token"] = True
    try:
        return snowflake.connector.connect(**{k: v for k, v in params.items() if v not in (None, "")})
    except snowflake.connector.errors.Error as exc:
        message = str(exc).strip().splitlines()[0]
        raise ExtractError(f"cannot sign in to Snowflake account {c['account']}: {message}") from None


def _fold(name: str) -> str:
    """``C_CUSTKEY`` -> ``c_custkey``, as the import named it; ``MixedCase`` stays as it is."""
    return name.lower() if name == name.upper() else name


def _snowflake_table(cursor: Any, query: dict[str, Any], database: str | None) -> str:
    """Where a table is: its ``source`` when given, or found by name in the database."""
    if query.get("source"):
        return query["source"]
    name = query["table"]
    cursor.execute(
        "select table_schema, table_name from information_schema.tables"
        " where lower(table_name) = lower(%s) and table_schema <> 'INFORMATION_SCHEMA'",
        (query.get("name") or name,),
    )
    found = cursor.fetchall()
    if query.get("schema"):
        found = [f for f in found if f[0].lower() == query["schema"].lower()]
    if not found:
        raise ExtractError(f"{name}: no such table in Snowflake database {database}")
    if len(found) > 1:
        options = ", ".join(f"{s}.{t}" for s, t in found)
        raise ExtractError(f"{name}: more than one table has that name ({options}); set its source to one")
    schema, table = found[0]
    return '"' + schema.replace('"', '""') + '"."' + table.replace('"', '""') + '"'


def extract_snowflake(settings: dict[str, Any], landing: Landing, state: dict[str, Any], only: str | None):
    c = settings["connection"]
    connection = _snowflake_connection(c)
    done = {}
    try:
        cursor = connection.cursor()
        for query in c.get("tables") or []:
            table = query["table"]
            if only and table != only:
                continue
            table_state = state.setdefault(table, {})
            limit = _sample(settings, landing, table, table_state)
            source = _snowflake_table(cursor, query, c.get("database"))
            sql = source if source.lstrip().lower().startswith("select") else f"select * from {source}"
            column, latest, bind = query.get("incremental_column"), table_state.get("watermark"), ()
            if limit:
                sql, column = f"select * from ({sql}) as source limit {limit}", None
            elif column and latest is not None:
                sql = f"select * from ({sql}) as source where {column} > %s order by {column}"
                bind = (latest,)
            cursor.execute(sql, bind)
            names = _table_names([_fold(d[0]) for d in cursor.description])
            writer = Writer(landing, table)
            while True:
                batch = cursor.fetchmany(10_000)
                if not batch:
                    break
                for row in batch:
                    record = dict(zip(names, row))
                    writer.add(record)
                    if column:
                        named = column_name(_fold(column), keep_leading=True)
                        latest = _latest(latest, record.get(named, record.get(column)))
            writer.flush()
            if latest is not None:
                table_state["watermark"] = latest
            done[table] = (writer.count, writer.files)
    finally:
        connection.close()
    return done


# Protobuf -----------------------------------------------------------------------------------------


_MODULES: dict[str, Any] = {}


def _messages_module(proto: str):
    """The .proto file compiled to Python with grpcio-tools, and imported (once per run)."""
    proto_path = Path(proto).resolve()
    if str(proto_path) in _MODULES:
        return _MODULES[str(proto_path)]
    try:
        import grpc_tools  # type: ignore[import-not-found]
        from grpc_tools import protoc  # type: ignore[import-not-found]
    except ImportError:
        raise _missing(
            "protobuf needs protobuf and grpcio-tools", "protobuf", "grpcio-tools", extra="protobuf"
        ) from None
    import importlib.util

    if not proto_path.is_file():
        raise ExtractError(f"no .proto file at {proto}")
    out = Path(tempfile.mkdtemp())
    well_known = Path(grpc_tools.__file__).parent / "_proto"  # google/protobuf/timestamp.proto and the rest
    code = protoc.main(["protoc", f"-I{proto_path.parent}", f"-I{well_known}", f"--python_out={out}", str(proto_path)])
    if code != 0:
        raise ExtractError(f"protoc could not compile {proto}")
    module_file = out / f"{proto_path.stem}_pb2.py"
    spec = importlib.util.spec_from_file_location(f"{proto_path.stem}_pb2", module_file)
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    _MODULES[str(proto_path)] = module
    return module


def _message_type(module, name: str):
    """A message class by its name in the .proto file; nested ones as Outer.Inner."""
    kind = module
    for part in name.split("."):
        kind = getattr(kind, part, None)
        if kind is None:
            raise ExtractError(f"the .proto file has no message {name}")
    return kind


class Decoder:
    """Turns one encoded message into the record for a table: the message's fields as JSON, with the
    names the .proto file gives them. For a versioned envelope (``variant``), only messages of that
    choice give a record: the choice's fields, after the envelope's own (an idempotency key, say)."""

    def __init__(self, proto: str, message: str, variant: str | None = None):
        from google.protobuf import json_format  # type: ignore[import-not-found]

        self.json = json_format
        self.kind = _message_type(_messages_module(proto), message)
        self.variant = variant
        if variant and variant not in self.kind.DESCRIPTOR.fields_by_name:
            raise ExtractError(f"{message} has no field {variant}")

    def record(self, raw: bytes) -> dict[str, Any] | None:
        parsed = self.kind()
        parsed.ParseFromString(raw)
        if not self.variant:
            return self.json.MessageToDict(parsed, preserving_proto_field_name=True)
        if not parsed.HasField(self.variant):
            return None
        inner = getattr(parsed, self.variant)
        oneof = self.kind.DESCRIPTOR.fields_by_name[self.variant].containing_oneof
        parsed.ClearField(oneof.name if oneof else self.variant)
        shared = self.json.MessageToDict(parsed, preserving_proto_field_name=True)
        return {**shared, **self.json.MessageToDict(inner, preserving_proto_field_name=True)}


def unframe(value: bytes) -> bytes:
    """A Kafka message's protobuf bytes, without a schema registry's header when there is one.

    A protobuf message never starts with byte 0 or 3 (field number 0 does not exist), so those mark
    a header: 0 is Confluent's (a 4-byte schema id, then the message indexes as varints), 3 is AWS
    Glue Schema Registry's (a compression byte, 5 for zlib, then a 16-byte schema version id)."""
    if not value:
        return value
    if value[0] == 0 and len(value) >= 5:
        position = 5
        count, position = _varint(value, position)
        for _ in range(_zigzag(count)):
            _, position = _varint(value, position)
        return value[position:]
    if value[0] == 3 and len(value) >= 18:
        body = value[18:]
        if value[1] == 5:
            import zlib

            body = zlib.decompress(body)
        return body
    return value


def _varint(data: bytes, position: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        byte = data[position]
        position += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, position
        shift += 7


def _zigzag(n: int) -> int:
    return (n >> 1) ^ -(n & 1)


def _delimited(data: bytes):
    """Length-delimited messages: each a varint length, then that many bytes."""
    position = 0
    while position < len(data):
        length = shift = 0
        while True:
            byte = data[position]
            position += 1
            length |= (byte & 0x7F) << shift
            if not byte & 0x80:
                break
            shift += 7
        yield data[position : position + length]
        position += length


def extract_protobuf(settings: dict[str, Any], landing: Landing, state: dict[str, Any], only: str | None):
    c = settings["connection"]
    done = {}
    for message in c.get("messages") or []:
        table = message["table"]
        if only and table != only:
            continue
        proto = message.get("proto") or c.get("proto")
        if not proto:
            raise ExtractError(f"{table}: no .proto file; give the connection or the message a proto")
        decoder = Decoder(proto, message["message"], message.get("variant"))
        writer = Writer(landing, table)
        location = c["location"].rstrip("/")
        if location.startswith("s3://"):
            client, bucket, prefix, found = _list_s3(location, message["pattern"], aws_session(c))

            def read(name: str, client=client, bucket=bucket, prefix=prefix) -> bytes:
                return client.get_object(Bucket=bucket, Key=f"{prefix.rstrip('/')}/{name}")["Body"].read()
        else:
            found = _list_local(location, message["pattern"])

            def read(name: str, location=location) -> bytes:
                return (Path(location) / name).read_bytes()

        seen = state.setdefault(table, {}).setdefault("files", {})
        for name, size, mtime in sorted(found, key=lambda f: f[2]):
            mark = f"{size}:{int(mtime)}"
            if seen.get(name) == mark:
                continue
            for raw in _delimited(read(name)):
                record = decoder.record(raw)
                if record is not None:
                    writer.add(record)
            seen[name] = mark
        writer.flush()
        done[table] = (writer.count, writer.files)
    return done


# Kafka --------------------------------------------------------------------------------------------

KAFKA_IDLE_SECONDS = 10  # a topic with nothing new for this long has been read up to now


def kafka_consumer(c: dict[str, Any], group: str, **options: Any):
    try:
        from kafka import KafkaConsumer  # type: ignore[import-not-found]
    except ImportError:
        raise _missing("Kafka needs kafka-python", "kafka-python", extra="kafka") from None
    settings: dict[str, Any] = {
        "bootstrap_servers": c["bootstrap_servers"].split(","),
        "security_protocol": c.get("security_protocol", "PLAINTEXT"),
        "group_id": group,
        **options,
    }
    if c.get("sasl_mechanism") == "AWS_MSK_IAM":
        # Amazon MSK with IAM: a token signed with the AWS credentials this runs with, sent as OAUTHBEARER
        settings["sasl_mechanism"] = "OAUTHBEARER"
        settings["sasl_oauth_token_provider"] = _MskToken(c)
    elif c.get("sasl_mechanism"):
        settings["sasl_mechanism"] = c["sasl_mechanism"]
        settings["sasl_plain_username"] = secret(c.get("username_env"), "the Kafka user")
        settings["sasl_plain_password"] = secret(c.get("password_env"), "the Kafka password")
    return KafkaConsumer(**settings)


class _MskToken:
    """kafka-python's OAUTHBEARER token provider for Amazon MSK IAM."""

    def __init__(self, c: dict[str, Any]):
        try:
            from aws_msk_iam_sasl_signer import MSKAuthTokenProvider  # type: ignore[import-not-found]
        except ImportError:
            raise _missing(
                "MSK IAM needs aws-msk-iam-sasl-signer-python", "aws-msk-iam-sasl-signer-python", extra="msk"
            ) from None
        self.provider = MSKAuthTokenProvider
        a = c.get("aws") or {}
        self.region = (
            a.get("region") or c.get("region") or os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
        )
        if not self.region:
            raise ExtractError("MSK IAM needs the cluster's region: set it in the AWS sign-in, or AWS_REGION")
        self.credentials = None
        if a:  # the source's own sign-in, not just this machine's
            from botocore.credentials import CredentialProvider  # type: ignore[import-not-found]

            session = aws_session(c)

            class Signed(CredentialProvider):
                METHOD = "murakumo"

                def load(self):
                    return session.get_credentials()

            self.credentials = Signed()

    def token(self) -> str:
        if self.credentials is not None:
            token, _ = self.provider.generate_auth_token_from_credentials_provider(self.region, self.credentials)
        else:
            token, _ = self.provider.generate_auth_token(self.region)
        return token

    def extensions(self) -> dict[str, str]:
        return {}


def extract_kafka(settings: dict[str, Any], landing: Landing, state: dict[str, Any], only: str | None):
    """Each topic's messages since the consumer group's last commit, as files: read until the topic
    has had nothing new for a while, write the files, then commit, so a message is never lost (one
    may land twice if a run stops between writing and committing; append tables keep both)."""
    c = settings["connection"]
    group = c.get("group") or f"murakumo-{settings['source']}"
    done = {}
    for item in c.get("topics") or []:
        table = item["table"]
        if only and table != only:
            continue
        consumer = kafka_consumer(
            c,
            f"{group}-{table}",
            auto_offset_reset="earliest",
            enable_auto_commit=False,
            consumer_timeout_ms=KAFKA_IDLE_SECONDS * 1000,
        )
        consumer.subscribe([item["topic"]])
        writer = Writer(landing, table)
        decoder = Decoder(item["proto"], item["message"], item.get("variant")) if item.get("proto") else None
        try:
            for message in consumer:
                if decoder is not None:
                    try:
                        record = decoder.record(unframe(message.value or b""))
                    except Exception as exc:  # the protobuf library's DecodeError, or a broken header
                        raise ExtractError(
                            f"{item['topic']}: a message is not a {item['message']} (offset {message.offset}): {exc}"
                        ) from None
                    if record is not None:
                        writer.add(record)
                    continue
                try:
                    record = json.loads(message.value)
                except (TypeError, ValueError):
                    raise ExtractError(f"{item['topic']}: a message is not JSON (offset {message.offset})") from None
                writer.add(record if isinstance(record, dict) else {"value": record})
            writer.flush()
            if writer.count:
                consumer.commit()
        finally:
            consumer.close()
        state.setdefault(table, {})["topic"] = item["topic"]
        done[table] = (writer.count, writer.files)
    return done


# Running ------------------------------------------------------------------------------------------

KINDS = {
    "rest": extract_rest,
    "files": extract_files,
    "sftp": extract_sftp,
    "database": extract_database,
    "snowflake": extract_snowflake,
    "protobuf": extract_protobuf,
    "kafka": extract_kafka,
}


def _project_folder(settings: dict[str, Any], here: Path | None) -> Path:
    return (here / settings.get("root", ".")).resolve() if here else Path.cwd()


def _resolve(settings: dict[str, Any], here: Path | None) -> dict[str, Any]:
    """Relative paths in the settings are from the project's folder: ``root``, from the settings file."""
    base = (here / settings.get("root", ".")).resolve() if here else Path.cwd()
    settings = json.loads(json.dumps(settings))

    def local(value: str) -> str:
        return value if "://" in value or Path(value).is_absolute() else str(base / value)

    settings["landing"] = local(settings.get("landing", "landing"))
    c = settings["connection"]
    for key in ("location", "proto"):
        if key in c:
            c[key] = local(c[key])
    for item in [*c.get("messages", []), *c.get("topics", [])]:
        if item.get("proto"):
            item["proto"] = local(item["proto"])
    return settings


def run(
    settings: dict[str, Any],
    landing: str | None = None,
    only: str | None = None,
    here: Path | None = None,
    rows: int | None = None,
) -> dict[str, tuple[int, list[str]]]:
    """Fetch what is new for each of a source's tables: {table: (records or files, files written)}.
    ``here`` is the settings file's folder, which relative paths start from. ``rows``: only that
    many rows of each table of a database or Snowflake, a sample to model from."""
    settings = _resolve(settings, here)
    if rows:
        settings["limit"] = int(rows)
    read_env_file(_project_folder(settings, here))
    kind = settings["connection"]["kind"]
    place = Landing(landing or os.environ.get("MURAKUMO_LANDING") or settings["landing"], settings["source"])
    state = place.read_state()
    done = KINDS[kind](settings, place, state, only)
    place.write_state(state)
    return done


def preview(connection: dict[str, Any], endpoint: dict[str, Any]) -> dict[str, Any]:
    """One request of a REST endpoint (its first page): what came back, for trying a request out."""
    rest = Rest(connection)
    started = time.monotonic()
    status, headers, records, data = next(rest.pages(endpoint, max_pages=1))
    found = endpoint.get("records")
    if not found:  # where the records are, when it was not said: the one list of objects in the response
        found = guess_records(data)
        if found:
            records = records_at(data, found)
    return {
        "records_at": found or None,
        "status": status,
        "milliseconds": round((time.monotonic() - started) * 1000),
        "headers": {k: v for k, v in headers.items() if k.lower() in {"content-type", "link", "x-total-count"}},
        "records": len(records),
        "sample": records[:20],
        "response": data,
    }


def handler(event: dict[str, Any] | None = None, context: Any = None) -> dict[str, Any]:
    """AWS Lambda: run the source named by MURAKUMO_SOURCE (its settings file is beside this one)."""
    source = (event or {}).get("source") or os.environ["MURAKUMO_SOURCE"]
    folder = Path(__file__).parent / "sources"
    settings = json.loads((folder / f"{source}.json").read_text(encoding="utf-8"))
    done = run(settings, only=(event or {}).get("table"), here=folder)
    return {table: {"rows": count, "files": files} for table, (count, files) in done.items()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fetch new data from a source into the landing area.")
    parser.add_argument("settings", help="the source's settings file, sources/<source>.json")
    parser.add_argument("--table", help="only this table")
    parser.add_argument("--landing", help="where files land (default: the settings' landing, or MURAKUMO_LANDING)")
    parser.add_argument("--rows", type=int, help="databases and Snowflake: only this many rows of each table")
    args = parser.parse_args(argv)
    settings = json.loads(Path(args.settings).read_text(encoding="utf-8"))
    try:
        done = run(settings, args.landing, args.table, here=Path(args.settings).parent, rows=args.rows)
    except ExtractError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    for table, (count, files) in done.items():
        unit = (
            "row(s)"
            if settings["connection"]["kind"] in {"rest", "database", "snowflake", "protobuf", "kafka"}
            else "file(s)"
        )
        print(f"{settings['source']}.{table}: {count} new {unit}, {len(files)} file(s) landed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
