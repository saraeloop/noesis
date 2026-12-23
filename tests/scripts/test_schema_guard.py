"""Exercise the published layout without regenerating or modifying checked-in schemas."""

import json
from pathlib import Path
from shutil import copytree

import pytest

from scripts import gen_schema, schema_guard


@pytest.mark.parametrize("name", ["event", "state"])
def test_guard_checks_published_schema_mirrors_without_writing(tmp_path, monkeypatch, name):
    root = Path(gen_schema.__file__).resolve().parents[1]
    for directory in ("docs/schema", "noesis/trace/schemas", "noesis/state", "internals/schema"):
        copytree(root / directory, tmp_path / directory)
    monkeypatch.setattr(gen_schema, "BASE_DIR", tmp_path)
    monkeypatch.setattr(gen_schema, "SCHEMA_SRC_DIR", tmp_path / "internal_docs/schema")
    monkeypatch.setattr(gen_schema, "SCHEMA_OUT_DIR", tmp_path / "docs/schema")
    assert gen_schema.main(["--check"]) == 0
    assert not (tmp_path / "docs/schema/MANIFEST.json").exists()
    mirror = next((tmp_path / "docs/schema" / name).glob("*.json"))
    changed = json.dumps({**json.loads(mirror.read_text()), "title": "Unexpected drift"})
    mirror.write_text(changed)
    assert gen_schema.main(["--check"]) != 0
    assert mirror.read_text() == changed


def test_guard_reports_unversioned_prompt_change(monkeypatch):
    path = schema_guard.SCHEMA_SRC_DIR / "prompt.v1.yaml"
    rel = path.relative_to(schema_guard.BASE_DIR).as_posix()
    monkeypatch.setattr(schema_guard, "_guard_generator", lambda: None)
    monkeypatch.setattr(schema_guard, "_resolve_base_ref", lambda _: "base")
    monkeypatch.setattr(schema_guard, "_list_changed_files", lambda _: [rel])
    old = {**schema_guard._load_yaml(path), "required": []}
    monkeypatch.setattr(schema_guard, "_load_yaml_from_git", lambda *_: old)
    assert [(f.code, f.file) for f in schema_guard.run_guard()] == [(2, rel)]
