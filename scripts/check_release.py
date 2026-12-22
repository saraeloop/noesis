"""Check release contents and reconcile a candidate with the public PyPI index."""

from __future__ import annotations

import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import time
from urllib.error import HTTPError
from urllib.request import urlopen
import zipfile


def distributions(version: str) -> dict[str, str]:
    if not re.fullmatch(r"[1-9]\d*\.\d+\.\d+", version):
        raise ValueError("Expected a stable release version")
    files = {f"noesis_core-{version}{suffix}" for suffix in ("-py3-none-any.whl", ".tar.gz")}
    if {p.name for p in Path("dist").iterdir()} != files:
        raise ValueError("Unexpected distribution inventory")
    return {name: sha256((Path("dist") / name).read_bytes()).hexdigest() for name in sorted(files)}


def inspect() -> None:
    tracked = set(subprocess.check_output(["git", "ls-files"], text=True).splitlines())
    with zipfile.ZipFile(next(Path("dist").glob("*.whl"))) as wheel:
        files = {n for n in wheel.namelist() if ".dist-info/" not in n}
        if wheel.testzip() is not None or not files or any(
            not n.startswith("noesis/") or n not in tracked or wheel.read(n) != Path(n).read_bytes()
            for n in files
        ):
            raise ValueError("Wheel differs from the tracked package")
    with tarfile.open(next(Path("dist").glob("*.tar.gz"))) as source:
        entries = {m.name.split("/", 1)[1] for m in source if m.isfile()} - {"PKG-INFO"}
        if any(m.issym() or m.islnk() for m in source):
            raise ValueError("Unexpected distribution link")
    if not files <= entries <= tracked or any(
        n.startswith("docs/internal/") or
        (not n.startswith(("noesis/", "docs/")) and n not in {"README.md", "pyproject.toml", "LICENSE", ".gitignore"})
        for n in entries
    ):
        raise ValueError("Unexpected source distribution contents")
    print(f"Checked {len(files)} package files and {len(entries)} source entries")


def missing(expected: dict[str, str], urls: list[dict]) -> set[str]:
    """Refuse mismatches, yanks or unexpected files even during a partial retry."""
    pending = set(expected)
    for item in urls:
        name = item["filename"]
        if name not in pending or item["yanked"] or item["digests"]["sha256"] != expected[name]:
            raise ValueError(f"Conflicting PyPI artifact: {name}")
        pending.remove(name)
    return pending


def index(version: str) -> list[dict]:
    try:
        with urlopen(f"https://pypi.org/pypi/noesis-core/{version}/json", timeout=30) as response:
            data = json.load(response)
    except HTTPError as exc:
        if exc.code == 404:
            return []
        raise
    if data["info"]["name"] != "noesis-core" or data["info"]["version"] != version:
        raise ValueError("Wrong project or version returned by PyPI")
    return data["urls"]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["inspect", "pending", "verify"])
    parser.add_argument("version")
    args = parser.parse_args()
    expected = distributions(args.version)
    if args.mode == "inspect":
        inspect()
        return
    if args.mode == "pending":
        todo = missing(expected, index(args.version))
        Path("pending").mkdir()
        for name in todo:
            shutil.copyfile(Path("dist") / name, Path("pending") / name)
        print(len(todo))
        return
    for attempt in range(12):
        urls = index(args.version)
        if not missing(expected, urls):
            for item in urls:
                if not item["url"].startswith("https://files.pythonhosted.org/"):
                    raise ValueError("Unexpected PyPI download host")
                with urlopen(item["url"], timeout=30) as response:
                    if sha256(response.read()).hexdigest() != expected[item["filename"]]:
                        raise ValueError("Published bytes differ from the verified build")
            print("Both published distributions match")
            return
        time.sleep(10)
    raise RuntimeError("PyPI did not serve the complete release")


if __name__ == "__main__":
    main()
