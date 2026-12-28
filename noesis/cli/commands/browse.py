"""Browse command: interactive episode browser TUI."""
from __future__ import annotations

import argparse

from ..context import CLIContext
from ..render.base import OutputRenderer


class BrowseCommand:
    """Interactive episode browser using Textual TUI."""

    name = "browse"
    help = "Interactive episode browser (TUI)"

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "-n", "--limit",
            type=int,
            default=50,
            help="Maximum episodes to load (default: 50)",
        )

    def run(self, args: argparse.Namespace, ctx: CLIContext, renderer: OutputRenderer) -> int:
        """Launch the interactive browser."""
        try:
            from ..tui.browse import run_browse
        except ImportError as e:
            renderer.echo(f"Textual not available: {e}")
            renderer.echo("Install with `uv add 'noesis-core[ui]'` or `pip install 'noesis-core[ui]'`.")
            return 1

        # Fetch episodes
        episodes = ctx.listed_runs(args.limit)

        if not episodes:
            renderer.echo("No episodes found. Run some tasks first!")
            renderer.echo("  $ noesis run 'your task here'")
            return 0

        # Launch the TUI
        run_browse(episodes)
        return 0


COMMAND = BrowseCommand()
