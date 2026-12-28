"""Sign a source in to a database with what you would type into any client for it.

Every kind works the same way, the way the Dynamics sign-in does:

- what the whole team shares (the account or host, the database, the warehouse) goes in the
  source's ``from:`` line in murakumo.yaml;
- what is yours (your user, password, key file or token) goes in the project's ``.env``, under
  names of this source's own (``CRM_SNOWFLAKE_PASSWORD``), and the ``from:`` line names them;
- nothing is read from the usual shell variables (``SNOWFLAKE_*``, ``PGPASSWORD``), so another
  project's settings never leak in;
- typing a value again replaces it, so a wrong password is fixed by typing the right one.

The ``from:`` line is ``introspect:`` and a URL: ``scheme://HOST/DATABASE?shared=...&user_env=NAME``.
"""

from __future__ import annotations

import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit

from murakumo import install, secret_file


class SignInError(ValueError):
    pass


@dataclass
class Field:
    key: str
    label: str
    placeholder: str = ""
    help: str | None = None
    kept: str = "shared"  # shared: in murakumo.yaml; yours: in .env; secret: in .env, never shown
    required: bool = True
    choices: list[tuple[str, str]] | None = None  # (value, label)
    when: dict[str, list[str]] | None = None  # only asked when another field has one of these values
    default: str = ""


@dataclass
class Kind:
    name: str
    label: str
    scheme: str
    host: str  # the field that is the URL's host
    database: str | None  # the field that is the URL's path
    help: str
    fields: list[Field] = field(default_factory=list)
    extra: str = ""  # the package it needs: murakumo[extra]

    def asked(self, values: dict[str, str]) -> list[Field]:
        return [f for f in self.fields if not f.when or all(values.get(k, "") in v for k, v in f.when.items())]


_SNOWFLAKE_AUTH = [("password", "Password"), ("key_pair", "Key pair"), ("sso", "Browser (SSO)")]

KINDS: dict[str, Kind] = {
    k.name: k
    for k in [
        Kind(
            "snowflake",
            "Snowflake",
            "snowflake",
            "account",
            "database",
            "Your account, user and password (or key pair, or SSO), as in any Snowflake client.",
            [
                Field(
                    "account",
                    "Account",
                    "e.g. MYORG-MYACCOUNT, xy12345.eu-west-2.aws, or xy12345.eu-west-2.privatelink",
                    help="As in any Snowflake client, or the URL you sign in at. Keep .privatelink for PrivateLink.",
                ),
                Field("database", "Database", "e.g. ANALYTICS"),
                Field("warehouse", "Warehouse", "your user’s default", required=False),
                Field("role", "Role", "your user’s default", required=False),
                Field("auth", "Sign in with", choices=_SNOWFLAKE_AUTH, default="password"),
                Field("user", "User", "your Snowflake login name", kept="yours"),
                Field(
                    "password",
                    "Password",
                    "password or programmatic access token",
                    kept="secret",
                    when={"auth": ["password"]},
                ),
                Field(
                    "private_key_path",
                    "Private key file",
                    "e.g. ~/rsa_key.p8",
                    help="Where the private key (.p8) is on this computer: a full path, or ~/ for your home "
                    "folder. Pasted with quotes is fine.",
                    kept="yours",
                    when={"auth": ["key_pair"]},
                ),
                Field(
                    "passphrase",
                    "Key passphrase",
                    "only if the key is encrypted",
                    kept="secret",
                    required=False,
                    when={"auth": ["key_pair"]},
                ),
            ],
            "snowflake",
        ),
        Kind(
            "postgres",
            "PostgreSQL",
            "postgresql",
            "host",
            "database",
            "Host, database, user and password, as in psql or any PostgreSQL client.",
            [
                Field("host", "Host", "e.g. db.internal or mydb.abc123.eu-west-2.rds.amazonaws.com"),
                Field("port", "Port", "5432", required=False, default="5432"),
                Field("database", "Database", "e.g. erp"),
                Field(
                    "sslmode",
                    "SSL",
                    choices=[("prefer", "Prefer"), ("require", "Require"), ("disable", "Off")],
                    default="prefer",
                ),
                Field("user", "User", "e.g. reader", kept="yours"),
                Field("password", "Password", kept="secret"),
            ],
            "postgres",
        ),
        Kind(
            "redshift",
            "Amazon Redshift",
            "redshift",
            "host",
            "database",
            "The cluster or Serverless workgroup endpoint, database, user and password.",
            [
                Field(
                    "host",
                    "Endpoint",
                    "e.g. mycluster.abc123.eu-west-2.redshift.amazonaws.com",
                    help="Paste it whole: the port and database at its end (:5439/dev) are taken from it.",
                ),
                Field("port", "Port", "5439", required=False, default="5439"),
                Field("database", "Database", "e.g. dev"),
                Field("user", "User", "e.g. awsuser", kept="yours"),
                Field("password", "Password", kept="secret"),
            ],
            "postgres",
        ),
        Kind(
            "bigquery",
            "Google BigQuery",
            "bigquery",
            "project",
            "dataset",
            "The project (and a dataset, or all of them), signed in with gcloud or a service account key.",
            [
                Field("project", "Project", "e.g. my-analytics-123456"),
                Field("dataset", "Dataset", "all datasets", required=False),
                Field("location", "Location", "e.g. EU or europe-west2 (optional)", required=False),
                Field(
                    "auth",
                    "Sign in with",
                    choices=[("gcloud", "gcloud (your Google login)"), ("service_account", "Service account key")],
                    default="gcloud",
                    help="gcloud uses what “gcloud auth application-default login” signed in on this computer.",
                ),
                Field(
                    "key_file",
                    "Key file",
                    "e.g. ~/keys/my-project-sa.json",
                    kept="yours",
                    when={"auth": ["service_account"]},
                ),
            ],
            "bigquery",
        ),
        Kind(
            "databricks",
            "Databricks",
            "databricks",
            "host",
            "catalog",
            "A SQL warehouse's server hostname and HTTP path (its Connection details tab), a catalog, and a token.",
            [
                Field("host", "Server hostname", "e.g. adb-1234567890123456.7.azuredatabricks.net"),
                Field("http_path", "HTTP path", "e.g. /sql/1.0/warehouses/abcdef1234567890"),
                Field("catalog", "Catalog", "e.g. main"),
                Field("token", "Access token", "a personal access token (dapi…)", kept="secret"),
            ],
            "databricks",
        ),
    ]
}


def kind_of_url(url: str) -> Kind | None:
    scheme = url.split("://", 1)[0] if "://" in url else ""
    return next((k for k in KINDS.values() if k.scheme == scheme), None)


def signed_in(url: str) -> bool:
    """Whether a URL names its own sign-in (variables of the source's own), rather than reading
    the usual environment variables."""
    if kind_of_url(url) is None:
        return False
    query = parse_qs(urlsplit(url).query)
    return any(k.endswith("_env") for k in query) or "auth" in query or "authenticator" in query


def variable(source: str, kind: Kind, key: str) -> str:
    return secret_file.variable(source, f"{kind.name}_{key}")


def variables(source: str, kind: Kind) -> dict[str, str]:
    return {f.key: variable(source, kind, f.key) for f in kind.fields if f.kept != "shared"}


def _clean(kind: Kind, values: dict[str, str]) -> dict[str, str]:
    values = {k: (v or "").strip() for k, v in values.items()}
    if kind.name == "snowflake" and values.get("account"):
        text = values["account"]
        if "://" in text:
            text = urlsplit(text).netloc
        text = text.split("/")[0]
        # The connector adds .snowflakecomputing.com itself; .privatelink stays, or it would sign in
        # over the public internet (or not at all, where only PrivateLink is allowed).
        for suffix in (".snowflakecomputing.com", ".snowflakecomputing.cn"):
            if text.lower().endswith(suffix):
                text = text[: -len(suffix)]
        values["account"] = text
    if kind.name in ("postgres", "redshift") and values.get("host"):
        # A pasted endpoint: host:port/database, or a whole URL
        text = values["host"]
        if "://" in text:
            parts = urlsplit(text)
            text = parts.netloc.rsplit("@", 1)[-1] + parts.path
        host, _, database = text.partition("/")
        if database and not values.get("database"):
            values["database"] = database
        if ":" in host:
            host, port = host.rsplit(":", 1)
            if port.isdigit():
                values["port"] = port
        values["host"] = host
    if kind.name == "databricks" and values.get("host"):
        values["host"] = re.sub(r"^https?://", "", values["host"]).strip("/")
    return values


KEY_FILES = ("private_key_path", "key_file")  # fields that are a path to a key file on this machine


def key_file(text: str, root: Path | None = None) -> str:
    """The key file a typed or pasted path means, as a full path that exists. Accepts quotes (as
    Windows' Copy as path adds), backslash-escaped spaces (as a terminal drag adds), ~, $HOME and
    %USERPROFILE%; a bare or relative name is looked for in the project, then in the home folder.
    Raises SignInError saying where it looked and which key files are there."""
    value = text.strip()
    if value.startswith("-----BEGIN"):
        raise SignInError("that is the key itself: give the path of the file it is in, such as ~/rsa_key.p8")
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        value = value[1:-1].strip()
    if "\\ " in value:
        value = value.replace("\\ ", " ")
    value = os.path.expandvars(os.path.expanduser(value))
    path = Path(value)
    tried = [path] if path.is_absolute() else [*([root / path] if root else []), Path.home() / path]
    found = next((p for p in tried if p.is_file()), None)
    if found is None:
        home = Path.home()
        places = dict.fromkeys([tried[-1].parent, home, home / ".snowflake", home / ".ssh", home / "keys"])
        keys = [
            str(k).replace(str(home), "~", 1)
            for place in places
            if place.is_dir()
            for k in sorted(place.glob("*"))
            if k.is_file()
            and (k.suffix in (".p8", ".pem", ".key") or (k.suffix == ".json" and "key" in k.name.lower()))
        ][:6]
        hint = f" Key files on this computer: {', '.join(keys)}." if keys else ""
        looked = " or ".join(str(p) for p in tried)
        raise SignInError(f"no file at {looked}.{hint} Give the full path, such as {Path.home() / 'rsa_key.p8'}")
    if found.suffix == ".pub":
        raise SignInError(
            f"{found} is the public key: give the private one (usually the same name without .pub, or .p8)"
        )
    return str(found.resolve())


def build(source: str, kind_name: str, given: dict[str, str], root: Path | None = None) -> tuple[str, dict[str, str]]:
    """The ``introspect:`` URL for a sign-in, and the .env values to keep: {variable: value}. A
    blank secret keeps the one already kept."""
    kind = KINDS.get(kind_name)
    if kind is None:
        raise SignInError(f"cannot sign in to {kind_name}; use one of {', '.join(KINDS)}")
    values = _clean(kind, given)
    for f in kind.fields:
        if f.choices and not values.get(f.key):
            values[f.key] = f.default
        if f.choices and values.get(f.key) not in {c for c, _ in f.choices}:
            raise SignInError(f"{f.label}: choose one of {', '.join(label for _, label in f.choices)}")
    asked = kind.asked(values)
    keep: dict[str, str] = {}
    query: dict[str, str] = {}
    for f in asked:
        value = values.get(f.key, "")
        if f.kept == "shared":
            if f.required and not value:
                raise SignInError(f"give the {f.label.lower()}")
            if f.key not in (kind.host, kind.database) and value and value != f.default:
                query[f.key] = value
            elif f.choices and f.key not in (kind.host, kind.database):
                query[f.key] = value
            continue
        name = variable(source, kind, f.key)
        if value and f.key in KEY_FILES:
            value = key_file(value, root)
        if value:
            keep[name] = value
        elif f.required and not os.environ.get(name):
            raise SignInError(f"give the {f.label.lower()}")
        if value or os.environ.get(name) or f.required:
            query[f"{f.key}_env"] = name
    host = values.get(kind.host, "")
    if not re.fullmatch(r"[A-Za-z0-9_.:\-]+", host):
        raise SignInError(f"{host!r} is not a {dict((f.key, f.label) for f in kind.fields)[kind.host].lower()}")
    database = values.get(kind.database, "") if kind.database else ""
    path = f"/{quote(database)}" if database else ""
    return f"{kind.scheme}://{host}{path}?{urlencode(query)}", keep


def form(root: Path, source: str, url: str | None, kind_name: str) -> dict[str, Any]:
    """What the canvas shows: the fields, the shared values, your own non-secret values from
    .env, and whether each secret is kept (never its value)."""
    kind = KINDS[kind_name]
    values: dict[str, str] = {f.key: f.default for f in kind.fields}
    if url and kind_of_url(url) is kind and signed_in(url):
        values.update(_shared(kind, url))
    stored = secret_file.read(root)
    secrets = {}
    for f in kind.fields:
        name = variable(source, kind, f.key)
        if f.kept == "yours":
            values[f.key] = stored.get(name, "")
        elif f.kept == "secret":
            values[f.key] = ""
            secrets[f.key] = secret_file.status(root, [name])[0]
    return {
        "kind": kind.name,
        "label": kind.label,
        "help": kind.help,
        "fields": [asdict(f) for f in kind.fields],
        "values": values,
        "secrets": secrets,
        "signed_in": bool(url) and signed_in(url or ""),
        "from_environment": bool(url) and not signed_in(url or "") and kind_of_url(url or "") is kind,
        "extra": kind.extra,
        # How to add what it needs, keeping every extra you have: none when it is there already.
        "install": install.hint(kind.extra) if kind.extra and kind.extra not in install.current()[0] else None,
    }


def _shared(kind: Kind, url: str) -> dict[str, str]:
    parts = urlsplit(url)
    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
    path = [p for p in parts.path.split("/") if p]
    out = {k: v for k, v in query.items() if not k.endswith("_env")}
    out[kind.host] = parts.netloc.rsplit("@", 1)[-1]
    if kind.database:
        out[kind.database] = unquote(path[0]) if path else ""
    if kind.name == "snowflake" and "authenticator" in query:  # written before the auth field
        out["auth"] = "sso"
    if kind.name == "snowflake" and "auth" not in out:
        out["auth"] = "key_pair" if "private_key_path_env" in query or "private_key_env" in query else "password"
    return out


def values(url: str) -> dict[str, str]:
    """Everything a signed-in URL connects with: the shared values, and yours from .env. Raises
    SignInError naming what is missing."""
    kind = kind_of_url(url)
    if kind is None:
        raise SignInError(f"{url.split('://')[0]} is not a kind Murakumo signs in to")
    query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
    out = {f.key: f.default for f in kind.fields}
    out.update(_shared(kind, url))
    for f in kind.asked(out):
        if f.kept == "shared":
            continue
        name = query.get(f"{f.key}_env") or (query.get("private_key_env") if f.key == "private_key_path" else None)
        value = os.environ.get(name, "").strip() if name else ""
        if not value and f.required:
            raise SignInError(f"the {kind.label} {f.label.lower()} is not set ({name}): sign in again in Sources")
        if value:
            out[f.key] = value
    return out


# AWS: a sign-in kept on a source's connection (S3 folders, Amazon MSK), not on its from: line ---------

AWS = Kind(
    "aws",
    "AWS",
    "aws",
    "region",
    None,
    "How this source signs in to AWS, to read its S3 folder or its Amazon MSK cluster.",
    [
        Field(
            "auth",
            "Sign in with",
            choices=[
                ("profile", "A profile (aws configure, or SSO)"),
                ("keys", "Access keys"),
                ("default", "Whatever this computer is signed in with"),
            ],
            default="profile",
            help="A profile is a name in ~/.aws/config; for SSO, “aws sso login --profile NAME” signs it in.",
        ),
        Field("profile", "Profile", "e.g. veripark-dev", kept="yours", when={"auth": ["profile"]}),
        Field("access_key_id", "Access key id", "AKIA…", kept="yours", when={"auth": ["keys"]}),
        Field("secret_access_key", "Secret access key", kept="secret", when={"auth": ["keys"]}),
        Field(
            "session_token",
            "Session token",
            "only for temporary keys",
            kept="secret",
            required=False,
            when={"auth": ["keys"]},
        ),
        Field("region", "Region", "e.g. eu-west-2", required=False),
        Field(
            "role_arn",
            "Role to assume",
            "arn:aws:iam::123456789012:role/reader (optional)",
            required=False,
            help="Signed in as above, then working as this role: for access granted to a role, not to you.",
        ),
    ],
    "",
)


def aws_build(source: str, given: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    """The connection's ``aws`` section (only names of variables, and what is shared) and the .env
    values to keep. A blank secret keeps the one already kept."""
    values = {k: (v or "").strip() for k, v in given.items()}
    auth = values.get("auth") or "profile"
    if auth not in {c for c, _ in AWS.fields[0].choices or []}:
        raise SignInError("Sign in with: choose a profile, access keys, or this computer's sign-in")
    values["auth"] = auth
    if values.get("role_arn") and not re.fullmatch(r"arn:aws[\w-]*:iam::\d{12}:role/[\w+=,.@/-]+", values["role_arn"]):
        raise SignInError("the role is an ARN, such as arn:aws:iam::123456789012:role/reader")
    section: dict[str, str] = {"auth": auth}
    keep: dict[str, str] = {}
    for f in AWS.asked(values):
        if f.key == "auth":
            continue
        value = values.get(f.key, "")
        if f.kept == "shared":
            if value:
                section[f.key] = value
            continue
        name = variable(source, AWS, f.key)
        if value:
            keep[name] = value
        elif f.required and not os.environ.get(name):
            raise SignInError(f"give the {f.label.lower()}")
        if value or os.environ.get(name):
            section[f"{f.key}_env"] = name
    return section, keep


def aws_form(root: Path, source: str, section: dict[str, Any] | None) -> dict[str, Any]:
    values: dict[str, str] = {f.key: f.default for f in AWS.fields}
    stored = secret_file.read(root)
    secrets = {}
    for f in AWS.fields:
        name = variable(source, AWS, f.key)
        if f.kept == "shared":
            values[f.key] = str((section or {}).get(f.key) or f.default)
        elif f.kept == "yours":
            values[f.key] = stored.get(name, "")
        else:
            values[f.key] = ""
            secrets[f.key] = secret_file.status(root, [name])[0]
    return {
        "kind": "aws",
        "label": AWS.label,
        "help": AWS.help,
        "fields": [asdict(f) for f in AWS.fields],
        "values": values,
        "secrets": secrets,
        "signed_in": bool(section),
        "from_environment": False,
        "extra": "aws",
        "install": None if install.installed("boto3") else install.hint("aws"),
    }


__all__ = [
    "AWS",
    "aws_build",
    "aws_form",
    "KINDS",
    "Field",
    "Kind",
    "SignInError",
    "build",
    "form",
    "kind_of_url",
    "signed_in",
    "values",
    "variables",
]
