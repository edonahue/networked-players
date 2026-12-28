"""Graph-library benchmark (Phase 3 Slice C): compares the existing
DuckDB-backed `CreditGraph`/CSR representations against three general-
purpose graph libraries (NetworkX, python-igraph, rustworkx) at
topic-corpus scale -- closing `docs/ROADMAP.md` section 7's open item
("compare compact arrays with at least one optimized graph library").

Real edges are loaded via `graph.py`'s own public `credit_edges_sql` --
the exact same co-credit semantics the production game traversal uses
(same_recording/co_performers/release_scope, placeholder/compilation
guards), never a simplified re-derivation. This module answers "what
structure exists in this network" (components, communities, degree) --
DuckDB/CSR already answer "how does A connect to B" well; nothing here
replaces `graph.py`'s production path.

Method is public; real numbers on real hardware never get committed here
or transcribed into a doc (ADR 0018) -- results belong in
`local/benchmarks/` only. `docs/RESEARCH_GRAPH_BENCHMARK_METHOD.md` is the
public methodology this module implements.
"""

from __future__ import annotations

import json
import multiprocessing
import os
import platform
import time
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass
from importlib.metadata import version
from pathlib import Path

import duckdb

from networked_players_graph_core.graph import credit_edges_sql

Edge = tuple[int, int, int]


def load_edges(corpus_snapshot_root: Path, *, max_artists_per_release: int = 50) -> list[Edge]:
    """Real `(artist_a_id, artist_b_id, release_id)` co-credit edges for a
    topic corpus, via `graph.py`'s own `credit_edges_sql` -- which reads
    both `credits` and `releases` (the latter for its non-studio-release
    title guard), mirroring `CreditGraph.open()`'s own view setup."""
    credits_glob = str(corpus_snapshot_root / "table=credits" / "*.parquet")
    releases_glob = str(corpus_snapshot_root / "table=releases" / "*.parquet")
    connection = duckdb.connect(database=":memory:")
    try:
        connection.execute(
            "CREATE VIEW credits AS SELECT * FROM "
            f"read_parquet('{credits_glob}', hive_partitioning=false)"
        )
        connection.execute(
            "CREATE VIEW releases AS SELECT * FROM "
            f"read_parquet('{releases_glob}', hive_partitioning=false)"
        )
        sql = credit_edges_sql(max_artists_per_release=max_artists_per_release)
        rows = connection.execute(
            f"SELECT artist_a_id, artist_b_id, release_id FROM ({sql})"
        ).fetchall()
    finally:
        connection.close()
    return [(int(a), int(b), int(r)) for a, b, r in rows]


def _undirected_dedup(edges: list[Edge]) -> set[tuple[int, int]]:
    """`credit_edges_sql` returns a directed relation (both `(a,b)` and
    `(b,a)` rows); every downstream library here wants a plain undirected
    edge set."""
    return {(min(a, b), max(a, b)) for a, b, _release_id in edges}


@dataclass(frozen=True)
class LibraryBenchmark:
    library: str
    node_count: int
    edge_count: int
    construction_time_s: float
    peak_memory_bytes: int
    component_count: int
    largest_component_size: int
    community_count: int | None
    community_time_s: float | None

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def _process_memory_bytes(field: str) -> int:
    """`VmRSS` (now) or `VmHWM` (highest so far) of this process, from Linux."""
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith(f"{field}:"):
            return int(line.split()[1]) * 1024
    raise RuntimeError(f"no {field} in /proc/self/status")


def _timed_peak_memory[T](fn: Callable[[], T]) -> tuple[T, float, int]:
    """Peak growth of the whole process while `fn` runs. `tracemalloc` would
    only see Python's own objects, and igraph and rustworkx keep their graph
    outside of those, so the three weren't comparable."""
    Path("/proc/self/clear_refs").write_text("5")  # restart the high-water mark
    before = _process_memory_bytes("VmRSS")
    start = time.perf_counter()
    result = fn()
    elapsed = time.perf_counter() - start
    return result, elapsed, max(0, _process_memory_bytes("VmHWM") - before)


def benchmark_networkx(pairs: set[tuple[int, int]]) -> LibraryBenchmark:
    import networkx as nx
    from networkx.algorithms.community import greedy_modularity_communities

    def build() -> nx.Graph:
        g = nx.Graph()
        g.add_edges_from(pairs)
        return g

    graph, construction_s, peak = _timed_peak_memory(build)
    components = list(nx.connected_components(graph))
    community_start = time.perf_counter()
    communities = list(greedy_modularity_communities(graph)) if graph.number_of_edges() else []
    community_s = time.perf_counter() - community_start

    return LibraryBenchmark(
        library="networkx",
        node_count=graph.number_of_nodes(),
        edge_count=graph.number_of_edges(),
        construction_time_s=construction_s,
        peak_memory_bytes=peak,
        component_count=len(components),
        largest_component_size=max((len(c) for c in components), default=0),
        community_count=len(communities),
        community_time_s=community_s,
    )


def benchmark_igraph(pairs: set[tuple[int, int]]) -> LibraryBenchmark:
    import igraph as ig

    def build() -> ig.Graph:
        # NetworkX takes the ids as they are; numbering them is part of what
        # this library needs, so it is measured too.
        node_ids = sorted({n for edge in pairs for n in edge})
        index_of = {node_id: i for i, node_id in enumerate(node_ids)}
        g = ig.Graph()
        g.add_vertices(len(node_ids))
        g.add_edges([(index_of[a], index_of[b]) for a, b in pairs])
        return g

    graph, construction_s, peak = _timed_peak_memory(build)
    components = graph.connected_components()
    community_start = time.perf_counter()
    communities = graph.community_leiden(objective_function="modularity") if graph.ecount() else []
    community_s = time.perf_counter() - community_start

    return LibraryBenchmark(
        library="igraph",
        node_count=graph.vcount(),
        edge_count=graph.ecount(),
        construction_time_s=construction_s,
        peak_memory_bytes=peak,
        component_count=len(components),
        largest_component_size=max((len(c) for c in components), default=0),
        community_count=len(communities),
        community_time_s=community_s,
    )


def benchmark_rustworkx(pairs: set[tuple[int, int]]) -> LibraryBenchmark:
    import rustworkx as rx

    def build() -> rx.PyGraph:
        # NetworkX takes the ids as they are; numbering them is part of what
        # this library needs, so it is measured too.
        node_ids = sorted({n for edge in pairs for n in edge})
        index_of = {node_id: i for i, node_id in enumerate(node_ids)}
        g = rx.PyGraph()
        g.add_nodes_from(node_ids)
        g.add_edges_from_no_data([(index_of[a], index_of[b]) for a, b in pairs])
        return g

    graph, construction_s, peak = _timed_peak_memory(build)
    components = rx.connected_components(graph)
    # rustworkx has no built-in Leiden/Louvain as of this pass -- community
    # detection is reported as unavailable for this library rather than
    # substituting a different algorithm quietly.
    return LibraryBenchmark(
        library="rustworkx",
        node_count=graph.num_nodes(),
        edge_count=graph.num_edges(),
        construction_time_s=construction_s,
        peak_memory_bytes=peak,
        component_count=len(components),
        largest_component_size=max((len(c) for c in components), default=0),
        community_count=None,
        community_time_s=None,
    )


def _in_own_process(
    benchmark: Callable[[set[tuple[int, int]]], LibraryBenchmark], pairs: set[tuple[int, int]]
) -> dict[str, object]:
    """A fresh process per library, so memory that one of them freed can't
    be handed to the next and hide what it needs."""
    context = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(max_workers=1, mp_context=context) as pool:
        return pool.submit(benchmark, pairs).result().to_dict()


def _provenance(corpus_snapshot_root: Path, max_artists_per_release: int) -> dict[str, object]:
    """What it takes to repeat the measurement. Never the machine's name."""
    manifest_path = corpus_snapshot_root / "manifest.json"
    manifest = json.loads(manifest_path.read_text()) if manifest_path.is_file() else {}
    return {
        "hardware": {
            "machine": platform.machine(),
            "cpu_count": os.cpu_count(),
            "memory_bytes": os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES"),
        },
        "python_version": platform.python_version(),
        "corpus": {
            "snapshot_date": manifest.get("snapshot_date"),
            "corpus_version": manifest.get("topic", {}).get("corpus_version"),
        },
        "method": {
            "max_artists_per_release": max_artists_per_release,
            "memory": "growth of process peak resident memory, one process per library",
            "library_versions": {
                name: version(name) for name in ("networkx", "igraph", "rustworkx")
            },
        },
        "input_bytes": sum(
            path.stat().st_size
            for table in ("credits", "releases")
            for path in (corpus_snapshot_root / f"table={table}").glob("*.parquet")
        ),
    }


def run_benchmark(
    corpus_snapshot_root: Path, *, max_artists_per_release: int = 50
) -> dict[str, object]:
    edges = load_edges(corpus_snapshot_root, max_artists_per_release=max_artists_per_release)
    pairs = _undirected_dedup(edges)
    results = [
        _in_own_process(benchmark, pairs)
        for benchmark in (benchmark_networkx, benchmark_igraph, benchmark_rustworkx)
    ]
    return {
        "schema_version": 2,
        **_provenance(corpus_snapshot_root, max_artists_per_release),
        "output_bytes": len(json.dumps(results)),
        "raw_edge_count": len(edges),
        "undirected_edge_count": len(pairs),
        "libraries": results,
    }
