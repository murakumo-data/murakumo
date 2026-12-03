"""Snowflake: connections and catalogue reads.

Connection string: ``snowflake://[USER@]ACCOUNT[/DATABASE][?warehouse=W&role=R]``. Anything left
out comes from the environment, the same variables the generated ``profiles.yml`` reads:

    SNOWFLAKE_ACCOUNT, SNOWFLAKE_USER, SNOWFLAKE_DATABASE, SNOWFLAKE_WAREHOUSE, SNOWFLAKE_ROLE
    SNOWFLAKE_PRIVATE_KEY_PATH   key-pair login (recommended), or
    SNOWFLAKE_PASSWORD           password login

``snowflake://`` on its own therefore uses the environment entirely, and ``snowflake:///DATABASE``
(three slashes) takes the account from the environment and names only the database. Secrets never appear in the
connection string, so nothing secret can reach the model.

A source signed in from the canvas names its own variables instead, kept in the project's ``.env``,
and reads nothing from ``SNOWFLAKE_*``, so a shell's settings for another account never leak in::

    snowflake://ACCOUNT/DATABASE?warehouse=W&auth=password&user_env=CRM_SNOWFLAKE_USER&password_env=...

Snowflake stores unquoted names in upper case. Names that are entirely upper case come back
lower case (``C_CUSTKEY`` becomes ``c_custkey``), which Snowflake folds back to the same column.
Names with any lower-case letter were created quoted and keep their exact spelling.
"""

from __future__ import annotations

import hashlib
import os
import threading
from collections import defaultdict
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from murakumo import install

SYSTEM_SCHEMAS = {"INFORMATION_SCHEMA"}


class SnowflakeUnavailable(Exception):
    pass


def _own(url: str) -> dict[str, Any]:
    """Settings for a source signed in from the canvas (see ``murakumo.signin``): nothing from
    SNOWFLAKE_*."""
    from murakumo import signin

    try:
        v = signin.values(url)
    except signin.SignInError as exc:
        raise SnowflakeUnavailable(str(exc)) from None
    values: dict[str, Any] = {
        "account": v.get("account"),
        "user": v.get("user"),
        "database": v.get("database"),
        "warehouse": v.get("warehouse"),
        "role": v.get("role"),
    }
    if v.get("auth") == "key_pair":
        values["authenticator"] = "SNOWFLAKE_JWT"
        try:  # a path kept before paths were checked: read it the same forgiving way
            values["private_key_file"] = signin.key_file(v["private_key_path"])
        except signin.SignInError as exc:
            raise SnowflakeUnavailable(f"the private key: {exc}") from None
        if v.get("passphrase"):
            values["private_key_file_pwd"] = v["passphrase"]
    elif v.get("auth") == "sso":
        values["authenticator"] = "externalbrowser"
        values["client_store_temporary_credential"] = True  # the browser opens once, not every time
    else:
        values["password"] = v.get("password")
        values["client_request_mfa_token"] = True  # one MFA push, then a cached token
    return {k: v for k, v in values.items() if v}


def settings(url: str = "snowflake://") -> dict[str, Any]:
    """Connection settings from the URL, filled in from the environment."""
    from murakumo import signin

    if signin.signed_in(url):
        return _own(url)
    parts = urlsplit(url)
    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
    path = [p for p in parts.path.split("/") if p]
    values = {
        # The account as written (urlsplit's hostname would lower-case it).
        "account": parts.netloc.rsplit("@", 1)[-1] or os.environ.get("SNOWFLAKE_ACCOUNT"),
        "user": unquote(parts.username) if parts.username else os.environ.get("SNOWFLAKE_USER"),
        "database": path[0] if path else os.environ.get("SNOWFLAKE_DATABASE"),
        "warehouse": query.get("warehouse") or os.environ.get("SNOWFLAKE_WAREHOUSE", "TRANSFORMING"),
        "role": query.get("role") or os.environ.get("SNOWFLAKE_ROLE", "TRANSFORMER"),
    }
    missing = [k for k in ("account", "user") if not values[k]]
    if missing:
        raise SnowflakeUnavailable(
            f"Snowflake {' and '.join(missing)} not set: put it in the URL or set "
            + " and ".join(f"SNOWFLAKE_{m.upper()}" for m in missing)
        )
    key_path = os.environ.get("SNOWFLAKE_PRIVATE_KEY_PATH")
    if key_path:
        values["authenticator"] = "SNOWFLAKE_JWT"
        values["private_key_file"] = os.path.expanduser(key_path)
    elif os.environ.get("SNOWFLAKE_PASSWORD"):
        values["password"] = os.environ["SNOWFLAKE_PASSWORD"]
    else:
        raise SnowflakeUnavailable("set SNOWFLAKE_PRIVATE_KEY_PATH (key-pair login) or SNOWFLAKE_PASSWORD")
    return {k: v for k, v in values.items() if v}


class _Shared:
    """A connection kept open for this process and handed out again: closing it only gives it
    back. The canvas asks Snowflake many things in a row; signing in for each would open the
    browser (SSO) or send an MFA push every time."""

    def __init__(self, connection: Any):
        self._connection = connection

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)

    def close(self) -> None:
        pass


_OPEN: dict[str, Any] = {}
_OPEN_LOCK = threading.Lock()


def _key(params: dict[str, Any]) -> str:
    return hashlib.sha256(repr(sorted((k, str(v)) for k, v in params.items())).encode()).hexdigest()


def connect(url: str = "snowflake://", **overrides: Any) -> Any:
    try:
        import snowflake.connector
    except ImportError:
        raise SnowflakeUnavailable(f"Snowflake support is not installed: {install.hint('snowflake')}") from None
    params = {**settings(url), **overrides}
    key = _key(params)
    with _OPEN_LOCK:
        kept = _OPEN.get(key)
        if kept is not None:
            try:
                if not kept.is_closed():
                    return _Shared(kept)
            except Exception:  # noqa: BLE001 - a connection that cannot say is not reused
                pass
            _OPEN.pop(key, None)
        import warnings

        # Newer connectors warn that a logout default will change; it does not affect reading.
        warnings.filterwarnings("ignore", message=".*enable_server_session_keep_alive_auto_detection.*")
        try:
            connection = snowflake.connector.connect(
                login_timeout=60, network_timeout=120, client_session_keep_alive=True, **params
            )
        except snowflake.connector.errors.Error as exc:
            message = str(exc).strip().splitlines()[0]
            raise SnowflakeUnavailable(
                f"cannot connect to Snowflake account {params.get('account')}: {explain(message)}"
            ) from None
        _OPEN[key] = connection
        return _Shared(connection)


def forget() -> None:
    """Close the kept connections: after signing in again, the next connect uses the new sign-in."""
    with _OPEN_LOCK:
        for connection in _OPEN.values():
            try:
                connection.close()
            except Exception:  # noqa: BLE001
                pass
        _OPEN.clear()


def explain(message: str) -> str:
    """What to do about the connector's commonest refusals."""
    lower = message.lower()
    if "id_token" in lower or "allow_id_token" in lower:
        return message + (
            " (to stop the browser opening each time, an admin can run: alter account set allow_id_token = true)"
        )
    if "mfa" in lower and "cach" in lower:
        return message + (
            " (to send one MFA push, not one per sign-in: alter account set allow_client_mfa_caching = true)"
        )
    if "privatelink" in lower or "could not resolve" in lower or "name or service not known" in lower:
        return message + (
            " (for PrivateLink, include .privatelink in the account and connect from inside your network)"
        )
    return message


def check(url: str) -> dict[str, Any]:
    """Sign in and say who as, and how many schemas the database has: proof the sign-in works,
    without reading the whole catalogue."""
    database = settings(url).get("database")
    connection = connect(url)
    try:
        cursor = connection.cursor()
        user, role, warehouse = cursor.execute("select current_user(), current_role(), current_warehouse()").fetchone()
        try:
            cursor.execute(f'show terse schemas in database "{database}"' if database else "show terse schemas")
            schemas = [row[1] for row in cursor.fetchall() if row[1] not in SYSTEM_SCHEMAS]
        except Exception as exc:  # noqa: BLE001 - the connector's ProgrammingError
            message = str(exc).strip().splitlines()[0]
            raise SnowflakeUnavailable(
                f"signed in as {user}, but cannot read database {database} as role {role}: {message}"
            ) from None
    finally:
        connection.close()
    return {"user": user, "role": role, "warehouse": warehouse, "database": database, "schemas": schemas}


def fold(name: str) -> str:
    """``C_CUSTKEY`` -> ``c_custkey``; ``MixedCase`` stays as it is."""
    return name.lower() if name == name.upper() else name


def read_catalogue(connection: Any, database: str) -> tuple[list[tuple], dict, list, dict, dict]:
    """Columns, primary keys, foreign keys, and table and column comments of one database.

    Shapes match ``database.introspect``: columns are (schema, table, column, position, type,
    nullable); keys and comments are keyed by (schema, table[, column]); names are folded.
    """
    cursor = connection.cursor()
    db = '"' + database.replace('"', '""') + '"' if database != database.upper() else database
    cursor.execute(
        "select table_schema, table_name, column_name, ordinal_position, data_type, is_nullable,"
        " character_maximum_length, numeric_precision, numeric_scale, comment"
        f" from {db}.information_schema.columns order by table_schema, table_name, ordinal_position"
    )
    columns = []
    column_comments: dict[tuple[str, str, str], str] = {}
    for schema, table, name, position, data_type, nullable, length, precision, scale, comment in cursor.fetchall():
        if schema in SYSTEM_SCHEMAS:
            continue
        text = str(data_type).upper()
        if text == "NUMBER" and precision is not None:
            text = f"NUMBER({precision},{scale or 0})"
        elif text == "TEXT":
            text = f"VARCHAR({length})" if length and length < 16_777_216 else "VARCHAR"
        key = (fold(schema), fold(table), fold(name))
        columns.append((*key, int(position), text, str(nullable).upper() == "YES"))
        if comment:
            column_comments[key] = comment

    table_comments: dict[tuple[str, str], str] = {}
    cursor.execute(f"select table_schema, table_name, comment from {db}.information_schema.tables")
    for schema, table, comment in cursor.fetchall():
        if comment and schema not in SYSTEM_SCHEMAS:
            table_comments[(fold(schema), fold(table))] = comment

    primary: dict[tuple[str, str], list[str]] = defaultdict(list)
    cursor.execute(f"show primary keys in database {db}")
    names = [d[0] for d in cursor.description]
    for row in sorted(
        cursor.fetchall(), key=lambda r: (r[names.index("constraint_name")], r[names.index("key_sequence")])
    ):
        record = dict(zip(names, row, strict=True))
        primary[(fold(record["schema_name"]), fold(record["table_name"]))].append(fold(record["column_name"]))

    grouped: dict[str, dict[str, Any]] = {}
    cursor.execute(f"show imported keys in database {db}")
    names = [d[0] for d in cursor.description]
    for row in cursor.fetchall():
        record = dict(zip(names, row, strict=True))
        entry = grouped.setdefault(
            record["fk_name"],
            {
                "from": (fold(record["fk_schema_name"]), fold(record["fk_table_name"])),
                "to": (fold(record["pk_schema_name"]), fold(record["pk_table_name"])),
                "pairs": [],
            },
        )
        entry["pairs"].append(
            (int(record["key_sequence"]), fold(record["fk_column_name"]), fold(record["pk_column_name"]))
        )
    foreign = []
    for entry in grouped.values():
        pairs = sorted(entry["pairs"])
        foreign.append((*entry["from"], [p[1] for p in pairs], *entry["to"], [p[2] for p in pairs]))
    cursor.close()
    return columns, dict(primary), foreign, table_comments, column_comments
