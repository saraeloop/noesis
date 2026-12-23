"""Filesystem boundaries for the local episode writer guard."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import os
from pathlib import Path
import subprocess
import sys

import pytest

from noesis.domain.run_lifecycle import RunLifecycleError, RunSealedError
from noesis.infrastructure import episode_admission, locking
from noesis.infrastructure.episode_admission import admit_episode
from noesis.runtime.paths import NoesisPaths, resolve_noesis_paths


@pytest.fixture
def layout(tmp_path: Path) -> NoesisPaths:
    root = tmp_path / "runs"
    root.mkdir()
    paths = resolve_noesis_paths(workspace=tmp_path, runs_dir=root)
    (paths.episodes_dir / "ep_A").mkdir(parents=True)
    return paths


def test_persistent_private_identity_and_cleanup(layout: NoesisPaths) -> None:
    home = layout.root.parent
    with pytest.raises(OSError, match="adapter"):
        with admit_episode(layout, "ep_A") as directory:
            assert not list(directory.iterdir())
            (sidecar,) = (home / ".noesis-locks" / "episodes").glob("*/ep_A.lock")
            identity = sidecar.stat()
            if os.name == "posix":
                assert identity.st_mode & 0o077 == 0
            with (
                pytest.raises(RunLifecycleError, match="busy"),
                admit_episode(layout, "ep_A"),
            ):
                pytest.fail("recursive admission")
            with admit_episode(layout, "ep_B", fresh=True) as fresh:
                assert not fresh.exists()
            raise OSError("adapter")
    with admit_episode(layout, "ep_A"):
        assert os.path.samestat(sidecar.stat(), identity)
    assert not list(layout.root.rglob("*.lock"))


def test_ambiguous_legacy_and_fresh_collision(layout: NoesisPaths) -> None:
    with pytest.raises(RunLifecycleError), admit_episode(layout, "ep_A", fresh=True):
        pytest.fail("fresh admission reused an ID")
    (layout.root.parent / "ep_A").mkdir()
    with (
        pytest.raises(RunLifecycleError, match="ambiguous"),
        admit_episode(layout, "ep_A"),
    ):
        pytest.fail("chose an ambiguous store")
    assert not (layout.root.parent / ".noesis-locks").exists()


def test_case_alias_when_supported(layout: NoesisPaths) -> None:
    alias = layout.root.parent / ".NOESIS" / "EPISODES"
    if not alias.exists():
        pytest.skip("case-sensitive volume")
    alternate = replace(layout, episodes_dir=alias)
    with admit_episode(layout, "ep_A"):
        with (
            pytest.raises(RunLifecycleError, match="busy"),
            admit_episode(alternate, "ep_a"),
        ):
            pytest.fail("case alias split ownership")
        with (
            pytest.raises(RunLifecycleError),
            admit_episode(alternate, "ep_a", fresh=True),
        ):
            pytest.fail("case variant reused an existing ID")


@pytest.mark.parametrize(
    "unsafe", ["ep_../x", "../ep_A", "ep_A/../ep_A", "ep_A\\child"]
)
def test_invalid_basename(layout: NoesisPaths, unsafe: str) -> None:
    with pytest.raises(RunLifecycleError), admit_episode(layout, unsafe):
        pytest.fail("accepted an unsafe ID")


def test_backend_failure_and_sealed_precedence(
    layout: NoesisPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(locking, "fcntl", None)
    monkeypatch.setattr(locking, "msvcrt", None)
    with (
        pytest.raises(RunLifecycleError, match="backend"),
        admit_episode(layout, "ep_A"),
    ):
        pytest.fail("no lock backend")
    (layout.episodes_dir / "ep_A" / "final.json").touch()
    with pytest.raises(RunSealedError), admit_episode(layout, "ep_A"):
        pytest.fail("reopened an incomplete seal")


@pytest.mark.skipif(os.name != "posix", reason="Unix file permissions")
def test_no_permissive_or_redirected_sidecar(
    layout: NoesisPaths, tmp_path: Path
) -> None:
    locks = layout.root.parent / ".noesis-locks"
    locks.mkdir()
    locks.chmod(0o755)
    with (
        pytest.raises(RunLifecycleError, match="permissions"),
        admit_episode(layout, "ep_A"),
    ):
        pytest.fail("accepted unsafe permissions")
    locks.chmod(0o700)
    redirect = tmp_path / "redirect"
    redirect.mkdir(mode=0o700)
    (locks / "episodes").symlink_to(redirect)
    with pytest.raises(RunLifecycleError), admit_episode(layout, "ep_A"):
        pytest.fail("followed coordination symlink")
    assert not list(redirect.iterdir())


def test_resolution_rechecked_under_lock(
    layout: NoesisPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    @contextmanager
    def rotate(path: Path):
        with locking.try_episode_lock(path):
            root = layout.episodes_dir / "ep_A"
            root.rename(root.with_name("moved"))
            root.mkdir()
            yield

    monkeypatch.setattr(episode_admission, "try_episode_lock", rotate)
    with (
        pytest.raises(RunLifecycleError, match="changed"),
        admit_episode(layout, "ep_A"),
    ):
        pytest.fail("used replacement evidence")


@pytest.mark.skipif(not hasattr(os, "fork"), reason="Unix fork")
def test_child_drops_inherited_handle_without_unlocking_parent(
    layout: NoesisPaths,
) -> None:
    # Fork in a separate, single-threaded interpreter. The descendant stays
    # alive until the parent has released and reacquired the original lock.
    script = """
import os, sys
from pathlib import Path
from noesis.domain.run_lifecycle import RunLifecycleError
from noesis.infrastructure.episode_admission import admit_episode
from noesis.runtime.paths import resolve_noesis_paths
layout = resolve_noesis_paths(workspace=None, runs_dir=Path(sys.argv[1]))
ready, signal = os.pipe()
finish, release = os.pipe()
with admit_episode(layout, "ep_A"):
    pid = os.fork()
    if not pid:
        os.close(ready)
        os.close(release)
        try:
            with admit_episode(layout, "ep_A"):
                os._exit(1)
        except RunLifecycleError as exc:
            assert "busy" in str(exc)
        os.write(signal, b"1")
        os.read(finish, 1)
        os._exit(0)
    os.close(signal)
    os.close(finish)
    assert os.read(ready, 1) == b"1"
try:
    with admit_episode(layout, "ep_A"):
        pass
finally:
    os.close(release)
    assert os.waitpid(pid, 0)[1] == 0
"""
    subprocess.run(
        [sys.executable, "-I", "-c", script, str(layout.root)], check=True, timeout=10
    )


def test_same_id_in_independent_stores(layout: NoesisPaths, tmp_path: Path) -> None:
    other = resolve_noesis_paths(workspace=tmp_path, runs_dir=tmp_path / "different")
    (other.episodes_dir / "ep_A").mkdir(parents=True)
    with admit_episode(layout, "ep_A") as first, admit_episode(other, "ep_A") as second:
        assert not first.samefile(second)


def test_dangling_lock_link_never_creates_its_target(
    layout: NoesisPaths,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    with admit_episode(layout, "ep_A"):
        pass
    locks = layout.root.parent / ".noesis-locks"
    (sidecar,) = locks.rglob("ep_A.lock")
    target = tmp_path / "outside"
    sidecar.rename(sidecar.with_suffix(".old"))
    try:
        sidecar.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
    with pytest.raises(RunLifecycleError), admit_episode(layout, "ep_A"):
        pytest.fail("accepted a redirected lock")
    assert not target.exists()


def test_custom_layout_binds_lifecycle_to_the_resolved_store(
    layout: NoesisPaths, tmp_path: Path
) -> None:
    import noesis as ns
    from noesis.infrastructure.layout import FileSystemLayoutResolver

    class Redirect(FileSystemLayoutResolver):
        def resolve(self, *, workspace, runs_dir):
            return layout

    session = ns.create_session()
    session.configure(runs_dir=str(tmp_path / "other"), governance_mode="off")
    session.with_ports(layout=(Redirect(), "layout/1.0"))
    episode = session.run("test", intuition=False)
    assert (layout.episodes_dir / episode / "final.json").is_file()
    with pytest.raises(RunSealedError):
        session.checkpoint(episode)
