from __future__ import annotations

from io import StringIO
from pathlib import Path

import pytest

from noesis.cli.view_models import build_episode_dashboard


def test_rich_viewer_output_contains_tables(demo_run: Path) -> None:
    pytest.importorskip("rich")
    from rich.console import Console
    from rich.theme import Theme

    from noesis.cli.render.richy import RichRenderer

    view = build_episode_dashboard(demo_run, validate=True)
    assert view.validation_issues == []

    console = Console(
        file=StringIO(),
        record=True,
        force_terminal=True,
        width=120,
        color_system=None,
        theme=Theme({"title": "bold"}),
    )
    renderer = RichRenderer(console)
    renderer.print_viewer(view)

    output = console.export_text()
    assert "KPIs" in output
    assert "Execution Map" in output
    assert "Verification" in output
    assert "Timeline" in output
    assert "┌" in output and "┐" in output, "expected table borders in rich output"
    # Check column headers exist (spacing may vary due to column widths)
    assert "Δt" in output and "PHASE" in output and "SUMMARY" in output


@pytest.mark.parametrize("width", [1, 20, 40, 64, 80, 120])
def test_list_keeps_copyable_episode_ids(width: int) -> None:
    from rich.console import Console
    from rich.theme import Theme

    from noesis.cli.render.richy import RichRenderer
    from noesis.cli.theme import build_theme_tokens

    console = Console(
        file=StringIO(), record=True, width=width, theme=Theme(build_theme_tokens().styles),
    )
    renderer = RichRenderer(console)
    ids = ["ep_" + "1" * 26, "ep_20251104_155501_805857_c5f4_s0"]
    rows = [
        {"episode_id": eid, "started_at": "2026-12-23T12:00:00+00:00", "task": "test " * 30}
        for eid in ids
    ]
    renderer.print_list(rows)
    output = console.export_text()
    for eid in ids:
        assert eid in output.split()
    renderer.print_list(rows, quiet=True)
    assert console.export_text().splitlines() == ids
