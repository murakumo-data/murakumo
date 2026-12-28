"""Small things that used to stop someone: install advice that cannot work, a valid murakumo.yaml
that could not be edited, and a broken .proto file that never finished reading."""

import runpy
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from murakumo import extract, install, query, signin
from murakumo.manifest_edit import ManifestEditError, set_section, write_section

MANIFEST = """version: 1
sources:
- name: erp
  from: csv:erp.csv
# taxis
- name: taxi
  from: csv:taxi.csv
governance:
  masking:
    pii: redact
  unmasked_roles:
  - analyst_pii
  - auditor
"""


def test_a_list_at_its_keys_own_indent_is_replaced_whole():
    text = set_section(MANIFEST, ("sources",), [{"name": "one"}])
    data = yaml.safe_load(text)
    assert data["sources"] == [{"name": "one"}]
    assert data["governance"] == yaml.safe_load(MANIFEST)["governance"]


def test_a_nested_list_at_its_keys_own_indent_is_replaced_whole():
    text = set_section(MANIFEST, ("governance", "unmasked_roles"), ["admin"])
    data = yaml.safe_load(text)
    assert data["governance"] == {"masking": {"pii": "redact"}, "unmasked_roles": ["admin"]}
    assert data["sources"] == yaml.safe_load(MANIFEST)["sources"]


def test_a_layout_that_cannot_be_edited_is_explained_and_left_alone(tmp_path):
    text = 'version: 1\n"sources": [\n{name: erp}\n'
    (tmp_path / "murakumo.yaml").write_text(text)
    with pytest.raises(ManifestEditError, match="by hand"):
        write_section(tmp_path, ("sources",), [{"name": "one"}])
    assert (tmp_path / "murakumo.yaml").read_text() == text


def test_missing_packages_are_added_the_way_murakumo_was_installed(monkeypatch):
    monkeypatch.setattr(install, "uv_tool", lambda: True)
    monkeypatch.setattr(install, "_receipt", lambda: (["canvas", "snowflake"], ["dbt-snowflake"]))
    monkeypatch.setitem(sys.modules, "boto3", None)  # importing it fails, as when it is missing
    with pytest.raises(extract.ExtractError) as error:
        extract.aws_session({})
    assert "uv tool install" in str(error.value)
    assert '"murakumo[aws,canvas,snowflake]" --with dbt-snowflake' in str(error.value)


def test_the_standalone_copy_says_pip():
    copy = runpy.run_path(str(Path(extract.__file__)), run_name="extract")
    assert str(copy["_missing"]("AWS needs boto3", "boto3", extra="aws")) == "AWS needs boto3: pip install boto3"


def test_the_aws_form_says_when_boto3_is_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(install, "installed", lambda module: module != "boto3")
    assert "aws" in signin.aws_form(tmp_path, "events", None)["install"]
    monkeypatch.setattr(install, "installed", lambda module: True)
    assert signin.aws_form(tmp_path, "events", None)["install"] is None


def test_a_proto_file_with_an_unclosed_quote_is_read_quickly():
    code = "from murakumo.importers.protobuf import _TOKEN; list(_TOKEN.finditer('\"' + '\\\\a' * 5000))"
    subprocess.run([sys.executable, "-c", code], check=True, timeout=20)
    from murakumo.importers.protobuf import _TOKEN

    assert _TOKEN.findall(r'a = "say \"hi\"";') == ["a", "=", r'"say \"hi\""', ";"]


def test_querying_a_source_without_sqlalchemy_says_how_to_add_it(monkeypatch):
    monkeypatch.setattr(query, "_source_url", lambda project, name: "sqlite://")
    monkeypatch.setitem(sys.modules, "sqlalchemy", None)
    with pytest.raises(query.QueryError, match="sqlalchemy"):
        query._on_source(None, "erp", "select 1", 5)
