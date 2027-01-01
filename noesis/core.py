"""
Execution core for Noēsis.

Responsibilities
    • Entry points: run(), solve(), run_using(), run_graph() (compat), set()
    • Orchestration: create episode IDs/dirs, emit start/terminate events
    • Intuition: normalize policy/mode for EpisodeRunner wiring
    • Adapters: load graph and select the appropriate actuator
    • Summarization: read events → compute metrics → write summary.json with flags

Key invariants
    - Every episode yields a well-formed events.jsonl and summary.json (success, error, or veto).
    - Intuition is optional; when disabled, core behavior is still fully traceable.
    - EpisodeRunner owns cognitive phase boundaries and governance ordering.

Schema
    SCHEMA_VERSION declares the summary schema version baked into artifacts.

Architecture notes
    - _run_impl sets up determinism/context and delegates to _run_episode.
    - EpisodeRunner emits observe → intuition → interpret → plan → direction → governance → act.
    - _finalize_episode centralizes artifact writes (summary, manifest, index).
"""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Final, TYPE_CHECKING, Callable, Mapping, Sequence
import os
import threading
import json
from uuid import uuid4
from ._graph_errors import _GraphFailure
from .domain.state import LineageTracker
from .state.episode import begin_episode
from .episode import EpisodeIndex
# Domain / use-case layer imports
from .domain.planner.minimal import MinimalActuator, MinimalPlanner
from .domain.planner.meta import MetaPlanner
from .domain.faculties.hooks import validate_event_hooks
from .domain.faculties.governance import GovernanceFailurePolicy, GovernanceMode, PreActGovernor
from .infrastructure.episode_admission import EpisodeStorage, admit_episode
from .infrastructure.state_repository import EpisodeContext, RuntimeStateRepository
from .domain.process import ProcessKind, derive_process_identity
from .infrastructure.snapshot import FileSystemSnapshotGateway, FileSystemSnapshotMetadataStore, UtcSnapshotClock
from .infrastructure.verification import FileSystemFileReader
from .infrastructure.actuation.dispatcher import resolve_executor
from .interfaces.observability import RuntimeEventBus
from .interfaces.config import PlannerMode
from .trace.events import read_events, is_terminate_event
from .intuition import Intuition, NullIntuition, IntuitionMode
from .loader import load_graph, GraphSource
from .runtime.utils import now as _now
from .runtime.clock import RuntimeClock
from .runtime.events_emitter import CognitiveEventEmitter
from .runtime.prompt_recorder import PromptRecorder
from .runtime.events import (
    runtime_lifecycle_event,
    start_event as _start_event,
    terminate_event as _terminate_event,
)
from .runtime.normalization import normalize_using
from .runtime.state_projection import build_state_projection_payload, derive_state_links
from .runtime.summary import finalize_summary as _finalize_summary
from .runtime.learning import ensure_learn_file
from .trace.schema import SUMMARY_SCHEMA_VERSION
from .runtime.artifacts.ids import EpisodeIds
from .runtime.artifacts.writer import ManifestWriter
from .runtime.artifacts.manifest import MANIFEST_SCHEMA_VERSION, compute_sha256
from .runtime.artifacts.immutability import default_artifact_guard
from .runtime.paths import NoesisPaths
from .usecases.episode_runner import (
    EpisodeDependencies,
    EpisodeInstrumentation,
    EpisodeRequest,
    EpisodeResult,
    ResumeAnchor,
    EpisodeRunner,
)
from .usecases.actuation.evidence import project_payload
from .usecases.governed_actuation import (
    EpisodeActuationBindings,
    GovernedActionActuator,
    build_governed_actuation_bindings,
    parse_governed_redaction,
)
from .usecases.tool_invocation.execute_prepared_tool_invocation import require_bound_approval
from .usecases.tool_invocation.review import FILE_COMMAND, ReviewGuard, checkpoint_review, governance_tags
from .usecases.tool_invocation.models import ToolInvocationInput
from .infrastructure.tool_invocation.file_command import FileCommandNormalizer, FileCommandPreflight
from .usecases.tool_invocation.runtime_bridge import (
    AllowAllAuthorizer,
    PassthroughAuthenticator,
    build_tool_invocation_actuation_bindings,
    ToolContractContinuationActuator,
    ToolRuntimeBridgePorts,
    build_resumed_tool_invocation_actuation_bindings,
)
from .infrastructure.tool_invocation.repositories import (
    FileApprovalDecisionRepository,
    FileIdempotencyStore,
    FilePreparedInvocationRepository,
)
from .infrastructure.tool_invocation.adapters import SubprocessToolInvocationAdapter
from .domain.tool_contract import (
    ApprovalDecisionBindingError,
    ApprovalDecisionRequiredError,
    PreparedToolInvocation,
    ToolProtocol,
    UnsupportedToolProtocolError,
)
from .verification import VerifyInput, normalize_verify
from .usecases.snapshot_artifacts import SnapshotArtifactWriter
from .usecases.memory_sync import persist_episode_memory
from .usecases.finalization import FinalizationWriter, map_outcome_to_final_contract
from .usecases.process_registry import ProcessRegistryService, STALE_TTL_SECONDS
from .usecases.run_lifecycle import RunLifecycleService, create_run_lifecycle_service
from .domain.artifacts.finalization import FinalizationRecord, FINAL_FILE_NAME
from .domain.run_lifecycle import ResumeAdapterMismatchError, ResumeAdapterRequiredError
from .context import RuntimeContext, get_context
from .exceptions import NoesisVeto

SCHEMA_VERSION: Final[str] = SUMMARY_SCHEMA_VERSION
EPISODE_STORE_TTL_DAYS: Final[int] = 30
_NONTERMINAL_RUN_STATUSES: frozenset[str] = frozenset({"interrupted", "paused"})


def _finalize_manifest(ctx: _EpCtx) -> tuple[Path, str]:
    writer = ManifestWriter(run_dir=ctx.run_dir, episode_id=ctx.episode_id)
    writer.finalize()
    digest = compute_sha256(writer.manifest_path)
    return writer.manifest_path, digest


def _seal_episode(
    *,
    ctx: _EpCtx,
    final_writer: FinalizationWriter,
    final_record: FinalizationRecord,
) -> tuple[Path, str]:
    """
    Seal an episode atomically at the contract level.

    Order:
    1) write final.json
    2) write manifest.json including final.json

    If manifest writing fails, remove final.json so the run is not marked sealed.
    """
    final_path = ctx.run_dir / FINAL_FILE_NAME
    final_writer.write(episode_dir=ctx.run_dir, record=final_record)
    try:
        return _finalize_manifest(ctx)
    except Exception:
        try:
            final_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def _update_process_run_status(
    *,
    setup: _EpisodeRuntime,
    run_id: str,
    outcome: str,
    status: str,
) -> None:
    try:
        process_id = setup.episode_ctx.process_id
        if process_id:
            factory = setup.runtime_context.require("process_registry_factory", "process_registry_factory/1.0")
            service = ProcessRegistryService(factory.create(setup.layout))
            service.end_run(
                process_id,
                run_id=run_id,
                run_index=setup.process_run_index,
                outcome=outcome,
                status=status,
            )
    except Exception:
        # Registry updates should not prevent artifact completion.
        pass


def _normalize_intuition(
    intuition_mode: IntuitionMode, intuition: bool | Intuition | None
) -> tuple[Intuition, bool]:
    """Normalize intuition argument without mutating caller-supplied policies."""
    mode = intuition_mode

    if intuition is True:
        i = NullIntuition()
        i.mode = mode
        return i, True
    if intuition is False or intuition is None:
        i = NullIntuition()
        i.mode = mode
        return i, False
    # Caller supplied a concrete policy; keep its own .mode.
    assert hasattr(intuition, "advise"), "Intuition implementations must define advise()"
    return intuition, True


def _safe_using_label(using: GraphSource) -> str:
    if isinstance(using, str):
        return using
    target = getattr(using, "func", using)
    if callable(target):
        name = getattr(target, "__name__", None)
        if name:
            return name
    return target.__class__.__name__


def _load_graph(source: GraphSource) -> Any:
    return load_graph(source)


def _load_sync_graph(source: GraphSource) -> Any:
    from noesis.infrastructure.episode.adapter_actuator import validate_sync_graph

    graph = _load_graph(source)
    if graph is None:
        raise TypeError("Graph factory returned None")
    validate_sync_graph(graph)
    return graph


def _workspace_identity(workspace: Path | str | None) -> str:
    if workspace is None:
        return str(Path.cwd().resolve())
    return str(Path(workspace).expanduser().resolve())

def _latest_event_id(run_dir: Path) -> str | None:
    events = read_events(run_dir)
    if not events:
        return None
    event_id = events[-1].get("id")
    return event_id if isinstance(event_id, str) and event_id.strip() else None


def _episode_lifecycle(setup: _EpisodeRuntime) -> RunLifecycleService:
    service = RunLifecycleService(layout=setup.layout, bound_run_dir=setup.ctx.run_dir)
    if setup.determinism and setup.event_id_factory:
        service.now_fn = setup.now_fn
        service.id_factory = setup.event_id_factory
    return service


def _persist_pause(
    setup: _EpisodeRuntime, result: EpisodeResult, lifecycle: RunLifecycleService | None,
) -> None:
    ensure_learn_file(setup.ctx.run_dir)
    result.state.set_links(**derive_state_links(terminal=False))
    setup.state_repo.persist(result.state)
    pending = result.pending_checkpoint
    if pending is not None:
        if lifecycle is None:
            raise RuntimeError("missing lifecycle service for reserved checkpoint")
        validate_event_hooks(read_events(setup.ctx.run_dir))
        lifecycle.checkpoint(
            setup.ctx.episode_id, caused_by=pending.interrupt_id, reserved_id=pending.checkpoint_id,
        )
        lifecycle.load_checkpoint_for_resume(setup.ctx.episode_id, checkpoint_id=pending.checkpoint_id)


def _emit_state_projection(
    *,
    setup: "_EpisodeRuntime",
    status: str,
    summary: str | None,
    metrics: Mapping[str, Any] | None,
    terminal: bool,
) -> dict[str, str]:
    links = derive_state_links(terminal=terminal)
    payload = build_state_projection_payload(
        status=status,
        summary=summary,
        metrics=metrics,
        links=links,
    )
    runtime_lifecycle_event(
        setup.ctx.run_dir,
        setup.ctx.episode_id,
        event_type="run.state_projection",
        payload=payload,
        caused_by=_latest_event_id(setup.ctx.run_dir),
        now_fn=setup.now_fn if setup.determinism else None,
        id_factory=setup.event_id_factory,
    )
    return links


def _resolve_governed_adapter_label(kind: str, payload: Mapping[str, Any]) -> str:
    adapter_label = payload.get("adapter_label")
    if isinstance(adapter_label, str) and adapter_label.strip():
        return adapter_label.strip()
    return f"adapter:{kind}"


def _resolve_governed_tool_label(kind: str, payload: Mapping[str, Any], adapter_label: str) -> str:
    tool = payload.get("tool")
    if isinstance(tool, str) and tool.strip():
        return tool.strip()
    return adapter_label or kind


def _governed_state_hash(run_dir: Path) -> str:
    state_path = run_dir / "state.json"
    if state_path.exists():
        return compute_sha256(state_path)
    return f"sha256:{'0' * 64}"


def _resolve_governed_executor(kind: str) -> Callable[..., Any]:
    from .runtime.actuation_registry import get_actuation_registry

    registry = get_actuation_registry()
    if kind == "shell":
        if registry.shell_executor is None:
            raise ValueError("shell executor is not configured; call ns.set(shell_executor=...)")
        return registry.shell_executor
    if kind == "adapter":
        if registry.adapter_executor is None:
            raise ValueError("adapter executor is not configured; call ns.set(adapter_executor=...)")
        return registry.adapter_executor
    raise ValueError(f"unsupported action kind: {kind!r}")


def _read_state_outcome(run_dir: Path) -> tuple[str, str]:
    path = run_dir / "state.json"
    if not path.exists():
        return "error", "state.json missing after governed execution"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "error", "state.json unreadable after governed execution"
    outcomes = payload.get("outcomes")
    if not isinstance(outcomes, dict):
        return "error", "missing outcome state"
    status = outcomes.get("status")
    summary = outcomes.get("summary")
    return str(status or "error"), str(summary or "")


def _build_veto_exception(*, run_dir: Path, kind: str, fallback_summary: str) -> NoesisVeto:
    events = read_events(run_dir)
    governance_event = next((event for event in reversed(events) if event.get("phase") == "governance"), None)
    candidate_event = next((event for event in reversed(events) if event.get("phase") == "action_candidate"), None)
    payload = governance_event.get("payload") if isinstance(governance_event, dict) else {}
    payload = payload if isinstance(payload, dict) else {}
    candidate_payload = candidate_event.get("payload") if isinstance(candidate_event, dict) else {}
    candidate_payload = candidate_payload if isinstance(candidate_payload, dict) else {}
    advice = str(payload.get("message") or fallback_summary or "Action blocked by governance")
    return NoesisVeto(
        advice=advice,
        target=kind,
        scope="governance.pre_act",
        decision=str(payload.get("decision") or "veto"),
        rule_id=str(payload.get("rule_id")) if payload.get("rule_id") else None,
        policy_id=str(payload.get("policy_id")) if payload.get("policy_id") else None,
        policy_version=str(payload.get("policy_version")) if payload.get("policy_version") else None,
        policy_kind=str(payload.get("policy_kind")) if payload.get("policy_kind") else None,
        enforced=bool(payload.get("enforced")) if "enforced" in payload else None,
        details=payload.get("details") if isinstance(payload.get("details"), dict) else None,
        error=payload.get("error") if isinstance(payload.get("error"), dict) else None,
        governance_id=str(governance_event.get("id")) if isinstance(governance_event, dict) else None,
        action_candidate_id=(
            str(candidate_payload.get("action_candidate_id"))
            if candidate_payload.get("action_candidate_id")
            else None
        ),
    )


# Public API

def set(*, context: RuntimeContext | None = None, **overrides: Any) -> None:
    from .runtime.actuation_registry import apply_actuation_overrides

    app = context or get_context()
    remaining = apply_actuation_overrides(overrides)
    if not remaining:
        return
    config_port = app.require("config", getattr(app.config_port, "__api_version__", "config/1.0-rc1"))
    config_port.set(**remaining)


def interrupt(
    episode_id: str,
    *,
    reason: str | None = None,
    caused_by: str | None = None,
    context: RuntimeContext | None = None,
    workspace: str | Path | None = None,
) -> str:
    """Emit a run interruption lifecycle event for an unsealed run."""
    app = context if context is not None else get_context()
    workspace_path = Path(workspace) if workspace is not None else None
    service = create_run_lifecycle_service(context=app, workspace=workspace_path, run_id=episode_id)
    with service.admit(episode_id) as owned:
        return owned.interrupt(episode_id, reason=reason, caused_by=caused_by)


def checkpoint(
    episode_id: str,
    *,
    caused_by: str | None = None,
    context: RuntimeContext | None = None,
    workspace: str | Path | None = None,
) -> Dict[str, object]:
    """Create a deterministic checkpoint pointer for an unsealed run."""
    app = context if context is not None else get_context()
    workspace_path = Path(workspace) if workspace is not None else None
    service = create_run_lifecycle_service(context=app, workspace=workspace_path, run_id=episode_id)
    with service.admit(episode_id) as owned:
        return owned.checkpoint(episode_id, caused_by=caused_by).to_dict()


def resume(
    episode_id: str,
    *,
    checkpoint_id: str,
    caused_by: str | None = None,
    context: RuntimeContext | None = None,
    workspace: str | Path | None = None,
) -> str:
    """Emit a run resume lifecycle event for an unsealed run checkpoint."""
    app = context if context is not None else get_context()
    workspace_path = Path(workspace) if workspace is not None else None
    service = create_run_lifecycle_service(context=app, workspace=workspace_path, run_id=episode_id)
    with service.admit(episode_id) as owned:
        return owned.resume(episode_id, checkpoint_id=checkpoint_id, caused_by=caused_by)


def resume_run(
    episode_id: str,
    *,
    checkpoint_id: str,
    using: GraphSource | None = None,
    caused_by: str | None = None,
    context: RuntimeContext | None = None,
    workspace: str | Path | None = None,
    verify: VerifyInput = None,
    determinism: "_DeterminismConfig | None" = None,
    _graph_failure: _GraphFailure | None = None,
) -> str:
    """Resume and continue execution on the same run from a checkpoint anchor."""
    app = context if context is not None else get_context()
    workspace_path = Path(workspace) if workspace is not None else None
    verify_specs = normalize_verify(verify)
    service = create_run_lifecycle_service(context=app, workspace=workspace_path, run_id=episode_id)
    with service.admit(episode_id) as owned:
        return _continue_episode(
            _graph_failure=_graph_failure,
            service=owned, episode_id=episode_id, checkpoint_id=checkpoint_id, using=using,
            caused_by=caused_by, app=app, workspace_path=workspace_path,
            verify_specs=verify_specs, determinism=determinism,
        )


def _continue_episode(
    *, service: RunLifecycleService, episode_id: str, checkpoint_id: str,
    using: GraphSource | None, caused_by: str | None, app: RuntimeContext,
    workspace_path: Path | None, verify_specs: VerifyInput, determinism: "_DeterminismConfig | None",
    _graph_failure: _GraphFailure | None = None,
) -> str:
    if using is None:
        checkpoint = service.load_checkpoint_for_resume(episode_id, checkpoint_id=checkpoint_id)
    else:
        # Graph resolution can run user factory code. Check the transition and
        # parent before loading it, then revalidate at the actual resume append.
        _, checkpoint, _ = service.validate_resume(
            episode_id, checkpoint_id=checkpoint_id, caused_by=caused_by,
        )
    setup = _bootstrap_resumed_episode(
        lifecycle=service,
        event_offset=checkpoint.event_offset,
        episode_id=episode_id,
        context=app,
        workspace=workspace_path,
        verify=verify_specs,
        determinism=determinism,
    )
    expected_using_raw = checkpoint.adapter_label or setup.raw_using_label
    expected_norm = normalize_using(expected_using_raw)
    expected_using_label = expected_norm.display if expected_norm else expected_using_raw
    if using is None:
        resolved_using_label = "core.minimal"
    else:
        resolved_raw = _safe_using_label(using)
        resolved_norm = normalize_using(resolved_raw)
        resolved_using_label = resolved_norm.display if resolved_norm else resolved_raw
    if using is None and expected_using_label != "core.minimal":
        raise ResumeAdapterRequiredError(
            "resume_run requires `using` for non-minimal runs; "
            f"checkpoint expects {expected_using_label!r}"
        )
    if resolved_using_label != expected_using_label:
        raise ResumeAdapterMismatchError(
            "resume_run adapter mismatch: "
            f"checkpoint expects {expected_using_label!r}, got {resolved_using_label!r}"
        )
    try:
        actuation_bindings = _resume_tool_invocation_bindings(setup, checkpoint.event_offset)
        if actuation_bindings is not None and using is not None:
            raise ResumeAdapterMismatchError("prepared tool continuation cannot use a graph")
    except (ApprovalDecisionRequiredError, ApprovalDecisionBindingError):
        # Remain paused at the original checkpoint. Entering the runner would
        # append run.resume and replace the state bound to that checkpoint.
        return episode_id
    # Validate the selected adapter under admission before consuming the checkpoint.
    graph = _load_sync_graph(using) if using is not None else None
    if determinism and actuation_bindings is None:
        service = _episode_lifecycle(setup)
    resume_event_id = service.resume(
        episode_id,
        checkpoint_id=checkpoint_id,
        caused_by=caused_by,
    )
    anchor = ResumeAnchor(
        checkpoint_id=checkpoint.checkpoint_id,
        state_hash=checkpoint.state_hash,
        last_event_id=checkpoint.last_event_id,
        resume_event_id=resume_event_id,
        event_offset=checkpoint.event_offset,
    )
    return _run_episode(
        _graph_failure=_graph_failure,
        setup=setup,
        task=setup.episode_ctx.task,
        seed=setup.episode_ctx.seed,
        tags=dict(setup.episode_ctx.tags),
        using=graph,
        resume_anchor=anchor,
        actuation_bindings=actuation_bindings,
    )


def prepare_file_command(
    task: str, *, request_factory: Callable[[str], ToolInvocationInput], context: RuntimeContext,
) -> str:
    """Enter the canonical runner with one approval-gated subprocess proposal."""
    with _bootstrap_episode(
        task=task, seed=0, tags=None, raw_using_label="core.minimal",
        adapter_label="adapter:core.minimal", context=context, workspace=None,
        verify=(), intuition=False, determinism=None,
    ) as setup:
        run_dir = setup.ctx.run_dir
        bindings = build_tool_invocation_actuation_bindings(
            request_factory=request_factory,
            run_dir=run_dir,
            ports=ToolRuntimeBridgePorts(
                prepared_repository=FilePreparedInvocationRepository(run_dir=run_dir),
                approval_repository=FileApprovalDecisionRepository(run_dir=run_dir),
                idempotency_store=FileIdempotencyStore(run_dir=run_dir),
                dispatch=SubprocessToolInvocationAdapter(),
                normalizer=FileCommandNormalizer(),
                authenticator=PassthroughAuthenticator(),
                authorizer=AllowAllAuthorizer(),
                preflight=FileCommandPreflight(),
            ),
            run_lifecycle=_episode_lifecycle(setup),
            now_fn=setup.now_fn,
            id_factory=setup.event_id_factory or uuid4,
        )
        return _run_episode(
            setup=setup, task=task, seed=0, tags=None, using=None, actuation_bindings=bindings,
        )


def _resume_tool_invocation_bindings(
    setup: _EpisodeRuntime, event_offset: int,
) -> EpisodeActuationBindings | None:
    prepared_repository = FilePreparedInvocationRepository(run_dir=setup.ctx.run_dir)
    pending = prepared_repository.load_pending_for_run(run_id=setup.ctx.episode_id)
    fingerprint = checkpoint_review(read_events(setup.ctx.run_dir)[:event_offset])
    if pending is None:
        if fingerprint:
            raise ApprovalDecisionBindingError("missing checkpointed file command")
        return None
    dispatch = _dispatch_for_prepared_invocation(pending)
    if pending.tool == FILE_COMMAND and not fingerprint:
        raise ApprovalDecisionBindingError("missing review evidence")
    guard = (
        ReviewGuard(fingerprint, FileCommandPreflight(), governance_tags(setup.cfg))
        if fingerprint else None
    )
    approval_repository = FileApprovalDecisionRepository(run_dir=setup.ctx.run_dir)
    require_bound_approval(pending, approval_repository, guard)
    return build_resumed_tool_invocation_actuation_bindings(
        run_dir=setup.ctx.run_dir,
        ports=ToolRuntimeBridgePorts(
            prepared_repository=prepared_repository,
            approval_repository=approval_repository,
            idempotency_store=FileIdempotencyStore(run_dir=setup.ctx.run_dir),
            dispatch=dispatch,
            review_guard=guard,
        ),
        now_fn=setup.now_fn,
        id_factory=setup.event_id_factory or uuid4,
    )


def _dispatch_for_prepared_invocation(invocation: PreparedToolInvocation) -> Any:
    if invocation.protocol is ToolProtocol.SUBPROCESS:
        return SubprocessToolInvocationAdapter()
    raise UnsupportedToolProtocolError(
        "tool runtime bridge only supports subprocess during ADR-016 PR-4; "
        f"cannot resume protocol={invocation.protocol.value!r}"
    )


def governed_act(
    *,
    goal: str,
    kind: str,
    payload: Mapping[str, Any],
    seed: int = 0,
    tags: Optional[Dict[str, Any]] = None,
    context: RuntimeContext | None = None,
    workspace: str | Path | None = None,
    provenance: Mapping[str, Any] | None = None,
    risk_tags: Sequence[str] | None = None,
    redaction: Mapping[str, Any] | None = None,
    determinism: "_DeterminismConfig | None" = None,
) -> Any:
    """
    Execute one governed side effect through the canonical episode runtime seam.

    This keeps governed_act as a public API while delegating orchestration,
    governance, finalization, and sealing to the same runtime path used by run/solve.
    """
    app = context if context is not None else get_context()
    workspace_path = Path(workspace).expanduser().resolve() if workspace is not None else None
    tags_dict = deepcopy(tags or {})
    payload_dict = dict(payload)
    redaction_spec = parse_governed_redaction(redaction)
    evidence = project_payload(payload_dict, redaction_spec)
    adapter_label = _resolve_governed_adapter_label(kind, evidence.payload)
    raw_using_label = adapter_label
    with _bootstrap_episode(
        task=goal,
        seed=seed,
        tags=tags_dict,
        raw_using_label=raw_using_label,
        adapter_label=adapter_label,
        context=app,
        workspace=workspace_path,
        verify=(),
        intuition=False,
        determinism=determinism,
    ) as setup:
        executor = _resolve_governed_executor(kind)
        actuation_bindings = build_governed_actuation_bindings(
            kind=kind,
            payload=payload_dict,
            tool_label=_resolve_governed_tool_label(kind, evidence.payload, adapter_label),
            evidence=evidence,
            executor=executor,
            state_hash_resolver=lambda: _governed_state_hash(setup.ctx.run_dir),
            provenance=provenance,
            risk_tags=risk_tags,
            redaction=redaction_spec.to_dict(),
        )
        actuator = actuation_bindings.actuator
        if not isinstance(actuator, GovernedActionActuator):
            raise TypeError("governed_act requires GovernedActionActuator bindings")

        _ = _run_episode(
            setup=setup,
            task=goal,
            seed=seed,
            tags=tags_dict,
            using=None,
            actuation_bindings=actuation_bindings,
        )
        status, summary = _read_state_outcome(setup.ctx.run_dir)
        if status == "ok":
            return actuator.result
        if status in {"vetoed", "partial", "paused", "interrupted"}:
            raise _build_veto_exception(
                run_dir=setup.ctx.run_dir,
                kind=kind,
                fallback_summary=summary,
            )
        if actuator.error is not None:
            raise actuator.error
        raise RuntimeError(summary or "governed action failed")


def solve(
    task: str,
    *,
    using: GraphSource,
    seed: int = 0,
    intuition: bool | Intuition = True,
    tags: Optional[Dict[str, Any]] = None,
    context: RuntimeContext | None = None,
    workspace: str | Path | None = None,
    process: str | None = None,
    verify: VerifyInput = None,
    determinism: "_DeterminismConfig | None" = None,
) -> str:
    app = context if context is not None else get_context()
    return run_using(
        using=using,
        task=task,
        seed=seed,
        intuition=intuition,
        tags=tags,
        context=app,
        workspace=workspace,
        verify=verify,
        determinism=determinism,
        process_name=process,
    )


async def solve_async(
    task: str,
    *,
    using: GraphSource,
    seed: int = 0,
    intuition: bool | Intuition = True,
    tags: Optional[Dict[str, Any]] = None,
    context: RuntimeContext | None = None,
    workspace: str | Path | None = None,
    process: str | None = None,
    verify: VerifyInput = None,
    determinism: "_DeterminismConfig | None" = None,
    _graph_failure: _GraphFailure | None = None,
) -> str:
    app = context if context is not None else get_context()
    return await run_using_async(
        using=using,
        task=task,
        seed=seed,
        intuition=intuition,
        tags=tags,
        context=app,
        workspace=workspace,
        verify=verify,
        determinism=determinism,
        _graph_failure=_graph_failure,
        process_name=process,
    )


@dataclass(slots=True)
class _EpCtx:
    ids: EpisodeIds
    run_dir: Path
    started_at: str
    # Invocation-local reporting only. Never persisted or used to decide execution.
    directory_identity: os.stat_result | None = None
    nonterminal: bool = False

    @property
    def episode_id(self) -> str:
        return self.ids.episode_id


@dataclass(slots=True)
class _EpisodeRuntime:
    cfg: Any
    port_versions: Any
    layout: NoesisPaths
    ctx: _EpCtx
    episode_ctx: EpisodeContext
    state_repo: RuntimeStateRepository
    state_path: Path
    adapter_label: str
    raw_using_label: str
    process_id: str
    process_name: str
    process_kind: ProcessKind
    process_run_index: int
    determinism: "_DeterminismConfig | None"
    now_fn: Callable[[], str]
    run_clock: RuntimeClock | None
    event_id_factory: Callable[[], Any] | None
    intuition_impl: Intuition
    intuition_enabled: bool
    runtime_context: RuntimeContext
    sync_graph: Any = None


def _mint_episode_ids(seed: int, determinism: "_DeterminismConfig | None") -> EpisodeIds:
    if determinism:
        # Ensure deterministic ULID generation is not affected by prior runs.
        from .runtime.artifacts.ids import reset_ulid_state

        reset_ulid_state()
        return EpisodeIds.mint(
            seed=seed,
            timestamp_ms=determinism.episode_timestamp_ms,
            entropy=determinism.rng.bytes(10),
        )
    return EpisodeIds.mint(seed=seed)


def _parse_governance_mode(raw: object) -> GovernanceMode:
    """Coerce arbitrary input into a GovernanceMode enum."""
    if raw is None:
        return GovernanceMode.OFF
    if isinstance(raw, GovernanceMode):
        return raw
    s = str(raw).strip().lower()
    if "." in s:
        s = s.split(".")[-1]
    return GovernanceMode(s)


def _parse_governance_failure_policy(raw: object, mode: GovernanceMode) -> GovernanceFailurePolicy:
    """Coerce arbitrary input into a GovernanceFailurePolicy, with mode default."""
    if raw is None:
        return GovernanceFailurePolicy.default_for(mode)
    if isinstance(raw, GovernanceFailurePolicy):
        return raw
    s = str(raw).strip().lower()
    if "." in s:
        s = s.split(".")[-1]
    return GovernanceFailurePolicy(s)


def _init_clock(
    determinism: "_DeterminismConfig | None", *, resume_at: datetime | None = None,
) -> tuple[RuntimeClock | None, Callable[[], str]]:
    if determinism:
        from noesis.runtime.determinism import DeterministicClock

        start_at = determinism.clock.start_at
        if resume_at is not None and resume_at > start_at:
            # Resume at the persisted instant. Keep the producer's configured
            # offset fixed so a zone transition cannot change tick arithmetic.
            offset = start_at.utcoffset()
            start_at = resume_at.astimezone(timezone(offset)) if offset is not None else resume_at
        run_clock = DeterministicClock(
            start_at=start_at,
            tick_ms=determinism.clock.tick_ms,
        )
        return run_clock, lambda: run_clock.now().isoformat()
    return None, _now


def _build_runner_ports(setup: _EpisodeRuntime) -> tuple[RuntimeEventBus, EpisodeInstrumentation, LineageTracker]:
    """Construct event bus + instrumentation using deterministic-friendly defaults."""
    lineage = LineageTracker()
    clock = setup.run_clock or RuntimeClock()
    now_fn = clock.now if setup.determinism else (lambda: datetime.now(timezone.utc))
    event_id_factory = setup.event_id_factory or uuid4
    emitter = CognitiveEventEmitter(run_dir=setup.ctx.run_dir)
    event_bus = RuntimeEventBus(
        context=setup.episode_ctx,
        emitter=emitter,
        lineage=lineage,
        clock=clock,
        now=now_fn,
        event_id_factory=event_id_factory,
    )
    instrumentation = EpisodeInstrumentation(
        clock=clock,
        emitter=emitter,
        lineage=lineage,
        prompt_recorder=setup.episode_ctx.prompt_recorder,
        now=now_fn,
        event_id_factory=event_id_factory,
        hooks=(),
    )
    return event_bus, instrumentation, lineage


def _start_process_heartbeat(setup: _EpisodeRuntime) -> tuple[threading.Event | None, threading.Thread | None]:
    process_id = setup.episode_ctx.process_id
    if not process_id:
        return None, None
    try:
        factory = setup.runtime_context.require("process_registry_factory", "process_registry_factory/1.0")
        service = ProcessRegistryService(factory.create(setup.layout))
    except Exception:
        return None, None
    interval = max(10, STALE_TTL_SECONDS // 2)
    stop_event = threading.Event()

    def _loop() -> None:
        while not stop_event.wait(interval):
            try:
                service.heartbeat(
                    process_id, run_id=setup.ctx.episode_id, run_index=setup.process_run_index
                )
            except Exception:
                pass

    thread = threading.Thread(target=_loop, name="noesis-process-heartbeat", daemon=True)
    thread.start()
    return stop_event, thread


def _finalize_episode(
    *,
    setup: _EpisodeRuntime,
    state: Any,
    task: str,
    seed: int,
    tags: Optional[Dict[str, Any]],
    status: str,
    adapter_result: str,
    outcome: str,
    verification: Dict[str, object | None],
) -> None:
    process_block: Dict[str, object] | None = None
    if setup.episode_ctx.process_id:
        process_block = {
            "id": setup.episode_ctx.process_id,
            "name": setup.episode_ctx.process_name,
            "kind": setup.episode_ctx.process_kind,
            "run_index": setup.episode_ctx.process_run_index,
        }

    _finalize_summary(
        run_dir=setup.ctx.run_dir,
        episode_id=setup.ctx.episode_id,
        task=task,
        seed=seed,
        started_at=setup.ctx.started_at,
        intuition_enabled=setup.intuition_enabled,
        intuition_mode=getattr(setup.intuition_impl, "mode", IntuitionMode.ADVISORY),
        using_label=setup.raw_using_label,
        tags=tags,
        intuition=setup.intuition_impl,
        process_id=setup.process_id,
        process_name=setup.process_name,
        process_kind=setup.process_kind,
        process_run_index=setup.process_run_index,
        schema_version=SCHEMA_VERSION,
        config=setup.cfg,
        ports=setup.port_versions,
        adapter_result=adapter_result,
        outcome=outcome,
        verification=verification,
        process=process_block,
    )

    persist_episode_memory(run_dir=setup.ctx.run_dir, context=setup.runtime_context)
    final_writer = FinalizationWriter(immutability_guard=default_artifact_guard())
    if setup.episode_ctx.process_id is None or setup.episode_ctx.process_run_index is None:
        raise ValueError("finalization requires process_id and run_index")
    final_outcome, verification_status = map_outcome_to_final_contract(
        outcome=outcome,
        terminal_status=status,
    )
    final_record = FinalizationRecord(
        episode_id=setup.ctx.episode_id,
        process_id=setup.episode_ctx.process_id,
        run_index=setup.episode_ctx.process_run_index,
        finalized_at=_now(),
        outcome=final_outcome,
        verification_status=verification_status,
    )

    try:
        manifest_path, manifest_sha = _seal_episode(
            ctx=setup.ctx,
            final_writer=final_writer,
            final_record=final_record,
        )
    except Exception:
        _update_process_run_status(
            setup=setup,
            run_id=setup.ctx.episode_id,
            outcome=outcome,
            status="error",
        )
        raise

    try:
        store_root = setup.layout.index_dir
        summary_path = setup.ctx.run_dir / "summary.json"
        EpisodeIndex(store_root, ttl_days=EPISODE_STORE_TTL_DAYS).append(
            episode_id=setup.ctx.episode_id,
            summary_path=summary_path,
            state_path=setup.state_path,
            status=status,
            task=task,
            using=setup.adapter_label,
            provenance={
                "schema_version": state.version,
                "state_schema_version": state.state_schema_version,
                "manifest_path": str(manifest_path),
                "manifest_sha256": manifest_sha,
                "manifest_schema_version": MANIFEST_SCHEMA_VERSION,
            },
        )
    except Exception:
        # Indexing is best-effort and should not fail the run.
        pass

    _update_process_run_status(
        setup=setup,
        run_id=setup.ctx.episode_id,
        outcome=outcome,
        status="error" if outcome == "error" else "idle",
    )


@contextmanager
def _bootstrap_episode(
    *,
    task: str,
    seed: int,
    tags: Optional[Dict[str, Any]],
    raw_using_label: str,
    adapter_label: str,
    context: RuntimeContext,
    workspace: str | Path | None,
    verify: VerifyInput,
    intuition: bool | Intuition,
    determinism: "_DeterminismConfig | None",
    process_name: str | None = None,
    sync_using: GraphSource | None = None,
    capture_identity: bool = False,
) -> Iterator[_EpisodeRuntime]:
    config_port = context.require("config", getattr(context.config_port, "__api_version__", "config/1.0-rc1"))
    cfg = config_port.get()
    port_versions = context.list_ports()
    workspace_path = Path(workspace).expanduser().resolve() if workspace is not None else None
    storage = EpisodeStorage.bind(context.require("layout", "layout/1.0"), cfg.runs_dir, workspace_path)
    members = storage.members()
    ids = _mint_episode_ids(seed, determinism)
    with admit_episode(members, ids.episode_id, fresh=True, storage=storage) as directory:
        layout = storage.execution_layout(members)
        # Keep factories inside admission, but reject async graphs before allocating a run.
        graph = _load_sync_graph(sync_using) if sync_using is not None else None
        run_dir = begin_episode(str(directory.parent), ids.episode_id, retries=0)
        identity = run_dir.lstat() if capture_identity else None
        run_clock, now_fn = _init_clock(determinism)
        ctx = _EpCtx(ids=ids, run_dir=run_dir, started_at=now_fn(), directory_identity=identity)
        intuition_impl, intuition_enabled = _normalize_intuition(cfg.intuition_mode, intuition)
        verify_specs = normalize_verify(verify)
        workspace_identity_path = workspace_path or Path(cfg.runs_dir).expanduser().resolve().parent
        identity = derive_process_identity(workspace_identity=str(workspace_identity_path), process_name=process_name)
        factory = context.require("process_registry_factory", "process_registry_factory/1.0")
        process_service = ProcessRegistryService(factory.create(layout))
        process_record = process_service.get_or_create(identity, kind="oneshot")
        process_record = process_service.start_run(process_record.process_id, run_id=ids.episode_id)

        episode_ctx = EpisodeContext(
            run_dir=ctx.run_dir,
            episode_id=ctx.episode_id,
            seed=seed,
            task=task,
            tags=tags or {},
            adapter_label=adapter_label,
            started_at=ctx.started_at,
            process_id=process_record.process_id,
            process_name=process_record.process_name,
            process_kind=process_record.kind,
            process_run_index=process_record.run_index,
            workspace=workspace_path,
            verify=verify_specs,
            intuition_mode=cfg.intuition_mode,
            prompt_provenance_enabled=cfg.prompt_provenance_enabled,
            prompt_provenance_mode=cfg.prompt_provenance_mode,
        )
        episode_ctx.prompt_recorder = PromptRecorder.from_context(episode_ctx)
        state_repo = RuntimeStateRepository(context=episode_ctx)
        state_path = ctx.run_dir / "state.json"

        event_id_factory = determinism.rng.event_id_factory(ids.directive_namespace) if determinism else None
        using_norm = normalize_using(raw_using_label)
        start_payload = {"task": task, "seed": seed, "using": using_norm.display if using_norm else raw_using_label}
        _start_event(
            ctx.run_dir,
            ctx.episode_id,
            start_payload,
            now_fn=lambda: ctx.started_at,
            id_factory=event_id_factory,
        )

        yield _EpisodeRuntime(
            cfg=cfg,
            port_versions=port_versions,
            layout=layout,
            ctx=ctx,
            episode_ctx=episode_ctx,
            state_repo=state_repo,
            state_path=state_path,
            adapter_label=adapter_label,
            raw_using_label=raw_using_label,
            process_id=process_record.process_id,
            process_name=process_record.process_name,
            process_kind=process_record.kind,
            process_run_index=process_record.run_index,
            determinism=determinism,
            now_fn=now_fn,
            run_clock=run_clock,
            event_id_factory=event_id_factory,
            intuition_impl=intuition_impl,
            intuition_enabled=intuition_enabled,
            runtime_context=context,
            sync_graph=graph,
        )


def _bootstrap_resumed_episode(
    *,
    lifecycle: RunLifecycleService,
    event_offset: int,
    episode_id: str,
    context: RuntimeContext,
    workspace: Path | None,
    verify: VerifyInput,
    determinism: "_DeterminismConfig | None",
) -> _EpisodeRuntime:
    """Rehydrate runtime setup for continuation on an existing run."""
    # Reuse the admitted configuration and provider even if a callback changes context.
    if lifecycle.storage is None or lifecycle.config is None:
        raise RuntimeError("continuation requires admitted storage")
    cfg = lifecycle.config
    port_versions = context.list_ports()
    workspace_path = workspace.expanduser().resolve() if workspace is not None else None
    layout = lifecycle.storage.execution_layout(lifecycle.layout)
    lifecycle.storage.provider.ensure(layout)

    run_dir = lifecycle.resolve_run_dir(episode_id)

    ids = EpisodeIds.from_episode(episode_id)
    # A fresh counter in the original namespace would alias earlier event IDs.
    # Continue from the persisted timeline, including any wall-clock pause.
    resume_at = None
    event_id_factory = None
    if determinism:
        resume_at = datetime.fromisoformat(read_events(run_dir)[-1]["timestamp"])
        namespace = determinism.rng.uuid_namespace(ids.directive_namespace, f"resume:{event_offset}")
        event_id_factory = determinism.rng.event_id_factory(namespace)
    run_clock, now_fn = _init_clock(determinism, resume_at=resume_at)
    verify_specs = normalize_verify(verify)

    probe_ctx = EpisodeContext(
        run_dir=run_dir,
        episode_id=episode_id,
        seed=0,
        task="",
        tags={},
        # Empty adapter label intentionally allows state.json episode.using to win.
        adapter_label="",
        started_at=_now(),
        workspace=workspace_path,
        verify=verify_specs,
        intuition_mode=cfg.intuition_mode,
        prompt_provenance_enabled=cfg.prompt_provenance_enabled,
        prompt_provenance_mode=cfg.prompt_provenance_mode,
    )
    probe_state = RuntimeStateRepository(context=probe_ctx).init(probe_ctx)

    if probe_state.process_id is None or probe_state.process_run_index is None:
        raise ValueError("resume_run requires process metadata in state.json (process.id and process.run_index)")

    using_norm = normalize_using(probe_state.adapter_label)
    raw_using_label = using_norm.display if using_norm else probe_state.adapter_label

    episode_ctx = EpisodeContext(
        run_dir=run_dir,
        episode_id=episode_id,
        seed=probe_state.seed,
        task=probe_state.task,
        tags=dict(probe_state.tags),
        adapter_label=probe_state.adapter_label,
        started_at=probe_state.started_at,
        process_id=probe_state.process_id,
        process_name=probe_state.process_name,
        process_kind=probe_state.process_kind,
        process_run_index=probe_state.process_run_index,
        workspace=workspace_path,
        verify=verify_specs,
        intuition_mode=probe_state.intuition_mode,
        prompt_provenance_enabled=cfg.prompt_provenance_enabled,
        prompt_provenance_mode=cfg.prompt_provenance_mode,
    )
    episode_ctx.prompt_recorder = PromptRecorder.from_context(episode_ctx)
    state_repo = RuntimeStateRepository(context=episode_ctx)
    state_path = run_dir / "state.json"
    intuition_impl, intuition_enabled = _normalize_intuition(probe_state.intuition_mode, False)
    ctx = _EpCtx(ids=ids, run_dir=run_dir, started_at=probe_state.started_at)

    return _EpisodeRuntime(
        cfg=cfg,
        port_versions=port_versions,
        layout=layout,
        ctx=ctx,
        episode_ctx=episode_ctx,
        state_repo=state_repo,
        state_path=state_path,
        adapter_label=probe_state.adapter_label,
        raw_using_label=raw_using_label,
        process_id=probe_state.process_id,
        process_name=probe_state.process_name or "",
        process_kind=probe_state.process_kind or "oneshot",
        process_run_index=probe_state.process_run_index,
        determinism=determinism,
        now_fn=now_fn,
        run_clock=run_clock,
        event_id_factory=event_id_factory,
        intuition_impl=intuition_impl,
        intuition_enabled=intuition_enabled,
        runtime_context=context,
    )


def _run_episode(
    *,
    setup: _EpisodeRuntime,
    task: str,
    seed: int,
    tags: Optional[Dict[str, Any]],
    using: Optional[GraphSource],
    resume_anchor: ResumeAnchor | None = None,
    actuation_bindings: EpisodeActuationBindings | None = None,
    _graph_failure: _GraphFailure | None = None,
) -> str:
    stop_event, thread = _start_process_heartbeat(setup)
    try:
        event_bus, instrumentation, _lineage = _build_runner_ports(setup)
        direction_planner = MetaPlanner() if setup.cfg.planner_mode == PlannerMode.META else None
        governance_mode = _parse_governance_mode(getattr(setup.cfg, "governance_mode", GovernanceMode.OFF))
        governance_pause_on_veto = bool(getattr(setup.cfg, "governance_pause_on_veto", False))
        lifecycle_service = (
            _episode_lifecycle(setup)
            if governance_pause_on_veto
            else None
        )
        governance_policy = PreActGovernor() if governance_mode != GovernanceMode.OFF else None
        governance_failure_policy = _parse_governance_failure_policy(
            getattr(setup.cfg, "governance_failure_policy", None),
            governance_mode,
        )
        governance_timeout_ms = getattr(setup.cfg, "governance_timeout_ms", None)

        if actuation_bindings is not None and using is not None:
            raise ValueError("actuation_bindings cannot be combined with graph-based execution")

        if actuation_bindings is not None:
            actuator = actuation_bindings.actuator
        elif using is None:
            actuator = MinimalActuator(tool_label=setup.adapter_label)
        else:
            from noesis.infrastructure.episode.adapter_actuator import AdapterActuator

            actuator = AdapterActuator(
                graph=using, tool_label=setup.adapter_label, _graph_failure=_graph_failure,
            )

        snapshot_writer = SnapshotArtifactWriter(
            gateway=FileSystemSnapshotGateway(),
            metadata_store=FileSystemSnapshotMetadataStore(),
            clock=UtcSnapshotClock(),
            immutability_guard=default_artifact_guard(),
        )
        def file_reader_factory(root):
            return FileSystemFileReader(root=root)

        deps = EpisodeDependencies(
            _graph_failure=_graph_failure,
            planner=MinimalPlanner(),
            actuator=actuator,
            event_bus=event_bus,
            state_repository=setup.state_repo,
            snapshot_writer=snapshot_writer,
            file_reader_factory=file_reader_factory,
            direction_planner=direction_planner,
            governance_policy=governance_policy,
            governance_mode=governance_mode,
            governance_failure_policy=governance_failure_policy,
            governance_timeout_ms=governance_timeout_ms,
            governance_pause_on_veto=governance_pause_on_veto,
            run_lifecycle=lifecycle_service,
            intuition_policy=setup.intuition_impl,
            intuition_enabled=setup.intuition_enabled,
            action_candidate_builder=(
                actuation_bindings.action_candidate_builder if actuation_bindings is not None else None
            ),
        )
        runner = EpisodeRunner(deps, instrumentation=instrumentation)
        using_norm = normalize_using(setup.raw_using_label)
        using_label = using_norm.display if using_norm else setup.raw_using_label
        episode_request = EpisodeRequest(
            goal=task,
            beliefs=tuple(),
            context=setup.episode_ctx,
            using_label=using_label,
        )
        if resume_anchor is None:
            result = runner.run(episode_request)
        else:
            result = runner.resume(episode_request, anchor=resume_anchor)

        status_value = str(result.outcome.status or "unknown")
        default_message = "Episode terminated."
        message_raw = result.outcome.summary
        message_value = str(message_raw).strip() if message_raw else ""
        if not message_value:
            message_value = f"{status_value}." if status_value != "unknown" else default_message
        status_payload: Dict[str, Any] = {
            "status": status_value,
            "message": message_value,
        }
        if status_value in _NONTERMINAL_RUN_STATUSES:
            _persist_pause(setup, result, lifecycle_service)
            if result.pending_checkpoint is None and actuation_bindings is not None:
                actuator = actuation_bindings.actuator
                if isinstance(actuator, ToolContractContinuationActuator) and actuator.pause_required:
                    lifecycle = _episode_lifecycle(setup)
                    interrupt_id = lifecycle.interrupt(
                        setup.ctx.episode_id,
                        reason=result.outcome.summary,
                        caused_by=actuator.pause_cause_event_id,
                    )
                    lifecycle.checkpoint(setup.ctx.episode_id, caused_by=interrupt_id)
            _emit_state_projection(
                setup=setup,
                status=status_value,
                summary=result.outcome.summary,
                metrics=result.outcome.metrics,
                terminal=False,
            )
            setup.ctx.nonterminal = True
            return setup.ctx.episode_id

        existing_events = read_events(setup.ctx.run_dir)
        if not any(is_terminate_event(evt) for evt in existing_events):
            _terminate_event(
                setup.ctx.run_dir,
                setup.ctx.episode_id,
                status_payload,
                now_fn=setup.now_fn if setup.determinism else None,
                id_factory=setup.event_id_factory,
            )

        state = result.state
        ensure_learn_file(setup.ctx.run_dir)
        links = _emit_state_projection(
            setup=setup,
            status=status_value,
            summary=result.outcome.summary,
            metrics=result.outcome.metrics,
            terminal=True,
        )
        state.set_links(**links)
        setup.state_repo.persist(state)

        _finalize_episode(
            setup=setup,
            state=state,
            task=task,
            seed=seed,
            tags=tags,
            status=status_payload["status"],
            adapter_result=result.adapter_result,
            outcome=result.verification_outcome,
            verification=result.verification,
        )

        return setup.ctx.episode_id
    finally:
        if stop_event is not None:
            stop_event.set()
        if thread is not None:
            thread.join(timeout=1.0)


def _run_impl(
    *,
    task: str,
    seed: int,
    intuition: bool | Intuition,
    tags: Optional[Dict[str, Any]],
    using: Optional[GraphSource],
    context: RuntimeContext,
    workspace: str | Path | None,
    verify: VerifyInput,
    determinism: "_DeterminismConfig | None",
    process_name: str | None = None,
    capture_identity: bool = False,
    _graph_failure: _GraphFailure | None = None,
) -> _EpCtx:
    tags = deepcopy(tags)
    minimal_mode = using is None
    raw_using_label: Optional[str]
    if minimal_mode:
        raw_using_label = "core.minimal"
    else:
        raw_using_label = _safe_using_label(using) if using is not None else "core.null"
    adapter_label = f"adapter:{raw_using_label}"

    with _bootstrap_episode(
        task=task,
        seed=seed,
        tags=tags,
        raw_using_label=raw_using_label,
        adapter_label=adapter_label,
        context=context,
        workspace=workspace,
        verify=verify,
        intuition=intuition,
        determinism=determinism,
        process_name=process_name,
        sync_using=using,
        capture_identity=capture_identity,
    ) as setup:
        _run_episode(
            setup=setup, task=task, seed=seed, tags=tags, _graph_failure=_graph_failure, using=setup.sync_graph,
        )
        return setup.ctx


async def _run_episode_async(
    *,
    setup: _EpisodeRuntime,
    task: str,
    seed: int,
    tags: Optional[Dict[str, Any]],
    using: Optional[GraphSource],
    _graph_failure: _GraphFailure | None = None,
) -> str:
    stop_event, thread = _start_process_heartbeat(setup)
    try:
        event_bus, instrumentation, _lineage = _build_runner_ports(setup)
        direction_planner = MetaPlanner() if setup.cfg.planner_mode == PlannerMode.META else None
        governance_mode = _parse_governance_mode(getattr(setup.cfg, "governance_mode", GovernanceMode.OFF))
        governance_pause_on_veto = bool(getattr(setup.cfg, "governance_pause_on_veto", False))
        lifecycle_service = (
            _episode_lifecycle(setup)
            if governance_pause_on_veto
            else None
        )
        governance_policy = PreActGovernor() if governance_mode != GovernanceMode.OFF else None
        governance_failure_policy = _parse_governance_failure_policy(
            getattr(setup.cfg, "governance_failure_policy", None),
            governance_mode,
        )
        governance_timeout_ms = getattr(setup.cfg, "governance_timeout_ms", None)

        if using is None:
            actuator = MinimalActuator(tool_label=setup.adapter_label)
        else:
            from noesis.infrastructure.episode.adapter_actuator import AsyncAdapterActuator

            graph = _load_graph(using)
            actuator = AsyncAdapterActuator(
                graph=graph, tool_label=setup.adapter_label, _graph_failure=_graph_failure,
            )

        snapshot_writer = SnapshotArtifactWriter(
            gateway=FileSystemSnapshotGateway(),
            metadata_store=FileSystemSnapshotMetadataStore(),
            clock=UtcSnapshotClock(),
            immutability_guard=default_artifact_guard(),
        )
        def file_reader_factory(root):
            return FileSystemFileReader(root=root)

        deps = EpisodeDependencies(
            _graph_failure=_graph_failure,
            planner=MinimalPlanner(),
            actuator=actuator,
            event_bus=event_bus,
            state_repository=setup.state_repo,
            snapshot_writer=snapshot_writer,
            file_reader_factory=file_reader_factory,
            direction_planner=direction_planner,
            governance_policy=governance_policy,
            governance_mode=governance_mode,
            governance_failure_policy=governance_failure_policy,
            governance_timeout_ms=governance_timeout_ms,
            governance_pause_on_veto=governance_pause_on_veto,
            run_lifecycle=lifecycle_service,
            intuition_policy=setup.intuition_impl,
            intuition_enabled=setup.intuition_enabled,
        )
        runner = EpisodeRunner(deps, instrumentation=instrumentation)
        using_norm = normalize_using(setup.raw_using_label)
        using_label = using_norm.display if using_norm else setup.raw_using_label
        episode_request = EpisodeRequest(
            goal=task,
            beliefs=tuple(),
            context=setup.episode_ctx,
            using_label=using_label,
        )
        result = await runner.run_async(episode_request)

        status_value = str(result.outcome.status or "unknown")
        default_message = "Episode terminated."
        message_raw = result.outcome.summary
        message_value = str(message_raw).strip() if message_raw else ""
        if not message_value:
            message_value = f"{status_value}." if status_value != "unknown" else default_message
        status_payload: Dict[str, Any] = {
            "status": status_value,
            "message": message_value,
        }
        if status_value in _NONTERMINAL_RUN_STATUSES:
            _persist_pause(setup, result, lifecycle_service)
            _emit_state_projection(
                setup=setup,
                status=status_value,
                summary=result.outcome.summary,
                metrics=result.outcome.metrics,
                terminal=False,
            )
            return setup.ctx.episode_id

        existing_events = read_events(setup.ctx.run_dir)
        if not any(is_terminate_event(evt) for evt in existing_events):
            _terminate_event(
                setup.ctx.run_dir,
                setup.ctx.episode_id,
                status_payload,
                now_fn=setup.now_fn if setup.determinism else None,
                id_factory=setup.event_id_factory,
            )

        state = result.state
        ensure_learn_file(setup.ctx.run_dir)
        links = _emit_state_projection(
            setup=setup,
            status=status_value,
            summary=result.outcome.summary,
            metrics=result.outcome.metrics,
            terminal=True,
        )
        state.set_links(**links)
        setup.state_repo.persist(state)

        _finalize_episode(
            setup=setup,
            state=state,
            task=task,
            seed=seed,
            tags=tags,
            status=status_payload["status"],
            adapter_result=result.adapter_result,
            outcome=result.verification_outcome,
            verification=result.verification,
        )

        return setup.ctx.episode_id
    finally:
        if stop_event is not None:
            stop_event.set()
        if thread is not None:
            thread.join(timeout=1.0)


def run(
    task: str,
    *,
    seed: int = 0,
    intuition: bool | Intuition = True,
    tags: Optional[Dict[str, Any]] = None,
    context: RuntimeContext | None = None,
    workspace: str | Path | None = None,
    verify: VerifyInput = None,
    determinism: "_DeterminismConfig | None" = None,
    process_name: str | None = None,
) -> str:
    app = context if context is not None else get_context()
    workspace_path = Path(workspace) if workspace is not None else None
    verify_specs = normalize_verify(verify)
    return _run_impl(
        task=task,
        seed=seed,
        intuition=intuition,
        tags=tags,
        using=None,
        context=app,
        workspace=workspace_path,
        verify=verify_specs,
        determinism=determinism,
        process_name=process_name,
    ).episode_id


def run_using(
    *,
    using: GraphSource,
    task: str,
    seed: int = 0,
    intuition: bool | Intuition = True,
    tags: Optional[Dict[str, Any]] = None,
    context: RuntimeContext | None = None,
    workspace: str | Path | None = None,
    verify: VerifyInput = None,
    determinism: "_DeterminismConfig | None" = None,
    process_name: str | None = None,
    _graph_failure: _GraphFailure | None = None,
) -> str:
    app = context if context is not None else get_context()
    workspace_path = Path(workspace) if workspace is not None else None
    verify_specs = normalize_verify(verify)
    return _run_impl(
        task=task,
        seed=seed,
        intuition=intuition,
        tags=tags,
        using=using,
        context=app,
        workspace=workspace_path,
        verify=verify_specs,
        determinism=determinism,
        _graph_failure=_graph_failure,
        process_name=process_name,
    ).episode_id


async def run_using_async(
    *,
    using: GraphSource,
    task: str,
    seed: int = 0,
    intuition: bool | Intuition = True,
    tags: Optional[Dict[str, Any]] = None,
    context: RuntimeContext | None = None,
    workspace: str | Path | None = None,
    verify: VerifyInput = None,
    determinism: "_DeterminismConfig | None" = None,
    process_name: str | None = None,
    _graph_failure: _GraphFailure | None = None,
) -> str:
    app = context if context is not None else get_context()
    workspace_path = Path(workspace) if workspace is not None else None
    verify_specs = normalize_verify(verify)
    return await _run_impl_async(
        task=task,
        seed=seed,
        intuition=intuition,
        tags=tags,
        using=using,
        context=app,
        workspace=workspace_path,
        verify=verify_specs,
        determinism=determinism,
        _graph_failure=_graph_failure,
        process_name=process_name,
    )


async def _run_impl_async(
    *,
    task: str,
    seed: int,
    intuition: bool | Intuition,
    tags: Optional[Dict[str, Any]],
    using: Optional[GraphSource],
    context: RuntimeContext,
    workspace: str | Path | None,
    verify: VerifyInput,
    determinism: "_DeterminismConfig | None",
    process_name: str | None = None,
    _graph_failure: _GraphFailure | None = None,
) -> str:
    tags = deepcopy(tags)
    minimal_mode = using is None
    raw_using_label: Optional[str]
    if minimal_mode:
        raw_using_label = "core.minimal"
    else:
        raw_using_label = _safe_using_label(using) if using is not None else "core.null"
    adapter_label = f"adapter:{raw_using_label}"

    with _bootstrap_episode(
        task=task,
        seed=seed,
        tags=tags,
        raw_using_label=raw_using_label,
        adapter_label=adapter_label,
        context=context,
        workspace=workspace,
        verify=verify,
        intuition=intuition,
        determinism=determinism,
        process_name=process_name,
    ) as setup:
        return await _run_episode_async(
            setup=setup, task=task, seed=seed, tags=tags, _graph_failure=_graph_failure, using=using,
        )


def run_graph(
    kind: GraphSource,
    *,
    task: str,
    seed: int = 0,
    intuition: bool | Intuition = True,
    tags: Optional[Dict[str, Any]] = None,
    context: RuntimeContext | None = None,
    determinism: "_DeterminismConfig | None" = None,
) -> str:
    return run_using(
        using=kind,
        task=task,
        seed=seed,
        intuition=intuition,
        tags=tags,
        context=context,
        determinism=determinism,
    )


if TYPE_CHECKING:
    from .runtime.session.models import DeterminismConfig as _DeterminismConfig
else:
    _DeterminismConfig = None
