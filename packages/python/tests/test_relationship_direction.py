"""A relationship means the same whichever way it is drawn: checks go on the side that points."""

import yaml

from murakumo import edit
from murakumo.generate import generate
from murakumo.generate.verify import explain
from murakumo.project import load_project
from murakumo.scaffold import init_project
from murakumo.validate import validate_project


def _project(tmp_path, relationship):
    project = init_project(tmp_path / "shop")
    folder = project.root / "model" / "entities" / "nyc_tlc"
    for name, columns in {
        "customers": [{"name": "customer_id", "type": "string", "key": "primary", "nullable": False}],
        "loans": [
            {"name": "loan_id", "type": "string", "key": "primary", "nullable": False},
            {"name": "borrower_id", "type": "string"},
        ],
    }.items():
        (folder / f"{name}.yaml").write_text(yaml.safe_dump({"name": name, "source": "nyc_tlc", "attributes": columns}))
    path = project.root / "model" / "relationships.yaml"
    existing = yaml.safe_load(path.read_text()) if path.exists() else {"relationships": []}
    existing["relationships"] = [*(existing.get("relationships") or []), relationship]
    path.write_text(yaml.safe_dump(existing, sort_keys=False))
    return load_project(project.root).project


def _relationship_tests(project):
    models = next(v for k, v in generate(project).files.items() if k.endswith("_nyc_tlc__models.yml"))
    out = []
    for model in yaml.safe_load(models)["models"]:
        for column in model.get("columns", []):
            for test in column.get("data_tests", column.get("tests", [])):
                if isinstance(test, dict) and "relationships" in test:
                    out.append(
                        (
                            model["name"],
                            column["name"],
                            test["relationships"]["arguments"]["to"]
                            if "arguments" in test["relationships"]
                            else test["relationships"]["to"],
                        )
                    )
    return out


def test_one_to_many_from_the_parent_is_checked_on_the_child(tmp_path):
    drawn = {
        "from": "customers",
        "to": "loans",
        "cardinality": "one_to_many",
        "keys": [{"from": "customer_id", "to": "borrower_id"}],
    }
    project = _project(tmp_path, drawn)
    assert not [d for d in validate_project(project) if d.code in ("MK302", "MK333")]
    tests = [t for t in _relationship_tests(project) if "customers" in t[2] or "loans" in t[2]]
    assert tests == [("stg_nyc_tlc__loans", "borrower_id", "ref('stg_nyc_tlc__customers')")]


def test_a_relationship_drawn_the_wrong_way_is_named_and_reversed(tmp_path):
    drawn = {"from": "customers", "to": "loans", "keys": [{"from": "customer_id", "to": "borrower_id"}]}
    project = _project(tmp_path, drawn)
    warned = [d.message for d in validate_project(project) if d.code == "MK333"]
    assert len(warned) == 1 and "wrong way round" in warned[0] and "loans → customers" in warned[0]
    rel = next(r for r in project.model.relationships if r.from_ == "customers")
    edit.reverse_relationship(project, rel.id)
    assert (rel.from_, rel.to, rel.cardinality.value) == ("loans", "customers", "many_to_one")
    assert [(k.from_, k.to) for k in rel.keys] == [("borrower_id", "customer_id")]
    assert not [d for d in validate_project(project) if d.code in ("MK302", "MK333")]


def test_failed_checks_are_explained():
    said = explain(
        "relationships",
        {"column_name": "contactid", "to": "ref('stg_x__parties')", "field": "customer_id"},
        "stg_x__contacts",
        191,
    )
    assert said.startswith("191 rows of stg_x__contacts have a contactid that no stg_x__parties row has in customer_id")
    assert "wrong way round" in said
    assert explain("not_null", {"column_name": "firstname"}, "stg_x__contacts", 40).startswith(
        "40 rows of stg_x__contacts have no firstname, which is marked never empty. If it can be empty"
    )
    assert explain("not_null", {"column_name": "x"}, "t", 0) is None
