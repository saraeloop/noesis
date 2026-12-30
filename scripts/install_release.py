"""Retry only transient exact-pin resolution failures during public release verification."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import subprocess
import time

from scripts.check_release import distributions, simple_missing


def missing_pin(tool: str, version: str, output: str) -> bool:
    requirement = f"noesis-core=={version}"
    if tool == "pip":
        errors = [line.strip() for line in output.splitlines() if line.startswith("ERROR:")]
        if len(errors) != 2 or errors[1] != f"ERROR: No matching distribution found for {requirement}":
            return False
        match = re.fullmatch(
            rf"ERROR: Could not find a version that satisfies the requirement {re.escape(requirement)} \(from versions: (.+)\)",
            errors[0],
        )
        return match is not None and version not in match[1].split(", ")
    # uv 0.9.8 reports a wrapped root conflict when the exact pin is absent.
    # Do not retry a dependency conflict, incompatible Python, or a download failure.
    message = " ".join(output.split())
    return message.endswith(
        f"Because there is no version of {requirement} and you require {requirement}, "
        "we can conclude that your requirements are unsatisfiable."
    )


def install(tool: str, environment: Path, version: str) -> None:
    """Run the real installer, with a small bounded retry for its own stale view."""
    expected = distributions(version)
    requirement = f"noesis-core=={version}"
    if tool == "pip":
        command = [str(environment / "bin/pip"), "install", "--no-cache-dir",
                   "--index-url", "https://pypi.org/simple", requirement]
    elif tool == "uv":
        command = ["uv", "pip", "install", "--no-cache", "--index-url", "https://pypi.org/simple",
                   "--python", str(environment / "bin/python"), requirement]
    else:
        raise ValueError(f"Unsupported installer: {tool}")

    for attempt in range(6):
        result = subprocess.run(
            command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            errors="replace", env={**os.environ, "NO_COLOR": "1"}, check=False,
        )
        print(result.stdout, end="", flush=True)
        if result.returncode == 0:
            return
        if attempt == 5 or not missing_pin(tool, version, result.stdout):
            raise subprocess.CalledProcessError(result.returncode, command)
        # Preserve the conflict/yank/hash gate before trying the resolver again.
        simple_missing(expected)
        print(f"{tool} cannot yet resolve {requirement}; retrying ({attempt + 1}/5)", flush=True)
        time.sleep(10)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("tool", choices=["pip", "uv"])
    parser.add_argument("environment", type=Path)
    parser.add_argument("version")
    args = parser.parse_args()
    install(args.tool, args.environment, args.version)


if __name__ == "__main__":
    main()
