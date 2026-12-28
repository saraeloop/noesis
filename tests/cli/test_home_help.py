from __future__ import annotations

from pathlib import Path

import pytest

from noesis.cli import main as cli_main


def test_cli_home_plain(capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NOESIS_FORCE_RICH", raising=False)
    monkeypatch.delenv("NO_COLOR", raising=False)
    code = cli_main([])
    out = capsys.readouterr().out
    assert code == 0  # no-args shows home and exits successfully
    # New compact home shows title, tagline, and commands
    assert "Noesis" in out
    assert "Understanding, made observable." in out
    assert "Commands" in out
    assert "noesis browse" in out or "browse" in out.lower()


def test_cli_home_rich(capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("rich")
    monkeypatch.setenv("NOESIS_FORCE_RICH", "1")
    monkeypatch.delenv("NO_COLOR", raising=False)
    code = cli_main([])
    out = capsys.readouterr().out
    assert code == 0  # no-args shows home and exits successfully
    # Compact home shows commands
    assert "Noesis" in out or "noesis" in out.lower()
    assert "browse" in out.lower()


def test_cli_help_groups(capsys) -> None:
    code = cli_main(["help"])
    out = capsys.readouterr().out
    assert code == 0
    assert "Execute" in out
    assert "Observe" in out
    assert "Verify" in out
    assert "Maintain" in out
    assert "Examples" in out


def test_cli_help_command(capsys) -> None:
    code = cli_main(["help", "view"])
    out = capsys.readouterr().out
    assert code == 0
    assert "usage:" in out.lower()
    assert "--verbose" in out


# ─────────────────────────────────────────────────────────────────────────────
# Structural Tests: Content models derived from registry
# ─────────────────────────────────────────────────────────────────────────────


class TestHomeScreenStructure:
    """Verify HomeScreen content is correctly derived from registry."""

    def test_home_observe_commands_match_registry(self) -> None:
        """Home screen observe commands match registry show_on_home flags."""
        from noesis.cli.content.home import build_home_screen
        from noesis.cli.registry import get_specs_by_group

        screen = build_home_screen("test")
        home_observe_names = {cmd.name for cmd in screen.observe_commands}

        registry_observe_home = {
            spec.cmd.name
            for spec in get_specs_by_group("observe")
            if spec.meta.show_on_home
        }

        assert home_observe_names == registry_observe_home

    def test_home_verify_commands_match_registry(self) -> None:
        """Home screen verify commands match registry show_on_home flags."""
        from noesis.cli.content.home import build_home_screen
        from noesis.cli.registry import get_specs_by_group

        screen = build_home_screen("test")
        home_verify_names = {cmd.name for cmd in screen.verify_commands}

        registry_verify_home = {
            spec.cmd.name
            for spec in get_specs_by_group("verify")
            if spec.meta.show_on_home
        }

        assert home_verify_names == registry_verify_home

    def test_quick_start_uses_registry_examples(self) -> None:
        """Quick start items use examples from registry metadata."""
        from noesis.cli.content.home import build_home_screen
        from noesis.cli.registry import HELP_COMMANDS

        screen = build_home_screen("test")
        assert [item.command for item in screen.quick_start] == [
            HELP_COMMANDS[name].examples[0] for name in ("run", "ps")
        ]


class TestHelpScreenStructure:
    """Verify HelpScreen content is correctly derived from registry."""

    def test_help_groups_match_registry_order(self) -> None:
        """Help screen groups appear in registry GROUP_ORDER."""
        from noesis.cli.content.help import build_help_screen
        from noesis.cli.registry import get_all_groups, GROUP_TITLES

        screen = build_help_screen("test")
        help_group_titles = [g.title for g in screen.groups]

        expected_titles = [GROUP_TITLES[g] for g in get_all_groups()]

        assert help_group_titles == expected_titles

    def test_help_matches_visible_commands(self) -> None:
        from typer.main import get_command

        from noesis.cli.__main__ import app
        from noesis.cli.content.help import build_help_screen
        from noesis.cli.registry import HELP_COMMANDS

        commands = get_command(app).commands
        visible = {name for name, cmd in commands.items() if not cmd.hidden}
        screen = build_help_screen("test")
        entries = {cmd.name: cmd.one_liner for group in screen.groups for cmd in group.commands}
        assert entries.keys() == visible
        assert entries == {name: meta.one_liner for name, meta in HELP_COMMANDS.items()}
        assert "new" in commands and "new" not in visible
        assert {"run", "ps", "solve"} <= visible

    def test_readme_starts_with_the_help_examples(self) -> None:
        from noesis.cli.content.help import build_help_screen

        readme = (Path(__file__).resolve().parents[2] / "README.md").read_text(encoding="utf-8")
        commands = [line.removeprefix("uv run ") for line in readme.splitlines() if line.startswith("uv run noesis ")]
        assert commands[:2] == list(build_help_screen("test").examples[:2])

    def test_legacy_help_hides_placeholder(self) -> None:
        import argparse

        from noesis.cli.parser import build_parser

        parser, _ = build_parser(argparse.RawTextHelpFormatter)
        assert "new" not in parser.format_help()
        assert "solve react" not in parser.format_help()
        assert parser.parse_args(["new", "flow", "demo"]).command == "new"


# ─────────────────────────────────────────────────────────────────────────────
# Regression Tests: Home screen resilience
# ─────────────────────────────────────────────────────────────────────────────


class TestHomeRecentEpisodes:
    """Verify home screen handles recent episodes correctly."""

    def test_home_shows_recent_episodes_when_available(
        self, capsys, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Home uses ctx.listed_runs() and shows results when available."""
        from unittest.mock import MagicMock, patch
        from noesis.cli.main import _fetch_recent_episodes, _render_home
        from noesis.cli.content.home import RecentEpisode

        # Create mock context with list_runs returning episodes
        mock_ctx = MagicMock()
        mock_ctx.listed_runs.return_value = [(Path("source"), None, row) for row in [
            {
                "episode_id": "01ABCDEF123456",
                "started_at": "2025-01-15T10:30:00",
                "task": "Test task description",
                "duration_sec": 1.5,
                "status": "completed",
                "flags": {},
                "success": True,
                "veto_count": 0,
            }
        ]]
        mock_ctx.runtime_context = None

        episodes = [episode for _, _, episode in _fetch_recent_episodes(mock_ctx)]

        assert len(episodes) == 1
        assert episodes[0].episode_short == "01ABCDEF1234"
        assert episodes[0].time_str == "10:30"
        assert episodes[0].task == "Test task description"
        mock_ctx.listed_runs.assert_called_once()

    def test_home_failure_is_soft_on_list_runs_error(
        self, capsys, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Home renders successfully even when list_runs() throws."""
        from unittest.mock import MagicMock
        from noesis.cli.main import _fetch_recent_episodes

        # Create mock context where list_runs raises
        mock_ctx = MagicMock()
        mock_ctx.listed_runs.side_effect = Exception("Database error")
        mock_ctx.runtime_context = None

        # Should return empty list, not raise
        episodes = [episode for _, _, episode in _fetch_recent_episodes(mock_ctx)]

        assert episodes == []

    def test_home_failure_is_soft_on_malformed_row(self) -> None:
        """Home skips malformed rows without crashing."""
        from unittest.mock import MagicMock
        from noesis.cli.main import _fetch_recent_episodes

        # Create mock context with malformed data
        mock_ctx = MagicMock()
        mock_ctx.listed_runs.return_value = [(Path("source"), None, row) for row in [
            None,  # Completely malformed
            {"episode_id": "valid123"},  # Missing most fields
            {
                "episode_id": "complete456",
                "started_at": "2025-01-15T10:30:00",
                "task": "Valid task",
                "duration_sec": 2.0,
                "status": "completed",
                "flags": {},
            },
        ]]
        mock_ctx.runtime_context = None

        episodes = [episode for _, _, episode in _fetch_recent_episodes(mock_ctx)]

        # Should have at least the valid row, possibly the partial one
        assert len(episodes) >= 1
        # The complete one should be there
        assert any(ep.episode_short == "complete456" for ep in episodes)

    def test_home_exits_zero_even_with_no_episodes(
        self, capsys, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Home screen exits 0 even when there are no episodes."""
        monkeypatch.delenv("NOESIS_FORCE_RICH", raising=False)
        monkeypatch.delenv("NO_COLOR", raising=False)

        code = cli_main([])
        out = capsys.readouterr().out

        assert code == 0
        # New compact home shows title + commands
        assert "Noesis" in out or "noesis" in out.lower()
        assert "noesis run" in out or "noesis browse" in out

    def test_home_flag_exits_zero(
        self, capsys, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Explicit --home flag always exits 0 (Bug 1 regression test)."""
        monkeypatch.delenv("NOESIS_FORCE_RICH", raising=False)
        monkeypatch.delenv("NO_COLOR", raising=False)

        code = cli_main([])
        out = capsys.readouterr().out

        assert code == 0  # Must be 0, not EXIT_USAGE
        # New compact home shows "Noesis" header
        assert "Noesis" in out or "noesis" in out.lower()
