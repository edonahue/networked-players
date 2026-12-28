from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from networked_players_platform.broker import publish_advertisement, read_advertisements
from networked_players_platform.cli import main
from networked_players_platform.executor import RunExecutionError, execute_run
from networked_players_platform.models import (
    CapabilityRequirement,
    DatasetIdentity,
    RunRequest,
    WorkerAdvertisement,
)
from networked_players_platform.scheduler import NoEligibleWorkerError, select_worker
from networked_players_platform.staging import describe_artifact, publish_completed_run
from networked_players_platform.workloads import (
    _artifact_validate_handler,
    _research_corpus_check_handler,
    discover_workloads,
)

COMMIT = "a" * 40
DIGEST = "e" * 64
MANIFEST_HASH = "b" * 64


class _FakeStore:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def setex(self, name: str, time: int, value: str) -> None:
        assert time > 0
        self.values[name] = value

    def scan_iter(self, match: str):
        prefix = match.removesuffix("*")
        return (key for key in self.values if key.startswith(prefix))

    def get(self, name: bytes | str) -> bytes | str | None:
        key = name.decode() if isinstance(name, bytes) else name
        return self.values.get(key)


def _install_digests(monkeypatch: pytest.MonkeyPatch, digest: str = DIGEST) -> None:
    monkeypatch.setattr(
        "networked_players_platform.executor.installed_digest_report",
        lambda: ({"platform.self-test": digest, "artifact.validate": digest}, {}),
    )


def _worker(
    worker_id: str,
    *,
    observed_at: datetime,
    active_jobs: int = 0,
    architecture: str = "aarch64",
) -> WorkerAdvertisement:
    return WorkerAdvertisement(
        schema_version=2,
        worker_id=worker_id,
        observed_at=observed_at.isoformat(),
        architecture=architecture,
        tags=("validation",),
        total_memory_mb=1024,
        max_job_memory_mb=512,
        runtime_commit=COMMIT,
        runtime_digests={"artifact.validate": DIGEST},
        workloads={"artifact.validate": "1"},
        datasets=(DatasetIdentity("discogs-onehop", "20260601", MANIFEST_HASH),),
        active_jobs=active_jobs,
    )


def test_scheduler_filters_stale_and_selects_lowest_load() -> None:
    now = datetime(2026, 7, 10, tzinfo=UTC)
    stale = _worker("worker-stale", observed_at=now - timedelta(minutes=3))
    busy = _worker("worker-busy", observed_at=now, active_jobs=1)
    idle = _worker("worker-idle", observed_at=now)
    selected = select_worker(
        [stale, busy, idle],
        CapabilityRequirement(architectures=("aarch64",), tags=("validation",), min_memory_mb=256),
        workload_id="artifact.validate",
        workload_version="1",
        runtime_digest=DIGEST,
        now=now,
    )
    assert selected.worker_id == "worker-idle"


def test_scheduler_requires_exact_dataset_and_runtime() -> None:
    now = datetime(2026, 7, 10, tzinfo=UTC)
    requirement = CapabilityRequirement(
        datasets=(DatasetIdentity("discogs-onehop", "20260601", "c" * 64),)
    )
    with pytest.raises(NoEligibleWorkerError):
        select_worker(
            [_worker("worker-1", observed_at=now)],
            requirement,
            workload_id="artifact.validate",
            workload_version="1",
            runtime_digest=DIGEST,
            now=now,
        )


def test_staging_hashes_and_atomically_publishes(tmp_path: Path) -> None:
    staging = tmp_path / ".run.staging"
    staging.mkdir()
    (staging / "output.json").write_text('{"ok": true}\n')
    descriptor = describe_artifact(staging, "output.json", name="result", contract="synthetic-v1")
    completed = tmp_path / "completed"
    publish_completed_run(staging, completed, result_manifest={"output": descriptor.sha256})
    assert not staging.exists()
    assert json.loads((completed / "result.json").read_text())["output"] == descriptor.sha256
    with pytest.raises(FileExistsError):
        publish_completed_run(tmp_path / ".second.staging", completed, result_manifest={})


def test_cluster_status_reads_local_advertisements(tmp_path: Path, capsys) -> None:
    workers = tmp_path / "workers"
    workers.mkdir()
    worker = _worker("worker-1", observed_at=datetime(2026, 7, 10, tzinfo=UTC))
    (workers / "worker-1.json").write_text(json.dumps(worker.to_dict()))
    assert main(["cluster-status", "--state-dir", str(tmp_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["worker_count"] == 1


def test_broker_round_trips_advertisements() -> None:
    store = _FakeStore()
    worker = _worker("worker-1", observed_at=datetime(2026, 7, 10, tzinfo=UTC))
    publish_advertisement(store, worker)
    assert read_advertisements(store) == [worker]


def test_installed_catalog_workload_is_discoverable() -> None:
    workload = discover_workloads()["cohort.score"]
    assert workload.spec.version == "1"
    assert workload.spec.capabilities.architectures == ("x86_64",)
    assert workload.spec.capabilities.min_memory_mb == 4096


def test_executor_publishes_verified_self_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    (run_dir / "input").mkdir(parents=True)
    request = RunRequest(
        schema_version=2,
        run_id="self-test-001",
        workload_id="platform.self-test",
        workload_version="1",
        submitted_at="2026-07-10T00:00:00+00:00",
        runtime_commit=COMMIT,
        runtime_digest=DIGEST,
        timeout_seconds=60,
        max_retries=0,
        capabilities=CapabilityRequirement(),
        inputs=(),
        expected_outputs=("self-test",),
        parameters={},
    )
    (run_dir / "request.json").write_text(json.dumps(request.to_dict()))
    monkeypatch.setenv("PLATFORM_RUNTIME_COMMIT", COMMIT)
    _install_digests(monkeypatch)
    monkeypatch.setenv("PLATFORM_WORKER_ID", "worker-1")

    result = execute_run(str(run_dir))
    assert result["status"] == "succeeded"
    assert (run_dir / "completed" / "self-test.json").exists()
    assert not (run_dir / ".output.staging").exists()


def test_executor_records_digest_mismatch_without_completed_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    (run_dir / "input").mkdir(parents=True)
    request = RunRequest(
        schema_version=2,
        run_id="self-test-002",
        workload_id="platform.self-test",
        workload_version="1",
        submitted_at="2026-07-10T00:00:00+00:00",
        runtime_commit=COMMIT,
        runtime_digest=DIGEST,
        timeout_seconds=60,
        max_retries=0,
        capabilities=CapabilityRequirement(),
        inputs=(),
        expected_outputs=("self-test",),
        parameters={},
    )
    (run_dir / "request.json").write_text(json.dumps(request.to_dict()))
    monkeypatch.setenv("PLATFORM_RUNTIME_COMMIT", COMMIT)
    _install_digests(monkeypatch, "d" * 64)
    monkeypatch.setenv("PLATFORM_WORKER_ID", "worker-1")

    with pytest.raises(RunExecutionError, match="digest mismatch"):
        execute_run(str(run_dir))
    assert (run_dir / "failed.json").exists()
    assert not (run_dir / "completed").exists()


def test_installed_research_corpus_check_workload_is_discoverable() -> None:
    workload = discover_workloads()["research.corpus-check"]
    assert workload.spec.version == "1"
    assert workload.spec.capabilities.architectures == ("aarch64", "x86_64")
    assert workload.spec.capabilities.tags == ("validation",)
    assert workload.spec.capabilities.min_memory_mb == 128


def test_research_corpus_check_flags_a_real_checksum_mismatch(tmp_path: Path) -> None:
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    (input_dir / "table=releases").mkdir()
    data_path = input_dir / "table=releases" / "part-00000.parquet"
    data_path.write_bytes(b"real content")
    real_descriptor = describe_artifact(
        input_dir, "table=releases/part-00000.parquet", name="releases", contract="synthetic-v1"
    )
    (input_dir / "manifest.json").write_text(
        json.dumps(
            {
                "files": [
                    {
                        "path": "table=releases/part-00000.parquet",
                        "sha256": real_descriptor.sha256,
                        "size_bytes": real_descriptor.size_bytes,
                    },
                    {
                        "path": "table=credits/part-00000.parquet",
                        "sha256": "c" * 64,
                        "size_bytes": 1,
                    },
                ]
            }
        )
    )
    output_dir = tmp_path / "output"

    request = RunRequest(
        schema_version=2,
        run_id="corpus-check-001",
        workload_id="research.corpus-check",
        workload_version="1",
        submitted_at="2026-08-04T00:00:00+00:00",
        runtime_commit=COMMIT,
        runtime_digest=DIGEST,
        timeout_seconds=120,
        max_retries=1,
        capabilities=CapabilityRequirement(),
        inputs=(),
        expected_outputs=("corpus-check-report",),
        parameters={},
    )
    outputs = _research_corpus_check_handler(request, input_dir, output_dir)
    report = json.loads((output_dir / "corpus-check-report.json").read_text())
    assert report["valid"] is False
    assert any("missing file" in failure for failure in report["failures"])
    assert outputs[0].name == "corpus-check-report"


def test_executor_runs_dependency_free_artifact_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "validation-run"
    input_dir = run_dir / "input"
    input_dir.mkdir(parents=True)
    (input_dir / "artifact.json").write_text('{"schema_version": 99}\n')
    descriptor = describe_artifact(
        input_dir,
        "artifact.json",
        name="artifact",
        contract="synthetic-json-v1",
    )
    request = RunRequest(
        schema_version=2,
        run_id="validation-001",
        workload_id="artifact.validate",
        workload_version="1",
        submitted_at="2026-07-10T00:00:00+00:00",
        runtime_commit=COMMIT,
        runtime_digest=DIGEST,
        timeout_seconds=120,
        max_retries=1,
        capabilities=CapabilityRequirement(),
        inputs=(descriptor,),
        expected_outputs=("validation-report",),
        parameters={"validator": "connectivity"},
    )
    (run_dir / "request.json").write_text(json.dumps(request.to_dict()))
    monkeypatch.setenv("PLATFORM_RUNTIME_COMMIT", COMMIT)
    _install_digests(monkeypatch)
    monkeypatch.setenv("PLATFORM_WORKER_ID", "worker-1")

    result = execute_run(str(run_dir))

    assert result["status"] == "succeeded"
    report = json.loads((run_dir / "completed" / "validation-report.json").read_text())
    assert report["valid"] is False
    assert report["validator"] == "connectivity"


def test_artifact_validate_handles_a_real_single_input_validator(tmp_path: Path) -> None:
    """ADR-0034 consolidation: `catalog` is one of the seven real validators
    migrated from the old scripts/enqueue_*_check.py fleet-validation
    scripts onto this generalized handler (Phase 3 follow-up)."""
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    (input_dir / "catalog.json").write_text('{"albums": []}\n')
    descriptor = describe_artifact(
        input_dir, "catalog.json", name="catalog", contract="synthetic-json-v1"
    )
    request = RunRequest(
        schema_version=2,
        run_id="validation-catalog-001",
        workload_id="artifact.validate",
        workload_version="1",
        submitted_at="2026-08-04T00:00:00+00:00",
        runtime_commit=COMMIT,
        runtime_digest=DIGEST,
        timeout_seconds=120,
        max_retries=1,
        capabilities=CapabilityRequirement(),
        inputs=(descriptor,),
        expected_outputs=("validation-report",),
        parameters={"validator": "catalog"},
    )
    output_dir = tmp_path / "output"

    outputs = _artifact_validate_handler(request, input_dir, output_dir)

    report = json.loads((output_dir / "validation-report.json").read_text())
    assert report["validator"] == "catalog"
    assert report["valid"] is False
    assert outputs[0].name == "validation-report"


def test_artifact_validate_handles_a_real_two_input_validator(tmp_path: Path) -> None:
    """`album-art` is one of the six real two-artifact validators migrated
    from the old fleet scripts -- input order (registry, catalog) must
    match what the old job body passed as job_args, not be arbitrary."""
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    (input_dir / "registry.json").write_text('{"entries": []}\n')
    (input_dir / "catalog.json").write_text('{"albums": []}\n')
    registry_descriptor = describe_artifact(
        input_dir, "registry.json", name="registry", contract="synthetic-json-v1"
    )
    catalog_descriptor = describe_artifact(
        input_dir, "catalog.json", name="catalog", contract="synthetic-json-v1"
    )
    request = RunRequest(
        schema_version=2,
        run_id="validation-album-art-001",
        workload_id="artifact.validate",
        workload_version="1",
        submitted_at="2026-08-04T00:00:00+00:00",
        runtime_commit=COMMIT,
        runtime_digest=DIGEST,
        timeout_seconds=120,
        max_retries=1,
        capabilities=CapabilityRequirement(),
        inputs=(registry_descriptor, catalog_descriptor),
        expected_outputs=("validation-report",),
        parameters={"validator": "album-art"},
    )
    output_dir = tmp_path / "output"

    outputs = _artifact_validate_handler(request, input_dir, output_dir)

    report = json.loads((output_dir / "validation-report.json").read_text())
    assert report["validator"] == "album-art"
    assert outputs[0].name == "validation-report"


def test_artifact_validate_rejects_the_wrong_input_count(tmp_path: Path) -> None:
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    (input_dir / "catalog.json").write_text('{"albums": []}\n')
    descriptor = describe_artifact(
        input_dir, "catalog.json", name="catalog", contract="synthetic-json-v1"
    )
    # "album-art" requires 2 inputs; only 1 is provided here.
    request = RunRequest(
        schema_version=2,
        run_id="validation-arity-001",
        workload_id="artifact.validate",
        workload_version="1",
        submitted_at="2026-08-04T00:00:00+00:00",
        runtime_commit=COMMIT,
        runtime_digest=DIGEST,
        timeout_seconds=120,
        max_retries=1,
        capabilities=CapabilityRequirement(),
        inputs=(descriptor,),
        expected_outputs=("validation-report",),
        parameters={"validator": "album-art"},
    )
    output_dir = tmp_path / "output"

    with pytest.raises(ValueError, match="requires exactly 2 input"):
        _artifact_validate_handler(request, input_dir, output_dir)


def _daily_manifest_fleet_request(
    tmp_path: Path, filenames: tuple[str, ...]
) -> tuple[RunRequest, Path, Path]:
    input_dir = tmp_path / "input"
    input_dir.mkdir(exist_ok=True)
    repo_root = Path(__file__).resolve().parents[3]
    web_public = repo_root / "apps/web/public"
    descriptors = []
    for index, source in enumerate(filenames):
        target = f"artifact-{index}.json"
        (input_dir / target).write_bytes((web_public / source).read_bytes())
        descriptors.append(
            describe_artifact(
                input_dir, target, name=f"artifact-{index}", contract="synthetic-json-v1"
            )
        )
    request = RunRequest(
        schema_version=2,
        run_id="validation-variadic-001",
        workload_id="artifact.validate",
        workload_version="1",
        submitted_at="2026-09-07T00:00:00+00:00",
        runtime_commit=COMMIT,
        runtime_digest=DIGEST,
        timeout_seconds=120,
        max_retries=1,
        capabilities=CapabilityRequirement(),
        inputs=tuple(descriptors),
        expected_outputs=("validation-report",),
        parameters={"validator": "daily-manifest"},
    )
    return request, input_dir, tmp_path / "output"


def test_artifact_validate_accepts_one_daily_manifest_input_per_generation(
    tmp_path: Path,
) -> None:
    """A schema-v2 manifest (ADR 0066) spans several frozen pool generations
    and needs one rounds artifact per generation. Fixed arity 2 could not
    express that, so the fleet check had been passing the v1 validator a v2
    manifest and failing ever since ADR 0066 shipped."""
    request, input_dir, output_dir = _daily_manifest_fleet_request(
        tmp_path,
        (
            "data/game/daily-manifest.v1.json",
            "data/game/generations/gen-1/rounds.json",
            "data/game/generations/gen-2/rounds.json",
            "data/game/rounds.v1.json",
        ),
    )
    _artifact_validate_handler(request, input_dir, output_dir)
    report = json.loads((output_dir / "validation-report.json").read_text())
    assert report["valid"] is True, report["failures"][:5]


def test_artifact_validate_rejects_too_few_daily_manifest_inputs(tmp_path: Path) -> None:
    request, input_dir, output_dir = _daily_manifest_fleet_request(
        tmp_path, ("data/game/daily-manifest.v1.json",)
    )
    with pytest.raises(ValueError, match="requires at least 2 input"):
        _artifact_validate_handler(request, input_dir, output_dir)


def test_research_corpus_check_never_passes_a_manifest_without_files(tmp_path: Path) -> None:
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    (input_dir / "manifest.json").write_text("{}")
    request = RunRequest(
        schema_version=2,
        run_id="corpus-check-002",
        workload_id="research.corpus-check",
        workload_version="1",
        submitted_at="2026-08-04T00:00:00+00:00",
        runtime_commit=COMMIT,
        runtime_digest="d" * 64,
        timeout_seconds=60,
        max_retries=0,
        capabilities=CapabilityRequirement(),
        inputs=(),
        expected_outputs=("corpus-check-report",),
        parameters={},
    )
    _research_corpus_check_handler(request, input_dir, tmp_path / "output")
    report = json.loads((tmp_path / "output" / "corpus-check-report.json").read_text())
    assert report["valid"] is False
