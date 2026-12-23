"""Help screen content model, derived from registry."""
from __future__ import annotations

from dataclasses import dataclass

from ..registry import GROUP_TITLES, HELP_COMMANDS, get_all_groups


@dataclass(frozen=True)
class CommandInfo:
    """Command info for help display."""

    name: str
    one_liner: str


@dataclass(frozen=True)
class CommandGroupInfo:
    """A group of commands for help display."""

    title: str
    commands: tuple[CommandInfo, ...]


@dataclass(frozen=True)
class HelpScreen:
    """Help screen content model."""

    version: str
    tagline: str
    usage: str
    groups: tuple[CommandGroupInfo, ...]
    examples: tuple[str, ...]
    footer: str


def build_help_screen(version: str) -> HelpScreen:
    """
    Build help screen from registry metadata.

    Args:
        version: The Noēsis version string.

    Returns:
        A HelpScreen instance with all content derived from the registry.
    """
    groups = tuple(
        CommandGroupInfo(
            title=GROUP_TITLES[group],
            commands=tuple(
                CommandInfo(name=name, one_liner=meta.one_liner)
                for name, meta in HELP_COMMANDS.items()
                if meta.group == group
            ),
        )
        for group in get_all_groups()
    )

    return HelpScreen(
        version=version,
        tagline="Run, inspect, and govern cognitive episodes.",
        usage="noesis <command> [options]",
        groups=groups,
        examples=tuple(HELP_COMMANDS[name].examples[0] for name in ("run", "ps", "version")),
        footer="Tip: noesis help <command> or noesis <command> -h for details.",
    )
