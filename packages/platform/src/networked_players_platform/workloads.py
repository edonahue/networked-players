"""Workload plugin discovery."""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .digest import (
    WORKLOAD_ENTRY_GROUP,
    contracts_version,
    entry_point_name_for_workload,
    installed_contracts_digest,
    installed_runtime_digests,
    workload_id_for_entry_point,
)
from .models import ArtifactDescriptor, CapabilityRequirement, RunRequest, WorkloadSpec
from .staging import describe_artifact

WorkloadHandler = Callable[[RunRequest, Path, Path], tuple[ArtifactDescriptor, ...]]


@dataclass(frozen=True, slots=True)
class RegisteredWorkload:
    spec: WorkloadSpec
    handler: WorkloadHandler


def _self_test_handler(
    request: RunRequest, input_dir: Path, output_dir: Path
) -> tuple[ArtifactDescriptor, ...]:
    del request, input_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "self-test.json").write_text('{"ok": true}\n')
    return (
        describe_artifact(
            output_dir,
            "self-test.json",
            name="self-test",
            contract="platform-self-test-v1",
        ),
    )


def _artifact_validators() -> dict[str, tuple[Callable[..., list[str]], int, int | None]]:
    """name -> (validator function, min inputs, max inputs; None = unbounded).
    Every function comes from
    `networked_players_contracts` (already a hard dependency of this
    package). Input order matters and must match `request.inputs`'
    order exactly -- this is what each of the old, now-migrated
    `scripts/enqueue_*_check.py` scripts passed as `job_args`, verified
    against the real job bodies during the ADR-0034 consolidation, not
    guessed:

    - album-art: (registry, catalog)
    - connection-rounds: (universe, rounds[, catalog]) -- the optional catalog
      adds the catalog-lineage checks (`networked_players_contracts.
      catalog_lineage`); the default fleet submission supplies it
    - record-routes: (universe, rounds[, catalog]) -- same
    - contributor-index: (index, catalog)
    - daily-manifest: (manifest, *rounds) -- a schema-v1 manifest takes one
      rounds artifact; a schema-v2 manifest (ADR 0066) takes ONE PER
      GENERATION, in `generations[]` order, because each entry must be
      verified against its own generation's frozen pool. Hence the only
      unbounded arity here. Before this, the fleet check passed the v1
      validator a v2 manifest and had been failing since ADR 0066 shipped --
      100 failures, 40 of them "no rounds artifact supplied for generation
      'gen-1'", entirely independent of any catalog expansion.
    - pathfinding-graph: (graph, catalog)
    - prominence: (prominence, pathfinding_graph)
    - album-credit-membership: (membership, catalog)
    - evidence-release-registry: (registry, catalog)
    - search-index: (index, catalog, contributor_index)
    """
    from networked_players_contracts import (
        album_art_failures,
        album_credit_membership_failures,
        connection_daily_manifest_failures_from_artifacts,
        connection_rounds_failures,
        connectivity_failures,
        contributor_index_failures,
        evidence_release_registry_failures,
        pathfinding_graph_failures,
        playable_cohort_failures,
        prominence_failures,
        public_album_catalog_failures,
        record_routes_failures,
        search_index_failures,
    )

    return {
        "connectivity": (connectivity_failures, 1, 1),
        "playable-cohort": (playable_cohort_failures, 1, 1),
        "catalog": (public_album_catalog_failures, 1, 1),
        "album-art": (album_art_failures, 2, 2),
        "connection-rounds": (connection_rounds_failures, 2, 3),
        "contributor-index": (contributor_index_failures, 2, 2),
        "daily-manifest": (connection_daily_manifest_failures_from_artifacts, 2, None),
        "pathfinding-graph": (pathfinding_graph_failures, 2, 2),
        "prominence": (prominence_failures, 2, 2),
        "record-routes": (record_routes_failures, 2, 3),
        "album-credit-membership": (album_credit_membership_failures, 2, 2),
        "evidence-release-registry": (evidence_release_registry_failures, 2, 2),
        "search-index": (search_index_failures, 3, 3),
    }


def _artifact_validate_handler(
    request: RunRequest, input_dir: Path, output_dir: Path
) -> tuple[ArtifactDescriptor, ...]:
    """Validate one, two, or three JSON artifacts using the dependency-free
    public contracts. Generalizes across every real Pi-fleet artifact check
    this project has (see `_artifact_validators`) -- the ADR-0034 consolidation
    of what used to be 8 separate `scripts/enqueue_*_check.py` scripts,
    each with its own pre-deployed job body. Content-addressed staging via
    `request.inputs` replaces the old pre-deployed-artifact pattern
    entirely; nothing needs to be copied to a worker ahead of time."""
    validators = _artifact_validators()
    validator = request.parameters.get("validator")
    if validator not in validators:
        raise ValueError(f"validator must be one of {sorted(validators)}")
    validate, min_inputs, max_inputs = validators[validator]
    count = len(request.inputs)
    if count < min_inputs or (max_inputs is not None and count > max_inputs):
        if min_inputs == max_inputs:
            raise ValueError(f"validator {validator!r} requires exactly {min_inputs} input(s)")
        raise ValueError(
            f"validator {validator!r} requires at least {min_inputs} input(s), got {count}"
        )

    artifacts = []
    for descriptor in request.inputs:
        input_path = input_dir / descriptor.relative_path
        artifact = json.loads(input_path.read_text())
        if not isinstance(artifact, dict):
            raise ValueError("every validation input must be a JSON object")
        artifacts.append(artifact)

    failures = validate(*artifacts)
    output_dir.mkdir(parents=True, exist_ok=True)
    # ADR 0073: attribute the verdict. The contracts package version is a constant
    # that is never bumped, so its content digest is what tells a stale worker
    # from a bad artifact.
    report = {
        "schema_version": 2,
        "validator": validator,
        "valid": not failures,
        "failures": failures,
        "contracts_version": contracts_version(),
        "contracts_digest": installed_contracts_digest(),
        "runtime_digest": installed_runtime_digests().get(request.workload_id),
        # The record that survives: the remote run is deleted after fetch and the RQ
        # result expires, so the report itself names the code, worker and attempt.
        "runtime_commit": os.environ.get("PLATFORM_RUNTIME_COMMIT") or None,
        "submitted_commit": request.runtime_commit,
        "worker_id": os.environ.get("PLATFORM_WORKER_ID") or None,
        "attempt": request.attempt,
    }
    (output_dir / "validation-report.json").write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n"
    )
    return (
        describe_artifact(
            output_dir,
            "validation-report.json",
            name="validation-report",
            contract="platform-validation-report-v2",
        ),
    )


def _research_corpus_check_handler(
    request: RunRequest, input_dir: Path, output_dir: Path
) -> tuple[ArtifactDescriptor, ...]:
    """Verify a topic corpus's real on-disk checksums/sizes against its own
    `manifest.json` (Phase 3 Slice E) -- a bounded schema/checksum audit,
    the same "small-partition audit" class of work every Pi job in this
    project is restricted to. Deliberately pure stdlib (`hashlib`/`json`
    only, like `artifact.validate` above) so it ships to every worker,
    Pi included, the moment the platform runtime itself is redeployed --
    no `networked-players-research`/DuckDB install needed on the Pi fleet
    for this workload specifically."""
    del request
    manifest_path = input_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    files = manifest.get("files")
    failures: list[str] = []
    if not isinstance(files, list) or not files:
        # Checking nothing is not the same as finding nothing wrong.
        failures.append("manifest.json lists no files")
        files = []
    for entry in files:
        relative_path = entry["path"]
        file_path = input_dir / relative_path
        if not file_path.is_file():
            failures.append(f"missing file: {relative_path}")
            continue
        digest = hashlib.sha256()
        with file_path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        if digest.hexdigest() != entry["sha256"]:
            failures.append(f"checksum mismatch: {relative_path}")
        if file_path.stat().st_size != entry["size_bytes"]:
            failures.append(f"size mismatch: {relative_path}")

    output_dir.mkdir(parents=True, exist_ok=True)
    report = {
        "schema_version": 1,
        "valid": not failures,
        "failures": failures,
        "file_count": len(files),
    }
    (output_dir / "corpus-check-report.json").write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n"
    )
    return (
        describe_artifact(
            output_dir,
            "corpus-check-report.json",
            name="corpus-check-report",
            contract="platform-research-corpus-check-report-v1",
        ),
    )


def _builtin_workloads() -> dict[str, RegisteredWorkload]:
    return {
        "platform.self-test": RegisteredWorkload(
            spec=WorkloadSpec(
                workload_id="platform.self-test",
                version="1",
                default_timeout_seconds=60,
                max_retries=1,
            ),
            handler=_self_test_handler,
        ),
        "artifact.validate": RegisteredWorkload(
            spec=WorkloadSpec(
                workload_id="artifact.validate",
                version="1",
                default_timeout_seconds=120,
                max_retries=1,
                capabilities=CapabilityRequirement(
                    architectures=("aarch64", "x86_64"),
                    tags=("validation",),
                    min_memory_mb=128,
                ),
            ),
            handler=_artifact_validate_handler,
        ),
        "research.corpus-check": RegisteredWorkload(
            spec=WorkloadSpec(
                workload_id="research.corpus-check",
                version="1",
                default_timeout_seconds=120,
                max_retries=1,
                capabilities=CapabilityRequirement(
                    architectures=("aarch64", "x86_64"),
                    tags=("validation",),
                    min_memory_mb=128,
                ),
            ),
            handler=_research_corpus_check_handler,
        ),
    }


def _load_entry_point(entry_point: importlib.metadata.EntryPoint) -> RegisteredWorkload:
    registered = entry_point.load()()
    if not isinstance(registered, RegisteredWorkload):
        raise TypeError(f"workload entry point {entry_point.name!r} returned the wrong type")
    expected_id = workload_id_for_entry_point(entry_point.name)
    if registered.spec.workload_id != expected_id:
        raise ValueError(
            f"entry point {entry_point.name!r} must register workload {expected_id!r}, "
            f"not {registered.spec.workload_id!r}"
        )
    return registered


def load_workload(workload_id: str) -> RegisteredWorkload | None:
    """Load ONLY the requested workload. The executor uses this so another plugin's
    import-time code never runs under this workload's digest."""
    builtin = _builtin_workloads()
    if workload_id in builtin:
        return builtin[workload_id]
    wanted = entry_point_name_for_workload(workload_id)
    for entry_point in importlib.metadata.entry_points(group=WORKLOAD_ENTRY_GROUP):
        if entry_point.name == wanted:
            return _load_entry_point(entry_point)
    return None


def discover_available_workloads() -> tuple[dict[str, RegisteredWorkload], dict[str, str]]:
    """(workloads, errors): a plugin that fails to import is reported unavailable
    instead of taking every other workload (and the heartbeat) down with it."""
    workloads = _builtin_workloads()
    errors: dict[str, str] = {}
    for entry_point in importlib.metadata.entry_points(group=WORKLOAD_ENTRY_GROUP):
        workload_id = workload_id_for_entry_point(entry_point.name)
        try:
            registered = _load_entry_point(entry_point)
        except Exception as exc:
            errors[workload_id] = f"{type(exc).__name__}: {exc}"[:200]
            continue
        if registered.spec.workload_id in workloads:
            errors[workload_id] = f"duplicate workload ID: {registered.spec.workload_id}"
            continue
        workloads[registered.spec.workload_id] = registered
    return workloads, errors


def discover_workloads() -> dict[str, RegisteredWorkload]:
    """Strict discovery (tests, submit-side lookups): any bad plugin raises."""
    workloads, errors = discover_available_workloads()
    if errors:
        raise RuntimeError(f"workload plugins failed to load: {errors}")
    return workloads
