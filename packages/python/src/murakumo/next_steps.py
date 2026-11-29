"""What to do next: the steps from an empty project to a platform that runs on its own, each one
checked against the project as it is, with the canvas action and the terminal command for it.

``murakumo next`` prints them; the canvas shows them in its Steps panel. A step is ``done``,
``next`` (the first that is not), ``todo`` or ``optional``; each says what is true now (``detail``),
why it matters, and how to do it in either place. Nothing here changes anything: it only looks.
The warehouse is asked only for its catalog (which tables exist, how many rows), never a table.
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from murakumo.ir.model import Layer
from murakumo.project import Project

VERIFY_FILE = Path(".murakumo") / "last_verify.json"


@dataclass
class Step:
    key: str
    title: str
    status: str  # done | next | todo | optional
    detail: str  # what is true now
    why: str
    canvas: str  # where to do it in the canvas
    command: str  # and in the terminal
    action: dict[str, Any] | None = None  # what the canvas's button does: {panel} or {job, options}
    problems: list[str] = field(default_factory=list)


def record_verify(root: Path, ok: bool, passed: int, tests: int, failed: list[str], warehouse: str) -> None:
    """Keep the last verify's outcome on this machine, for the steps to say whether it passed."""
    path = root / VERIFY_FILE
    try:
        path.parent.mkdir(exist_ok=True)
        payload = {
            "at": time.time(),
            "ok": ok,
            "passed": passed,
            "tests": tests,
            "failed": failed[:20],
            "warehouse": warehouse,
        }
        path.write_text(json.dumps(payload), encoding="utf-8")
    except OSError:
        pass


def _last_verify(root: Path) -> dict[str, Any] | None:
    try:
        return json.loads((root / VERIFY_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _ago(seconds: float) -> str:
    minutes = int(seconds // 60)
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes} min ago"
    hours = minutes // 60
    return f"{hours} h ago" if hours < 48 else f"{hours // 24} days ago"


def steps(project: Project, environment: str | None = None, live: bool = True) -> list[Step]:
    """The steps, in order, each checked. ``live`` also asks the warehouse's catalog what is loaded
    and built (quick; on a cloud warehouse it wakes it)."""
    from murakumo.validate import validate_project

    model = project.model
    raw = [e for e in model.entities if e.layer is Layer.RAW]
    declared = project.manifest.sources
    sources = sorted({e.source for e in raw if e.source} | {d.name for d in declared})
    connected = [d for d in declared if d.connection is not None]
    fetchable = {t for d in connected for t in d.tables()}
    diagnostics = validate_project(project)
    errors = [d for d in diagnostics if d.level.value == "error"]
    reversed_rels = [d for d in diagnostics if d.code == "MK333"]
    loose = [d for d in diagnostics if d.code in ("MK302", "MK205", "MK204")]

    loaded: dict[str, int | None] = {}
    built: dict[str, bool] = {}
    reason = None
    if live and raw:
        try:
            from murakumo.explore import status

            found = status(project, environment)
            loaded = {k: v.get("rows") for k, v in found["tables"].items() if v.get("exists")}
            reason = found.get("reason")
            from murakumo.query import targets

            # Every model the build makes, staging views included: is each there?
            built = {
                f"{t.stage}:{t.label}": bool(t.built)
                for t in targets(project, environment)
                if t.stage in ("staging", "intermediate", "marts", "snapshot") and t.built is not None
            }
        except Exception as exc:  # noqa: BLE001 - no warehouse yet is a state, not a failure
            reason = str(exc)

    out: list[Step] = []

    # 1. A source ----------------------------------------------------------------------------------
    out.append(
        Step(
            "source",
            "Add a source",
            "done" if sources else "todo",
            f"{len(sources)} source(s): {', '.join(sources[:6])}" if sources else "No source yet.",
            "Where the raw data comes from: Dynamics, an API, a database, files, a .proto contract.",
            "Sources → + Add source",
            "murakumo import --help   (or: murakumo source connect NAME KIND ...)",
            {"panel": "sources"},
        )
    )

    # 2. Its tables on the canvas -----------------------------------------------------------------
    out.append(
        Step(
            "tables",
            "Put its tables on the canvas",
            "done" if raw else "todo",
            f"{len(raw)} raw table(s)." if raw else "No raw tables yet.",
            "Pick the tables and columns you need; each becomes a raw table, read as its staging view.",
            "Sources → Connection → Tables to put on the canvas (Dynamics, APIs), or Browse tables (databases)",
            "murakumo import database URL --source NAME --table schema.table",
            {"panel": "sources"},
        )
    )

    # 3. How its data is fetched -----------------------------------------------------------------
    unfetched = [e.name for e in raw if e.name not in fetchable]
    if not raw:
        status, detail = "todo", "Nothing to fetch yet."
    elif connected:
        status = "done"
        detail = f"{len(fetchable & {e.name for e in raw})} of {len(raw)} raw table(s) fetched by Murakumo."
        if unfetched:
            more = f" and {len(unfetched) - 2} more" if len(unfetched) > 2 else ""
            detail += f" Not fetched: {', '.join(unfetched[:2])}{more}."
    else:
        status, detail = "todo", "No source has a connection, so nothing is fetched yet."
    out.append(
        Step(
            "connect",
            "Say how to fetch the data",
            status,
            detail,
            "Signing in once lets Murakumo fetch only what is new each time.",
            "Sources → Connection (or Sign-in)",
            "murakumo source connect NAME KIND key=value ...   then: murakumo source test NAME",
            {"panel": "sources"},
        )
    )

    # 4. Fetch and load ----------------------------------------------------------------------------
    have = [e.name for e in raw if e.name in loaded]
    empty = [e.name for e in raw if e.name in fetchable and e.name not in loaded]
    if not raw or not live:
        status, detail = ("todo" if not raw else "optional"), "Not checked." if raw else "Nothing to load yet."
    elif reason and not loaded:
        status, detail = "todo", f"Nothing loaded yet ({reason.splitlines()[0][:160]})."
    elif empty:
        status = "todo"
        more = f" and {len(empty) - 3} more" if len(empty) > 3 else ""
        detail = f"{len(have)} of {len(raw)} raw table(s) loaded. Not yet: {', '.join(empty[:3])}{more}."
    else:
        status, detail = ("done" if have else "todo"), f"{len(have)} of {len(raw)} raw table(s) loaded."
    first = connected[0].name if len(connected) == 1 else None
    out.append(
        Step(
            "load",
            "Fetch and load the raw tables",
            status,
            detail,
            "Real rows to look at, model against, and check relationships on.",
            "Sources → Connection → Fetch and load",
            f"murakumo ingest{f' --source {first}' if first else ''} --load",
            {"job": "ingest", "options": {"load": True, **({"source": first} if first else {})}},
        )
    )

    # 5. Model: keys and relationships --------------------------------------------------------------
    keyed = [e for e in raw if e.primary_key]
    problems = [d.message for d in reversed_rels + loose][:8]
    if errors:
        status, detail = "todo", f"{len(errors)} error(s) in the model to fix first."
        problems = [d.message for d in errors][:8] + problems
    elif reversed_rels:
        status = "todo"
        detail = f"{len(reversed_rels)} relationship(s) drawn the wrong way round: each one's check will fail."
    elif not model.relationships and len(raw) > 1:
        status, detail = "todo", f"{len(keyed)} of {len(raw)} raw table(s) have a key; no relationships yet."
    else:
        status = "done" if raw else "todo"
        detail = f"{len(keyed)} of {len(raw)} raw table(s) have a key; {len(model.relationships)} relationship(s)."
    out.append(
        Step(
            "model",
            "Mark keys and draw relationships",
            status,
            detail,
            "Keys and relationships are what joins, checks and the marts are written from.",
            "Click a table's key column; the light bulb suggests relationships; Problems shows what to fix",
            "murakumo validate   (and: murakumo relations suggest)",
            {"panel": "issues" if (errors or reversed_rels) else "suggestions"},
            problems,
        )
    )

    # 6. Verify --------------------------------------------------------------------------------------
    last = _last_verify(project.root)
    if last is None:
        status, detail = "todo", "Not verified on this machine yet."
    elif last.get("ok"):
        status = "done"
        detail = (
            f"Passed {_ago(time.time() - last['at'])}: {last['passed']}/{last['tests']} checks on {last['warehouse']}."
        )
    else:
        status = "todo"
        detail = f"Failed {_ago(time.time() - last['at'])}: {last['tests'] - last['passed']} of {last['tests']} checks."
    out.append(
        Step(
            "verify",
            "Verify the model",
            status,
            detail,
            "Builds everything on made-up rows that fit the model, twice, and runs every check: proof it "
            "builds before it touches real data. A failure there is the model contradicting itself.",
            "Steps → Verify (or Build → Verify)",
            "murakumo verify",
            {"job": "verify", "options": {}},
            [f"failed: {name}" for name in (last or {}).get("failed", [])][:8] if last and not last.get("ok") else [],
        )
    )

    # 7. Build ---------------------------------------------------------------------------------------
    staged = [name for name, ok in built.items() if ok]
    last_run, failing = None, []
    if live and staged:
        try:
            from murakumo import runlog

            log = runlog.read(project, environment, limit=1)
            last_run = (log.get("runs") or [None])[0]
            failing = [f"{f['test']}: {f['failures']} row(s)" for f in log.get("failed") or []]
        except Exception:  # noqa: BLE001 - no run log yet is fine
            pass
    build_problems: list[str] = []
    if not live or not raw:
        status, detail = "todo", "Not checked." if raw else "Nothing to build yet."
    elif not staged:
        status, detail = "todo", "Nothing built yet: staging, intermediate and marts are made by Build, not by loading."
    elif last_run and int(last_run.get("tests_failed") or 0):
        status = "todo"
        detail = (
            f"{len(staged)} of {len(built)} model(s) built; the last build ({last_run['started_at']}) had "
            f"{last_run['tests_failed']} failing check(s) on your data. Fix them, then build again."
        )
        build_problems = failing[:8]
    else:
        status, detail = (
            "done",
            f"{len(staged)} of {len(built)} model(s) built"
            + (f", every check passed ({last_run['started_at']})." if last_run else "."),
        )
    out.append(
        Step(
            "build",
            "Build it on your data",
            status,
            detail,
            "Makes the staging views and every model after them from the loaded rows, and runs the checks.",
            "Steps → Build (or Build → Build)",
            "murakumo build",
            {"job": "build", "options": {}},
            build_problems,
        )
    )

    # 8. Schedule ------------------------------------------------------------------------------------
    schedules = project.manifest.orchestration.schedules
    out.append(
        Step(
            "schedule",
            "Schedule it",
            "done" if schedules else "optional",
            f"{len(schedules)} schedule(s)." if schedules else "No schedule: it runs when you run it.",
            "Fetch, load and build on a timetable, with the orchestrator the stack names.",
            "Schedules",
            "murakumo schedules",
            {"panel": "schedules"},
        )
    )

    by_key = {s.key: s for s in out}
    if by_key["build"].status == "done" and by_key["verify"].status == "todo":
        # Built on real data with every check passing: verifying is for changes, before they reach it.
        by_key["verify"].status = "optional"
        by_key["verify"].detail += " Your build passed every check; verify before changes reach your data."
    for step in out:
        if step.status == "todo":
            step.status = "next"
            break
    return out


def as_dicts(found: list[Step]) -> list[dict[str, Any]]:
    return [asdict(s) for s in found]


__all__ = ["Step", "as_dicts", "record_verify", "steps"]
