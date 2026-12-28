from __future__ import annotations

import argparse

from noesis.io import _check_artifact, _episode_dir
from noesis.trace.summary import SUMMARY_FILE, read_summary
from ..query import remote_summary
from ..context import CLIContext
from ..render.base import OutputRenderer


class ShowCommand:
    name = "show"
    help = "Show a single episode summary"

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("episode_id", help="Episode identifier")
        parser.add_argument("-j", "--json", action="store_true", help="JSON output")
        parser.add_argument("-q", "--quiet", action="store_true", help="Print id only")

    def run(self, args: argparse.Namespace, ctx: CLIContext, renderer: OutputRenderer) -> int:
        root = _episode_dir(args.episode_id, ctx.episode_layout)
        if root is None:
            summary = remote_summary(ctx.ns, ctx.runtime_context, args.episode_id)
        else:
            _check_artifact(root, SUMMARY_FILE)
            summary = read_summary(root)
        if args.json:
            renderer.json(summary)
            return 0
        if args.quiet:
            renderer.echo(summary.get("episode_id", ""))
            return 0
        renderer.print_summary(summary)
        return 0


COMMAND = ShowCommand()
