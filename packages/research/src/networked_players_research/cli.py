"""CLI for the Networked Players research platform (Phase 3). Granular
subcommands (`research-resolve-seed`, `research-build-corpus`,
`research-analyze`, `research-report`) plus one composed convenience
command (`research-run`) -- the same "granular commands plus one composed
command" shape `networked-players-catalog`'s CLI already uses elsewhere
(e.g. `build-album-catalog` over `rank_album_candidates`/
`assemble_album_catalog`).
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb

from .analyses import ANALYSIS_REGISTRY
from .compare import (
    DEFAULT_MAX_HOPS,
    DEFAULT_MAX_ROUTE_CANDIDATE_PAIRS,
    CompareAlbumsRequest,
    CompareArtistsRequest,
    CompareError,
    CompareScenesRequest,
    run_comparison_and_persist,
)
from .corpus import (
    AmbiguousSeedError,
    NoSeedMatchError,
    TopicCorpusError,
    build_topic_corpus,
    resolve_artist_seed,
    topic_corpus_version,
)
from .report import (
    ResearchReportError,
    render_markdown_report,
    write_findings,
    write_promotion_candidates,
)
from .request import ResearchRequest, ResearchRequestError, load_request
from .runs import RESEARCH_ROOT, corpus_root, new_run_id, new_run_paths, write_run_manifest
from .scope_tier import ScopeTierError, measure_scope_tiers, render_scope_tier_table


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="networked-players-research")
    subparsers = parser.add_subparsers(dest="command", required=True)

    resolve = subparsers.add_parser(
        "research-resolve-seed", help="resolve a seed artist name to a real artist_id"
    )
    resolve.add_argument("--dataset", type=Path, required=True, help="parsed snapshot root")
    resolve.add_argument("--name", required=True)

    build_corpus = subparsers.add_parser(
        "research-build-corpus", help="resolve seeds and build a bounded topic corpus"
    )
    build_corpus.add_argument("--config", type=Path, required=True, help="request.json path")
    build_corpus.add_argument("--dataset", type=Path, required=True, help="parsed snapshot root")
    build_corpus.add_argument("--research-root", type=Path, default=RESEARCH_ROOT)
    build_corpus.add_argument("--overwrite", action="store_true")

    analyze = subparsers.add_parser(
        "research-analyze", help="run configured analyses against a built corpus"
    )
    analyze.add_argument("--config", type=Path, required=True)
    analyze.add_argument("--research-root", type=Path, default=RESEARCH_ROOT)
    analyze.add_argument("--run-id")

    report = subparsers.add_parser(
        "research-report", help="render a run's analysis outputs and findings into a report"
    )
    report.add_argument("--research-root", type=Path, default=RESEARCH_ROOT)
    report.add_argument("--config", type=Path, required=True)
    report.add_argument("--run-id", required=True)

    run = subparsers.add_parser(
        "research-run", help="composed: resolve seeds, build corpus, analyze, report"
    )
    run.add_argument("--config", type=Path, required=True)
    run.add_argument("--dataset", type=Path, required=True)
    run.add_argument("--research-root", type=Path, default=RESEARCH_ROOT)
    run.add_argument("--overwrite-corpus", action="store_true")

    graph_benchmark = subparsers.add_parser(
        "research-graph-benchmark",
        help=(
            "compare NetworkX/igraph/rustworkx at topic-corpus scale "
            "(docs/RESEARCH_GRAPH_BENCHMARK_METHOD.md); requires the "
            "'graph' extra (uv sync --package networked-players-research --extra graph)"
        ),
    )
    graph_benchmark.add_argument(
        "--corpus-snapshot",
        type=Path,
        required=True,
        help="a built topic corpus's snapshot=<date>/ dir",
    )
    graph_benchmark.add_argument(
        "--output", type=Path, default=None, help="optional JSON report path (local-only)"
    )

    route_quality = subparsers.add_parser(
        "research-route-quality",
        help=(
            "measure Connect route quality over the PUBLISHED pathfinding graph "
            "(Phase 5 / ADR 0059) -- reads only committed public artifacts, so it "
            "needs no private one-hop corpus"
        ),
    )
    route_quality.add_argument(
        "--graph",
        type=Path,
        default=Path("apps/web/public/data/pathfinding/graph.v4.json"),
        help=(
            "published pathfinding graph -- v3 or v4 (ADR 0071); "
            "load_published_graph decodes v4's role dictionary transparently"
        ),
    )
    route_quality.add_argument(
        "--catalog",
        type=Path,
        default=Path("apps/web/public/data/catalog/albums.v1.json"),
        help="canonical album catalog (supplies the album ids to pair)",
    )
    route_quality.add_argument(
        "--pairs", type=int, default=40, help="how many stratified album pairs to measure"
    )
    route_quality.add_argument(
        "--max-user-hops", type=int, default=4, help="user-visible hop budget"
    )
    route_quality.add_argument(
        "--max-routes", type=int, default=200, help="per-pair enumeration route cap"
    )
    route_quality.add_argument(
        "--max-expansions",
        type=int,
        # Chosen from the measurement, not rounded to taste: the worst
        # sampled pair consumes 358,505 slots (125,975 reverse + the
        # forward walk), and at 200,000 one of the 40 shortest layers is
        # cut off -- which invalidates every equal-hop statistic derived
        # from it. 400,000 completes all 40.
        default=400_000,
        help="per-pair enumeration expansion cap",
    )
    route_quality.add_argument(
        "--output", type=Path, default=None, help="optional JSON report path (local-only)"
    )

    scope_tier = subparsers.add_parser(
        "research-scope-tier",
        help=(
            "measure the core-discography-vs-exploration-neighborhood corpus-scope "
            "tradeoff (docs/archive/NEXT_PATH_BRIEF.md) over an already-built topic corpus "
            "-- reusable, tested replacement for the hand-run five-artist measurement"
        ),
    )
    scope_tier.add_argument(
        "--corpus-snapshot",
        type=Path,
        required=True,
        help="a built topic corpus's snapshot=<date>/ dir",
    )
    scope_tier.add_argument(
        "--seed-artist-id",
        type=int,
        default=None,
        help="defaults to the corpus manifest's own seed_artist_ids, when there's exactly one",
    )
    scope_tier.add_argument(
        "--max-artists-per-release",
        type=int,
        default=50,
        help="passed through to credit_edges_sql's compilation guard",
    )
    scope_tier.add_argument(
        "--output", type=Path, default=None, help="optional JSON report path (local-only)"
    )

    compare = subparsers.add_parser(
        "research-compare",
        help=(
            "compare two things over an already-built corpus (Phase 7 PR D, Slices 1-2) -- "
            "writes a run under local/research/<topic>/runs/<run-id>/, exactly like "
            "research-analyze"
        ),
    )
    compare.add_argument(
        "--mode",
        choices=("albums", "artists", "scenes"),
        required=True,
        help="the workbench server/UI is a follow-up slice",
    )
    compare.add_argument(
        "--corpus-root",
        type=Path,
        required=True,
        help="a snapshot-shaped dataset: the full canonical snapshot, or a "
        "research-build-corpus topic corpus's snapshot=<date>/ dir",
    )
    compare.add_argument(
        "--album-a", type=int, default=None, help="release_id -- required for --mode albums"
    )
    compare.add_argument(
        "--album-b", type=int, default=None, help="release_id -- required for --mode albums"
    )
    compare.add_argument(
        "--artist-a", type=int, default=None, help="artist_id -- required for --mode artists"
    )
    compare.add_argument(
        "--artist-b", type=int, default=None, help="artist_id -- required for --mode artists"
    )
    compare.add_argument(
        "--scene-a",
        type=int,
        nargs="+",
        default=None,
        help="space-separated artist_ids -- required for --mode scenes",
    )
    compare.add_argument(
        "--scene-b",
        type=int,
        nargs="+",
        default=None,
        help="space-separated artist_ids -- required for --mode scenes",
    )
    compare.add_argument(
        "--topic",
        required=True,
        help="run bookkeeping slug -- used directly as local/research/<topic>/, not "
        "slugified (pass an already-filesystem-safe value)",
    )
    compare.add_argument("--max-hops", type=int, default=DEFAULT_MAX_HOPS)
    compare.add_argument(
        "--max-route-candidate-pairs", type=int, default=DEFAULT_MAX_ROUTE_CANDIDATE_PAIRS
    )
    compare.add_argument(
        "--include-non-performers",
        action="store_true",
        help="ADR 0068: by default this traverses the same performer-only edge relation "
        "as the public site (matching CreditGraph.open's own performer_only=True "
        "default), so a result can always be reconciled against what the site would "
        "show. Pass this to widen the traversal to the broader, pre-ADR-0068 relation "
        "-- producers, engineers, mixers, mastering, arrangers, and bare-NULL extra "
        "credits all edge-forming again. Never appropriate for anything that becomes a "
        "public artifact.",
    )
    compare.add_argument("--research-root", type=Path, default=RESEARCH_ROOT)
    compare.add_argument("--run-id")

    for name, help_text in (
        (
            "research-album-projection",
            "album-projection clustering study (Campaign Atlas S1/E1, ADR 0072 section 6) over "
            "the PUBLISHED graph + catalog -- measures the gate criteria, decides nothing; "
            "requires the 'graph' extra",
        ),
        (
            "research-album-projection-sweep",
            "the same study over min_shared x resolution (sensitivity table)",
        ),
    ):
        study = subparsers.add_parser(name, help=help_text)
        study.add_argument(
            "--graph",
            type=Path,
            default=Path("apps/web/public/data/pathfinding/graph.v4.json"),
        )
        study.add_argument(
            "--catalog",
            type=Path,
            default=Path("apps/web/public/data/catalog/albums.v1.json"),
        )
        study.add_argument(
            "--output",
            type=Path,
            required=True,
            help="JSON output path (local-only; refused under apps/web/public/); a "
            "Markdown rendering is written beside it with a .md suffix",
        )
        study.add_argument("--seeds", type=int, default=10, help="number of Leiden seeds (0..n-1)")
        study.add_argument("--null-count", type=int, default=20)
        study.add_argument("--perturbation-repeats", type=int, default=10)
        study.add_argument("--include-same-artist", action="store_true")
        if name == "research-album-projection":
            study.add_argument("--min-shared", type=int, default=2)
            study.add_argument("--resolution", type=float, default=2.0)

    return parser


def _route_metrics_json(metrics: Any) -> dict[str, Any] | None:
    """Serialize a RouteMetrics for the local-only research report. Facts
    only -- no score, since the ranking policy is ADR 0059's decision and
    is derived FROM these numbers, not baked into the measurement."""
    if metrics is None:
        return None
    return {
        "user_hop_count": metrics.user_hop_count,
        "contributor_node_ids": list(metrics.contributor_node_ids),
        "contributor_names": list(metrics.contributor_names),
        "evidence_release_ids": list(metrics.evidence_release_ids),
        "max_contributor_degree": metrics.max_contributor_degree,
        "mean_contributor_degree": round(metrics.mean_contributor_degree, 2),
        "role_categories": list(metrics.role_categories),
        "performer_hop_share": round(metrics.performer_hop_share, 3),
    }


def _open_credits_view(dataset_root: Path) -> duckdb.DuckDBPyConnection:
    connection = duckdb.connect(database=":memory:")
    credits_glob = str(dataset_root / "table=credits" / "*.parquet")
    connection.execute(
        "CREATE VIEW credits AS SELECT * FROM "
        f"read_parquet('{credits_glob}', hive_partitioning=false)"
    )
    return connection


def _resolve_seeds(dataset_root: Path, names: list[str]) -> list[int]:
    connection = _open_credits_view(dataset_root)
    try:
        artist_ids = []
        for name in names:
            resolution = resolve_artist_seed(connection, name)
            print(
                f"resolved {name!r} -> artist_id={resolution.artist_id} "
                f"({resolution.matched_credits} credits)",
                file=sys.stderr,
            )
            artist_ids.append(resolution.artist_id)
        return artist_ids
    finally:
        connection.close()


def _build_corpus(
    config_path: Path,
    dataset_root: Path,
    research_root: Path,
    *,
    overwrite: bool,
    reuse: bool = False,
) -> dict[str, Any]:
    """`reuse` returns the manifest of a corpus that these exact inputs
    already produced, instead of refusing because it exists. One built from
    other inputs is still refused by `build_topic_corpus`."""
    request = load_request(config_path)
    seed_artist_ids = _resolve_seeds(dataset_root, list(request.seed_artist_names))
    output_root = research_root / request.topic_slug() / "corpus"
    source_manifest_path = dataset_root / "manifest.json"
    if reuse and not overwrite and source_manifest_path.is_file():
        source_manifest = json.loads(source_manifest_path.read_text())
        existing = output_root / f"snapshot={source_manifest['snapshot_date']}" / "manifest.json"
        if existing.is_file():
            existing_manifest: dict[str, Any] = json.loads(existing.read_text())
            expected = topic_corpus_version(
                seed_artist_ids, source_manifest, topic=request.topic, hop_tier=request.hop_tier
            )
            if existing_manifest.get("topic", {}).get("corpus_version") == expected:
                return existing_manifest
            raise TopicCorpusError(
                f"the corpus under {existing.parent} was built from other inputs or by an older "
                "builder; pass --overwrite-corpus to build it again"
            )
    manifest = build_topic_corpus(
        seed_artist_ids,
        dataset_root,
        output_root,
        topic=request.topic,
        hop_tier=request.hop_tier,
        overwrite=overwrite,
    )
    return manifest


def _latest_corpus_snapshot(research_root: Path, topic_slug: str) -> Path:
    root = corpus_root(topic_slug, research_root=research_root)
    snapshots = sorted(root.glob("snapshot=*"))
    if not snapshots:
        raise TopicCorpusError(f"no corpus built for topic {topic_slug!r} under {root}")
    return snapshots[-1]


def _run_analyses(request: ResearchRequest, snapshot_root: Path) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    for name in request.analyses:
        analysis_fn = ANALYSIS_REGISTRY.get(name)
        if analysis_fn is None:
            print(f"skipping {name!r}: not yet implemented (see Slice D)", file=sys.stderr)
            continue
        results[name] = analysis_fn(snapshot_root)
    return results


def _write_analysis_outputs(analysis_dir: Path, results: dict[str, dict[str, Any]]) -> None:
    analysis_dir.mkdir(parents=True, exist_ok=True)
    for name, result in results.items():
        (analysis_dir / f"{name}.json").write_text(
            json.dumps(result, indent=2, sort_keys=True, default=str) + "\n"
        )


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "research-resolve-seed":
            connection = _open_credits_view(args.dataset)
            try:
                resolution = resolve_artist_seed(connection, args.name)
            finally:
                connection.close()
            print(
                json.dumps(
                    {
                        "artist_id": resolution.artist_id,
                        "name": resolution.name,
                        "matched_credits": resolution.matched_credits,
                    },
                    indent=2,
                )
            )
            return 0

        if args.command == "research-build-corpus":
            manifest = _build_corpus(
                args.config, args.dataset, args.research_root, overwrite=args.overwrite
            )
            print(json.dumps(manifest, indent=2, sort_keys=True))
            return 0

        if args.command == "research-analyze":
            started_at = datetime.now(UTC).isoformat()
            request = load_request(args.config)
            snapshot_root = _latest_corpus_snapshot(args.research_root, request.topic_slug())
            results = _run_analyses(request, snapshot_root)
            run_paths = new_run_paths(
                request.topic_slug(), args.run_id, research_root=args.research_root
            )
            run_paths.ensure_dirs()
            _write_analysis_outputs(run_paths.analysis_dir, results)
            # The same record research-run leaves: without it nobody can tell
            # later which corpus and settings these files came from.
            run_paths.request_path.write_text(
                json.dumps(json.loads(args.config.read_text()), indent=2, sort_keys=True) + "\n"
            )
            corpus_manifest = json.loads((snapshot_root / "manifest.json").read_text())
            write_run_manifest(
                run_paths,
                topic=request.topic,
                run_id=args.run_id,
                corpus_version=str(corpus_manifest["topic"]["corpus_version"]),
                analyses=sorted(results),
                started_at=started_at,
                finished_at=datetime.now(UTC).isoformat(),
            )
            print(json.dumps({"run_root": str(run_paths.root), "analyses_run": sorted(results)}))
            return 0

        if args.command == "research-report":
            request = load_request(args.config)
            run_paths = new_run_paths(
                request.topic_slug(), args.run_id, research_root=args.research_root
            )
            results = {
                path.stem: json.loads(path.read_text())
                for path in sorted(run_paths.analysis_dir.glob("*.json"))
            }
            findings = write_findings(run_paths.findings_path, results)
            write_promotion_candidates(run_paths.promotion_candidates_path)
            report_text = render_markdown_report(
                topic=request.topic,
                run_id=args.run_id,
                questions=list(request.questions),
                analysis_results=results,
                findings=findings,
            )
            (run_paths.report_dir / "index.md").write_text(report_text)
            print(
                json.dumps({"run_root": str(run_paths.root), "findings": len(findings["findings"])})
            )
            return 0

        if args.command == "research-run":
            started_at = datetime.now(UTC).isoformat()
            request = load_request(args.config)
            corpus_manifest = _build_corpus(
                args.config,
                args.dataset,
                args.research_root,
                overwrite=args.overwrite_corpus,
                reuse=True,
            )
            snapshot_root = (
                corpus_root(request.topic_slug(), research_root=args.research_root)
                / f"snapshot={corpus_manifest['snapshot_date']}"
            )
            results = _run_analyses(request, snapshot_root)

            run_id = new_run_id()
            run_paths = new_run_paths(
                request.topic_slug(), run_id, research_root=args.research_root
            )
            run_paths.ensure_dirs()
            request_payload = json.loads(args.config.read_text())
            run_paths.request_path.write_text(
                json.dumps(request_payload, indent=2, sort_keys=True) + "\n"
            )
            _write_analysis_outputs(run_paths.analysis_dir, results)

            findings = write_findings(run_paths.findings_path, results)
            write_promotion_candidates(run_paths.promotion_candidates_path)
            report_text = render_markdown_report(
                topic=request.topic,
                run_id=run_id,
                questions=list(request.questions),
                analysis_results=results,
                findings=findings,
            )
            (run_paths.report_dir / "index.md").write_text(report_text)

            finished_at = datetime.now(UTC).isoformat()
            write_run_manifest(
                run_paths,
                topic=request.topic,
                run_id=run_id,
                corpus_version=str(corpus_manifest["topic"]["corpus_version"]),
                analyses=sorted(results),
                started_at=started_at,
                finished_at=finished_at,
            )
            print(json.dumps({"run_id": run_id, "run_root": str(run_paths.root)}, indent=2))
            return 0

        if args.command == "research-graph-benchmark":
            from .graph_bench import run_benchmark

            report = run_benchmark(args.corpus_snapshot)
            if args.output is not None:
                args.output.parent.mkdir(parents=True, exist_ok=True)
                args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
            print(json.dumps(report, indent=2, sort_keys=True))
            return 0

        if args.command in ("research-album-projection", "research-album-projection-sweep"):
            from . import album_projection as ap

            if ap.is_under_public_artifacts(args.output):
                print(
                    "refusing to write under apps/web/public/: research outputs are not "
                    "publication artifacts (ADR 0054)",
                    file=sys.stderr,
                )
                return 2
            if args.output.suffix.lower() != ".json":
                # The Markdown rendering is written beside the JSON with the
                # suffix swapped; any other suffix (".md" above all) would make
                # the second write clobber the first.
                print(
                    f"--output must end in .json (got {args.output.name!r}): the Markdown "
                    "rendering is written beside it as .md",
                    file=sys.stderr,
                )
                return 2
            try:
                seeds = tuple(range(args.seeds))
                if args.command == "research-album-projection":
                    study = ap.run_study(
                        args.graph,
                        args.catalog,
                        min_shared=args.min_shared,
                        include_same_artist=args.include_same_artist,
                        resolution=args.resolution,
                        seeds=seeds,
                        null_count=args.null_count,
                        perturbation_repeats=args.perturbation_repeats,
                    )
                    markdown = ap.render_markdown(study)
                else:
                    study = ap.run_sweep(
                        args.graph,
                        args.catalog,
                        include_same_artist=args.include_same_artist,
                        seeds=seeds,
                        null_count=args.null_count,
                        perturbation_repeats=args.perturbation_repeats,
                    )
                    markdown = ap.render_sweep_markdown(study)
            except ap.AlbumProjectionError as exc:
                print(f"ERROR: {exc}", file=sys.stderr)
                return 1
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(ap.dumps(study))
            args.output.with_suffix(".md").write_text(markdown)
            print(
                json.dumps(
                    {"json": str(args.output), "markdown": str(args.output.with_suffix(".md"))}
                )
            )
            return 0

        if args.command == "research-route-quality":
            from .route_quality import (
                iter_measurements,
                load_published_graph,
                stratified_album_pairs,
                summarize,
            )

            graph = load_published_graph(args.graph)
            catalog = json.loads(args.catalog.read_text())
            album_ids = [
                str(album["id"])
                for album in catalog.get("albums", [])
                if isinstance(album, dict) and "id" in album
            ]
            pairs = stratified_album_pairs(graph, album_ids, limit=args.pairs)
            measurements = list(
                iter_measurements(
                    graph,
                    pairs,
                    max_user_hops=args.max_user_hops,
                    max_routes=args.max_routes,
                    max_expansions=args.max_expansions,
                )
            )
            report = {
                "graph": str(args.graph),
                "catalog": str(args.catalog),
                "bounds": {
                    "max_user_hops": args.max_user_hops,
                    "max_routes": args.max_routes,
                    "max_expansions": args.max_expansions,
                },
                "summary": summarize(measurements),
                "pairs": [
                    {
                        "from_album_id": m.from_album_id,
                        "to_album_id": m.to_album_id,
                        "shortest_user_hops": m.shortest_user_hops,
                        "equal_hop_route_count": m.equal_hop_route_count,
                        "routes_within_one_extra_hop": m.routes_within_one_extra_hop,
                        "equal_hop_improves_hub": m.equal_hop_improves_hub,
                        "enumeration_expansions": m.enumeration_expansions,
                        "shortest_layer_expansions": m.shortest_layer_expansions,
                        "reverse_expansions": m.reverse_expansions,
                        "truncated_at_user_hops": m.truncated_at_user_hops,
                        "enumeration_truncated": m.enumeration_truncated,
                        "shortest_layer_complete": m.shortest_layer_complete,
                        "bfs_first": _route_metrics_json(m.bfs_first),
                        "best_equal_hop_by_degree": _route_metrics_json(m.best_equal_hop_by_degree),
                    }
                    for m in measurements
                ],
            }
            if args.output is not None:
                args.output.parent.mkdir(parents=True, exist_ok=True)
                args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
            print(json.dumps(report["summary"], indent=2, sort_keys=True))
            return 0

        if args.command == "research-scope-tier":
            seed_artist_id = args.seed_artist_id
            if seed_artist_id is None:
                manifest_path = args.corpus_snapshot / "manifest.json"
                if not manifest_path.is_file():
                    raise ScopeTierError(
                        f"no manifest.json under {args.corpus_snapshot} -- pass "
                        "--seed-artist-id explicitly"
                    )
                seed_ids = (
                    json.loads(manifest_path.read_text()).get("topic", {}).get("seed_artist_ids")
                    or []
                )
                if len(seed_ids) != 1:
                    raise ScopeTierError(
                        f"corpus manifest has {len(seed_ids)} seed_artist_ids "
                        f"({seed_ids}) -- pass --seed-artist-id explicitly to disambiguate"
                    )
                seed_artist_id = int(seed_ids[0])

            report = measure_scope_tiers(
                args.corpus_snapshot,
                seed_artist_id,
                max_artists_per_release=args.max_artists_per_release,
            )
            if args.output is not None:
                args.output.parent.mkdir(parents=True, exist_ok=True)
                args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
            print(render_scope_tier_table(report), file=sys.stderr)
            print(json.dumps(report, indent=2, sort_keys=True))
            return 0

        if args.command == "research-compare":
            compare_request: CompareAlbumsRequest | CompareArtistsRequest | CompareScenesRequest
            if args.mode == "albums":
                if args.album_a is None or args.album_b is None:
                    raise CompareError("--mode albums requires --album-a and --album-b")
                compare_request = CompareAlbumsRequest(
                    corpus_snapshot_root=args.corpus_root,
                    album_a_release_id=args.album_a,
                    album_b_release_id=args.album_b,
                    max_hops=args.max_hops,
                    max_route_candidate_pairs=args.max_route_candidate_pairs,
                    performer_only=not args.include_non_performers,
                )
            elif args.mode == "artists":
                if args.artist_a is None or args.artist_b is None:
                    raise CompareError("--mode artists requires --artist-a and --artist-b")
                compare_request = CompareArtistsRequest(
                    corpus_snapshot_root=args.corpus_root,
                    artist_a_id=args.artist_a,
                    artist_b_id=args.artist_b,
                    max_hops=args.max_hops,
                    performer_only=not args.include_non_performers,
                )
            else:
                if args.scene_a is None or args.scene_b is None:
                    raise CompareError("--mode scenes requires --scene-a and --scene-b")
                compare_request = CompareScenesRequest(
                    corpus_snapshot_root=args.corpus_root,
                    scene_a_artist_ids=tuple(args.scene_a),
                    scene_b_artist_ids=tuple(args.scene_b),
                    max_hops=args.max_hops,
                    max_route_candidate_pairs=args.max_route_candidate_pairs,
                    performer_only=not args.include_non_performers,
                )

            compare_result = run_comparison_and_persist(
                args.mode,
                compare_request,
                topic=args.topic,
                research_root=args.research_root,
                run_id=args.run_id,
            )
            print(
                json.dumps(
                    {
                        "run_id": compare_result["run_id"],
                        "run_root": compare_result["run_root"],
                    },
                    indent=2,
                )
            )
            return 0

        raise AssertionError(f"unhandled command: {args.command}")
    except (
        ResearchRequestError,
        TopicCorpusError,
        AmbiguousSeedError,
        NoSeedMatchError,
        ResearchReportError,
        ScopeTierError,
        CompareError,
    ) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
