"""Guards the dispatch scripts apply before anything leaves this machine."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = REPO_ROOT / "scripts"


def _load(name: str) -> ModuleType:
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_rounds_url_cannot_reach_outside_the_public_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load("submit_artifact_check")
    monkeypatch.setattr(module, "REPO_ROOT", tmp_path)
    (tmp_path / "apps/web/public/data").mkdir(parents=True)
    private = tmp_path / "data/private/seed.json"
    private.parent.mkdir(parents=True)
    private.write_text("{}")
    manifest = tmp_path / "manifest.json"
    generation = {
        "generation_id": "gen-1",
        "rounds_url": "/data/../../../../data/private/seed.json",
    }
    manifest.write_text(json.dumps({"schema_version": 2, "generations": [generation]}))
    with pytest.raises(SystemExit):
        module._daily_manifest_generation_rounds(manifest)
    assert "leaves the public data" in capsys.readouterr().err


def test_the_disk_floor_stays_above_the_spill_ceiling() -> None:
    floor = _load("submit_cohort_score")._min_free_disk_gb
    assert floor(None, "5GB") == pytest.approx(5e9 / 2**30 + 2)
    assert floor(None, "8GiB") == 10
    assert floor(None, "") == 2
    assert floor(1.5, "5GB") == 1.5  # an explicit floor is the operator's own
    with pytest.raises(SystemExit):
        floor(None, "plenty")


def test_an_oversized_corpus_is_refused_before_anything_is_staged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load("submit_research_platform_job")
    monkeypatch.setattr(module, "MAX_CORPUS_CHECK_BYTES", 10)
    snapshot = tmp_path / "snapshot=20260601"
    (snapshot / "table=credits").mkdir(parents=True)
    (snapshot / "manifest.json").write_text("{}")
    (snapshot / "table=credits/part-00000.parquet").write_bytes(b"x" * 11)
    with pytest.raises(RuntimeError, match="nothing was staged"):
        module._stage_inputs("corpus-check", snapshot, tmp_path / "input")
    assert not (tmp_path / "input").exists()


def test_burst_workers_are_told_where_the_replicated_cache_is() -> None:
    """The dataset playbooks fill `catalog_cache_root`; the verify job reads
    only CATALOG_DATA_DIR. The burst worker has to pass one on as the other."""
    playbook = (REPO_ROOT / "infra/ansible/playbooks/run-rq-burst-worker.yml").read_text()
    line = next(x for x in playbook.splitlines() if "--setenv=CATALOG_DATA_DIR" in x)
    assert "catalog_data_dir is defined or catalog_cache_root is defined" in line
    assert "catalog_data_dir | default(catalog_cache_root)" in line


def test_an_own_daily_manifest_brings_its_rounds_along(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load("submit_artifact_check")
    monkeypatch.setattr(module, "REPO_ROOT", tmp_path)
    rounds = tmp_path / "apps/web/public/data/game/rounds.v1.json"
    rounds.parent.mkdir(parents=True)
    rounds.write_text("{}")
    manifest = tmp_path / "own.json"
    generation = {"generation_id": "gen-1", "rounds_url": "/data/game/rounds.v1.json"}
    manifest.write_text(json.dumps({"schema_version": 2, "generations": [generation]}))
    assert module._resolve_artifact_paths("daily-manifest", [str(manifest)]) == [manifest, rounds]

    monkeypatch.setattr(module, "MAX_OVERRIDE_ARTIFACT_BYTES", 1)
    with pytest.raises(SystemExit):
        module._resolve_artifact_paths("daily-manifest", [str(manifest)])
