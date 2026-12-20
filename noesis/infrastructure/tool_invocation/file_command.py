"""Local subprocess profile with one declared file target as the final argument."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from noesis.domain.tool_contract import (
    PreflightBinding,
    PreparedToolInvocation,
    ToolIdentity,
    ToolProtocol,
    fingerprint_payload,
)
from noesis.runtime.artifacts.manifest import compute_sha256


class FileCommandNormalizer:
    def validate_and_normalize(
        self, *, protocol: ToolProtocol, tool: ToolIdentity, payload: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        target = Path(payload["target"])
        return {
            "argv": [*payload["argv"], str(target)],
            "cwd": str(target.parent),
            "env": {},
            "timeout_ms": payload["timeout_ms"],
        }


class FileCommandPreflight:
    def compute(self, *, invocation: PreparedToolInvocation) -> PreflightBinding:
        argv = invocation.payload.normalized_payload["argv"]
        executable, target = Path(argv[0]), Path(argv[-1])
        if not target.parent.is_dir() or not executable.is_file():
            raise ValueError("working directory or executable unavailable")
        if target.resolve() != target or executable.resolve(strict=True) != executable:
            raise ValueError("file command paths changed")
        try:
            target.stat()
        except FileNotFoundError:
            digest = None
        else:
            if not target.is_file():
                raise ValueError("target must be a regular file or absent")
            digest = compute_sha256(target)
        witness = {"target": str(target), "contents": digest, "executable": compute_sha256(executable)}
        return PreflightBinding(impact_hash=fingerprint_payload(witness), witness=witness)
