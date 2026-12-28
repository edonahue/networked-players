"""Canonical, dependency-free validation for the challenge artifact.

`apps/web/public/data/challenge.v3.json` is the album-centered,
evidence-preserving static challenge: an album -> artist -> album documented
credit path over a bounded one-hop working set (ADR 0012). Generation-time
validation lives in
`packages/graph-core/.../challenge.py::validate_challenge`, which delegates
to `challenge_failures` here so the two can never drift -- same pattern as
`record_routes.py`'s `validate_record_routes_artifact` ->
`record_routes_failures` (ADR 0046). `CHALLENGE_SCHEMA_VERSION` here must
agree with graph-core's own constant of the same name (each layer keeps its
own copy, same convention as every other artifact pair in this package).

Reuses `.rounds`'s `_seed_key_paths`/`_privacy_failures` for the no-leaked-
`seed`-key and forbidden-substring/phrase scan, rather than a second copy --
the same protection every other real artifact in this package already gets.

`provenance.graph_policy_version` (ADR 0068, optional) records which
`graph.py.GRAPH_POLICY_VERSION` produced this artifact's paths.
`challenge.v3.json` sets it; the still-live `challenge.v1.json` demo
artifact predates the field entirely and correctly has no opinion on it
(the retired `challenge.v2.json` was in the same position). The field stays
OPTIONAL rather than required because `CHALLENGE_SCHEMA_VERSION` is 2 for
both the old and the new shape (the shape is genuinely unchanged), so this
field -- not the schema version -- is what a consumer checks to know
whether an artifact's paths were built under the performer gate.

Pure Python (no lxml/pyarrow/duckdb), safe for the Pi fleet and the web build.
"""

from __future__ import annotations

from typing import Any

from .canonical import content_hash
from .rounds import _privacy_failures, _seed_key_paths

CHALLENGE_SCHEMA_VERSION = 2

_TOP_LEVEL_KEYS = frozenset(
    {"schema_version", "provenance", "albums", "artists", "paths", "releases"}
)
# Per data/contracts/challenge-v2.md (RELEASE_SCHEMA minus `images`) plus the
# `credits` evidence array the builder adds. Must agree with graph-core's own
# `_RELEASE_KEYS` of the same name.
_RELEASE_KEYS = frozenset(
    {
        "snapshot_date",
        "release_id",
        "status",
        "title",
        "country",
        "released",
        "master_id",
        "master_is_main_release",
        "data_quality",
        "source_url",
        "credits",
    }
)
_PROVENANCE_REQUIRED = ("source", "license", "snapshot_date", "generated_by", "graph_core_version")


def challenge_content_version(artifact: dict[str, Any]) -> str:
    """Complete-content hash of everything the challenge publishes and a
    player sees: albums, artists, paths and the evidence releases, in
    published order -- the same "hash everything actually published" rule as
    `record_routes_artifact_version` (ADR 0046 slice-9 addendum). `provenance`
    is deliberately excluded: it holds `generated_by`, notes, the catalog
    version and build parameters, which are not content (a catalog change
    that leaves every path identical must not rename the challenge).

    Computed here so the generator and this dependency-free validator share
    one formula and cannot drift."""
    payload = {
        "albums": artifact.get("albums"),
        "artists": artifact.get("artists"),
        "paths": artifact.get("paths"),
        "releases": artifact.get("releases"),
    }
    snapshot_date = (artifact.get("provenance") or {}).get("snapshot_date")
    return (
        f"challenge-v{CHALLENGE_SCHEMA_VERSION}-{snapshot_date}-{content_hash(payload, length=12)}"
    )


def challenge_hops_missing_from_graph(artifact: Any, graph: Any) -> list[str]:
    """Opt-in cross-artifact check (campaign Atlas G1b): every hop of every
    published challenge path must be an edge of the supplied pathfinding graph
    (CSR `node_ids`/`offsets`/`neighbors`, schema v1-v4). Returns one failure
    string per offending hop (empty = every hop present).

    NOT part of `validate-public-artifacts` defaults yet: challenge.v3 as
    committed carries hops with no graph edge (both endpoints non-seed) until
    the Round 2 rebuild applies the shared seed-scope rule; it becomes
    mandatory with that rebuild (docs/CAMPAIGN.md, docs/EXPANSION_PIPELINE.md).
    Dependency-free so the fleet and web build can run it too."""
    if not isinstance(artifact, dict) or not isinstance(graph, dict):
        return ["challenge and graph must both be objects"]
    node_ids = graph.get("node_ids")
    offsets = graph.get("offsets")
    neighbors = graph.get("neighbors")
    if not (
        isinstance(node_ids, list) and isinstance(offsets, list) and isinstance(neighbors, list)
    ):
        return ["graph is missing node_ids/offsets/neighbors"]
    index_of = {int(a): i for i, a in enumerate(node_ids)}
    failures: list[str] = []
    for path in artifact.get("paths") or []:
        for position, hop in enumerate(path.get("hops") or [], start=1):
            a, b = hop.get("artist_a_id"), hop.get("artist_b_id")
            ia, ib = index_of.get(a), index_of.get(b)
            present = False
            if ia is not None and ib is not None and ia + 1 < len(offsets):
                present = ib in neighbors[offsets[ia] : offsets[ia + 1]]
            if not present:
                failures.append(
                    f"path {path.get('id')!r} hop {position}: artists {a}-{b} "
                    f"(release {hop.get('release_id')}) is not an edge of the pathfinding graph"
                )
    return failures


def challenge_failures(artifact: Any, catalog: Any | None = None) -> list[str]:
    """Return every contract failure in a challenge.v2 artifact.

    If `catalog` is given and the artifact's own `provenance.catalog_version`
    is not `None`, it must agree with `catalog["catalog_version"]`. A
    hand-written `{artist,title}` query list legitimately has no catalog to
    agree with (its own provenance note documents this) -- a `None`
    `catalog_version` is never itself a failure, with or without a `catalog`
    argument."""
    if not isinstance(artifact, dict):
        return ["challenge artifact must be an object"]

    failures: list[str] = []
    if set(artifact) != _TOP_LEVEL_KEYS:
        failures.append(f"unexpected top-level keys: {sorted(artifact)}")
    if artifact.get("schema_version") != CHALLENGE_SCHEMA_VERSION:
        failures.append(f"schema_version must be {CHALLENGE_SCHEMA_VERSION}")

    provenance = artifact.get("provenance")
    if not isinstance(provenance, dict):
        failures.append("provenance must be an object")
        provenance = {}
    else:
        for field_name in _PROVENANCE_REQUIRED:
            if not provenance.get(field_name):
                failures.append(f"provenance.{field_name} is required")
        # Optional, not required (ADR 0068): a pre-existing artifact built
        # before this field existed (challenge.v1.json, and the retired
        # challenge.v2.json) legitimately has no graph_policy_version --
        # CHALLENGE_SCHEMA_VERSION stays 2 for both, so schema_version alone
        # cannot distinguish "old" from "new" the way pathfinding_graph.py's
        # schema_version bump does. When present, it must be a real graph
        # policy generation, not merely truthy -- `bool` is an `int` subtype
        # in Python, so `True` must not silently pass as a valid version.
        if "graph_policy_version" in provenance:
            graph_policy_version = provenance.get("graph_policy_version")
            if (
                not isinstance(graph_policy_version, int)
                or isinstance(graph_policy_version, bool)
                or graph_policy_version < 1
            ):
                failures.append("provenance.graph_policy_version must be a positive integer")

        # Optional (ADR 0072 section 1): absent on a challenge built before it
        # existed. When present it must equal the recomputed content hash, so
        # a hand edit or a post-build mutation that skipped re-stamping fails.
        if "challenge_version" in provenance:
            expected_version = challenge_content_version(artifact)
            if provenance.get("challenge_version") != expected_version:
                failures.append(
                    f"provenance.challenge_version {provenance.get('challenge_version')!r} "
                    f"does not match the artifact's recomputed content ({expected_version!r})"
                )

        # Optional (graph-expansion plan Y3): the parameters this build
        # actually ran with. Never required -- an artifact built before this
        # landed has no such block and must stay valid.
        if "build_parameters" in provenance:
            build_parameters = provenance.get("build_parameters")
            if not isinstance(build_parameters, dict):
                failures.append("provenance.build_parameters must be an object")
            else:
                for int_field in ("max_paths", "max_hops"):
                    value = build_parameters.get(int_field)
                    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                        failures.append(
                            f"provenance.build_parameters.{int_field} must be a "
                            "non-negative integer"
                        )
                if "max_frontier_expansion" not in build_parameters:
                    # null means "no limit"; absent would mean "nobody knows".
                    failures.append("provenance.build_parameters.max_frontier_expansion is missing")
                else:
                    value = build_parameters["max_frontier_expansion"]
                    if value is not None and (
                        not isinstance(value, int) or isinstance(value, bool) or value < 0
                    ):
                        failures.append(
                            "provenance.build_parameters.max_frontier_expansion must be a "
                            "non-negative integer or null"
                        )
                if not isinstance(build_parameters.get("carried_forward_pairs_used"), bool):
                    failures.append(
                        "provenance.build_parameters.carried_forward_pairs_used must be a boolean"
                    )

    if isinstance(catalog, dict):
        catalog_version = provenance.get("catalog_version")
        if catalog_version is not None and catalog_version != catalog.get("catalog_version"):
            failures.append(
                f"provenance.catalog_version {catalog_version!r} does not match the canonical "
                f"catalog's own {catalog.get('catalog_version')!r}"
            )

    releases = artifact.get("releases", [])
    if not isinstance(releases, list):
        failures.append("releases must be an array")
        releases = []
    release_ids: set[Any] = set()
    for release in releases:
        if not isinstance(release, dict):
            failures.append("release entry must be an object")
            continue
        if set(release) != _RELEASE_KEYS:
            failures.append(
                f"release {release.get('release_id')} has unexpected keys: {sorted(release)}"
            )
            continue
        release_ids.add(release.get("release_id"))

    artists = artifact.get("artists", [])
    if not isinstance(artists, list):
        failures.append("artists must be an array")
        artists = []
    artist_ids = {a.get("artist_id") for a in artists if isinstance(a, dict)}

    albums = artifact.get("albums", [])
    if not isinstance(albums, list):
        failures.append("albums must be an array")
        albums = []
    for album in albums:
        if not isinstance(album, dict):
            failures.append("album entry must be an object")
            continue
        main_release_id = album.get("main_release_id")
        if not isinstance(main_release_id, int) or main_release_id <= 0:
            failures.append(f"album {album.get('id')} has an invalid main_release_id")

    paths = artifact.get("paths", [])
    if not isinstance(paths, list):
        failures.append("paths must be an array")
        paths = []
    for path in paths:
        if not isinstance(path, dict):
            failures.append("path entry must be an object")
            continue
        for hop in path.get("hops", []):
            if not isinstance(hop, dict):
                failures.append(f"path {path.get('id')} hop must be an object")
                continue
            if hop.get("release_id") not in release_ids:
                failures.append(f"path {path.get('id')} references an unpublished release")
            if hop.get("artist_a_id") not in artist_ids or hop.get("artist_b_id") not in artist_ids:
                failures.append(f"path {path.get('id')} references an unpublished artist")

    failures.extend(f"artifact must not have a 'seed' key ({p})" for p in _seed_key_paths(artifact))
    failures.extend(_privacy_failures(artifact, name="artifact"))

    return failures
