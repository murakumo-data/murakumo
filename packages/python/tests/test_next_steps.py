"""What to do next, checked against the project; and removing a source with what it holds."""

import pytest
import yaml
from typer.testing import CliRunner

from murakumo import next_steps, secret_file, sources
from murakumo.cli import app
from murakumo.project import load_project, save_model
from murakumo.scaffold import init_project

runner = CliRunner()


def test_a_new_project_starts_at_verify_and_each_step_says_how(tmp_path):
    project = init_project(tmp_path / "taxi")
    found = {s.key: s for s in next_steps.steps(project, live=False)}
    assert [s.status for s in found.values()].count("next") == 1
    assert found["source"].status == "done" and found["tables"].status == "done"
    assert found["verify"].status in ("next", "todo") and found["verify"].command == "murakumo verify"
    next_steps.record_verify(project.root, True, 50, 50, [], "duckdb")
    found = {s.key: s for s in next_steps.steps(load_project(project.root).project, live=False)}
    assert found["verify"].status == "done" and "50/50" in found["verify"].detail


def test_a_relationship_the_wrong_way_round_makes_modelling_the_next_step(tmp_path):
    project = init_project(tmp_path / "taxi")
    rels = project.root / "model" / "relationships.yaml"
    data = yaml.safe_load(rels.read_text())
    first = data["relationships"][0]
    first["from"], first["to"] = first["to"], first["from"]
    for key in first["keys"]:
        key["from"], key["to"] = key["to"], key["from"]
    first.pop("cardinality", None)
    rels.write_text(yaml.safe_dump(data, sort_keys=False))
    step = next(s for s in next_steps.steps(load_project(project.root).project, live=False) if s.key == "model")
    assert step.status in ("next", "todo") and "wrong way round" in step.detail
    assert step.action == {"panel": "issues"} and step.problems


def test_murakumo_next_prints_the_steps(tmp_path):
    project = init_project(tmp_path / "taxi")
    result = runner.invoke(app, ["next", "-p", str(project.root), "--offline"])
    assert result.exit_code == 0, result.output
    assert "Add a source" in result.output and "terminal:" in result.output


def test_a_source_goes_with_its_tables_relationships_and_secrets(tmp_path):
    project = init_project(tmp_path / "taxi")
    secret_file.save(project.root, "NYC_TLC_TOKEN", "t0k3n")
    usage = sources.source_usage(project, "nyc_tlc")
    assert len(usage["tables"]) >= 2 and usage["relationships"] >= 1
    with pytest.raises(sources.SourceError, match="still has tables"):
        sources.remove_source(project, "nyc_tlc")
    # a later model made from its tables stops it
    assert usage["used_by"]
    with pytest.raises(sources.SourceError, match="change those first"):
        sources.remove_source(project, "nyc_tlc", with_tables=True)


def test_the_canvas_removes_a_source_with_its_tables(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from murakumo.server import create_app

    project = init_project(tmp_path / "taxi")
    folder = project.root / "model" / "entities" / "crm"
    folder.mkdir(parents=True)
    for name in ("leads", "owners"):
        (folder / f"{name}.yaml").write_text(
            yaml.safe_dump(
                {
                    "name": name,
                    "source": "crm",
                    "attributes": [
                        {"name": f"{name[:-1]}_id", "type": "string", "key": "primary"},
                        {"name": "owner_id", "type": "string"},
                    ],
                }
            )
        )
    project = load_project(project.root).project
    from murakumo import edit

    edit.add_relationship(project, "leads", "owners", [("owner_id", "owner_id")])
    sources.set_from(
        project, "crm", "introspect:postgresql://db/crm?user_env=CRM_POSTGRES_USER&password_env=CRM_POSTGRES_PASSWORD"
    )
    save_model(project)
    secret_file.save(project.root, "CRM_POSTGRES_PASSWORD", "pw")
    client = TestClient(create_app(project.root), base_url="http://localhost")
    usage = client.get("/api/sources/crm/usage").json()
    assert sorted(usage["tables"]) == ["leads", "owners"] and usage["relationships"] == 1
    assert usage["secrets"] == ["CRM_POSTGRES_PASSWORD"] and usage["used_by"] == []
    removed = client.delete("/api/sources/crm?tables=true&secrets=true")
    assert removed.status_code == 200, removed.text
    after = load_project(project.root).project
    assert after.model.entity("leads") is None and not any(s.name == "crm" for s in after.manifest.sources)
    assert "CRM_POSTGRES_PASSWORD" not in secret_file.read(project.root)
