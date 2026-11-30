"""The canvas API: read and change a project's model over HTTP, through the same edits as the CLI.

Every request loads the project from disk, so changes made in an editor or with the CLI show up
straight away, and every change is saved to the YAML files before the response is sent. The
response to a change is the whole new state, validated, so the canvas never has to guess.

Two people (or a person and their editor) can change the same files, so each state carries a
``revision``: a fingerprint of the model files. A change sent with an ``X-Murakumo-Revision``
header that no longer matches is refused with 409 and the current state, instead of overwriting
what someone else saved.

The server only listens on 127.0.0.1 and only answers requests addressed to localhost, so a web
page in another tab cannot reach it by DNS tricks; changes need a JSON body, which browsers will
not send across sites without the server's consent. Changes that take no body (undo, generate, run
the CI) have no such guard, so every request that is not a read is also refused when the browser
says it comes from another site (its ``Origin`` or ``Sec-Fetch-Site`` header).
"""

from __future__ import annotations

import difflib
import hashlib
import re
import threading
import urllib.parse
from collections.abc import Callable
from contextvars import ContextVar
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID

from fastapi import Body, FastAPI, Header, HTTPException, Request
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from murakumo import __version__, edit
from murakumo import history as history_module
from murakumo import schedules as schedules_module
from murakumo import sources as sources_module
from murakumo.diagnostics import Diagnostic, Level
from murakumo.expressions import check_expression, preview_expression
from murakumo.generate import GENERATED_DIR, INDEX_FILE, compare, generate, write
from murakumo.ir.model import Cardinality, Classification, EntityKind, History, Layer
from murakumo.ir.types import TypeName
from murakumo.lineage import resolve_ref, trace
from murakumo.manifest import MANIFEST_FILE, Warehouse
from murakumo.migrate import MIGRATIONS_DIR, Pending, plan_migration, write_migration
from murakumo.project import MODEL_DIR, Project, load_canvas, load_layout, load_project, save_layout, save_model
from murakumo.validate import validate_project

REVISION_HEADER = "X-Murakumo-Revision"
PREVIEW_HEADER = "X-Murakumo-Preview"  # on an edit: say what it would reach, without saving it
PREVIEW: ContextVar[bool] = ContextVar("preview", default=False)
LOCAL_HOSTS = ["localhost", "127.0.0.1"]
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
UPLOADS_DIR = "data"
UPLOAD_NAME = re.compile(r"^[A-Za-z0-9._-]{1,120}$")
UPLOAD_TYPES = {".csv", ".parquet", ".json", ".jsonl", ".xlsx", ".xls", ".tsv"}
UPLOAD_LIMIT = 2_000_000_000  # 2 GB: a month of NYC taxi trips is 50 MB

Revision = Annotated[str | None, Header(alias=REVISION_HEADER)]
Changes = Annotated[dict[str, Any], Body()]


# Request bodies ---------------------------------------------------------------------------------


class Position(BaseModel):
    x: float
    y: float


class NewEntity(BaseModel):
    name: str
    layer: Layer = Layer.RAW
    kind: EntityKind = EntityKind.TABLE
    source: str | None = None
    domain: str | None = None
    description: str | None = None
    position: Position | None = None


class NewColumn(BaseModel):
    name: str
    type: str
    primary_key: bool = False
    nullable: bool | None = None
    description: str | None = None
    pii: bool = False
    classification: Classification | None = None


class JoinPair(BaseModel):
    from_: str = Field(alias="from")
    to: str


class NewRelationship(BaseModel):
    from_: str = Field(alias="from")
    to: str
    keys: list[JoinPair]
    cardinality: Cardinality = Cardinality.MANY_TO_ONE
    name: str | None = None
    optional: bool = False
    role: str | None = None


class SuggestedRelationship(BaseModel):
    from_entity: str
    from_column: str
    to_entity: str
    to_column: str
    cardinality: Cardinality = Cardinality.MANY_TO_ONE


class AddSuggested(BaseModel):
    relationships: list[SuggestedRelationship] = Field(min_length=1)


class Layout(BaseModel):
    positions: dict[UUID, Position]


class LakehouseBody(BaseModel):
    table_format: str = Field(pattern="^(iceberg|delta|hudi|native)$")
    catalog: str = Field(default="none", pattern="^(polaris|unity|glue|nessie|none)$")
    layers: list[str] = Field(default_factory=lambda: ["marts"])
    storage: str | None = None
    catalog_uri: str | None = None
    warehouse: str | None = None
    external_volume: str | None = None


class AssistantBody(BaseModel):
    enabled: bool | None = None
    model: str | None = Field(default=None, min_length=1, max_length=100, pattern=r"^[\w.:-]+$")
    key_env: str | None = Field(default=None, pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,99}$")


class SuggestBody(BaseModel):
    kind: str = Field(pattern="^(describe|classify|map|draft)$")
    entities: list[str] = Field(default_factory=list)
    entity: str | None = None
    request: str | None = Field(default=None, max_length=4000)


class ApplyBody(BaseModel):
    suggestions: list[dict[str, Any]] = Field(max_length=500)


class DbtImportBody(BaseModel):
    folder: str = Field(min_length=1, max_length=1000)
    dry_run: bool = False


class QueryBody(BaseModel):
    sql: str = Field(min_length=1, max_length=100_000)
    engine: str = Field(default="warehouse", pattern=r"^(warehouse|files|lake|source:[\w.-]{1,100})$")
    environment: str | None = Field(default=None, pattern=r"^[\w-]{1,64}$")
    limit: int = Field(default=1000, ge=1, le=10_000)
    timeout: int = Field(default=30, ge=1, le=600)


class ExploreBody(BaseModel):
    entity: str = Field(min_length=1, max_length=200)
    column: str | None = Field(default=None, max_length=200)
    environment: str | None = Field(default=None, pattern=r"^[\w-]{1,64}$")
    full: bool = False
    wide: bool = False
    only: list[str] | None = Field(default=None, max_length=50)


class FindBody(BaseModel):
    value: str = Field(min_length=1, max_length=500)
    environment: str | None = Field(default=None, pattern=r"^[\w-]{1,64}$")
    every_column: bool = False


class OdcsImportBody(BaseModel):
    path: str = Field(min_length=1, max_length=1000)
    source: str | None = Field(default=None, pattern=r"^[A-Za-z_][\w]{0,99}$")
    dry_run: bool = False


class SettingsBody(BaseModel):
    """What `murakumo config` and murakumo.yaml's switches set; only the fields given change."""

    warehouse: Warehouse | None = None
    orchestrator: str | None = None
    pattern: str | None = None
    python_engine: str | None = Field(default=None, pattern="^(pyspark|polars|none)$")
    plain_sql: bool | None = None
    run_log: bool | None = None
    raw_text: bool | None = None
    base_branch: str | None = Field(default=None, min_length=1, max_length=100, pattern=r"^[\w./-]+$")
    personal_schemas: bool | None = None
    personal_database: str | None = Field(default=None, max_length=255, pattern=r"^[\w.$-]*$")
    environments: list[EnvironmentBody] | None = None
    unknown_members: bool | None = None
    guide: bool | None = None
    masking: dict[str, str] | None = None
    unmasked_roles: list[str] | None = None
    lakehouse: LakehouseBody | None = None
    # Quality: the tools the rules are written for, reconciliation, write-audit-publish, and where
    # data contracts are enforced.
    quality_tools: list[str] | None = None
    reconciliation: bool | None = None
    write_audit_publish: bool | None = None
    contracts_enforce_on: list[str] | None = None

    @field_validator("quality_tools")
    @classmethod
    def _tools(cls, value: list[str] | None) -> list[str] | None:
        if value is not None and set(value) - {"great_expectations", "soda"}:
            raise ValueError("quality tools are great_expectations and soda")
        return value

    @field_validator("contracts_enforce_on")
    @classmethod
    def _enforce(cls, value: list[str] | None) -> list[str] | None:
        if value is not None and set(value) - {"sources", "marts"}:
            raise ValueError("contracts are enforced on sources, marts or both")
        return value


class ExposuresBody(BaseModel):
    exposures: list[dict[str, Any]]


class MetricsBody(BaseModel):
    metrics: list[dict[str, Any]]


class EnvironmentBody(BaseModel):
    name: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    database: str | None = Field(default=None, max_length=255, pattern=r"^[\w.$/-]*$")
    branch: str | None = Field(default=None, max_length=100, pattern=r"^[\w./-]*$")


class BranchBody(BaseModel):
    kind: str = Field(pattern="^(feature|fix|chore|hotfix)$")
    name: str = Field(min_length=1, max_length=80)


class JobBody(BaseModel):
    kind: str
    options: dict[str, Any] = Field(default_factory=dict)


class CopyColumns(BaseModel):
    columns: list[str] = Field(min_length=1)  # entity.column


class BulkChange(BaseModel):
    ids: list[UUID] = Field(min_length=1)
    changes: dict[str, Any]


class BulkRemove(BaseModel):
    ids: list[UUID] = Field(min_length=1)


class Label(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    colour: str = Field(pattern=r"^#[0-9a-fA-F]{6}$")
    description: str | None = None


class Note(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    text: str = ""
    x: int = 0
    y: int = 0
    width: int = Field(default=220, ge=80, le=1200)
    colour: str | None = None
    diagram: str | None = None  # the diagram it was written on; none: shown on "All tables"


class Diagram(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=80)
    entities: list[str] = Field(default_factory=list)


class CanvasSettings(BaseModel):
    """What the canvas draws besides the model: given keys replace what is saved, others stay."""

    label: str | None = None  # what undo calls this change
    collapse_over: int | None = Field(default=None, ge=0, le=500)
    collapsed: dict[str, bool] | None = None
    labels: list[Label] | None = None
    colours: dict[str, str] | None = None
    notes: list[Note] | None = None
    diagrams: list[Diagram] | None = None
    dismissed: list[str] | None = None  # relationship suggestions set aside: "from.column>to.column"


class MappingBody(BaseModel):
    sources: list[str] = Field(default_factory=list)
    expression: str | None = None


class MigrationBody(BaseModel):
    name: str | None = None


class ColumnOrder(BaseModel):
    columns: list[UUID]


class ExpressionBody(BaseModel):
    expression: str
    sources: list[str] = Field(default_factory=list)
    entity: str | None = None  # the entity whose column it calculates


class CalculatedColumn(BaseModel):
    name: str
    expression: str
    type: str | None = None


class NewSource(BaseModel):
    name: str
    kind: str  # database, snowflake, csv, excel, file, openapi or protobuf
    location: str = ""  # an environment variable's name for a database; a path or URL otherwise


class SourceImportBody(BaseModel):
    tables: list[str] | None = None  # schema.table or table; None imports the whole source
    prune: bool = False


class NewSchedule(BaseModel):
    name: str
    cron: str
    select: list[str] = Field(default_factory=list)
    description: str | None = None


class TimezoneBody(BaseModel):
    timezone: str


class StackBody(BaseModel):
    values: dict[str, str]
    why: str | None = Field(default=None, max_length=2000)


class ConnectionBody(BaseModel):
    connection: dict[str, Any] | None  # null takes the connection away
    why: str | None = Field(default=None, max_length=2000)


class RequestBody(BaseModel):
    """A REST request to try: a connection (saved or not) and one of its endpoints."""

    connection: dict[str, Any]
    endpoint: dict[str, Any]


class SecretBody(BaseModel):
    value: str = Field(min_length=1, max_length=20000)


class DynamicsBody(BaseModel):
    """A Dynamics 365 / Dataverse source from four things; the id and secret only when they change."""

    url: str = Field(min_length=1, max_length=500)
    tenant: str = Field(min_length=1, max_length=200)
    client_id: str | None = Field(default=None, max_length=500)
    client_secret: str | None = Field(default=None, max_length=5000)
    why: str | None = Field(default=None, max_length=2000)


class SqlColumnsBody(BaseModel):
    sql: str = Field(min_length=1, max_length=50000)
    entity: str | None = None


class UnpackKey(BaseModel):
    path: list[str] = Field(min_length=1, max_length=10)
    name: str | None = Field(default=None, max_length=200)
    type: str = Field(default="string", max_length=100)


class UnpackBody(BaseModel):
    """Columns to read out of a JSON column in staging; ``pairs`` for a list of name/value pairs."""

    keys: list[UnpackKey] = Field(min_length=1, max_length=500)
    pairs: list[str] | None = Field(default=None, min_length=2, max_length=2)


class SignInBody(BaseModel):
    """A source signed in to a database from the canvas: the kind, and what its form asks for.
    Secrets only when they change: a blank one keeps what is kept."""

    kind: str = Field(min_length=1, max_length=40)
    values: dict[str, str] = Field(default_factory=dict)
    why: str | None = Field(default=None, max_length=2000)


class DynamicsTable(BaseModel):
    entity_set: str = Field(min_length=1, max_length=200)  # what the Web API calls it: accounts
    logical_name: str | None = Field(default=None, max_length=200)  # its own name: account (its id is accountid)


class DynamicsTables(BaseModel):
    tables: list[str | DynamicsTable] = Field(min_length=1, max_length=200)
    why: str | None = Field(default=None, max_length=2000)


class SourceTableBody(BaseModel):
    table: str = Field(min_length=1, max_length=200)  # the raw table's name
    entity_set: str | None = Field(default=None, max_length=200)  # Dynamics: what the Web API calls it
    logical_name: str | None = Field(default=None, max_length=200)
    columns: list[str] = Field(default_factory=list, max_length=2000)  # as the source names them
    why: str | None = Field(default=None, max_length=2000)


class ColumnIds(BaseModel):
    column_ids: list[UUID] = Field(min_length=1, max_length=2000)


class PastedRequest(BaseModel):
    text: str = Field(min_length=1, max_length=20000)


class TableFromRecords(BaseModel):
    source: str
    table: str
    records: list[dict[str, Any]] = Field(max_length=5000)
    path: str | None = None


class DecisionBody(BaseModel):
    what: str = Field(min_length=1, max_length=500)
    why: str | None = Field(default=None, max_length=2000)


class CIBody(BaseModel):
    provider: str = "github"
    deploy: bool = False
    preview: bool = False
    force: bool = False


class CommitBody(BaseModel):
    message: str


class NewDomain(BaseModel):
    name: str
    owner: str | None = None
    description: str | None = None


# State ------------------------------------------------------------------------------------------


def _fingerprint(files: list[Path], root: Path) -> str:
    digest = hashlib.sha1()
    for path in files:
        if path.is_file():
            stat = path.stat()
            digest.update(f"{path.relative_to(root)}:{stat.st_size}:{stat.st_mtime_ns};".encode())
    return digest.hexdigest()[:16]


def revision(root: Path) -> str:
    """A fingerprint of the manifest and every model file: path, size and modification time."""
    return _fingerprint([root / MANIFEST_FILE, *sorted((root / MODEL_DIR).rglob("*"))], root)


def generated_revision(root: Path) -> str:
    """A fingerprint of what was last generated and migrated, to notice `murakumo generate` runs."""
    files = [root / GENERATED_DIR / INDEX_FILE, *sorted((root / MIGRATIONS_DIR).rglob("*"))]
    return _fingerprint(files, root)


def _diagnostic(d: Diagnostic, project: Project | None, root: Path) -> dict[str, Any]:
    entity_id = None
    if project is not None and d.file is not None:
        entity_id = next((str(i) for i, path in project.origins.items() if path == d.file), None)
    file = d.file.relative_to(root) if d.file is not None and d.file.is_relative_to(root) else d.file
    return {
        "level": d.level.value,
        "code": d.code,
        "message": d.message,
        "file": str(file) if file is not None else None,
        "where": d.where,
        "entity_id": entity_id,
        "column_id": _column_of(d, project, entity_id),
        "relationship_id": _relationship_of(d, project),
        "fix": "reverse" if d.code == "MK333" else None,  # one click puts it right
    }


_RELATIONSHIP_WHERE = re.compile(r"^relationships\[([^\]]+)\]")


def _relationship_of(d: Diagnostic, project: Project | None) -> str | None:
    """The relationship a problem is about, from ``relationships[name or index]``."""
    match = _RELATIONSHIP_WHERE.match(d.where or "")
    if project is None or match is None:
        return None
    named = match.group(1)
    rels = project.model.relationships
    found = next((r for r in rels if r.name == named), None)
    if found is None and named.isdigit() and int(named) < len(rels):
        found = rels[int(named)]
    return str(found.id) if found else None


_COLUMN_WHERE = re.compile(r"^(?:attributes|mappings)\[([^\]]+)\]")


def _column_of(d: Diagnostic, project: Project | None, entity_id: str | None) -> str | None:
    """The column a problem is about, from where it was found (``attributes[name]``, ``mappings[name]``),
    so the canvas can mark the column itself."""
    match = _COLUMN_WHERE.match(d.where or "")
    if project is None or entity_id is None or match is None:
        return None
    entity = next((e for e in project.model.entities if str(e.id) == entity_id), None)
    column = entity and next((a for a in entity.attributes if a.name.lower() == match.group(1).lower()), None)
    return str(column.id) if column else None


HISTORIES: dict[Path, history_module.History] = {}  # one undo history per project the server edits


def _added_columns(project: Project) -> dict[str, list[str]]:
    names = project.manifest.conventions.audit_names
    return {
        "raw": ["_ingested_at", "_batch_id"],
        "staging": ["_ingested_at", "_batch_id", "_source_system", "_record_hash"],
        "modelled": [names.get("_loaded_at", "_loaded_at"), names.get("_updated_at", "_updated_at")],
    }


def _staging_names(project: Project) -> dict[str, str]:
    """Each raw table's staging view: what it is read as by everything after it."""
    from murakumo.generate.plan import staging_name

    return {e.name: staging_name(project, e) for e in project.model.entities if e.layer is Layer.RAW}


def state(root: Path) -> dict[str, Any]:
    """Everything the canvas draws: the model, positions, diagnostics and the choices for its forms."""
    result = load_project(root)
    project = result.project
    diagnostics = list(result.diagnostics)
    editable = project is not None and not any(d.level is Level.ERROR for d in diagnostics)
    if project is not None:
        diagnostics += validate_project(project)
    layout = load_layout(root) if project is not None else {}
    sources = sorted(
        {s.name for s in project.model.sources} | {s.name for s in project.manifest.sources} if project else set(),
        key=str.lower,
    )
    return {
        "version": __version__,
        "revision": revision(root),
        "project": project.manifest.project.name if project else root.name,
        "editable": editable,
        "model": project.model.model_dump(mode="json", by_alias=True) if project else None,
        "layout": {str(k): {"x": x, "y": y} for k, (x, y) in layout.items()},
        "canvas": load_canvas(root) if project is not None else {},
        "staging": _staging_names(project) if project else {},
        # The columns Murakumo adds itself, by layer, so the canvas can show them
        "added_columns": _added_columns(project) if project else {},
        "sources": sources_module.list_sources(project) if project else [],
        "orchestration": schedules_module.summary(project) if project else None,
        "domains": [
            {**d.model_dump(), "entities": len(edit.domain_usage(project, d.name))}
            for d in (project.manifest.project.domains if project else [])
        ],
        "diagnostics": [_diagnostic(d, project, root) for d in diagnostics],
        "history": HISTORIES[root].summary() if root in HISTORIES else {"undo": None, "redo": None},
        "environments": {
            "personal": project.manifest.collaboration.personal_environment if project else "personal",
            "shared": project.manifest.targets.names if project else [],
        },
        "choices": {
            "sources": sources,
            "layers": [v.value for v in Layer],
            "kinds": [v.value for v in EntityKind],
            "histories": [v.value for v in History],
            "cardinalities": [v.value for v in Cardinality],
            "classifications": [v.value for v in Classification],
            "types": [v.value for v in TypeName],
        },
    }


# Generated code -------------------------------------------------------------------------------


def _blocked(root: Path) -> tuple[Project | None, str | None]:
    """The project, if it can be generated; otherwise why not."""
    result = load_project(root)
    project = result.project
    if project is None or any(d.level is Level.ERROR for d in result.diagnostics):
        return None, "Some model files did not load; fix them first."
    if any(d.level is Level.ERROR for d in validate_project(project)):
        return project, "The model has errors; fix them to see the generated code."
    return project, None


def _migration(pending: Pending) -> dict[str, Any] | None:
    if not pending.changes and not pending.baseline:
        return None
    return {
        "number": pending.number,
        "file": f"{MIGRATIONS_DIR}/{pending.warehouse.value}/{pending.file_name}",
        "baseline": pending.baseline,
        "changes": [{"summary": c.summary, "destructive": c.destructive} for c in pending.changes],
        "sql": pending.sql,
    }


def generated(root: Path, warehouse: Warehouse | None = None) -> dict[str, Any]:
    """What `murakumo generate` would write, compared with generated/, and the next migration."""
    project, blocked = _blocked(root)
    chosen = Warehouse(warehouse or (project.manifest.targets.warehouse.type if project else Warehouse.DUCKDB))
    summary: dict[str, Any] = {
        "warehouse": chosen.value,
        "revision": generated_revision(root),
        "blocked": blocked,
        "diagnostics": [],
        "files": [],
        "migration": None,
        "notes": [],
    }
    if project is None or blocked:
        return summary
    output = generate(project, chosen)
    changes = compare(output, root)
    status = {p: "added" for p in changes.added} | {p: "changed" for p in changes.changed}
    files = [
        {
            "path": path,
            "status": status.get(path, "unchanged"),
            "entities": [str(i) for i in output.owners.get(path, [])],
            "edited_by_hand": path in changes.edited_by_hand,
        }
        for path in output.files
    ]
    files += [{"path": p, "status": "removed", "entities": [], "edited_by_hand": False} for p in changes.removed]
    summary["files"] = sorted(files, key=lambda f: f["path"])
    summary["diagnostics"] = [_diagnostic(d, project, root) for d in output.diagnostics]
    pending = plan_migration(project, chosen)
    summary["migration"] = _migration(pending)
    summary["notes"] = pending.notes
    return summary


def _diff(before: str, after: str, path: str) -> str:
    lines = difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True), f"a/{path}", f"b/{path}", n=3
    )
    return "".join(lines)


# App --------------------------------------------------------------------------------------------


def canvas_files() -> Path | None:
    """The built canvas: packaged next to this module, or the repository's apps/canvas/dist."""
    here = Path(__file__).resolve().parent
    for folder in (here / "web", here.parents[3] / "apps" / "canvas" / "dist" if len(here.parents) > 3 else None):
        if folder is not None and (folder / "index.html").is_file():
            return folder
    return None


class _CanvasFiles(StaticFiles):
    """The built canvas. The page is checked for a newer one each time it opens, so an upgraded
    Murakumo shows its new canvas at once; the files it loads have their content in their names
    (index-<hash>.js), so they are kept."""

    def file_response(self, full_path, stat_result, scope, status_code=200):  # type: ignore[override]
        response = super().file_response(full_path, stat_result, scope, status_code)
        if str(full_path).endswith(".html"):
            response.headers["Cache-Control"] = "no-cache"
        elif "/assets/" in str(full_path).replace("\\", "/"):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


def create_app(root: Path, static: Path | None = None) -> FastAPI:
    root = root.resolve()
    lock = threading.Lock()  # one change at a time: load, edit, save
    history = HISTORIES.setdefault(root, history_module.History())
    app = FastAPI(
        title="Murakumo canvas API", version=__version__, docs_url="/api/docs", openapi_url="/api/openapi.json"
    )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=LOCAL_HOSTS)

    @app.middleware("http")
    async def same_site_only(request, call_next):
        """Refuse a change sent by a page on another site. A browser names the page's site in
        ``Origin`` on every cross-origin request that is not a read; curl and scripts send neither
        header, and are let through."""
        if request.method not in SAFE_METHODS:
            origin = request.headers.get("origin")
            foreign = origin is not None and urllib.parse.urlsplit(origin).hostname not in LOCAL_HOSTS
            if foreign or request.headers.get("sec-fetch-site") == "cross-site":
                return JSONResponse({"message": "changes are only accepted from the canvas itself"}, status_code=403)
        return await call_next(request)

    @app.middleware("http")
    async def security_headers(request, call_next):
        """No other site may show the canvas in a frame (and trick clicks into it), sniff its
        responses as another type, or learn its address from a link."""
        response = await call_next(request)
        response.headers.setdefault(
            "Content-Security-Policy", "frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'self'"
        )
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        response.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
        return response

    @app.middleware("http")
    async def preview_header(request, call_next):
        token = PREVIEW.set(request.headers.get(PREVIEW_HEADER) == "1")
        try:
            return await call_next(request)
        finally:
            PREVIEW.reset(token)

    def change(
        action: Callable[[Project], Any], expected: str | None, prune: bool = False, previewable: bool = False
    ) -> dict[str, Any]:
        with lock:
            if expected and expected != revision(root):
                raise HTTPException(
                    409, {"message": "the model changed on disk; showing the latest", "state": state(root)}
                )
            result = load_project(root)
            project = result.project
            if project is None or any(d.level is Level.ERROR for d in result.diagnostics):
                raise HTTPException(
                    409, {"message": "fix the errors in the model files before editing", "state": state(root)}
                )
            before = history_module.take(root)
            old_model, old_manifest = project.model.model_copy(deep=True), project.manifest.model_copy(deep=True)
            try:
                placed = action(project)
            except edit.EditError as exc:
                raise HTTPException(400, {"message": str(exc)}) from None
            if previewable and PREVIEW.get():
                # Asked what the edit would reach: answer from memory, and save nothing.
                from murakumo.impact import report

                before = load_project(root).project.model
                return {"preview": report(project, before, project.model).as_dict()}
            positions = load_layout(root)
            if isinstance(placed, dict):  # an action that adds an entity may say where to draw it
                positions.update(placed)
            save_model(project, prune=prune)
            save_layout(project, positions)  # drops the positions of removed entities
            history.record(
                history_module.label(old_model, project.model, old_manifest, project.manifest),
                before,
                history_module.take(root),
            )
            return state(root)

    def entity_name(project: Project, entity_id: UUID) -> str:
        entity = next((e for e in project.model.entities if e.id == entity_id), None)
        if entity is None:
            raise edit.EditError(f"entity {entity_id} does not exist")
        return entity.name

    def column_name(project: Project, entity_id: UUID, column_id: UUID) -> str:
        entity = project.model.entity(entity_name(project, entity_id))
        column = next((a for a in entity.attributes if a.id == column_id), None)
        if column is None:
            raise edit.EditError(f"{entity.name} has no column {column_id}")
        return column.name

    @app.exception_handler(HTTPException)
    def _error(_request, exc: HTTPException) -> JSONResponse:
        detail = exc.detail if isinstance(exc.detail, dict) else {"message": str(exc.detail)}
        return JSONResponse(detail, status_code=exc.status_code)

    @app.get("/api/state")
    def get_state() -> dict[str, Any]:
        return state(root)

    @app.get("/api/revision")
    def get_revision() -> dict[str, str]:
        """Cheap to poll: the canvas reloads the state, or the generated code, when these change."""
        return {"revision": revision(root), "generated": generated_revision(root)}

    @app.get("/api/generated")
    def get_generated(warehouse: Warehouse | None = None) -> dict[str, Any]:
        return generated(root, warehouse)

    @app.get("/api/generated/file")
    def get_generated_file(path: str, warehouse: Warehouse | None = None) -> dict[str, Any]:
        """One file as it would be generated, and its diff against what is in generated/."""
        project, blocked = _blocked(root)
        if project is None or blocked:
            raise HTTPException(409, {"message": blocked})
        output = generate(project, warehouse)
        folder = (root / GENERATED_DIR).resolve()
        on_disk = (folder / path).resolve()
        if not on_disk.is_relative_to(folder):
            raise HTTPException(400, {"message": "not a generated file"})
        before = on_disk.read_text(encoding="utf-8") if on_disk.is_file() else ""
        after = output.files.get(path)
        if after is None and not before:
            raise HTTPException(404, {"message": f"{path} is not generated"})
        return {"path": path, "content": after, "diff": _diff(before, after or "", path)}

    @app.get("/api/entities/{entity_id}/code")
    def get_entity_code(entity_id: UUID, warehouse: Warehouse | None = None) -> dict[str, Any]:
        """The dbt SQL generated for one entity, and its table's DDL."""
        project, blocked = _blocked(root)
        if project is None or blocked:
            return {"blocked": blocked, "files": [], "ddl": None}
        output = generate(project, warehouse)
        changes = compare(output, root)
        status = {p: "added" for p in changes.added} | {p: "changed" for p in changes.changed}
        files = [
            {"path": path, "status": status.get(path, "unchanged"), "content": output.files[path]}
            for path, owners in output.owners.items()
            if entity_id in owners and path.endswith(".sql") and path.startswith("dbt/")
        ]
        return {"blocked": None, "files": files, "ddl": output.ddl.get(entity_id)}

    @app.post("/api/generate")
    def post_generate(warehouse: Warehouse | None = None) -> dict[str, Any]:
        """Write generated/, as `murakumo generate` does."""
        with lock:
            project, blocked = _blocked(root)
            if project is None or blocked:
                raise HTTPException(409, {"message": blocked})
            write(generate(project, warehouse), root)
            return generated(root, warehouse)

    @app.post("/api/migrations")
    def post_migration(body: MigrationBody, warehouse: Warehouse | None = None) -> dict[str, Any]:
        """Write the next migration, as `murakumo migrate` does."""
        with lock:
            project, blocked = _blocked(root)
            if project is None or blocked:
                raise HTTPException(409, {"message": blocked})
            pending = plan_migration(project, warehouse)
            if write_migration(project, pending, body.name) is None:
                raise HTTPException(409, {"message": "nothing has changed since the last migration"})
            return generated(root, warehouse)

    @app.put("/api/entities/{entity_id}/mappings/{column_id}")
    def put_mapping(entity_id: UUID, column_id: UUID, body: MappingBody, rev: Revision = None) -> dict[str, Any]:
        def action(project: Project) -> None:
            entity, column = entity_name(project, entity_id), column_name(project, entity_id, column_id)
            edit.set_mapping(project, entity, column, body.sources, body.expression)

        return change(action, rev)

    @app.post("/api/entities")
    def add_entity(body: NewEntity, rev: Revision = None) -> dict[str, Any]:
        def action(project: Project) -> dict[UUID, tuple[int, int]]:
            entity = edit.add_entity(
                project, body.name, body.layer, body.kind, body.source, body.domain, body.description
            )
            return {entity.id: (round(body.position.x), round(body.position.y))} if body.position else {}

        return change(action, rev)

    @app.patch("/api/entities/{entity_id}")
    def update_entity(entity_id: UUID, body: Changes, rev: Revision = None) -> dict[str, Any]:
        def action(project: Project) -> None:
            name = entity_name(project, entity_id)
            changes = dict(body)
            new_name = changes.pop("name", None)
            if changes:
                edit.update_entity(project, name, changes)
            if new_name and new_name != name:
                edit.rename_entity(project, name, new_name)

        return change(action, rev, prune=True, previewable=True)

    @app.patch("/api/entities")
    def update_entities(body: BulkChange, rev: Revision = None) -> dict[str, Any]:
        """The same change (domain, layer...) to several tables at once: one change, one undo."""
        if "name" in body.changes:
            raise HTTPException(400, {"message": "rename tables one at a time"})

        def action(project: Project) -> None:
            for name in [entity_name(project, i) for i in body.ids]:
                edit.update_entity(project, name, dict(body.changes))

        return change(action, rev, prune=True, previewable=True)

    @app.post("/api/entities/remove")
    def remove_entities(body: BulkRemove, rev: Revision = None) -> dict[str, Any]:
        def action(project: Project) -> None:
            for name in [entity_name(project, i) for i in body.ids]:
                edit.remove_entity(project, name)

        return change(action, rev, prune=True, previewable=True)

    @app.delete("/api/entities/{entity_id}")
    def remove_entity(entity_id: UUID, rev: Revision = None) -> dict[str, Any]:
        return change(lambda p: edit.remove_entity(p, entity_name(p, entity_id)), rev, prune=True, previewable=True)

    @app.post("/api/entities/{entity_id}/columns/copy")
    def copy_columns(entity_id: UUID, body: CopyColumns, rev: Revision = None) -> dict[str, Any]:
        """Bring in columns of other tables: same names, types, descriptions and keys' nullability,
        each mapped to where it comes from (raw tables are loaded, not mapped). One change, one undo."""

        def action(project: Project) -> None:
            name = entity_name(project, entity_id)
            target = project.model.entity(name)
            have = {a.name.lower() for a in target.attributes}
            for ref in body.columns:
                source_entity, _, column_name = ref.partition(".")
                source = project.model.entity(source_entity)
                if source is None:
                    raise edit.EditError(f"there is no table {source_entity}")
                column = next((a for a in source.attributes if a.name.lower() == column_name.lower()), None)
                if column is None:
                    raise edit.EditError(f"{source_entity} has no column {column_name}")
                if column.name.lower() in have:
                    continue
                have.add(column.name.lower())
                edit.add_column(
                    project, name, column.name, str(column.type), False, None, column.description, column.pii, None
                )
                if target.layer.value != "raw":
                    edit.set_mapping(project, name, column.name, [f"{source.name}.{column.name}"])

        return change(action, rev)

    @app.post("/api/entities/{entity_id}/columns")
    def add_column(entity_id: UUID, body: NewColumn, rev: Revision = None) -> dict[str, Any]:
        def action(project: Project) -> None:
            edit.add_column(
                project,
                entity_name(project, entity_id),
                body.name,
                body.type,
                body.primary_key,
                body.nullable,
                body.description,
                body.pii,
                body.classification,
            )

        return change(action, rev)

    @app.patch("/api/entities/{entity_id}/columns/{column_id}")
    def update_column(entity_id: UUID, column_id: UUID, body: Changes, rev: Revision = None) -> dict[str, Any]:
        def action(project: Project) -> None:
            entity, column = entity_name(project, entity_id), column_name(project, entity_id, column_id)
            changes = dict(body)
            new_name = changes.pop("name", None)
            if changes:
                edit.update_column(project, entity, column, changes)
            if new_name and new_name != column:
                edit.rename_column(project, entity, column, new_name)

        return change(action, rev, previewable=True)

    @app.put("/api/entities/{entity_id}/columns/order")
    def put_column_order(entity_id: UUID, body: ColumnOrder, rev: Revision = None) -> dict[str, Any]:
        def action(project: Project) -> None:
            names = [column_name(project, entity_id, column_id) for column_id in body.columns]
            edit.order_columns(project, entity_name(project, entity_id), names)

        return change(action, rev)

    @app.delete("/api/entities/{entity_id}/columns/{column_id}")
    def remove_column(entity_id: UUID, column_id: UUID, rev: Revision = None) -> dict[str, Any]:
        def action(project: Project) -> None:
            edit.remove_column(project, entity_name(project, entity_id), column_name(project, entity_id, column_id))

        return change(action, rev, previewable=True)

    @app.post("/api/entities/{entity_id}/columns/remove")
    def remove_columns(entity_id: UUID, body: ColumnIds, rev: Revision = None) -> dict[str, Any]:
        """Remove several columns at once, as one change that one undo takes back."""

        from murakumo import source_tables

        removed_from: list[str] = []

        def action(project: Project) -> None:
            table = entity_name(project, entity_id)
            names = [column_name(project, entity_id, c) for c in body.column_ids]
            if len(names) >= len(project.model.entity(table).attributes):  # type: ignore[union-attr]
                raise edit.EditError(f"{table} keeps at least one column")
            for column in names:
                edit.remove_column(project, table, column)
            removed_from.append(table)

        changed = change(action, rev, previewable=True)
        if removed_from and "preview" not in changed:  # and stop fetching them
            following = source_tables.fetched_columns(loaded(), removed_from[0])
            if following:
                with lock:
                    save_connection(
                        following[0], following[1], f"Stop fetching the columns removed from {removed_from[0]}"
                    )
                changed = state(root)
        return changed

    @app.post("/api/relationships")
    def add_relationship(body: NewRelationship, rev: Revision = None) -> dict[str, Any]:
        def action(project: Project) -> None:
            keys = [(k.from_, k.to) for k in body.keys]
            edit.add_relationship(
                project, body.from_, body.to, keys, body.cardinality, body.name, body.optional, body.role
            )

        return change(action, rev)

    @app.post("/api/queries/columns")
    def query_columns(body: SqlColumnsBody) -> dict[str, Any]:
        """The columns a table's SQL gives, with their types, from the query alone (no data read)."""
        from murakumo import queries

        try:
            return {"columns": queries.columns(loaded(), body.sql, body.entity)}
        except queries.QueryError as exc:
            raise HTTPException(400, {"message": str(exc)}) from None

    @app.post("/api/entities/{entity}/sql/columns")
    def take_query_columns(entity: str, rev: Revision = None) -> dict[str, Any]:
        """Give a table written as SQL the columns its query gives that it lacks, as one change."""
        from murakumo import queries

        added: list[str] = []

        def action(project: Project) -> None:
            found = project.model.entity(entity)
            if found is None:
                raise edit.EditError(f"no table {entity}")
            try:
                added.extend(queries.take_columns(project, found))
            except queries.QueryError as exc:
                raise edit.EditError(str(exc)) from None

        return {**change(action, rev), "added": added}

    @app.get("/api/entities/{entity}/columns/{column}/json")
    def get_json_keys(entity: str, column: str, environment: str | None = None) -> dict[str, Any]:
        """What a JSON column holds, from a sample of the loaded table: its keys (or the names of
        its name/value pairs), with a column name, a type and examples for each."""
        from murakumo import unpack

        try:
            return unpack.keys(loaded(), entity, column, environment)
        except unpack.UnpackError as exc:
            raise HTTPException(400, {"message": str(exc)}) from None

    @app.post("/api/entities/{entity}/columns/{column}/unpack")
    def post_unpack(entity: str, column: str, body: UnpackBody, rev: Revision = None) -> dict[str, Any]:
        """Add columns read out of a JSON column in staging, as one change."""
        from murakumo import unpack

        added: list[str] = []

        def action(project: Project) -> None:
            try:
                added.extend(unpack.add(project, entity, column, [k.model_dump() for k in body.keys], body.pairs))
            except (unpack.UnpackError, ValueError) as exc:
                raise edit.EditError(str(exc)) from None

        return {**change(action, rev), "added": added}

    @app.get("/api/relationships/suggested")
    def get_suggested_relationships(entity: str | None = None, environment: str | None = None) -> dict[str, Any]:
        """Relationships the model does not have yet, from the source's own definitions (Dynamics)
        and from names, each checked on the loaded data."""
        from murakumo import suggest_relationships

        return suggest_relationships.suggest(loaded(), environment, entity)

    @app.post("/api/relationships/suggested")
    def add_suggested_relationships(body: AddSuggested, rev: Revision = None) -> dict[str, Any]:
        """Add the chosen suggestions, all as one change (one undo takes them back)."""
        from murakumo import suggest_relationships

        chosen = [r.model_dump(mode="json") for r in body.relationships]
        return change(lambda project: suggest_relationships.add(project, chosen), rev)

    @app.patch("/api/relationships/{relationship_id}")
    def update_relationship(relationship_id: UUID, body: Changes, rev: Revision = None) -> dict[str, Any]:
        return change(lambda p: edit.update_relationship(p, relationship_id, body), rev, previewable=True)

    @app.put("/api/conventions/case")
    def set_naming_case(body: dict[str, str], rev: Revision = None) -> dict[str, Any]:
        """How names are checked: snake_case, or kept as written (PascalCase and the like)."""
        from murakumo.manifest_edit import write_section

        style = body.get("case")
        if style not in ("snake", "preserve"):
            raise HTTPException(400, {"message": "case is snake or preserve"})
        with lock:
            current = loaded().manifest.conventions.model_dump(exclude_defaults=True)
            write_section(root, ("conventions",), {**current, "case": style})
        return state(root)

    @app.post("/api/relationships/{relationship_id}/reverse")
    def reverse_relationship(relationship_id: UUID, rev: Revision = None) -> dict[str, Any]:
        """Draw it the other way round (many to one when it now points at a key)."""
        return change(lambda p: edit.reverse_relationship(p, relationship_id), rev)

    @app.delete("/api/relationships/{relationship_id}")
    def remove_relationship(relationship_id: UUID, rev: Revision = None) -> dict[str, Any]:
        return change(lambda p: edit.remove_relationship(p, relationship_id), rev, previewable=True)

    from murakumo import ci as ci_module

    checks = ci_module.Runner(root)

    @app.get("/api/ci")
    def get_ci(provider: str = "github", deploy: bool = False, preview: bool = False) -> dict[str, Any]:
        """The CI file: there, as Murakumo would write it, or changed; and the last local run of its checks."""
        project, _ = _blocked(root)
        if project is None:
            raise HTTPException(409, {"message": "the project did not load"})
        try:
            return {**ci_module.status(project, provider, deploy, preview), "run": checks.run.as_dict()}
        except ci_module.CIError as exc:
            raise HTTPException(400, {"message": str(exc)}) from None

    @app.post("/api/ci")
    def post_ci(body: CIBody) -> dict[str, Any]:
        """Write the CI file at the repository root. A file with changes of its own needs force."""
        with lock:
            project, _ = _blocked(root)
            if project is None:
                raise HTTPException(409, {"message": "the project did not load"})
            try:
                written = ci_module.write(project, body.provider, body.deploy, body.force, body.preview)
                return {**written, "run": checks.run.as_dict()}
            except ci_module.CIError as exc:
                raise HTTPException(409, {"message": str(exc)}) from None

    def settings() -> dict[str, Any]:
        from murakumo.manifest import ModellingPattern, Orchestrator

        project, _ = _blocked(root)
        if project is None:
            raise HTTPException(409, {"message": "the project did not load"})
        m = project.manifest
        return {
            "warehouse": m.targets.warehouse.type.value,
            "orchestrator": m.generation.orchestrator.value,
            "pattern": m.modelling.pattern.value,
            "python_engine": m.generation.python_engine,
            "plain_sql": m.generation.plain_sql,
            "run_log": m.quality.run_log,
            "raw_text": m.modelling.raw_columns == "text",
            "base_branch": m.collaboration.base_branch,
            "personal_schemas": m.collaboration.personal_schemas,
            "personal_database": m.collaboration.personal_database,
            "environments": [e.model_dump() for e in m.targets.environments],
            "unknown_members": m.modelling.unknown_members,
            "guide": m.generation.guide,
            "masking": m.governance.masking,
            "unmasked_roles": m.governance.unmasked_roles,
            "quality_tools": sorted(set(m.quality.framework) - {"dbt_tests"}),
            "reconciliation": m.quality.reconciliation,
            "write_audit_publish": m.quality.write_audit_publish,
            "contracts_enforce_on": m.contracts.enforce_on,
            "lakehouse": (
                m.targets.lakehouse.model_dump(
                    mode="json",
                    include={
                        "table_format",
                        "catalog",
                        "layers",
                        "storage",
                        "catalog_uri",
                        "warehouse",
                        "external_volume",
                    },
                )
                if m.targets.lakehouse
                else None
            ),
            "choices": {
                "warehouses": [w.value for w in Warehouse],
                "orchestrators": [o.value for o in Orchestrator],
                "patterns": [p.value for p in ModellingPattern],
                "python_engines": ["none", "polars", "pyspark"],
            },
        }

    @app.get("/api/settings")
    def get_settings() -> dict[str, Any]:
        return settings()

    @app.put("/api/settings")
    def put_settings(body: SettingsBody) -> dict[str, Any]:
        """Change the project's settings in murakumo.yaml, keeping its comments; undoable."""
        from murakumo.manifest import ModellingPattern, Orchestrator
        from murakumo.manifest_edit import ManifestEditError, write_section
        from murakumo.scaffold import configure_project

        given = body.model_dump(exclude_unset=True)
        with lock:
            before = history_module.take(root)
            try:
                changed = configure_project(
                    root,
                    body.warehouse,
                    Orchestrator(body.orchestrator) if body.orchestrator else None,
                    ModellingPattern(body.pattern) if body.pattern else None,
                )
                paths = {
                    "python_engine": ("generation", "python_engine"),
                    "plain_sql": ("generation", "plain_sql"),
                    "run_log": ("quality", "run_log"),
                    "base_branch": ("collaboration", "base_branch"),
                    "personal_schemas": ("collaboration", "personal_schemas"),
                    "personal_database": ("collaboration", "personal_database"),
                    "unknown_members": ("modelling", "unknown_members"),
                    "guide": ("generation", "guide"),
                    "masking": ("governance", "masking"),
                    "unmasked_roles": ("governance", "unmasked_roles"),
                    "reconciliation": ("quality", "reconciliation"),
                    "write_audit_publish": ("quality", "write_audit_publish"),
                    "contracts_enforce_on": ("contracts", "enforce_on"),
                }
                current = settings()

                def current_tools() -> list[str]:
                    return list(current["quality_tools"])

                if "quality_tools" in given and given["quality_tools"] is not None:
                    tools = sorted(set(given["quality_tools"]))
                    if tools != current_tools():
                        framework = ["dbt_tests", *tools]
                        try:
                            write_section(root, ("quality", "framework"), framework)
                        except ManifestEditError:
                            write_section(root, ("quality",), {"framework": framework})
                        shown = [", ".join(t) or "dbt only" for t in (current_tools(), tools)]
                        changed.append(f"quality tools: {shown[0]} → {shown[1]}")

                if "raw_text" in given and given["raw_text"] is not None and given["raw_text"] != current["raw_text"]:
                    value = "text" if given["raw_text"] else "typed"
                    write_section(root, ("modelling", "raw_columns"), value)
                    changed.append(f"raw columns: {'text' if current['raw_text'] else 'typed'} → {value}")
                for key, path in paths.items():
                    if key in given and given[key] is not None and given[key] != current[key]:
                        try:
                            write_section(root, path, given[key])
                        except ManifestEditError:  # no such section yet: add it, with just this key
                            write_section(root, path[:1], {path[1]: given[key]})
                        changed.append(f"{key.replace('_', ' ')}: {current[key]} → {given[key]}")
                if body.lakehouse is not None:
                    wanted = {k: v for k, v in body.lakehouse.model_dump().items() if v not in (None, "")}
                    if wanted != {k: v for k, v in (current["lakehouse"] or {}).items() if v not in (None, "")}:
                        write_section(root, ("targets", "lakehouse"), wanted)
                        changed.append(f"lakehouse: {wanted['table_format']} ({', '.join(wanted['layers'])})")
                if body.environments is not None:
                    wanted = [
                        {k: v for k, v in e.model_dump().items() if v not in (None, "")} for e in body.environments
                    ]
                    if wanted != [{k: v for k, v in e.items() if v not in (None, "")} for e in current["environments"]]:
                        write_section(root, ("targets", "environments"), wanted)
                        changed.append("environments: " + ", ".join(e["name"] for e in wanted))
            except (ValueError, ManifestEditError) as exc:
                raise HTTPException(400, {"message": str(exc)}) from None
            if changed:
                history.record("settings: " + "; ".join(changed), before, history_module.take(root))
            return {**settings(), "changed": changed, "state": state(root)}

    # The stack, the sources' connections, and the decisions log -----------------------------------

    from murakumo import stack as stack_module

    def loaded() -> Project:
        project, _ = _blocked(root)
        if project is None:
            raise HTTPException(409, {"message": "the project did not load"})
        return project

    def stack_state(project: Project) -> dict[str, Any]:
        from murakumo.generate.ingestion import connected

        values = stack_module.current(project)
        return {
            "parts": [
                {
                    "key": p.key,
                    "title": p.title,
                    "question": p.question,
                    "value": values[p.key],
                    "options": [{"value": v, "label": label} for v, label in p.options.items()],
                }
                for p in stack_module.PARTS
            ],
            "problems": [{"level": lv, "part": part, "message": m} for lv, part, m in stack_module.check(project)],
            "sources": [
                {
                    "name": d.name,
                    "connection": d.connection.model_dump(exclude_none=True) if d.connection else None,
                    "tables": d.tables(),
                }
                for d in project.manifest.sources
            ],
            "connected": [d.name for d in connected(project)],
            "environments": project.manifest.targets.names,
            "decisions": stack_module.decisions(root),
        }

    @app.get("/api/stack")
    def get_stack() -> dict[str, Any]:
        return stack_state(loaded())

    @app.put("/api/stack")
    def put_stack(body: StackBody) -> dict[str, Any]:
        """Change parts of the stack (`murakumo stack set`), each recorded in the decisions log; undoable."""
        with lock:
            project = loaded()
            before = history_module.take(root)
            try:
                changed = stack_module.set_parts(project, body.values, body.why)
            except stack_module.StackError as exc:
                raise HTTPException(400, {"message": str(exc)}) from None
            if changed:
                history.record("stack: " + "; ".join(changed), before, history_module.take(root))
            return {**stack_state(loaded()), "changed": changed, "state": state(root)}

    @app.put("/api/sources/{name}/connection")
    def put_connection(name: str, body: ConnectionBody) -> dict[str, Any]:
        """Say how a source's data is fetched (`murakumo source connect`), or stop fetching it."""
        from murakumo.manifest import SourceDeclaration

        existing = current_connection(name) or {}
        if body.connection is not None and "aws" not in body.connection and existing.get("aws"):
            # The AWS sign-in is set on its own: saving the rest of the form keeps it.
            if existing.get("kind") == body.connection.get("kind"):
                body.connection = {**body.connection, "aws": existing["aws"]}
        if body.connection is not None:
            try:
                SourceDeclaration.model_validate({"name": name, "connection": body.connection})
            except ValueError as exc:
                errors = exc.errors() if hasattr(exc, "errors") else [{"loc": (), "msg": str(exc)}]
                kinds = {"rest", "sftp", "database", "files", "protobuf", "kafka"}
                where = ".".join(str(x) for x in errors[0]["loc"][1:] if str(x) not in kinds)
                message = errors[0]["msg"].removeprefix("Value error, ")
                raise HTTPException(400, {"message": f"{where}: {message}" if where else message}) from None
        with lock:
            project = loaded()
            before = history_module.take(root)
            try:
                what = stack_module.set_connection(project, name, body.connection, body.why)
            except stack_module.StackError as exc:
                raise HTTPException(400, {"message": str(exc)}) from None
            history.record(what, before, history_module.take(root))
            return {**stack_state(loaded()), "changed": [what], "state": state(root)}

    @app.post("/api/sources/request")
    def try_request(body: RequestBody) -> dict[str, Any]:
        """Send one request (its first page) and show what came back, as the extract code would send it.
        Secrets come from this machine's environment variables, as in a run."""
        from murakumo import ingest
        from murakumo.manifest import Endpoint, RestConnection

        try:
            connection = RestConnection.model_validate({**body.connection, "endpoints": []}).model_dump(
                exclude_none=True
            )
            endpoint = Endpoint.model_validate(body.endpoint).model_dump(exclude_none=True)
        except ValueError as exc:
            raise HTTPException(400, {"message": " ".join(str(exc).split())[:300]}) from None
        try:
            return ingest.preview(connection, endpoint)
        except ingest.IngestError as exc:
            raise HTTPException(400, {"message": str(exc)}) from None

    # Secrets: kept in the project's .env (gitignored), never sent back -------------------------------

    def connection_secrets(project: Project) -> list[str]:
        """The variables the connections read their secrets from."""
        names: list[str] = []
        for declaration in project.manifest.sources:
            c = declaration.connection
            if c is None:
                continue
            data = c.model_dump(exclude_none=True)
            for holder in (data, data.get("auth") or {}):
                names += [str(v) for k, v in holder.items() if k.endswith("_env") or (k == "env" and v)]
        return names

    @app.get("/api/secrets")
    def get_secrets(names: str | None = None) -> dict[str, Any]:
        """Whether each secret is set, and where (the project's .env or the environment). Never a value."""
        from murakumo import secret_file

        wanted = [n for n in (names or "").split(",") if n] or connection_secrets(loaded())
        return {"secrets": secret_file.status(root, wanted), "file": secret_file.FILE}

    @app.put("/api/secrets/{name}")
    def put_secret(name: str, body: SecretBody) -> dict[str, Any]:
        """Keep a secret in the project's .env (added to .gitignore), and use it from now on."""
        from murakumo import secret_file

        try:
            with lock:
                secret_file.save(root, name, body.value)
        except secret_file.SecretError as exc:
            raise HTTPException(400, {"message": str(exc)}) from None
        return {"secrets": secret_file.status(root, [name])}

    @app.delete("/api/secrets/{name}")
    def delete_secret(name: str) -> dict[str, Any]:
        from murakumo import secret_file

        with lock:
            removed = secret_file.remove(root, name)
        return {"removed": removed, "secrets": secret_file.status(root, [name])}

    # Microsoft Dynamics 365 / Dataverse ---------------------------------------------------------------

    def save_connection(name: str, connection: dict[str, Any], why: str | None) -> str:
        from murakumo.manifest import SourceDeclaration

        SourceDeclaration.model_validate({"name": name, "connection": connection})
        project = loaded()
        before = history_module.take(root)
        what = stack_module.set_connection(project, name, connection, why)
        history.record(what, before, history_module.take(root))
        return what

    def current_connection(name: str) -> dict[str, Any] | None:
        declaration = next((d for d in loaded().manifest.sources if d.name.lower() == name.lower()), None)
        if declaration is None or declaration.connection is None:
            return None
        return declaration.connection.model_dump(exclude_none=True)

    @app.get("/api/sources/{name}/dynamics")
    def get_dynamics(name: str) -> dict[str, Any]:
        """A Dynamics source's URL and tenant, and whether its client id and secret are set."""
        from murakumo import dynamics, secret_file

        connection = current_connection(name)
        client_id, client_secret = dynamics.variables(name)
        settings = dynamics.settings_of(connection) if dynamics.is_dynamics(connection) else {"url": "", "tenant": ""}
        tables = [e["table"] for e in (connection or {}).get("endpoints", [])] if settings["url"] else []
        return {
            **settings,
            "secrets": secret_file.status(root, [client_id, client_secret]),
            "tables": tables,
        }

    @app.post("/api/sources/{name}/dynamics")
    def connect_dynamics(name: str, body: DynamicsBody) -> dict[str, Any]:
        """Keep the client id and secret, sign in, list the environment's tables, and save the
        connection (keeping the tables it already fetches)."""
        from murakumo import dynamics, extract, secret_file

        try:
            fresh = dynamics.connection(name, body.url, body.tenant)
        except dynamics.DynamicsError as exc:
            raise HTTPException(400, {"message": str(exc)}) from None
        client_id, client_secret = dynamics.variables(name)
        with lock:
            if body.client_id and body.client_id.strip():
                secret_file.save(root, client_id, body.client_id.strip())
            if body.client_secret and body.client_secret.strip():
                secret_file.save(root, client_secret, body.client_secret.strip())
        try:
            tables = dynamics.tables(fresh)
        except extract.ExtractError as exc:
            raise HTTPException(400, {"message": dynamics.explain(str(exc))}) from None
        existing = current_connection(name) or {}
        if dynamics.is_dynamics(existing):
            fresh["endpoints"] = existing.get("endpoints", [])
        elif existing.get("kind") == "rest" and dynamics.API in str(existing.get("base_url", "")):
            # A Dynamics source set up by hand: its tables carry on, now with every page followed.
            fresh["endpoints"] = [
                {**e, "path": e.get("path") or f"/{e['table']}", "records": e.get("records") or "value"}
                for e in existing.get("endpoints", [])
            ]
        with lock:
            try:
                save_connection(name, fresh, body.why or "Connected to Microsoft Dynamics 365")
            except (ValueError, stack_module.StackError) as exc:
                raise HTTPException(400, {"message": " ".join(str(exc).split())[:300]}) from None
        return {**state(root), "tables": tables, "fetching": [e["table"] for e in fresh["endpoints"]]}

    def introspected(name: str) -> str | None:
        declaration = next((d for d in loaded().manifest.sources if d.name.lower() == name.lower()), None)
        line = (declaration.from_ or "") if declaration else ""
        return line.removeprefix("introspect:") if line.startswith("introspect:") else None

    @app.get("/api/sources/{name}/aws")
    def get_aws(name: str) -> dict[str, Any]:
        """How a source signs in to AWS: the form, your profile or key id, and whether its secrets
        are kept (never their values)."""
        from murakumo import signin

        connection = current_connection(name) or {}
        return signin.aws_form(root, name, connection.get("aws"))

    @app.post("/api/sources/{name}/aws")
    def post_aws(name: str, body: SignInBody) -> dict[str, Any]:
        """Keep your profile or keys in .env, sign in to AWS to check them (and that the source's
        S3 folder can be read), then save the sign-in on the source's connection."""
        from murakumo import extract, secret_file, signin

        connection = current_connection(name)
        if connection is None or connection.get("kind") not in ("files", "protobuf", "kafka"):
            raise HTTPException(400, {"message": "give the source a files, protobuf or Kafka connection first"})
        try:
            section, keep = signin.aws_build(name, body.values)
        except signin.SignInError as exc:
            raise HTTPException(400, {"message": str(exc)}) from None
        with lock:
            try:
                for variable, value in keep.items():
                    secret_file.save(root, variable, value)
            except secret_file.SecretError as exc:
                raise HTTPException(400, {"message": str(exc)}) from None
        trying = {**connection, "aws": section}
        try:
            session = extract.aws_session(trying)
            who = session.client("sts").get_caller_identity()["Arn"]
        except extract.ExtractError as exc:
            raise HTTPException(400, {"message": str(exc)}) from None
        except Exception as exc:  # noqa: BLE001 - botocore errors: expired SSO, bad keys...
            raise HTTPException(400, {"message": sources_module._safe(f"cannot sign in to AWS: {exc}")}) from None
        signed: dict[str, Any] = {"user": who, "database": "AWS", "schemas": []}
        location = str(connection.get("location") or "")
        if location.startswith("s3://"):
            bucket, _, prefix = location.removeprefix("s3://").partition("/")
            try:
                listed = session.client("s3").list_objects_v2(Bucket=bucket, Prefix=prefix.rstrip("/"), MaxKeys=5)
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(
                    400, {"message": sources_module._safe(f"signed in as {who}, but cannot read {location}: {exc}")}
                ) from None
            signed = {**signed, "database": location, "schemas": [o["Key"] for o in listed.get("Contents", [])]}
        with lock:
            try:
                save_connection(name, trying, body.why or "Signed in to AWS")
            except (ValueError, stack_module.StackError) as exc:
                raise HTTPException(400, {"message": " ".join(str(exc).split())[:300]}) from None
        return {**state(root), "signed_in": signed}

    @app.get("/api/signin/kinds")
    def signin_kinds() -> dict[str, Any]:
        """The databases a source can sign in to, and what each one asks for."""
        from murakumo import signin

        return {"kinds": [{"name": k.name, "label": k.label, "help": k.help} for k in signin.KINDS.values()]}

    @app.get("/api/sources/{name}/signin")
    def get_signin(name: str, kind: str | None = None) -> dict[str, Any]:
        """A source's sign-in form: its fields, what is set (your user, not your secrets), and
        whether each secret is kept."""
        from murakumo import signin

        url = introspected(name)
        found = signin.kind_of_url(url or "")
        chosen = kind or (found.name if found else None)
        if chosen not in signin.KINDS:
            raise HTTPException(400, {"message": f"say which kind: one of {', '.join(signin.KINDS)}"})
        return signin.form(root, name, url, chosen)

    @app.post("/api/sources/{name}/signin")
    def post_signin(name: str, body: SignInBody, rev: Revision = None) -> dict[str, Any]:
        """Keep your user and secrets in .env, sign in to check them, then point the source at the
        database. Typing a value again replaces it, so a wrong password is fixed the same way."""
        from murakumo import secret_file, signin
        from murakumo.importers.database import SourceUnavailable, check

        try:
            url, keep = signin.build(name, body.kind, body.values, root)
        except signin.SignInError as exc:
            raise HTTPException(400, {"message": str(exc)}) from None
        with lock:
            try:
                for variable, value in keep.items():
                    secret_file.save(root, variable, value)
            except secret_file.SecretError as exc:
                raise HTTPException(400, {"message": str(exc)}) from None
        if body.kind == "snowflake":  # signing in again: the kept connection used the old sign-in
            from murakumo.importers import snowflake

            snowflake.forget()
        try:
            signed = check(url)
        except SourceUnavailable as exc:
            raise HTTPException(400, {"message": sources_module._safe(str(exc)) or str(exc)}) from None
        except Exception as exc:  # noqa: BLE001 - driver errors vary; never with secrets in them
            raise HTTPException(400, {"message": sources_module._safe(f"cannot sign in: {exc}")}) from None
        line = f"introspect:{url}"

        def action(project: Project) -> None:
            try:
                sources_module.set_from(project, name, line)
            except sources_module.SourceError as exc:
                raise edit.EditError(str(exc)) from None

        current = introspected(name)
        result = state(root) if current == url else change(action, rev)
        return {**result, "signed_in": signed}

    @app.post("/api/sources/{name}/dynamics/tables")
    def dynamics_tables(name: str, body: DynamicsTables, rev: Revision = None) -> dict[str, Any]:
        """Fetch these tables too: make each raw table from its first rows (columns and types, with
        modifiedon as its watermark), and add its request to the connection."""
        from murakumo import dynamics, extract
        from murakumo.importers.api import import_records
        from murakumo.importers.base import merge, safe_name

        connection = current_connection(name)
        if not dynamics.is_dynamics(connection):
            raise HTTPException(400, {"message": f"{name} is not connected to Dynamics yet"})
        assert connection is not None
        made: list[dict[str, Any]] = []
        samples: dict[str, list[dict[str, Any]]] = {}
        logical = {
            t.entity_set if isinstance(t, DynamicsTable) else t: t.logical_name
            if isinstance(t, DynamicsTable)
            else None
            for t in body.tables
        }
        for entity_set in logical:
            table = dynamics.table_name(entity_set)
            try:
                rows = dynamics.sample(connection, entity_set)
            except extract.ExtractError as exc:
                made.append({"table": table, "entity_set": entity_set, "error": dynamics.explain(str(exc))})
                continue
            if not rows:
                made.append(
                    {"table": table, "entity_set": entity_set, "error": "it has no rows yet to read its columns from"}
                )
                continue
            samples[entity_set] = dynamics.useful_labels(rows)
        if samples:

            def action(project: Project) -> None:
                from murakumo.source_tables import keeping_columns

                for entity_set, rows in samples.items():
                    table = dynamics.table_name(entity_set)
                    with keeping_columns(project, table):  # what is already there stays as you left it
                        report = merge(project, import_records(rows, safe_name(name, "source"), table, path="value"))
                    entity = project.model.entity(table)
                    watermark = entity is not None and any(a.name == dynamics.WATERMARK for a in entity.attributes)
                    if entity is not None:
                        dynamics.shape(entity, entity_set, logical.get(entity_set))
                    made.append(
                        {
                            "table": table,
                            "entity_set": entity_set,
                            "columns": len(entity.attributes) if entity is not None else 0,
                            "added": bool(report.added),
                            "watermark": watermark,
                        }
                    )

            change(action, rev)
        wanted = {m["entity_set"]: m for m in made if "error" not in m}
        endpoints = [e for e in connection.get("endpoints", []) if e.get("path", "").lstrip("/") not in wanted]
        endpoints += [dynamics.endpoint(entity_set, m["watermark"]) for entity_set, m in wanted.items()]
        if wanted:
            with lock:
                save_connection(
                    name,
                    {**dynamics.with_labels(connection), "endpoints": endpoints},
                    body.why or f"Fetch {', '.join(wanted)}",
                )
        return {**state(root), "made": made}

    @app.get("/api/sources/{name}/tables")
    def source_tables_list(name: str) -> dict[str, Any]:
        """The tables a connected source can give, and which are in the model, fetched and landed."""
        from murakumo import source_tables

        try:
            return {"tables": source_tables.available(loaded(), name)}
        except source_tables.SourceTableError as exc:
            raise HTTPException(400, {"message": str(exc)}) from None

    @app.post("/api/sources/{name}/tables/columns")
    def source_table_columns(name: str, body: SourceTableBody) -> dict[str, Any]:
        """A table's columns, from a sample of its rows: type, how often filled, a few values."""
        from murakumo import source_tables

        try:
            return source_tables.columns(loaded(), name, body.table, body.entity_set)
        except source_tables.SourceTableError as exc:
            raise HTTPException(400, {"message": str(exc)}) from None

    @app.post("/api/sources/{name}/tables/add")
    def source_table_add(name: str, body: SourceTableBody, rev: Revision = None) -> dict[str, Any]:
        """Put a table on the canvas with only the chosen columns (or add columns to it)."""
        from murakumo import source_tables

        result: dict[str, Any] = {}

        def action(project: Project) -> None:
            try:
                result.update(
                    source_tables.add(project, name, body.table, body.columns, body.entity_set, body.logical_name)
                )
            except source_tables.SourceTableError as exc:
                raise HTTPException(400, {"message": str(exc)}) from None

        changed = change(action, rev)
        connection = result.pop("connection", None)
        if connection is not None:
            with lock:
                save_connection(name, connection, body.why or f"Fetch {body.table}: {result['columns']} columns")
            changed = state(root)
        return {**changed, "added_table": result}

    @app.post("/api/sources/{name}/paste")
    def paste_request(name: str, body: PastedRequest) -> dict[str, Any]:
        """A connection from a request that works (a URL or a curl command): its secret goes in the
        project's .env, and the connection names the variable. Nothing is saved to murakumo.yaml."""
        from murakumo import pasted_request, secret_file

        try:
            parsed = pasted_request.parse(body.text)
        except pasted_request.PastedRequestError as exc:
            raise HTTPException(400, {"message": str(exc)}) from None
        auth = parsed["connection"]["auth"]
        secret, saved = parsed.pop("secret"), []
        with lock:
            if secret and auth["type"] == "basic":
                user, _, password = secret.partition(":")
                auth["user_env"] = secret_file.variable(name, "user")
                auth["password_env"] = secret_file.variable(name, "password")
                secret_file.save(root, auth["user_env"], user)
                secret_file.save(root, auth["password_env"], password)
                saved += [auth["user_env"], auth["password_env"]]
            elif secret:
                auth["env"] = secret_file.variable(name, "token" if auth["type"] == "bearer" else "api_key")
                secret_file.save(root, auth["env"], secret)
                saved.append(auth["env"])
        return {**parsed, "saved": saved}

    @app.post("/api/sources/{name}/test")
    def test_source(name: str) -> dict[str, Any]:
        """Check a source's connection without landing anything (`murakumo source test`)."""
        from murakumo import ingest

        try:
            return {"lines": ingest.test(loaded(), name)}
        except ingest.IngestError as exc:
            raise HTTPException(400, {"message": str(exc)}) from None

    @app.post("/api/sources/table-from-records")
    def table_from_records(body: TableFromRecords, rev: Revision = None) -> dict[str, Any]:
        """Make (or update) a raw table from records a request returned: its columns and their types."""
        from murakumo.importers.api import import_records
        from murakumo.importers.base import merge, safe_name

        if not body.records:
            raise HTTPException(400, {"message": "the response had no records to make a table from"})
        reports: list[dict[str, Any]] = []

        def action(project: Project) -> None:
            imported = import_records(body.records, safe_name(body.source, "source"), body.table, path=body.path)
            report = merge(project, imported)
            reports.append({"added": report.added, "changed": report.changed})

        return {**change(action, rev), "reports": reports}

    @app.get("/api/stack/deploy")
    def get_deploy(env: str) -> dict[str, Any]:
        """The steps to deploy an environment (`murakumo stack deploy`): nothing runs from here."""
        from murakumo import deploy

        try:
            return {"steps": [s.as_dict() for s in deploy.plan(loaded(), env)]}
        except deploy.DeployError as exc:
            raise HTTPException(400, {"message": str(exc)}) from None

    @app.get("/api/decisions")
    def get_decisions() -> dict[str, Any]:
        return {"decisions": stack_module.decisions(root)}

    @app.post("/api/decisions")
    def add_decision(body: DecisionBody) -> dict[str, Any]:
        with lock:
            stack_module.record(root, body.what, why=body.why)
        return {"decisions": stack_module.decisions(root)}

    # The replication guide, the bus matrix and exposures -------------------------------------------

    @app.get("/api/guide")
    def get_guide() -> dict[str, Any]:
        """The replication guide's chapters (generated/guide), as the model is now."""
        from murakumo.generate import generate as generate_files
        from murakumo.generate import replication

        project = loaded()
        output = generate_files(project)
        chapters = replication.chapters(project, output.plan, output.files)
        return {"chapters": [c.as_dict() for c in chapters], "folder": f"generated/{replication.FOLDER}"}

    @app.get("/api/bus")
    def get_bus() -> dict[str, Any]:
        """The bus matrix: which facts use which dimensions, and which dimensions are conformed."""
        from murakumo.bus import bus_matrix, conformed_problems

        project = loaded()
        problems = [{"code": c, "entity": e, "message": m} for c, e, m in conformed_problems(project.model)]
        return {**bus_matrix(project.model).as_dict(), "problems": problems}

    @app.put("/api/exposures")
    def put_exposures(body: ExposuresBody, rev: Revision = None) -> dict[str, Any]:
        """The dashboards, notebooks and apps that read the model (model/exposures.yaml), all at once."""
        from pydantic import ValidationError

        from murakumo.ir.model import Exposure

        def action(project: Project) -> None:
            try:
                exposures = [Exposure.model_validate(x) for x in body.exposures]
            except ValidationError as exc:
                raise edit.EditError(str(exc.errors()[0].get("msg"))) from None
            names = [x.name.lower() for x in exposures]
            if len(names) != len(set(names)):
                raise edit.EditError("each exposure needs a name of its own")
            for exposure in exposures:
                missing = [n for n in exposure.depends_on if project.model.entity(n) is None]
                if missing:
                    raise edit.EditError(f"{exposure.name} reads {', '.join(missing)}, which do not exist")
            project.model.exposures = exposures

        return change(action, rev)

    @app.put("/api/metrics")
    def put_metrics(body: MetricsBody, rev: Revision = None) -> dict[str, Any]:
        """The metrics (model/metrics.yaml), all at once: dbt's semantic layer is written from them."""
        from pydantic import ValidationError

        from murakumo.generate.semantic import problems as semantic_problems
        from murakumo.ir.model import Metric

        def action(project: Project) -> None:
            try:
                metrics = [Metric.model_validate(x) for x in body.metrics]
            except ValidationError as exc:
                raise edit.EditError(str(exc.errors()[0].get("msg"))) from None
            names = [m.name.lower() for m in metrics]
            if len(names) != len(set(names)):
                raise edit.EditError("each metric needs a name of its own")
            for metric in metrics:
                if project.model.entity(metric.entity) is None:
                    raise edit.EditError(f"{metric.name} is counted on {metric.entity}, which does not exist")
            project.model.metrics = metrics
            wrong = [d for d in semantic_problems(project) if d.level.value == "error"]
            if wrong:
                raise edit.EditError(wrong[0].message)

        return change(action, rev)

    @app.get("/api/env/provision")
    def get_provision() -> dict[str, str]:
        """What an administrator runs once to create the environments (`murakumo env provision`)."""
        from murakumo.environments import provision

        project, _ = _blocked(root)
        if project is None:
            raise HTTPException(409, {"message": "the project did not load"})
        return {"sql": provision(project)}

    @app.get("/api/setup")
    def get_setup(connect: bool = False) -> dict[str, Any]:
        """What this project needs on this machine (`murakumo setup`): each check, and how to fix it."""
        from murakumo.guide import Status, run_checks

        project, _ = _blocked(root)
        if project is None:
            raise HTTPException(409, {"message": "the project did not load"})
        checks = run_checks(project, connect=connect)
        return {"ready": not any(c.status is Status.TODO for c in checks), "checks": [c.as_dict() for c in checks]}

    # Files added from the canvas: data to load, dictionaries to import. They go to data/ in the
    # project, which git ignores, so nobody commits a client's data by accident.
    data_dir = root / UPLOADS_DIR

    def upload_path(name: str) -> Path:
        if not UPLOAD_NAME.match(name) or name.startswith("."):
            raise HTTPException(400, {"message": "name the file with letters, digits, dots, dashes and underscores"})
        if Path(name).suffix.lower() not in UPLOAD_TYPES:
            raise HTTPException(400, {"message": f"add {', '.join(sorted(UPLOAD_TYPES))} files"})
        return data_dir / name

    def ignore_uploads() -> None:
        ignore = root / ".gitignore"
        text = ignore.read_text(encoding="utf-8") if ignore.is_file() else ""
        if not any(line.strip() in (f"{UPLOADS_DIR}/", UPLOADS_DIR, f"/{UPLOADS_DIR}/") for line in text.splitlines()):
            ignore.write_text(
                text
                + ("" if text.endswith("\n") or not text else "\n")
                + f"# Files added from the canvas (data to load, dictionaries)\n{UPLOADS_DIR}/\n",
                encoding="utf-8",
            )

    def describe(path: Path) -> dict[str, Any]:
        return {"name": path.name, "path": f"{UPLOADS_DIR}/{path.name}", "size": path.stat().st_size}

    @app.get("/api/uploads")
    def list_uploads() -> dict[str, Any]:
        files = sorted(p for p in data_dir.glob("*") if p.is_file()) if data_dir.is_dir() else []
        return {"files": [describe(p) for p in files if p.suffix.lower() in UPLOAD_TYPES]}

    @app.put("/api/uploads/{name}")
    async def put_upload(name: str, request: Request) -> dict[str, Any]:
        """Add a file, sent as its raw bytes. Only application/octet-stream is accepted, which a page
        on another site cannot send here without the server's consent."""
        if request.headers.get("content-type", "").split(";")[0].strip() != "application/octet-stream":
            raise HTTPException(415, {"message": "send the file as application/octet-stream"})
        path = upload_path(name)
        data_dir.mkdir(exist_ok=True)
        ignore_uploads()
        partial = path.with_name(f".{path.name}.part")
        size = 0
        with partial.open("wb") as out:
            async for chunk in request.stream():
                size += len(chunk)
                if size > UPLOAD_LIMIT:
                    out.close()
                    partial.unlink(missing_ok=True)
                    raise HTTPException(413, {"message": f"files up to {UPLOAD_LIMIT // 1_000_000} MB"})
                out.write(chunk)
        partial.replace(path)
        return describe(path)

    @app.delete("/api/uploads/{name}")
    def delete_upload(name: str) -> dict[str, Any]:
        path = upload_path(name)
        path.unlink(missing_ok=True)
        return list_uploads()

    from murakumo import jobs as jobs_module

    @app.get("/api/env")
    def get_env(environment: str | None = None, prefix: str | None = None) -> dict[str, Any]:
        """Where an environment's builds go (`murakumo env`): the prefix, and each schema's tables."""
        from murakumo.environments import EnvError, connect, describe, developer, placement_for

        project, _ = _blocked(root)
        if project is None:
            raise HTTPException(409, {"message": "the project did not load"})
        if prefix and not jobs_module.PREFIX.match(prefix):
            raise HTTPException(400, {"message": "a schema prefix is lower case and ends in _"})
        warehouse = project.manifest.targets.warehouse.type
        try:
            placement = placement_for(project, environment, warehouse, prefix)
        except EnvError as exc:
            raise HTTPException(400, {"message": str(exc)}) from None
        out: dict[str, Any] = {
            "developer": developer(),
            "environment": placement.environment,
            "prefix": placement.prefix,
            "single": placement.single,
            "database": placement.database,
            "where": placement.describe(),
            "warehouse": warehouse.value,
            "schemas": [],
        }
        try:
            connection = connect(
                project, read_only=True, database=placement.database, environment=placement.environment
            )
        except EnvError as exc:
            return {**out, "reason": str(exc)}
        try:
            out["schemas"] = describe(project, connection, placement)
        finally:
            connection.close()
        return out

    @app.get("/api/diff")
    def get_diff(ref: str = "") -> dict[str, Any]:
        """What changed in the model since a branch, tag or commit (`murakumo diff`), and what it reaches."""
        from murakumo import gitsync, impact

        project, _ = _blocked(root)
        if project is None:
            raise HTTPException(409, {"message": "the project did not load"})
        if ref and not re.match(r"^[\w./~^-]{1,200}$", ref):
            raise HTTPException(400, {"message": "name a branch, tag or commit"})
        try:
            w = gitsync.where(project)
            against = ref or w.ref
            old = gitsync.model_at(project, w, against)
        except gitsync.GitError as exc:
            raise HTTPException(409, {"message": str(exc)}) from None
        result = impact.report(project, old, project.model)
        return {"against": against, **result.as_dict(), "markdown": impact.markdown(result, against)}

    # What the newer commands do, for the canvas: monitor, cost, the assistant, importing a dbt
    # project, and lineage for a catalog.

    @app.get("/api/monitor")
    def get_monitor(environment: str | None = None, prefix: str | None = None) -> dict[str, Any]:
        """What is unusual in the loads and the latest run (`murakumo monitor`)."""
        from murakumo import monitor

        return monitor.check(loaded(), environment, prefix)

    @app.get("/api/cost")
    def get_cost(environment: str | None = None) -> dict[str, Any]:
        """Roughly what the schedules cost to run each month (`murakumo cost`)."""
        from murakumo import cost

        return cost.estimate(loaded(), environment).as_dict()

    @app.get("/api/catalog")
    def get_catalog(format: str = "json") -> Any:
        """The lineage for a catalog (`murakumo catalog export`): a graph, or OpenLineage events."""
        from murakumo import catalog

        project = loaded()
        return {"events": catalog.events(project)} if format == "openlineage" else catalog.graph(project)

    def assistant_state(project: Project) -> dict[str, Any]:
        import os

        settings = project.manifest.assistant
        return {
            "enabled": settings.enabled,
            "provider": settings.provider,
            "model": settings.model,
            "key_env": settings.key_env,
            "key_set": bool(os.environ.get(settings.key_env)),
        }

    @app.get("/api/assistant")
    def get_assistant() -> dict[str, Any]:
        return assistant_state(loaded())

    @app.put("/api/assistant")
    def put_assistant(body: AssistantBody) -> dict[str, Any]:
        """Turn the assistant on or off, or change its model (`murakumo ai enable`)."""
        from murakumo.manifest_edit import write_section

        with lock:
            project = loaded()
            changes = body.model_dump(exclude_none=True)
            write_section(root, ("assistant",), {**project.manifest.assistant.model_dump(exclude_none=True), **changes})
            return assistant_state(loaded())

    @app.post("/api/assistant/suggest")
    def assistant_suggest(body: SuggestBody) -> dict[str, Any]:
        """Ask for suggestions (`murakumo ai describe | classify | map | draft`). Nothing is changed."""
        from murakumo import assistant

        try:
            found = assistant.suggest(
                loaded(), body.kind, entities=body.entities or None, entity=body.entity, request=body.request
            )
        except assistant.AssistantError as exc:
            raise HTTPException(400, {"message": str(exc)}) from None
        return {"suggestions": [{**s.as_dict(), "text": str(s)} for s in found]}

    @app.post("/api/assistant/apply")
    def assistant_apply(body: ApplyBody, rev: Revision = None) -> dict[str, Any]:
        """Make the chosen suggestions' changes. One the model would not take by hand is refused."""
        from murakumo import assistant

        outcome: dict[str, Any] = {}

        def action(project: Project) -> None:
            result = assistant.apply(project, [assistant.from_dict(s) for s in body.suggestions])
            outcome["applied"] = [str(s) for s in result.applied]
            outcome["refused"] = [{"text": str(s), "why": s.refused} for s in result.refused]

        state_ = change(action, rev)
        return {**outcome, "state": state_}

    @app.post("/api/import/dbt")
    def import_dbt(body: DbtImportBody, rev: Revision = None) -> dict[str, Any]:
        """Bring an existing dbt project into the model (`murakumo import dbt`)."""
        from murakumo.importers import dbt_project

        folder = Path(body.folder).expanduser()
        folder = folder if folder.is_absolute() else root / folder
        try:
            imported = dbt_project.read(folder)
        except dbt_project.DbtImportError as exc:
            raise HTTPException(400, {"message": str(exc)}) from None
        outcome: dict[str, Any] = {}

        def action(project: Project) -> None:
            report = dbt_project.apply(project, imported)
            outcome.update(
                name=imported.name,
                compiled=imported.compiled,
                added=report.added,
                added_sources=report.added_sources,
                existing=report.existing,
                skipped=report.skipped,
                mapped=report.mapped,
                unmapped=report.unmapped,
                relationships=report.relationships,
                notes=report.notes[:100],
            )

        if body.dry_run:
            action(loaded())
            return {**outcome, "written": False}
        state_ = change(action, rev)
        return {**outcome, "written": True, "state": state_}

    @app.get("/api/query/targets")
    def get_query_targets(environment: str | None = None) -> dict[str, Any]:
        """What the console can query, at every stage, each with a query that previews it."""
        from murakumo import query

        project = loaded()
        return {
            "engines": query.engines(project),
            "targets": [t.as_dict() for t in query.targets(project, environment)],
            "limit": query.LIMIT,
        }

    @app.post("/api/query")
    def post_query(body: QueryBody) -> dict[str, Any]:
        """Run one read-only query (`SELECT`, `DESCRIBE`, `SHOW`), cut at the limit and the timeout."""
        from murakumo import query

        try:
            return query.run(loaded(), body.sql, body.engine, body.environment, body.limit, body.timeout).as_dict()
        except query.QueryError as exc:
            raise HTTPException(400, {"message": str(exc)}) from None

    def explored(action: Callable[[], Any]) -> Any:
        from murakumo.explore import ExploreError
        from murakumo.query import QueryError

        try:
            return action()
        except (ExploreError, QueryError) as exc:
            raise HTTPException(400, {"message": str(exc)}) from None

    @app.get("/api/explore/status")
    def get_explore_status(environment: str | None = None) -> dict[str, Any]:
        """Which raw tables exist in the warehouse and their rows, from its catalog alone."""
        from murakumo import explore

        return explored(lambda: explore.status(loaded(), environment))

    @app.post("/api/explore/preview")
    def post_explore_preview(body: ExploreBody) -> dict[str, Any]:
        """A table's rows before it is built: its model run on samples of the raw tables (or all)."""
        from murakumo import explore

        return explored(lambda: explore.preview(loaded(), body.entity, body.environment, full=body.full))

    @app.post("/api/explore/estimate")
    def post_explore_estimate(body: ExploreBody) -> dict[str, Any]:
        """What previewing a table on all its data would read, before running it."""
        from murakumo import explore

        return explored(lambda: explore.estimate(loaded(), body.entity, body.environment))

    @app.get("/api/explore/suggested")
    def get_explore_suggested(entity: str, environment: str | None = None) -> dict[str, Any]:
        """Queries to start from on a table, written from the model (no AI)."""
        from murakumo import explore

        return {"queries": explored(lambda: explore.suggested(loaded(), entity, environment))}

    @app.get("/api/explore/values")
    def get_explore_values(entity: str, column: str, environment: str | None = None) -> dict[str, Any]:
        """What a column holds: how often it has a value, and its most common values, on a sample."""
        from murakumo import explore

        return explored(lambda: explore.values(loaded(), entity, column, environment))

    @app.get("/api/explore/relations")
    def get_explore_relations(entity: str, column: str) -> dict[str, Any]:
        """Where a column probably appears again, from names and types alone: no query runs."""
        from murakumo import relations

        return explored(lambda: relations.candidates(loaded(), entity, column))

    @app.post("/api/explore/relations")
    def post_explore_relations(body: ExploreBody) -> dict[str, Any]:
        """Compare a column's values with its candidates' on the warehouse, on samples."""
        from murakumo import relations

        if not body.column:
            raise HTTPException(400, {"message": "say which column"})
        return explored(
            lambda: relations.check(loaded(), body.entity, body.column, body.environment, body.only, body.wide)
        )

    @app.post("/api/explore/find")
    def post_explore_find(body: FindBody) -> dict[str, Any]:
        """Which raw and staging columns hold a value, searching only where it can be."""
        from murakumo import relations

        return explored(lambda: relations.find(loaded(), body.value, body.environment, ids_only=not body.every_column))

    @app.get("/api/contracts")
    def get_contracts(environment: str | None = None, check: bool = False) -> dict[str, Any]:
        """Each table's data contract (ODCS), and, with check, whether the latest loads kept to them."""
        from murakumo import contracts
        from murakumo.generate import generate

        project = loaded()
        files = generate(project).files
        found = {
            path.removeprefix("contracts/").removesuffix(".odcs.yaml"): text
            for path, text in files.items()
            if path.startswith("contracts/")
        }
        result: dict[str, Any] = {
            "standard": project.manifest.contracts.standard,
            "enforce_on": project.manifest.contracts.enforce_on,
            "contracts": found,
        }
        if check:
            result["check"] = contracts.check(project, environment)
        return result

    @app.post("/api/import/odcs")
    def import_odcs(body: OdcsImportBody, rev: Revision = None) -> dict[str, Any]:
        """Bring in a data contract someone sent (`murakumo import odcs`)."""
        from murakumo import contracts

        path = Path(body.path).expanduser()
        path = path if path.is_absolute() else root / path
        try:
            data = contracts.read(path)
        except ValueError as exc:
            raise HTTPException(400, {"message": str(exc)}) from None
        outcome: dict[str, Any] = {}

        def action(project: Project) -> None:
            outcome["tables"] = [r.__dict__ for r in contracts.apply(project, data, body.source)]

        if body.dry_run:
            action(loaded())
            return {**outcome, "written": False}
        return {**outcome, "written": True, "state": change(action, rev)}

    @app.get("/api/runs")
    def get_runs(environment: str | None = None, prefix: str | None = None, limit: int = 20) -> dict[str, Any]:
        """What the runs recorded in the audit schema: by day, each run, loads, failed tests, and
        when each schedule last ran."""
        from murakumo import runlog

        project, _ = _blocked(root)
        if project is None:
            raise HTTPException(409, {"message": "the project did not load"})
        if prefix and not jobs_module.PREFIX.match(prefix):
            raise HTTPException(400, {"message": "a schema prefix is lower case and ends in _"})
        return runlog.read(project, environment, prefix, max(1, min(limit, 200)))

    jobs = jobs_module.Jobs(root)

    def job_call(action: Callable[[], Any]) -> Any:
        try:
            return action()
        except jobs_module.JobError as exc:
            raise HTTPException(409, {"message": str(exc)}) from None

    @app.post("/api/jobs")
    def start_job(body: JobBody) -> dict[str, Any]:
        """Start a long command (build, verify, backfill...) in the background; follow it with GET."""
        return job_call(lambda: jobs.start(body.kind, body.options).as_dict())

    @app.get("/api/jobs")
    def list_jobs() -> dict[str, Any]:
        return {"jobs": [{**j.as_dict(), "lines": j.lines[-3:]} for j in reversed(jobs.jobs)]}

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: str, since: int = 0) -> dict[str, Any]:
        """The job and its output from line `since` on, so the canvas fetches only what is new."""
        return job_call(lambda: jobs.get(job_id).as_dict(since))

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel_job(job_id: str) -> dict[str, Any]:
        return job_call(lambda: jobs.cancel(job_id).as_dict())

    @app.post("/api/ci/run")
    def run_ci() -> dict[str, Any]:
        """Run the CI's checks on this machine, in the background; GET /api/ci/run follows them."""
        return checks.start().as_dict()

    @app.get("/api/ci/run")
    def get_ci_run() -> dict[str, Any]:
        return checks.run.as_dict()

    from murakumo import gitsync

    def git_call(action: Callable[[], Any]) -> Any:
        try:
            return action()
        except gitsync.GitError as exc:
            raise HTTPException(409, {"message": str(exc)}) from None

    @app.get("/api/git")
    def get_git(refresh: bool = False) -> dict[str, Any]:
        """Branch, parent branch, how far apart, and the model changes on each side."""
        project, _ = _blocked(root)
        if project is None:
            raise HTTPException(409, {"message": "the project did not load"})
        from murakumo import branches as branches_module
        from murakumo.environments import developer, placement_for

        info = git_call(lambda: gitsync.status(project, refresh=refresh))
        personal = project.manifest.collaboration.personal_environment
        warehouse = project.manifest.targets.warehouse.type
        return {
            **info,
            "developer": developer(),
            "personal_environment": personal,
            "flow": [{"environment": f.environment, "branch": f.branch} for f in branches_module.flow(project)],
            "personal_prefix": placement_for(project, None, warehouse).prefix,
            "personal_schema": placement_for(project, None, warehouse).single,
            "personal_where": placement_for(project, None, warehouse).describe(),
        }

    @app.post("/api/git/start")
    def post_git_start() -> dict[str, Any]:
        """Create the environments' branches (dev, stage) from main if missing (`murakumo branch start`)."""
        from murakumo import branches as branches_module

        project, _ = _blocked(root)
        if project is None:
            raise HTTPException(409, {"message": "the project did not load"})
        return {"done": git_call(lambda: branches_module.start(project))}

    @app.post("/api/git/branch")
    def post_git_branch(body: BranchBody) -> dict[str, Any]:
        """Start new work on a branch of its own, from the latest dev (`murakumo branch new`)."""
        from murakumo import branches as branches_module

        with lock:
            project, _ = _blocked(root)
            if project is None:
                raise HTTPException(409, {"message": "the project did not load"})
            branch = git_call(lambda: branches_module.new(project, body.kind, body.name))
            return {"branch": branch, "state": state(root)}

    @app.get("/api/git/promotion")
    def get_promotion(branch: str) -> dict[str, Any]:
        """What promoting an environment's branch to the next would move (`murakumo branch promote`)."""
        from murakumo import branches as branches_module

        project, _ = _blocked(root)
        if project is None:
            raise HTTPException(409, {"message": "the project did not load"})
        return git_call(lambda: branches_module.promotion(project, branch))

    @app.post("/api/git/sync")
    def post_sync(resume: bool = False) -> dict[str, Any]:
        """Bring in the parent branch, as `murakumo sync` does. Returns the result and the new state."""
        with lock:
            result = load_project(root)
            if result.project is None:
                raise HTTPException(409, {"message": "the project did not load"})
            done = git_call(lambda: gitsync.sync(result.project, resume=resume))
            return {"sync": done.as_dict(), "state": state(root)}

    @app.post("/api/git/abort")
    def post_abort() -> dict[str, Any]:
        with lock:
            result = load_project(root)
            git_call(lambda: gitsync.abort(result.project))
            return {"state": state(root)}

    @app.post("/api/git/commit")
    def post_commit(body: CommitBody) -> dict[str, Any]:
        """Commit everything in the project's folder."""
        with lock:
            result = load_project(root)
            if result.project is None:
                raise HTTPException(409, {"message": "the project did not load"})
            return {"commit": git_call(lambda: gitsync.commit(result.project, body.message))}

    @app.get("/api/pipeline-docs", response_class=HTMLResponse)
    def get_docs() -> HTMLResponse:
        """The pipeline docs page, as `murakumo generate` writes it to generated/docs/index.html."""
        from murakumo.generate import docs
        from murakumo.generate.plan import build_plan
        from murakumo.generate.targets import target_for

        project, blocked = _blocked(root)
        if project is None or blocked:
            raise HTTPException(409, {"message": blocked or "the project did not load"})
        plan = build_plan(project, target_for(project.manifest.targets.warehouse.type))
        return HTMLResponse(docs.html(project, plan))

    @app.get("/api/lineage")
    def get_lineage(entity: str, column: str | None = None) -> dict[str, Any]:
        """Where a column (or every column of an entity) comes from, and what uses it."""
        project, _ = _blocked(root)
        if project is None:
            raise HTTPException(409, {"message": "the project did not load"})
        try:
            name, attribute = resolve_ref(project, f"{entity}.{column}" if column else entity)
        except ValueError as exc:
            raise HTTPException(404, {"message": str(exc)}) from None
        return trace(project, name, attribute)

    @app.post("/api/expressions/check")
    def post_expression_check(body: ExpressionBody) -> dict[str, Any]:
        """What an expression reads, whether it is valid, the type it returns and its warehouse SQL."""
        project, _ = _blocked(root)
        if project is None:
            raise HTTPException(409, {"message": "the project did not load"})
        return check_expression(project, body.expression, body.sources, body.entity).as_dict()

    @app.post("/api/expressions/preview")
    def post_expression_preview(body: ExpressionBody) -> dict[str, Any]:
        """The expression run on a few made-up rows, in DuckDB in memory."""
        project, _ = _blocked(root)
        if project is None:
            raise HTTPException(409, {"message": "the project did not load"})
        return preview_expression(project, body.expression, body.sources, body.entity)

    @app.post("/api/entities/{entity_id}/calculated")
    def add_calculated(entity_id: UUID, body: CalculatedColumn, rev: Revision = None) -> dict[str, Any]:
        def action(project: Project) -> None:
            edit.add_calculated_column(project, entity_name(project, entity_id), body.name, body.expression, body.type)

        return change(action, rev)

    @app.post("/api/sources")
    def add_source(body: NewSource, rev: Revision = None) -> dict[str, Any]:
        """Declare a source in murakumo.yaml. A database is named by an environment variable."""

        def action(project: Project) -> None:
            try:
                sources_module.add_source(project, body.name, body.kind, body.location)
            except sources_module.SourceError as exc:
                raise edit.EditError(str(exc)) from None

        return change(action, rev)

    @app.get("/api/next")
    def get_next(environment: str | None = None) -> dict[str, Any]:
        """The steps from here to a running platform, each checked against the project as it is."""
        from murakumo import next_steps

        found = next_steps.steps(loaded(), environment)
        return {"steps": next_steps.as_dicts(found)}

    @app.get("/api/sources/{name}/usage")
    def source_usage(name: str) -> dict[str, Any]:
        """What removing a source would take with it, to show before it is removed."""
        try:
            return sources_module.source_usage(loaded(), name)
        except sources_module.SourceError as exc:
            raise HTTPException(400, {"message": str(exc)}) from None

    @app.delete("/api/sources/{name}")
    def remove_source(name: str, tables: bool = False, secrets: bool = False, rev: Revision = None) -> dict[str, Any]:
        """Remove a source; with ``tables``, its raw tables and their relationships too (one change,
        one undo); with ``secrets``, the variables it kept in .env."""
        from murakumo import secret_file

        forget = sources_module.source_usage(loaded(), name)["secrets"] if secrets else []

        def action(project: Project) -> None:
            try:
                sources_module.remove_source(project, name, with_tables=tables)
            except sources_module.SourceError as exc:
                raise edit.EditError(str(exc)) from None

        result = change(action, rev, prune=True)
        with lock:
            for variable in forget:
                secret_file.remove(root, variable)
        return result

    @app.get("/api/sources/{name}/browse")
    def browse_source(name: str) -> dict[str, Any]:
        """A database source's schemas, tables and columns. Reads the catalogue only, never rows."""
        project, _ = _blocked(root)
        if project is None:
            raise HTTPException(409, {"message": "the project did not load"})
        try:
            return {"schemas": sources_module.browse_source(project, name)}
        except sources_module.SourceError as exc:
            raise HTTPException(400, {"message": str(exc)}) from None

    @app.post("/api/sources/{name}/import/preview")
    def preview_import(name: str, body: SourceImportBody) -> dict[str, Any]:
        """What importing would change, without writing anything."""
        project, _ = _blocked(root)
        if project is None:
            raise HTTPException(409, {"message": "the project did not load"})
        try:
            return {"reports": sources_module.import_source(project, name, body.tables, body.prune)}
        except sources_module.SourceError as exc:
            raise HTTPException(400, {"message": str(exc)}) from None

    @app.post("/api/sources/{name}/import")
    def run_import(name: str, body: SourceImportBody, rev: Revision = None) -> dict[str, Any]:
        reports: list[dict[str, Any]] = []

        def action(project: Project) -> None:
            try:
                reports.extend(sources_module.import_source(project, name, body.tables, body.prune))
            except sources_module.SourceError as exc:
                raise edit.EditError(str(exc)) from None
            problems = [d for r in reports for d in r["diagnostics"] if d["level"] == "error"]
            if problems:
                raise edit.EditError("; ".join(d["message"] for d in problems))

        new_state = change(action, rev, prune=body.prune)
        return {**new_state, "reports": reports}

    def schedule_change(action: Callable[[Project], Any]) -> Callable[[Project], Any]:
        def guarded(project: Project) -> Any:
            try:
                return action(project)
            except schedules_module.ScheduleError as exc:
                raise edit.EditError(str(exc)) from None

        return guarded

    @app.post("/api/schedules")
    def add_schedule(body: NewSchedule, rev: Revision = None) -> dict[str, Any]:
        return change(
            schedule_change(
                lambda p: schedules_module.add_schedule(p, body.name, body.cron, body.select, body.description)
            ),
            rev,
        )

    @app.patch("/api/schedules/{name}")
    def update_schedule(name: str, body: Changes, rev: Revision = None) -> dict[str, Any]:
        return change(schedule_change(lambda p: schedules_module.update_schedule(p, name, body)), rev)

    @app.delete("/api/schedules/{name}")
    def remove_schedule(name: str, rev: Revision = None) -> dict[str, Any]:
        return change(schedule_change(lambda p: schedules_module.remove_schedule(p, name)), rev)

    @app.put("/api/orchestration/timezone")
    def put_timezone(body: TimezoneBody, rev: Revision = None) -> dict[str, Any]:
        return change(schedule_change(lambda p: schedules_module.set_timezone(p, body.timezone)), rev)

    @app.post("/api/domains")
    def add_domain(body: NewDomain, rev: Revision = None) -> dict[str, Any]:
        return change(lambda p: edit.add_domain(p, body.name, body.owner, body.description), rev)

    @app.patch("/api/domains/{name}")
    def update_domain(name: str, body: Changes, rev: Revision = None) -> dict[str, Any]:
        return change(lambda p: edit.update_domain(p, name, body), rev)

    @app.delete("/api/domains/{name}")
    def remove_domain(name: str, rev: Revision = None) -> dict[str, Any]:
        return change(lambda p: edit.remove_domain(p, name), rev)

    @app.post("/api/undo")
    def undo() -> dict[str, Any]:
        """Take back the last change the canvas made."""
        return travel(history.undo, "Undid")

    @app.post("/api/redo")
    def redo() -> dict[str, Any]:
        return travel(history.redo, "Redid")

    def travel(step: Callable[[Path], str], done: str) -> dict[str, Any]:
        with lock:
            try:
                what = step(root)
            except history_module.HistoryError as exc:
                raise HTTPException(409, {"message": str(exc), "state": state(root)}) from None
            return {**state(root), "message": f"{done}: {what}"}

    @app.put("/api/canvas")
    def put_canvas(body: CanvasSettings) -> dict[str, Any]:
        """Collapsed tables, colour labels, notes and diagrams: kept in the layout file, and undoable."""
        with lock:
            result = load_project(root)
            if result.project is None:
                raise HTTPException(409, {"message": "the project did not load"})
            given = {k: v for k, v in body.model_dump(mode="json").items() if k in body.model_fields_set}
            label = given.pop("label", None) or "change the canvas"
            settings = {**load_canvas(root), **given}
            if "labels" in given:  # a removed label leaves no table coloured with it
                names = {lb["name"] for lb in given["labels"]}
                settings["colours"] = {k: v for k, v in (settings.get("colours") or {}).items() if v in names}
            before = history_module.take(root)
            save_layout(result.project, load_layout(root), settings)
            history.record(label, before, history_module.take(root))
            return state(root)

    @app.put("/api/layout")
    def put_layout(body: Layout) -> dict[str, str]:
        """Save positions. No revision check: moving boxes never conflicts with a model change."""
        with lock:
            result = load_project(root)
            if result.project is None:
                raise HTTPException(409, {"message": "the project did not load"})
            positions = load_layout(root)
            positions.update({k: (round(v.x), round(v.y)) for k, v in body.positions.items()})
            save_layout(result.project, positions)
            return {"revision": revision(root)}

    if static is not None:
        app.mount("/", _CanvasFiles(directory=static, html=True), name="canvas")
    return app
