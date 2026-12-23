from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path

import pytest

from noesis.domain.process import Process
from noesis.infrastructure.layout_migration import migrate_layout
from noesis.runtime.paths import resolve_noesis_paths


def _write_summary(run_dir: Path, episode_id: str) -> None:
    payload = {
        "schema_version": "1.3.0",
        "episode_id": episode_id,
        "task": "legacy task",
        "started_at": "2025-01-01T00:00:00Z",
        "duration_sec": 0.1,
        "flags": {"mode": "off"},
        "metrics": {"success": 1},
    }
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "summary.json").write_text(json.dumps(payload), encoding="utf-8")


def test_migrate_layout_copies_legacy_artifacts(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    legacy_run = runs_dir / "ep_legacy"
    _write_summary(legacy_run, "ep_legacy")

    legacy_processes = runs_dir / "processes"
    legacy_processes.mkdir(parents=True, exist_ok=True)
    (legacy_processes / "proc_1.json").write_text(
        json.dumps(
            {
                "process_id": "proc_1",
                "process_name": "proc",
                "kind": "oneshot",
                "status": "idle",
                "created_at": "2025-01-01T00:00:00Z",
                "last_seen_at": "2025-01-01T00:00:00Z",
                "active_run_id": None,
                "last_run_outcome": None,
                "run_index": 0,
            }
        )
    )

    layout = resolve_noesis_paths(workspace=None, runs_dir=runs_dir)
    result = migrate_layout(layout)

    assert result.episodes_copied == 1
    assert result.processes_copied == 1
    assert (layout.episodes_dir / "ep_legacy").exists()
    assert (layout.processes_dir / "proc_1.json").exists()
    assert {p.name for p in layout.root.iterdir()} == {"episodes", "processes"}
    report = json.loads((runs_dir / ".noesis-ci/migrations/MIGRATED_FROM.json").read_text())
    assert datetime.fromisoformat(report.pop("migrated_at")).utcoffset() is not None
    assert report == result.to_dict()


def test_retry_via_aliases_keeps_historical_marker_records_and_locks(tmp_path: Path) -> None:
    store = tmp_path / "store"
    root = store / ".noesis"
    (root / "processes").mkdir(parents=True)
    alias = tmp_path / "alias"
    alias.mkdir()
    (alias / ".noesis").symlink_to(root, target_is_directory=True)
    legacy = store / "processes/p.json"
    legacy.parent.mkdir()
    legacy.write_text(json.dumps(Process("p", "daily", run_index=2, next_run_index=9).to_dict()))
    protected = [
        root / "MIGRATED_FROM.json",
        root / "processes/p.lock",
        root / "episodes/ep_sealed/final.json",
        store / ".noesis-locks/episodes/key/ep_sealed.lock",
    ]
    for path in protected:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"keep")
    before = [(p.stat().st_ino, p.read_bytes()) for p in protected]
    original = legacy.read_bytes()
    destination = root / "processes/p.json"
    report = store / ".noesis-ci/migrations/MIGRATED_FROM.json"
    for index, runs in enumerate((store, root, root / "episodes", alias)):
        layout = resolve_noesis_paths(workspace=None, runs_dir=runs)
        result = migrate_layout(layout)
        assert not result.warnings
        assert result.processes_copied == (1 if index == 0 else 0)
        assert json.loads(report.read_text())["processes_copied"] == result.processes_copied
        assert destination.read_bytes() == original == legacy.read_bytes()
        assert [(p.stat().st_ino, p.read_bytes()) for p in protected] == before
    assert not (alias / ".noesis-ci").exists()


def test_direct_legacy_stores_have_separate_reports(tmp_path: Path) -> None:
    for name in ("first", "second"):
        store = tmp_path / name
        (store / "episodes").mkdir(parents=True)
        migrate_layout(resolve_noesis_paths(workspace=None, runs_dir=store))
        assert not (store / "MIGRATED_FROM.json").exists()
    for name in ("first", "second"):
        assert (tmp_path / ".noesis-ci/migrations/legacy" / name / "MIGRATED_FROM.json").is_file()


@pytest.mark.parametrize("redirect", [".noesis-ci", ".noesis-ci/migrations", ".noesis-ci/migrations/MIGRATED_FROM.json"])
def test_redirected_report_cannot_enter_evidence(tmp_path: Path, redirect: str) -> None:
    layout = resolve_noesis_paths(workspace=None, runs_dir=tmp_path)
    sealed = layout.episodes_dir / "ep_one"
    sealed.mkdir(parents=True)
    (sealed / "final.json").write_bytes(b"seal")
    link = tmp_path / redirect
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(sealed, target_is_directory=True)
    result = migrate_layout(layout)
    assert any("migration report" in warning for warning in result.warnings)
    assert link.is_symlink()
    assert list(sealed.iterdir()) == [sealed / "final.json"]
    assert not (layout.root / "MIGRATED_FROM.json").exists()


def test_report_publication_failure_can_be_retried(tmp_path: Path, monkeypatch) -> None:
    layout = resolve_noesis_paths(workspace=None, runs_dir=tmp_path)
    marker = tmp_path / ".noesis-ci/migrations/MIGRATED_FROM.json"
    marker.parent.mkdir(parents=True)
    marker.write_bytes(b"previous")

    def interrupt(self, target):
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", interrupt)
        result = migrate_layout(layout)
    assert any("interrupted" in warning for warning in result.warnings)
    assert marker.read_bytes() == b"previous"
    assert list(marker.parent.iterdir()) == [marker]
    assert not (layout.root / "MIGRATED_FROM.json").exists()
    assert not migrate_layout(layout).warnings
    assert json.loads(marker.read_text())["warnings"] == []


@pytest.mark.parametrize("relative", ["runs", "episodes/aux"])
def test_direct_store_inside_runtime_cannot_publish_report(tmp_path: Path, relative: str) -> None:
    runtime = tmp_path / ".noesis"
    direct = runtime / relative
    (direct / "episodes").mkdir(parents=True)
    layout = resolve_noesis_paths(workspace=None, runs_dir=direct)
    result = migrate_layout(layout)
    assert not list(runtime.rglob(".noesis-ci"))
    assert any("migration report" in warning for warning in result.warnings)


def test_report_directory_cannot_double_as_legacy_registry(tmp_path: Path) -> None:
    reports = tmp_path / ".noesis-ci/migrations"
    reports.mkdir(parents=True)
    (tmp_path / "processes").symlink_to(reports, target_is_directory=True)
    record = reports / "MIGRATED_FROM.json"
    original = json.dumps(Process("MIGRATED_FROM", "daily", run_index=4, next_run_index=11).to_dict())
    record.write_text(original)
    layout = resolve_noesis_paths(workspace=None, runs_dir=tmp_path)
    result = migrate_layout(layout)
    assert record.read_text() == original
    assert (layout.processes_dir / record.name).read_text() == original
    assert any("migration report" in warning for warning in result.warnings)


def test_report_alias_uses_the_same_store_on_case_insensitive_volumes(tmp_path: Path) -> None:
    (tmp_path / ".noesis/episodes").mkdir(parents=True)
    alias = tmp_path / ".NOESIS"
    if not alias.exists():
        pytest.skip("case-sensitive filesystem")
    layout = resolve_noesis_paths(workspace=None, runs_dir=alias)
    assert not migrate_layout(layout).warnings
    assert (tmp_path / ".noesis-ci/migrations/MIGRATED_FROM.json").is_file()


def test_unencodable_warning_does_not_lose_result(tmp_path: Path, monkeypatch) -> None:
    from noesis.infrastructure import layout_migration

    def warn(layout, result):
        result.warnings.append("legacy path with invalid byte: \udcff")

    monkeypatch.setattr(layout_migration, "_copy_episodes", warn)
    layout = resolve_noesis_paths(workspace=None, runs_dir=tmp_path)
    result = migrate_layout(layout)
    assert len(result.warnings) == 2
    assert "migration report" in result.warnings[-1]
    assert not (tmp_path / ".noesis-ci").exists()
