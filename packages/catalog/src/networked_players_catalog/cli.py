"""Command-line entry point for the initial catalog vertical slice."""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from networked_players_platform.sharding import write_atomic

from . import __version__
from .build_parameters import (
    CHALLENGE_DEFAULT_BUILD_PARAMETERS,
    CONNECTION_ROUNDS_DEFAULT_BUILD_PARAMETERS,
    RECORD_ROUTES_DEFAULT_BUILD_PARAMETERS,
    format_build_parameters_report,
    read_previous_build_parameters,
    resolve_build_parameters,
)
from .build_parameters import (
    summary as build_parameters_summary,
)
from .build_parameters import (
    values as build_parameter_values,
)
from .discogs.download import download_file
from .discogs.manifest import DumpKind, SnapshotManifest, build_manifest


def _require_local_only_output(output: Path, *, command: str, why: str) -> None:
    """Refuse an `--output` that does not land inside a real `local/` directory.

    Resolves before deciding. A textual `startswith("local/")` test accepts
    `local/../apps/web/public/data/whatever.json`, which `write_text` then
    happily follows straight into the public tree -- the exact opposite of what
    this guard exists to do. `resolve()` also collapses symlinks, so a symlinked
    `local/` pointing somewhere else cannot smuggle a private report out either.
    (`apps/review/review_server.py`'s `/art/*` handler already takes this
    approach for the same reason.)

    `local/` is matched as a real path component, never as a substring: a
    sibling directory named `locally/` or a file called `local-notes.json` must
    not satisfy a rule about the `local/` tree.

    Known and accepted limit: this asks "is any ancestor literally named
    `local`", not "is this under THIS repository's local/". Anchoring to
    `Path.cwd()` instead would reject legitimate absolute paths (the real
    `local/` here is a bind mount, and operators do pass absolute paths), and
    the case it would additionally catch -- a checkout whose own ancestors are
    named `local` -- is not an exfiltration vector, because the public tree
    would then sit under that same ancestor and no path rule could separate
    them.
    """
    resolved = output.resolve()
    if "local" not in resolved.parts:
        raise ValueError(f"{command} refuses to write outside local/: {str(output)!r} -- {why}")


def _require_private_only_output(output: Path, *, command: str, why: str) -> None:
    """Refuse an `--output` that does not land inside a real `data/private/`
    directory -- the same resolved-path discipline
    `_require_local_only_output` already applies to `local/`, applied here
    to the OTHER private location this repo recognizes
    (`docs/PUBLIC_PRIVATE_BOUNDARY.md`). Resolves before deciding, so
    `data/private/../../apps/web/public/data/x.json` cannot satisfy a
    textual prefix check and then escape via `..`.
    """
    resolved = output.resolve()
    parts = resolved.parts
    is_under_private = any(
        parts[i] == "data" and i + 1 < len(parts) and parts[i + 1] == "private"
        for i in range(len(parts))
    )
    if not is_under_private:
        raise ValueError(
            f"{command} refuses to write outside data/private/: {str(output)!r} -- {why}"
        )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="networked-players-catalog")
    subparsers = parser.add_subparsers(dest="command", required=True)

    manifest = subparsers.add_parser("manifest", help="create an offline monthly dump manifest")
    manifest.add_argument("--snapshot", required=True, help="monthly date as YYYYMM01")
    manifest.add_argument("--output", type=Path, required=True)
    manifest.add_argument("--base-url", default=None)
    manifest.add_argument("--terms-reviewed-at", default=date.today().isoformat())

    download = subparsers.add_parser("download", help="download one object from a manifest")
    download.add_argument("--manifest", type=Path, required=True)
    download.add_argument("--kind", choices=[kind.value for kind in DumpKind], required=True)
    download.add_argument("--raw-dir", type=Path, required=True)

    parse = subparsers.add_parser("parse-releases", help="stream a release dump into Parquet")
    parse.add_argument("--input", type=Path, required=True)
    parse.add_argument("--snapshot", required=True)
    parse.add_argument("--source-url", required=True)
    parse.add_argument("--output-root", type=Path, required=True)
    parse.add_argument("--max-releases", type=int)
    parse.add_argument("--chunk-releases", type=int, default=5_000)
    parse.add_argument("--overwrite", action="store_true")
    parse.add_argument(
        "--resume",
        action="store_true",
        help="continue an interrupted parse from its staging directory (re-read and skip)",
    )
    parse.add_argument(
        "--input-manifest",
        type=Path,
        help="download manifest whose recorded sha256/size identify --input (never re-hashed)",
    )

    parse_masters = subparsers.add_parser(
        "parse-masters", help="stream a masters dump into Parquet"
    )
    parse_masters.add_argument("--input", type=Path, required=True)
    parse_masters.add_argument("--snapshot", required=True)
    parse_masters.add_argument("--source-url", required=True)
    parse_masters.add_argument("--output-root", type=Path, required=True)
    parse_masters.add_argument("--max-masters", type=int)
    parse_masters.add_argument("--chunk-masters", type=int, default=10_000)
    parse_masters.add_argument("--overwrite", action="store_true")

    parse_artist_relations = subparsers.add_parser(
        "parse-artist-relations",
        help="stream an artists dump's <groups>/<members> tags into Parquet",
    )
    parse_artist_relations.add_argument("--input", type=Path, required=True)
    parse_artist_relations.add_argument("--snapshot", required=True)
    parse_artist_relations.add_argument("--source-url", required=True)
    parse_artist_relations.add_argument("--output-root", type=Path, required=True)
    parse_artist_relations.add_argument("--max-artists", type=int)
    parse_artist_relations.add_argument("--chunk-artists", type=int, default=50_000)
    parse_artist_relations.add_argument("--overwrite", action="store_true")

    artist_family = subparsers.add_parser(
        "build-artist-family-exclusions",
        help="build a scoped person->group_act_ids exclusion artifact from parsed artist relations",
    )
    artist_family.add_argument("--dataset", type=Path, required=True)
    artist_family.add_argument(
        "--artist-ids-file",
        type=Path,
        required=True,
        help="JSON file containing a flat array of artist IDs to scope the artifact to",
    )
    artist_family.add_argument("--snapshot", required=True)
    artist_family.add_argument("--output", type=Path, required=True)

    validate = subparsers.add_parser("validate", help="validate a normalized snapshot with DuckDB")
    validate.add_argument("--dataset", type=Path, required=True)

    validate_masters = subparsers.add_parser(
        "validate-masters", help="validate a parsed masters dataset with DuckDB"
    )
    validate_masters.add_argument("--dataset", type=Path, required=True)

    format_policy = subparsers.add_parser(
        "classify-release-formats",
        help="classify normalized release formats with a named local policy",
    )
    format_policy.add_argument("--dataset", type=Path, required=True)
    format_policy.add_argument("--output", type=Path, required=True)
    format_policy.add_argument("--policy", default="studio-album-v1")
    format_policy.add_argument(
        "--master-ids",
        type=Path,
        default=None,
        help=(
            "bounded mode: JSON list of master ids; classify only the releases under them "
            "(same rules as the full run). Combine with --release-ids for a union"
        ),
    )
    format_policy.add_argument(
        "--release-ids",
        type=Path,
        default=None,
        help="bounded mode: JSON list of release ids; classify only those releases",
    )
    format_policy.add_argument("--memory-limit", default=None)
    format_policy.add_argument("--threads", type=int, default=None)

    format_shadow = subparsers.add_parser(
        "compare-release-format-policy",
        help="compare the title safeguard with a generated release-format policy",
    )
    format_shadow.add_argument("--dataset", type=Path, required=True)
    format_shadow.add_argument("--policy", type=Path, required=True)
    format_shadow.add_argument("--output", type=Path, required=True)

    classify_roles = subparsers.add_parser(
        "classify-roles",
        help=(
            "corpus coverage diagnostic for the role taxonomy: share of role_text "
            "classified and the unknown-role frequency distribution -- never "
            "a filter or a build step, and never published"
        ),
    )
    classify_roles.add_argument("--dataset", type=Path, required=True)
    classify_roles.add_argument(
        "--output",
        type=Path,
        default=None,
        help="optional JSON report path (local-only, e.g. local/analysis/role-taxonomy/)",
    )
    classify_roles.add_argument("--top-unknown", type=int, default=50)

    format_index = subparsers.add_parser(
        "build-release-format-scoring-index",
        help="write a compact allowed-release index from a review policy",
    )
    format_index.add_argument("--policy", type=Path, required=True)
    format_index.add_argument("--output", type=Path, required=True)

    import_seed = subparsers.add_parser(
        "import-seed", help="reduce a local Discogs collection export to a release-ID seed"
    )
    import_seed.add_argument("--input", type=Path, required=True)
    import_seed.add_argument("--output", type=Path, required=True)
    import_seed.add_argument("--source", default="discogs-collection-export-csv")

    expand = subparsers.add_parser(
        "expand-one-hop",
        help="expand the private seed one hop over a parsed snapshot (Milestone 5)",
    )
    expand.add_argument("--seed", type=Path, default=Path("data/private/discogs-seed.json"))
    expand.add_argument("--dataset", type=Path, required=True, help="parsed snapshot root")
    expand.add_argument("--output-root", type=Path, required=True)
    expand.add_argument("--memory-limit", default="3GB", help="DuckDB memory ceiling")
    expand.add_argument("--threads", type=int, default=2)
    expand.add_argument("--temp-dir", type=Path, default=None, help="DuckDB spill directory")
    expand.add_argument(
        "--max-retained-releases",
        type=int,
        default=None,
        help="abort (writing nothing) if the retained release count exceeds this bound",
    )
    expand.add_argument("--overwrite", action="store_true")
    expand.add_argument(
        "--additional-seed",
        type=Path,
        default=None,
        help=(
            "a committed, PUBLIC editorial seed (data/albums/editorial-seed-v1.json, "
            "kind='public-editorial-seed') whose release IDs are unioned into the "
            "frontier alongside the private seed's -- see data/contracts/editorial-seed-v1.md"
        ),
    )
    expand.add_argument(
        "--quiet",
        action="store_true",
        help="suppress the coarse per-pass progress lines this otherwise prints to stderr",
    )

    scoring_corpus = subparsers.add_parser(
        "build-scoring-corpus",
        help=(
            "write a bounded scoring corpus: the one-hop corpus plus every row of the "
            "candidate masters' releases, extracted from the FULL corpus (Round 2, R2-2)"
        ),
    )
    scoring_corpus.add_argument("--onehop-root", type=Path, required=True)
    scoring_corpus.add_argument(
        "--full-root", type=Path, required=True, help="FULL parsed snapshot root"
    )
    scoring_corpus.add_argument("--masters-root", type=Path, required=True)
    scoring_corpus.add_argument(
        "--candidates", type=Path, required=True, help="theme-candidates.json (rows with master_id)"
    )
    scoring_corpus.add_argument(
        "--output-root", type=Path, required=True, help="must be under local/ (git-ignored)"
    )
    scoring_corpus.add_argument("--memory-limit", default="2GB")
    scoring_corpus.add_argument("--threads", type=int, default=2)
    scoring_corpus.add_argument("--overwrite", action="store_true")
    scoring_corpus.add_argument("--quiet", action="store_true")

    resolve_editorial = subparsers.add_parser(
        "resolve-editorial-albums",
        help=(
            "resolve a human-curated {artist, title} (or master_id-pinned) query list "
            "against the FULL parsed snapshot into a committed, public editorial-seed file"
        ),
    )
    resolve_editorial.add_argument(
        "--dataset", type=Path, required=True, help="FULL parsed snapshot root (not one-hop)"
    )
    resolve_editorial.add_argument(
        "--queries", type=Path, required=True, help='JSON {"queries": [{"artist","title"}, ...]}'
    )
    resolve_editorial.add_argument(
        "--masters-root",
        type=Path,
        default=None,
        help="parsed masters snapshot -- without it, the genre/style gate is reported unchecked",
    )
    resolve_editorial.add_argument(
        "--studio-album-exclusions",
        type=Path,
        default=None,
        help="data/albums/studio-album-master-exclusions-v1.json",
    )
    resolve_editorial.add_argument("--memory-limit", default="2GB")
    resolve_editorial.add_argument("--threads", type=int, default=2)
    resolve_editorial.add_argument(
        "--output", type=Path, required=True, help="data/albums/editorial-seed-v1.json"
    )
    resolve_editorial.add_argument(
        "--unresolved-output",
        type=Path,
        default=None,
        help="optional: also write the unresolved/excluded queries with reasons",
    )
    resolve_editorial.add_argument("--note", default="")

    build_demo = subparsers.add_parser(
        "build-demo-challenge",
        help="fetch curated Discogs API releases and emit a real challenge.v1-shaped artifact",
    )
    build_demo.add_argument("--seed", type=Path, default=Path("data/private/discogs-seed.json"))
    build_demo.add_argument(
        "--cache-dir", type=Path, default=Path("data/private/discogs-api-cache")
    )
    build_demo.add_argument("--output", type=Path, required=True)
    build_demo.add_argument("--snapshot", default=date.today().strftime("%Y%m%d"))
    build_demo.add_argument("--max-paths", type=int, default=8)
    build_demo.add_argument("--seed-artists", type=int, default=10)
    build_demo.add_argument("--request-delay", type=float, default=1.1)

    build_challenge = subparsers.add_parser(
        "build-challenge-from-dump",
        help="build the real, album-centered challenge artifact (schema v2, published as "
        "challenge.v3.json) from a one-hop dataset",
    )
    build_challenge.add_argument(
        "--onehop-root", type=Path, required=True, help="one-hop snapshot root"
    )
    build_challenge.add_argument(
        "--albums", type=Path, default=Path("data/albums/top-albums-v1.json")
    )
    build_challenge.add_argument(
        "--masters-root", type=Path, default=None, help="optional parsed masters snapshot root"
    )
    build_challenge.add_argument("--output", type=Path, required=True)
    build_challenge.add_argument(
        "--carry-forward-challenge",
        type=Path,
        default=None,
        help=(
            "a PREVIOUSLY published challenge.v3.json -- its artist pairs are kept "
            "at the front of the candidate order (after every album's own first "
            "pair) so paths documented in an earlier round stay documented, and "
            "their contributors keep their /contributors/ pages. Without it, adding "
            "albums reshuffles the pair walk and previously documented pairs fall "
            "past --max-paths: measured on the real Round 1 rebuild, 112 of 530 "
            "contributor pages would have 404'd. Also raises the default "
            "--max-paths so the carried pairs actually fit"
        ),
    )
    build_challenge.add_argument(
        "--verify-hops-against-graph",
        type=Path,
        default=None,
        help=(
            "opt-in build-time check (campaign Atlas G1b): after building, fail loudly if any "
            "published hop is not an edge of this pathfinding graph (graph.v4.json). Not a "
            "validate-public-artifacts default yet -- the committed challenge.v3 would fail "
            "until the Round 2 rebuild; mandatory from that rebuild on "
            "(docs/EXPANSION_PIPELINE.md). The round runner passes it for every new round"
        ),
    )
    build_challenge.add_argument(
        "--max-paths",
        type=int,
        default=None,
        help="stop after this many paths; default is 2 x the album count, so every album "
        "gets a documented path before any album gets a third (see "
        "networked_players_graph_core.challenge._candidate_album_pairs)",
    )
    # default=None so --carry-forward-challenge's own build_parameters block
    # can supply these; the real fallbacks live in build_parameters.py.
    build_challenge.add_argument(
        "--max-hops",
        type=int,
        default=None,
        help=f"default {CHALLENGE_DEFAULT_BUILD_PARAMETERS['max_hops']} when neither this flag "
        "nor --carry-forward-challenge's recorded build parameters supply a value",
    )
    build_challenge.add_argument(
        "--max-frontier-expansion",
        type=int,
        default=None,
        help="bound each find_path search's per-hop degree (same default as the cohort scorer); "
        "0 or negative disables the bound. Default "
        f"{CHALLENGE_DEFAULT_BUILD_PARAMETERS['max_frontier_expansion']} when neither this flag "
        "nor --carry-forward-challenge's recorded build parameters supply a value. Note a "
        "recorded null means the bound was deliberately disabled and is inherited as such",
    )
    build_challenge.add_argument("--max-artists-per-release", type=int, default=50)
    build_challenge.add_argument(
        "--in-memory-search",
        action="store_true",
        help=(
            "run path search over an in-memory copy of credit_edges instead of "
            "issuing per-hop DuckDB queries (identical results, asserted by "
            "test_in_memory_find_path_matches_the_duckdb_implementation). On the "
            "real catalog this is the difference between a build that finishes "
            "and one that does not: measured 2026-09-01, all 14,878 candidate "
            "pairs in 636s with no frontier cap, versus not completing in 2h+ "
            "via DuckDB. Pair with --max-frontier-expansion 0 to disable the cap "
            "entirely, which is what makes full album coverage achievable"
        ),
    )
    build_challenge.add_argument("--memory-limit", default="1GB")
    build_challenge.add_argument("--threads", type=int, default=2)
    build_challenge.add_argument(
        "--max-workers",
        type=int,
        default=1,
        help="find_path() candidate pairs concurrently across this many DuckDB cursors; "
        "default 1 preserves the original sequential, early-stopping behavior",
    )
    build_challenge.add_argument(
        "--artist-family-exclusions",
        type=Path,
        default=None,
        help="optional artist-family-exclusions-v1.json; drops trivial group/frontperson pairs",
    )
    build_challenge.add_argument(
        "--release-format-policy",
        type=Path,
        default=None,
        help=(
            "optional release-format-scoring-index.json; fail-closed gates every matched "
            "album (editorial or hybrid-catalog) by the studio-album-v1 policy"
        ),
    )
    build_challenge.add_argument(
        "--studio-album-exclusions",
        type=Path,
        default=None,
        help="optional studio-album-master-exclusions-v1.json; curated non-studio master deny-list",
    )
    build_challenge.add_argument(
        "--quiet",
        action="store_true",
        help="suppress the periodic progress lines this otherwise prints to stderr",
    )
    build_challenge.add_argument("--enrich-images", action="store_true")
    build_challenge.add_argument(
        "--cache-dir", type=Path, default=Path("data/private/discogs-api-cache")
    )
    build_challenge.add_argument("--request-delay", type=float, default=1.1)

    validate_challenge = subparsers.add_parser(
        "validate-challenge", help="validate a challenge.v2 artifact against its contract"
    )
    validate_challenge.add_argument("--input", type=Path, required=True)

    check_hops = subparsers.add_parser(
        "check-challenge-hops-in-graph",
        help=(
            "opt-in check: every challenge hop must be an edge of the pathfinding graph "
            "(campaign Atlas G1b); exits 1 listing offending hops"
        ),
    )
    check_hops.add_argument("--challenge", type=Path, required=True)
    check_hops.add_argument("--pathfinding-graph", type=Path, required=True)

    build_rounds = subparsers.add_parser(
        "build-rounds-from-dump",
        help=(
            "LEGACY/exploratory -- ordinal round ids, no mode field, embedded cover art. "
            "Use build-record-routes for the production Record Routes artifact pair "
            "(content-derived ids, mode='record_routes', art-free, ADR 0046). Builds a real "
            "performer-only universe.v1/rounds.v1 artifact pair from a one-hop dataset"
        ),
    )
    build_rounds.add_argument("--onehop-root", type=Path, required=True)
    build_rounds.add_argument(
        "--albums",
        type=Path,
        required=True,
        help='an {"albums": [...]} file, e.g. build-album-catalog\'s output',
    )
    build_rounds.add_argument(
        "--masters-root", type=Path, default=None, help="optional parsed masters snapshot root"
    )
    build_rounds.add_argument(
        "--artist-family-exclusions",
        type=Path,
        default=None,
        help="optional artist-family-exclusions-v1.json; drops trivial group/frontperson pairs",
    )
    build_rounds.add_argument(
        "--release-format-policy",
        type=Path,
        default=None,
        help=(
            "optional release-format-scoring-index.json; gates matched albums and every "
            "two-hop round's bridge evidence by the studio-album-v1 policy"
        ),
    )
    build_rounds.add_argument(
        "--studio-album-exclusions",
        type=Path,
        default=None,
        help="optional studio-album-master-exclusions-v1.json; curated non-studio master deny-list",
    )
    build_rounds.add_argument("--one-hop-target", type=int, default=400)
    build_rounds.add_argument("--two-hop-target", type=int, default=100)
    build_rounds.add_argument("--max-endpoint-share", type=float, default=0.15)
    build_rounds.add_argument("--max-bridge-share", type=float, default=0.2)
    build_rounds.add_argument("--pool-version", required=True)
    build_rounds.add_argument("--max-artists-per-release", type=int, default=50)
    build_rounds.add_argument("--memory-limit", default="1GB")
    build_rounds.add_argument("--threads", type=int, default=2)
    build_rounds.add_argument("--output-universe", type=Path, required=True)
    build_rounds.add_argument("--output-rounds", type=Path, required=True)

    validate_rounds = subparsers.add_parser(
        "validate-rounds",
        help="validate a universe.v1/rounds.v1 artifact pair against its contract",
    )
    validate_rounds.add_argument("--universe", type=Path, required=True)
    validate_rounds.add_argument("--rounds", type=Path, required=True)

    build_connection_rounds = subparsers.add_parser(
        "build-connection-rounds",
        help=(
            "build the real Connection Guesser universe.v1/rounds.v1 pair (apps/web's "
            "GameUniverse/GameRounds contract) -- a performer credited on BOTH displayed "
            "albums directly, distinct from build-rounds-from-dump's path semantic"
        ),
    )
    build_connection_rounds.add_argument("--onehop-root", type=Path, required=True)
    build_connection_rounds.add_argument(
        "--albums",
        type=Path,
        required=True,
        help=(
            "the canonical catalog artifact (apps/web/public/data/catalog/albums.v1.json, "
            "build-album-catalog's output) -- the same --albums input build-challenge-from-dump "
            "consumes, so both real public surfaces derive their album set from one source"
        ),
    )
    build_connection_rounds.add_argument(
        "--artist-family-exclusions",
        type=Path,
        default=None,
        help="optional artist-family-exclusions-v1.json; drops trivial group/frontperson pairs",
    )
    build_connection_rounds.add_argument(
        "--previous-connection-universe",
        type=Path,
        default=None,
        help="a PREVIOUSLY published game/universe.v1.json. Its own "
        "provenance.build_parameters supply the defaults for the four targets below, so a "
        "rebuild reproduces the published pool instead of silently inheriting a changed CLI "
        "default (the same failure class as --previous-routes-universe). Pass it every round.",
    )
    # default=None means "not supplied" so the previous artifact can win; the
    # real fallbacks live in build_parameters.py.
    build_connection_rounds.add_argument(
        "--one-hop-target",
        type=int,
        default=None,
        help=f"default {CONNECTION_ROUNDS_DEFAULT_BUILD_PARAMETERS['one_hop_target']} when "
        "neither this flag nor --previous-connection-universe supplies a value",
    )
    build_connection_rounds.add_argument(
        "--two-hop-target",
        type=int,
        default=None,
        help=f"default {CONNECTION_ROUNDS_DEFAULT_BUILD_PARAMETERS['two_hop_target']} when "
        "neither this flag nor --previous-connection-universe supplies a value",
    )
    build_connection_rounds.add_argument(
        "--max-endpoint-share",
        type=float,
        default=None,
        help=f"default {CONNECTION_ROUNDS_DEFAULT_BUILD_PARAMETERS['max_endpoint_share']} when "
        "neither this flag nor --previous-connection-universe supplies a value",
    )
    build_connection_rounds.add_argument(
        "--max-bridge-share",
        type=float,
        default=None,
        help=f"default {CONNECTION_ROUNDS_DEFAULT_BUILD_PARAMETERS['max_bridge_share']} when "
        "neither this flag nor --previous-connection-universe supplies a value",
    )
    build_connection_rounds.add_argument("--memory-limit", default="1GB")
    build_connection_rounds.add_argument("--threads", type=int, default=2)
    build_connection_rounds.add_argument("--output-universe", type=Path, required=True)
    build_connection_rounds.add_argument("--output-rounds", type=Path, required=True)

    validate_connection_rounds = subparsers.add_parser(
        "validate-connection-rounds",
        help="validate a real Connection Guesser universe.v1/rounds.v1 pair against its contract",
    )
    validate_connection_rounds.add_argument("--universe", type=Path, required=True)
    validate_connection_rounds.add_argument("--rounds", type=Path, required=True)

    build_record_routes = subparsers.add_parser(
        "build-record-routes",
        help=(
            "build the real Record Routes universe/rounds pair "
            "(apps/web/public/data/routes/*, the path-guessing mode) -- album->artist->album "
            "documented credit paths, mode='record_routes', content-derived route ids, "
            "art-free; NOT the Connection Guesser's game/rounds.v1.json (ADR 0046)"
        ),
    )
    build_record_routes.add_argument("--onehop-root", type=Path, required=True)
    build_record_routes.add_argument(
        "--albums",
        type=Path,
        required=True,
        help="the canonical catalog artifact (apps/web/public/data/catalog/albums.v1.json)",
    )
    build_record_routes.add_argument("--artist-family-exclusions", type=Path, default=None)
    build_record_routes.add_argument("--release-format-policy", type=Path, default=None)
    build_record_routes.add_argument("--studio-album-exclusions", type=Path, default=None)
    build_record_routes.add_argument("--masters-root", type=Path, default=None)
    build_record_routes.add_argument(
        "--previous-routes-universe",
        type=Path,
        default=None,
        help="a PREVIOUSLY published routes/universe.v1.json. Its own "
        "provenance.build_parameters supply the defaults for the four targets below, so a "
        "rebuild reproduces the published pool instead of silently inheriting a changed CLI "
        "default. Round 1 rebuilt with --two-hop-target's default of 100 against a published "
        "200, halving the two-hop pool and dropping 94 routes-only contributor pages -- "
        "diagnosed a round later. Pass it every round.",
    )
    # default=None means "not supplied" so the previous artifact can win; the
    # real fallbacks live in build_parameters.py, interpolated into the help
    # text below so the constant stays the single source of truth.
    build_record_routes.add_argument(
        "--one-hop-target",
        type=int,
        default=None,
        help=f"default {RECORD_ROUTES_DEFAULT_BUILD_PARAMETERS['one_hop_target']} when neither "
        "this flag nor --previous-routes-universe supplies a value",
    )
    build_record_routes.add_argument(
        "--two-hop-target",
        type=int,
        default=None,
        help=f"default {RECORD_ROUTES_DEFAULT_BUILD_PARAMETERS['two_hop_target']} when neither "
        "this flag nor --previous-routes-universe supplies a value",
    )
    build_record_routes.add_argument(
        "--max-endpoint-share",
        type=float,
        default=None,
        help=f"default {RECORD_ROUTES_DEFAULT_BUILD_PARAMETERS['max_endpoint_share']} when "
        "neither this flag nor --previous-routes-universe supplies a value",
    )
    build_record_routes.add_argument(
        "--max-bridge-share",
        type=float,
        default=None,
        help=f"default {RECORD_ROUTES_DEFAULT_BUILD_PARAMETERS['max_bridge_share']} when "
        "neither this flag nor --previous-routes-universe supplies a value",
    )
    build_record_routes.add_argument("--max-artists-per-release", type=int, default=50)
    build_record_routes.add_argument("--memory-limit", default="1GB")
    build_record_routes.add_argument("--threads", type=int, default=2)
    build_record_routes.add_argument("--output-universe", type=Path, required=True)
    build_record_routes.add_argument("--output-rounds", type=Path, required=True)

    validate_record_routes = subparsers.add_parser(
        "validate-record-routes",
        help="validate a Record Routes universe/rounds pair against its contract (ADR 0046)",
    )
    validate_record_routes.add_argument("--universe", type=Path, required=True)
    validate_record_routes.add_argument("--rounds", type=Path, required=True)

    build_daily = subparsers.add_parser(
        "build-daily-manifest",
        help=(
            "Record Routes ONLY -- schedules rounds.py's path-shaped rounds (top-level "
            "pool_version). NOT for the flagship Connection Guesser's Connection of the "
            "Day: use build-connection-daily-manifest for that (different contract, "
            "provenance.pool_version not a top-level field, one-hop/real-records "
            "filtering built in). See ADR 0043's corrective-slice-4.6 addendum."
        ),
    )
    build_daily.add_argument("--rounds", type=Path, required=True)
    build_daily.add_argument("--start-date", required=True, help="YYYY-MM-DD")
    build_daily.add_argument("--days", type=int, default=365)
    build_daily.add_argument("--output", type=Path, required=True)

    extend_daily = subparsers.add_parser(
        "extend-daily-manifest",
        help=(
            "Record Routes ONLY (see build-daily-manifest); append new dates to an "
            "existing daily manifest without touching history"
        ),
    )
    extend_daily.add_argument("--manifest", type=Path, required=True)
    extend_daily.add_argument("--rounds", type=Path, required=True)
    extend_daily.add_argument("--days", type=int, default=365)
    extend_daily.add_argument("--output", type=Path, required=True)

    validate_daily = subparsers.add_parser(
        "validate-daily-manifest",
        help=(
            "Record Routes ONLY (see build-daily-manifest); validate a daily-manifest.v1 "
            "artifact against its contract"
        ),
    )
    validate_daily.add_argument("--manifest", type=Path, required=True)
    validate_daily.add_argument("--rounds", type=Path, required=True)

    build_connection_daily = subparsers.add_parser(
        "build-connection-daily-manifest",
        help=(
            "the flagship Connection Guesser's Connection of the Day: build a frozen, "
            "append-only date->round schedule from real one-hop rounds only (filters "
            "out two-hop, Record Routes, and synthetic rounds explicitly; ADR 0043)"
        ),
    )
    build_connection_daily.add_argument(
        "--rounds", type=Path, required=True, help="apps/web/public/data/game/rounds.v1.json"
    )
    build_connection_daily.add_argument("--start-date", required=True, help="YYYY-MM-DD")
    build_connection_daily.add_argument("--days", type=int, default=90)
    build_connection_daily.add_argument("--output", type=Path, required=True)
    build_connection_daily.add_argument(
        "--generated-at",
        required=True,
        help="explicit ISO datetime for this build, e.g. 2026-08-01T00:00:00+00:00 -- "
        "never the wall clock, so identical arguments reproduce a byte-identical "
        "manifest (corrective slice 5.1)",
    )

    extend_connection_daily = subparsers.add_parser(
        "extend-connection-daily-manifest",
        help=(
            "append new dates to an existing Connection Guesser daily manifest; "
            "re-verifies every existing entry's content fingerprint before appending "
            "anything, and never touches an already-published date"
        ),
    )
    extend_connection_daily.add_argument("--manifest", type=Path, required=True)
    extend_connection_daily.add_argument("--rounds", type=Path, required=True)
    extend_connection_daily.add_argument("--days", type=int, default=90)
    extend_connection_daily.add_argument("--output", type=Path, required=True)
    extend_connection_daily.add_argument(
        "--generated-at",
        required=True,
        help="explicit ISO datetime for this extension -- never the wall clock "
        "(corrective slice 5.1)",
    )

    extend_connection_daily_v2 = subparsers.add_parser(
        "extend-connection-daily-manifest-v2",
        help=(
            "append new dates to a schema-v2 (multi-generation, ADR 0066) Connection "
            "Guesser daily manifest -- extends only the NEWEST generation's pool; "
            "introducing a genuinely different pool is "
            "migrate-connection-daily-manifest-generation's job, not this one"
        ),
    )
    extend_connection_daily_v2.add_argument("--manifest", type=Path, required=True)
    extend_connection_daily_v2.add_argument(
        "--rounds", type=Path, required=True, help="the NEWEST generation's own rounds artifact"
    )
    extend_connection_daily_v2.add_argument("--days", type=int, default=90)
    extend_connection_daily_v2.add_argument("--output", type=Path, required=True)
    extend_connection_daily_v2.add_argument(
        "--generated-at",
        required=True,
        help="explicit ISO datetime for this extension -- never the wall clock",
    )
    extend_connection_daily_v2.add_argument(
        "--existing-rounds",
        action="append",
        default=[],
        metavar="GENERATION_ID=PATH",
        help="repeat once per OLDER, already-frozen generation referenced by an existing "
        "schedule entry, e.g. gen-1=apps/web/public/data/game/generations/gen-1/rounds.json "
        "-- needed only so the post-write validation can re-verify the whole manifest, not "
        "just the newest generation; without it, a manifest with entries from older "
        "generations is refused",
    )

    validate_connection_daily = subparsers.add_parser(
        "validate-connection-daily-manifest",
        help="validate a Connection Guesser daily-manifest artifact against its contract",
    )
    validate_connection_daily.add_argument("--manifest", type=Path, required=True)
    validate_connection_daily.add_argument("--rounds", type=Path, required=True)

    upgrade_connection_daily_v2 = subparsers.add_parser(
        "upgrade-connection-daily-manifest-to-v2",
        help=(
            "pure, lossless structural upgrade of a schema-v1 Connection Guesser daily "
            "manifest to schema v2 (multi-generation support, Phase 7 catalog expansion) "
            "-- zero content change, every existing entry keeps its exact date/round_id/"
            "round_fingerprint and gains a generation tag"
        ),
    )
    upgrade_connection_daily_v2.add_argument("--manifest", type=Path, required=True)
    upgrade_connection_daily_v2.add_argument(
        "--generation-id", required=True, help="e.g. gen-1 -- names the v1 manifest's own pool"
    )
    upgrade_connection_daily_v2.add_argument(
        "--rounds-url",
        required=True,
        help=(
            "where this generation's rounds now live, e.g. "
            "/data/game/generations/gen-1/rounds.json -- the migration runbook must copy "
            "the current rounds.v1.json there BYTE-IDENTICALLY before running this"
        ),
    )
    upgrade_connection_daily_v2.add_argument("--output", type=Path, required=True)

    migrate_connection_daily_generation = subparsers.add_parser(
        "migrate-connection-daily-manifest-generation",
        help=(
            "introduce a new Connection Guesser pool generation effective a chosen future "
            "cutover date -- every entry before the cutover is preserved exactly; only "
            "never-reached, never-revealed future entries are replaced (Phase 7)"
        ),
    )
    migrate_connection_daily_generation.add_argument("--manifest", type=Path, required=True)
    migrate_connection_daily_generation.add_argument(
        "--new-rounds", type=Path, required=True, help="the NEW generation's rounds artifact"
    )
    migrate_connection_daily_generation.add_argument("--cutover-date", required=True)
    migrate_connection_daily_generation.add_argument("--new-generation-id", required=True)
    migrate_connection_daily_generation.add_argument("--new-rounds-url", required=True)
    migrate_connection_daily_generation.add_argument("--days", type=int, default=90)
    migrate_connection_daily_generation.add_argument("--generated-at", required=True)
    migrate_connection_daily_generation.add_argument(
        "--existing-rounds",
        action="append",
        default=[],
        metavar="GENERATION_ID=PATH",
        help="repeat once per EXISTING generation referenced by a kept schedule entry, e.g. "
        "gen-1=apps/web/public/data/game/generations/gen-1/rounds.json -- every kept "
        "entry's fingerprint is re-verified against its own named generation before "
        "anything is written",
    )
    migrate_connection_daily_generation.add_argument("--output", type=Path, required=True)

    freeze_connection_daily_generation = subparsers.add_parser(
        "freeze-connection-daily-manifest-generation",
        help=(
            "freeze one generation's rounds pool to its own immutable path and repoint "
            "the manifest at it -- run this on the OUTGOING generation BEFORE regenerating "
            "rounds.v1.json or introducing a new generation. ADR 0066's design points the "
            "newest generation at the live rounds file, so regenerating that file without "
            "freezing first makes every one of that generation's already-published dates "
            "stop resolving (the real Round 1 incident: 90 dates, including that day's)"
        ),
    )
    freeze_connection_daily_generation.add_argument("--manifest", type=Path, required=True)
    freeze_connection_daily_generation.add_argument("--generation-id", required=True)
    freeze_connection_daily_generation.add_argument(
        "--source-rounds",
        type=Path,
        required=True,
        help=(
            "the exact rounds artifact this generation's dates were scheduled against -- "
            "its provenance triple must equal the generation's pinned triple AND every one "
            "of that generation's scheduled rounds must still fingerprint-match in it"
        ),
    )
    freeze_connection_daily_generation.add_argument(
        "--frozen-output",
        type=Path,
        required=True,
        help="where the BYTE-IDENTICAL copy is published; must end with --rounds-url",
    )
    freeze_connection_daily_generation.add_argument("--rounds-url", required=True)
    freeze_connection_daily_generation.add_argument("--output", type=Path, required=True)

    validate_connection_daily_v2 = subparsers.add_parser(
        "validate-connection-daily-manifest-v2",
        help="validate a schema-v2 (multi-generation) Connection Guesser daily manifest",
    )
    validate_connection_daily_v2.add_argument("--manifest", type=Path, required=True)
    validate_connection_daily_v2.add_argument(
        "--rounds",
        action="append",
        default=[],
        required=True,
        metavar="GENERATION_ID=PATH",
        help="repeat once per generation named in the manifest's generations[]",
    )

    connection_daily_diagnostics = subparsers.add_parser(
        "connection-daily-manifest-diagnostics",
        help=(
            "report honest, non-optimizing schedule diagnostics for a Connection "
            "Guesser daily manifest (endpoint/performer reuse, difficulty/decade "
            "distribution, repeat streaks)"
        ),
    )
    connection_daily_diagnostics.add_argument("--manifest", type=Path, required=True)
    connection_daily_diagnostics.add_argument("--rounds", type=Path, required=True)

    connection_daily_status = subparsers.add_parser(
        "connection-daily-manifest-status",
        help=(
            "how much schedule runway remains before a Connection Guesser daily "
            "manifest needs extending; exits 1 only if already expired, 0 while "
            "merely inside the warning window (a non-alarmist periodic check)"
        ),
    )
    connection_daily_status.add_argument("--manifest", type=Path, required=True)
    connection_daily_status.add_argument(
        "--as-of",
        default=None,
        help="explicit ISO date to evaluate from; defaults to today (UTC) if omitted",
    )
    connection_daily_status.add_argument("--warn-within-days", type=int, default=14)

    advance_pin_parser = subparsers.add_parser(
        "advance-daily-manifest-pin",
        help=(
            "advance (or seed) the committed pin over already-played daily dates; refuses "
            "to move backwards, to pin a date not strictly before --as-of (default today, "
            "UTC), to pin beyond the manifest's last date, or to advance while the "
            "already-pinned prefix no longer matches the manifest"
        ),
    )
    advance_pin_parser.add_argument("--manifest", type=Path, required=True)
    advance_pin_parser.add_argument("--pin", type=Path, required=True)
    advance_pin_parser.add_argument("--through", required=True, help="YYYY-MM-DD")
    advance_pin_parser.add_argument("--as-of", default=None, help="defaults to today (UTC)")

    measure_role_modes = subparsers.add_parser(
        "measure-role-mode-candidates",
        help=(
            "MEASUREMENT ONLY (Phase 2 Slice H, ADR 0053): real one-hop/two-hop candidate "
            "counts per role-aware game mode (Behind the Glass, Rhythm Section, Guitar "
            "Paths) against a real album catalog, BEFORE building any of them. Output is "
            "local-only diagnostics, never published."
        ),
    )
    measure_role_modes.add_argument("--onehop-root", type=Path, required=True)
    measure_role_modes.add_argument(
        "--albums", type=Path, required=True, help="apps/web/public/data/catalog/albums.v1.json"
    )
    measure_role_modes.add_argument("--output", type=Path, default=None)
    measure_role_modes.add_argument("--memory-limit", default="1GB")
    measure_role_modes.add_argument("--threads", type=int, default=2)

    rank_albums = subparsers.add_parser(
        "rank-album-candidates",
        help="rank master_ids by release-variant count x credit richness (local-only shortlist)",
    )
    rank_albums.add_argument("--dataset", type=Path, required=True)
    rank_albums.add_argument("--output", type=Path, required=True)
    rank_albums.add_argument("--limit", type=int, default=200)
    rank_albums.add_argument("--memory-limit", default="3GB")
    rank_albums.add_argument("--threads", type=int, default=2)
    rank_albums.add_argument(
        "--release-format-policy",
        type=Path,
        default=None,
        help="optional release-format-scoring-index.json; excludes non-studio-album candidates",
    )
    rank_albums.add_argument(
        "--masters-root",
        type=Path,
        default=None,
        help="optional parsed masters snapshot root; supplies the original album year and "
        "the Discogs genre/style non-studio (soundtrack/stage) exclusion",
    )
    rank_albums.add_argument(
        "--studio-album-exclusions",
        type=Path,
        default=None,
        help="optional studio-album-master-exclusions-v1.json; curated master-ID deny-list",
    )
    rank_albums.add_argument(
        "--exclude-published-catalog",
        type=Path,
        default=None,
        help=(
            "optional apps/web/public/data/catalog/albums.v1.json; drops any master already "
            "published before ranking, so every count in the output is over real, addable "
            "candidates (see rank_album_candidates' own docstring for the measured reason)"
        ),
    )

    build_album_catalog = subparsers.add_parser(
        "build-album-catalog",
        help=(
            "EXPLORATORY/internal only -- policy inputs are optional here, so this can "
            "silently omit masters/format-policy/exclusions. NOT the correct way to "
            "produce the committed public catalog (apps/web/public/data/catalog/"
            "albums.v1.json): use build-public-album-catalog for that, which requires "
            "every policy input and fails closed if one is missing (ADR 0038, ADR 0043)"
        ),
    )
    build_album_catalog.add_argument("--onehop-root", type=Path, required=True)
    build_album_catalog.add_argument(
        "--editorial-albums", type=Path, default=Path("data/albums/top-albums-v1.json")
    )
    build_album_catalog.add_argument(
        "--candidates", type=Path, required=True, help="rank-album-candidates output"
    )
    build_album_catalog.add_argument("--target-count", type=int, required=True)
    build_album_catalog.add_argument("--output", type=Path, required=True)
    build_album_catalog.add_argument("--memory-limit", default="1GB")
    build_album_catalog.add_argument("--threads", type=int, default=2)
    build_album_catalog.add_argument(
        "--release-format-policy",
        type=Path,
        default=None,
        help="optional release-format-scoring-index.json; also gates the editorial entries",
    )
    build_album_catalog.add_argument(
        "--masters-root",
        type=Path,
        default=None,
        help="optional parsed masters snapshot root; original album year + genre/style "
        "non-studio exclusion for both the editorial and candidate sides",
    )
    build_album_catalog.add_argument(
        "--studio-album-exclusions",
        type=Path,
        default=None,
        help="optional studio-album-master-exclusions-v1.json; curated master-ID deny-list",
    )

    validate_album_catalog = subparsers.add_parser(
        "validate-album-catalog",
        help="validate the canonical apps/web/public/data/catalog/albums.v1.json artifact",
    )
    validate_album_catalog.add_argument("--input", type=Path, required=True)

    select_graph_rich = subparsers.add_parser(
        "select-graph-rich-candidates",
        help=(
            "deterministic greedy selection by TRUE marginal credit_edges_sql value -- "
            "Phase 7 Bucket B, local-only, never a publication step"
        ),
    )
    select_graph_rich.add_argument(
        "--dataset", type=Path, required=True, help="the widened one-hop working set (v4)"
    )
    select_graph_rich.add_argument(
        "--baseline-catalog",
        type=Path,
        required=True,
        help="apps/web/public/data/catalog/albums.v1.json -- defines the starting edge scope",
    )
    select_graph_rich.add_argument(
        "--additional-baseline",
        type=Path,
        default=None,
        help="optional data/albums/editorial-seed-v1.json -- Bucket A additions also in scope",
    )
    select_graph_rich.add_argument(
        "--finalists",
        type=Path,
        required=True,
        help="a bounded shortlist, e.g. rank-album-candidates output already policy-filtered",
    )
    select_graph_rich.add_argument("--count", type=int, required=True)
    select_graph_rich.add_argument(
        "--expansion-policy",
        type=Path,
        default=None,
        help=(
            "data/albums/expansion-policy-v1.json -- when given (with "
            "--scored-candidates), finalists outside the committed automatic-lane "
            "roster band or below overlap_existing_minimum are dropped BEFORE the "
            "greedy runs. This selection optimises purely for marginal edge count "
            "and otherwise ignores the policy entirely: in Round 1 four of its six "
            "picks had rosters of 34-50 against a 5-30 band and were filtered out "
            "by hand afterwards. Enforcing the band measurably improved that lane "
            "(6 of 6 slots filled instead of 4, 36 new performers instead of 34)"
        ),
    )
    select_graph_rich.add_argument(
        "--scored-candidates",
        type=Path,
        default=None,
        help=(
            "score-expansion-candidates output -- supplies the roster_size and "
            "overlap_existing --expansion-policy gates on; never recomputed here, "
            "so the pool and the score cannot disagree. Required with "
            "--expansion-policy"
        ),
    )
    select_graph_rich.add_argument("--memory-limit", default="2GB")
    select_graph_rich.add_argument("--threads", type=int, default=2)
    select_graph_rich.add_argument("--output", type=Path, required=True)

    collection_candidates_parser = subparsers.add_parser(
        "build-collection-candidates",
        help=(
            "derive expansion candidates from the private collection seed "
            "(graph-expansion Phase 2, plan section 4): seed releases -> masters "
            "-> master-level eligibility -> not already published. This is the "
            "editorial lane's candidate SUPPLY -- score-expansion-candidates and "
            "select-graph-rich-candidates only annotate or re-rank a shortlist, "
            "neither can introduce one. Local-only output: the result is "
            "collection membership and must never be committed or published"
        ),
    )
    collection_candidates_parser.add_argument("--onehop-root", type=Path, required=True)
    collection_candidates_parser.add_argument(
        "--masters-root",
        type=Path,
        required=True,
        help="needed for eligibility's genre/style gate and the candidate's title/year",
    )
    collection_candidates_parser.add_argument(
        "--seed",
        type=Path,
        required=True,
        help=(
            "data/private/discogs-seed.json -- read through SeedManifest, which by "
            "contract carries release ids and nothing else (data/contracts/discogs-seed-v1.md)"
        ),
    )
    collection_candidates_parser.add_argument("--release-format-policy", type=Path, required=True)
    collection_candidates_parser.add_argument(
        "--studio-album-exclusions",
        type=Path,
        default=None,
        help="optional studio-album-master-exclusions-v1.json; curated master-ID deny-list",
    )
    collection_candidates_parser.add_argument(
        "--already-published-catalog",
        type=Path,
        default=None,
        help=(
            "apps/web/public/data/catalog/albums.v1.json -- masters already published are "
            "dropped BEFORE eligibility runs, so every count here is over albums that "
            "could actually be added (same reasoning as rank-album-candidates')"
        ),
    )
    collection_candidates_parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="must resolve under local/ -- never a committed or public path",
    )
    collection_candidates_parser.add_argument(
        "--master-ids-output",
        type=Path,
        default=None,
        help=(
            'optional sidecar written as {"master_ids": [...]} over the ELIGIBLE rows '
            "only -- the producer score-expansion-candidates' --private-seed-master-ids "
            "has never had. Must also resolve under local/"
        ),
    )
    collection_candidates_parser.add_argument("--memory-limit", default="3GB")
    collection_candidates_parser.add_argument("--threads", type=int, default=2)
    collection_candidates_parser.add_argument(
        "--quiet",
        action="store_true",
        help="suppress the coarse progress lines this otherwise prints to stderr",
    )

    contributor_continuity = subparsers.add_parser(
        "check-contributor-continuity",
        help=(
            "compare a rebuilt round against the previously published one and "
            "report what it did to /contributors/ URLs. Exits non-zero when a "
            "previously documented PATH ENDPOINT is no longer documented -- the "
            "one continuity guarantee the site makes. Contributor-index churn is "
            "reported but never fails: pages are derived from current documented "
            "paths and may legitimately come and go (owner decision 2026-09-05). "
            "Run it after every round's cascade -- nothing else catches a "
            "contributor page disappearing"
        ),
    )
    contributor_continuity.add_argument(
        "--previous-challenge",
        type=Path,
        required=True,
        help="the PUBLISHED challenge.v3.json (e.g. git show HEAD:...)",
    )
    contributor_continuity.add_argument(
        "--current-challenge",
        type=Path,
        required=True,
    )
    contributor_continuity.add_argument(
        "--previous-contributor-index",
        type=Path,
        required=True,
    )
    contributor_continuity.add_argument(
        "--current-contributor-index",
        type=Path,
        required=True,
    )

    relationship_pool_parser = subparsers.add_parser(
        "build-relationship-pool",
        help=(
            "build a candidate pool by RELATIONSHIP to the published catalog "
            "(graph-expansion Phase 2's 'Pool B'): masters carrying at least "
            "--minimum-overlap performers who are already on catalog albums. "
            "Substitutes for rank-album-candidates as the pool source for the "
            "graph-value and coverage lanes -- that command ranks by corpus "
            "weight (variant_count * credit_rows) with no notion of the catalog, "
            "which measurably produced a pool where no in-band candidate added "
            "any new performer at all"
        ),
    )
    relationship_pool_parser.add_argument("--onehop-root", type=Path, required=True)
    relationship_pool_parser.add_argument(
        "--masters-root",
        type=Path,
        required=True,
        help="supplies the candidate's title/year and the genre/style non-studio gate",
    )
    relationship_pool_parser.add_argument(
        "--album-credit-membership",
        type=Path,
        required=True,
        help=(
            "apps/web/public/data/albums/credit-membership.v1.json -- the published "
            "catalog's own rosters, gated to performers by the same ADR 0068 rule "
            "the scorer's roster_size uses"
        ),
    )
    relationship_pool_parser.add_argument("--release-format-policy", type=Path, required=True)
    relationship_pool_parser.add_argument(
        "--minimum-overlap",
        type=int,
        default=2,
        help=(
            "distinct catalog performers a master must carry to enter the pool "
            "(default 2, expansion-policy-v1.json's automatic-lane "
            "overlap_existing_minimum -- one shared performer adds a star, not "
            "structure); pass 1 for the collection-relaxed threshold"
        ),
    )
    relationship_pool_parser.add_argument(
        "--studio-album-exclusions",
        type=Path,
        default=None,
        help="optional studio-album-master-exclusions-v1.json; curated master-ID deny-list",
    )
    relationship_pool_parser.add_argument(
        "--already-published-catalog",
        type=Path,
        default=None,
        help="apps/web/public/data/catalog/albums.v1.json -- published masters are dropped",
    )
    relationship_pool_parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="optional cap on pool size, applied after ordering by overlap descending",
    )
    relationship_pool_parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="must resolve under local/ -- a pre-decision candidate pool, never published",
    )
    relationship_pool_parser.add_argument("--memory-limit", default="3GB")
    relationship_pool_parser.add_argument("--threads", type=int, default=2)
    relationship_pool_parser.add_argument(
        "--quiet",
        action="store_true",
        help="suppress the coarse progress lines this otherwise prints to stderr",
    )

    score_expansion_candidates_parser = subparsers.add_parser(
        "score-expansion-candidates",
        help=(
            "score a rank-album-candidates-shaped shortlist as a transparent data "
            "product (graph-expansion Phase 2, plan section 5.2) -- one explicit "
            "component per candidate (eligibility, roster_size, overlap_existing, "
            "new_performers), never a scalar weighted sum; local-only, never a "
            "publication step"
        ),
    )
    score_expansion_candidates_parser.add_argument("--onehop-root", type=Path, required=True)
    score_expansion_candidates_parser.add_argument(
        "--masters-root",
        type=Path,
        required=True,
        help="needed for eligibility's genre/style gate (master_studio_eligibility_reason)",
    )
    score_expansion_candidates_parser.add_argument(
        "--candidates", type=Path, required=True, help="rank-album-candidates output"
    )
    score_expansion_candidates_parser.add_argument(
        "--pathfinding-graph",
        type=Path,
        required=True,
        help=(
            "apps/web/public/data/pathfinding/graph.v4.json -- supplies "
            "existing_node_ids (overlap_existing is judged against what a player can "
            "already reach, not the whole one-hop corpus)"
        ),
    )
    score_expansion_candidates_parser.add_argument(
        "--release-format-policy", type=Path, required=True
    )
    score_expansion_candidates_parser.add_argument(
        "--studio-album-exclusions",
        type=Path,
        default=None,
        help="optional studio-album-master-exclusions-v1.json; curated master-ID deny-list",
    )
    score_expansion_candidates_parser.add_argument(
        "--editorial-master-ids",
        type=Path,
        default=None,
        help='optional JSON {"master_ids": [...]} -- flagged editorial=1, never interpreted here',
    )
    score_expansion_candidates_parser.add_argument(
        "--editorial-seed",
        type=Path,
        default=None,
        help=(
            "optional data/albums/editorial-seed-v1.json (or a per-round sibling of "
            "the same shape) -- extracts master_id from each albums[] entry itself "
            "(skipping any with a null master_id) and unions it into the same "
            "editorial=1 flag as --editorial-master-ids, so a round's editorial seed "
            'never needs a manual {"master_ids": [...]} transform step first; may be '
            "combined with --editorial-master-ids, both contribute to the same set"
        ),
    )
    score_expansion_candidates_parser.add_argument(
        "--private-seed-master-ids",
        type=Path,
        default=None,
        help=(
            'optional JSON {"master_ids": [...]} -- flagged in_private_seed=1; this '
            "input file itself must live under local/ or data/private/, never committed"
        ),
    )
    score_expansion_candidates_parser.add_argument(
        "--underrepresented-buckets",
        type=Path,
        default=None,
        help=(
            "optional measure-coverage-gaps output (its dict with an 'underrepresented' "
            'list) or the bare list of {"dimension", "bucket", "count"} objects '
            "(coverage_gaps.identify_underrepresented's output over the CURRENT catalog, "
            "computed once by the caller) -- populates "
            "coverage_delta; omit to leave every row's coverage_delta at 0"
        ),
    )
    score_expansion_candidates_parser.add_argument("--output", type=Path, required=True)
    score_expansion_candidates_parser.add_argument("--memory-limit", default="3GB")
    score_expansion_candidates_parser.add_argument("--threads", type=int, default=2)
    score_expansion_candidates_parser.add_argument(
        "--quiet",
        action="store_true",
        help="suppress the coarse progress lines this otherwise prints to stderr",
    )
    score_expansion_candidates_parser.add_argument(
        "--shard-count",
        type=int,
        default=None,
        help=(
            "score only one stable-hash shard of the candidates by master_id (Campaign "
            "Atlas I2; needs --shard-index); merge shard outputs with merge-scored-shards"
        ),
    )
    score_expansion_candidates_parser.add_argument("--shard-index", type=int, default=None)

    merge_scored_shards_parser = subparsers.add_parser(
        "merge-scored-shards",
        help=(
            "gather score-expansion-candidates --shard-index/--shard-count outputs into the "
            "single-node output (byte-identical); fails on a missing, duplicated or "
            "mismatched shard; local-only"
        ),
    )
    merge_scored_shards_parser.add_argument("--candidates", type=Path, required=True)
    merge_scored_shards_parser.add_argument("--shard-count", type=int, required=True)
    merge_scored_shards_parser.add_argument(
        "--shard-output", type=Path, action="append", required=True, dest="shard_outputs"
    )
    merge_scored_shards_parser.add_argument("--output", type=Path, required=True)

    review_packet_parser = subparsers.add_parser(
        "build-review-packet",
        help=(
            "render a self-contained offline HTML review page (round or collection mode); "
            "approves and publishes nothing; writes under data/private/ or local/ only"
        ),
    )
    review_packet_parser.add_argument("--mode", choices=("round", "collection"), required=True)
    review_packet_parser.add_argument("--output", type=Path, required=True)
    review_packet_parser.add_argument("--generated-at", default="", help="label only")
    review_packet_parser.add_argument(
        "--scored-candidates", type=Path, help="round: score-expansion-candidates output"
    )
    review_packet_parser.add_argument(
        "--round", type=int, dest="round_number", help="round: number"
    )
    review_packet_parser.add_argument("--catalog", type=Path, help="round: albums.v1.json")
    review_packet_parser.add_argument(
        "--review-packet", type=Path, help="round: build-expansion-review-packet JSON (optional)"
    )
    review_packet_parser.add_argument(
        "--approved-pool", type=Path, help="round: approved-pool-v1.json (optional)"
    )
    review_packet_parser.add_argument(
        "--guidance",
        type=Path,
        help='round: optional JSON {"<lane>": <target count>} shown against approved counts',
    )
    review_packet_parser.add_argument(
        "--study", type=Path, help="collection: research-album-projection JSON"
    )

    build_expansion_packet = subparsers.add_parser(
        "build-expansion-review-packet",
        help=(
            "combine Bucket A/B/C sources into one human-reviewable packet -- never "
            "promotes, never selects; writes under data/private/ only"
        ),
    )
    build_expansion_packet.add_argument(
        "--catalog", type=Path, required=True, help="apps/web/public/data/catalog/albums.v1.json"
    )
    build_expansion_packet.add_argument(
        "--personal-seed", type=Path, required=True, help="data/albums/editorial-seed-v1.json"
    )
    build_expansion_packet.add_argument(
        "--graph-rich-selection",
        type=Path,
        required=True,
        help="select-graph-rich-candidates output",
    )
    build_expansion_packet.add_argument(
        "--coverage-gap-candidates",
        type=Path,
        required=True,
        help=(
            'JSON {"snapshot_date": "YYYYMMDD", "candidates": [...]} -- already-resolved '
            "Bucket C picks with gap rationale; snapshot_date must match every other input"
        ),
    )
    build_expansion_packet.add_argument("--generated-at", required=True)
    build_expansion_packet.add_argument(
        "--output",
        type=Path,
        required=True,
        help="must resolve under data/private/ -- never a committed or public path",
    )

    measure_coverage = subparsers.add_parser(
        "measure-coverage-gaps",
        help=(
            "measure catalog decade/genre/style composition and flag thin buckets -- "
            "Phase 7 Bucket C input, local-only, never a selection tool"
        ),
    )
    measure_coverage.add_argument(
        "--catalog", type=Path, required=True, help="apps/web/public/data/catalog/albums.v1.json"
    )
    measure_coverage.add_argument("--masters-root", type=Path, required=True)
    measure_coverage.add_argument("--min-count", type=int, default=3)
    measure_coverage.add_argument("--output", type=Path, required=True)

    review_candidates = subparsers.add_parser(
        "review-album-candidates",
        help=(
            "PLANNER, NOT EXECUTOR: decorate a rank-album-candidates shortlist with a "
            "structural new-contributor-count (against the real published pathfinding "
            "graph) and evidence-format caveats, for a human reviewer -- never adds a "
            "candidate to any catalog itself (local-only output)"
        ),
    )
    review_candidates.add_argument("--dataset", type=Path, required=True)
    review_candidates.add_argument(
        "--candidates", type=Path, required=True, help="rank-album-candidates output"
    )
    review_candidates.add_argument(
        "--pathfinding-graph",
        type=Path,
        required=True,
        help="apps/web/public/data/pathfinding/graph.v4.json -- supplies the published node_ids "
        "this report treats as 'already in the graph'",
    )
    review_candidates.add_argument("--output", type=Path, required=True)
    review_candidates.add_argument("--memory-limit", default="1GB")
    review_candidates.add_argument("--threads", type=int, default=2)

    rank_exploration_tier = subparsers.add_parser(
        "rank-exploration-tier",
        help=(
            "MEASUREMENT ONLY -- assembles a candidate exploration-graph tier at a given "
            "--target-count for measurement (Phase 2 Slice D, ADR 0049). Reuses the same "
            "assemble_album_catalog ranking as build-album-catalog, but stamps the result "
            "with exploration_corpus_version (a distinct explore-v1- prefix), never "
            "catalog_version, so a tier can never be confused with or accidentally "
            "validated against the real editorial/game catalog. --output must be under "
            "local/ -- this command refuses to write anywhere under apps/web/public/ or "
            "any other path, since a tier is never a publication candidate on its own."
        ),
    )
    rank_exploration_tier.add_argument("--onehop-root", type=Path, required=True)
    rank_exploration_tier.add_argument(
        "--editorial-albums", type=Path, default=Path("data/albums/top-albums-v1.json")
    )
    rank_exploration_tier.add_argument(
        "--candidates", type=Path, required=True, help="rank-album-candidates output"
    )
    rank_exploration_tier.add_argument("--target-count", type=int, required=True)
    rank_exploration_tier.add_argument("--output", type=Path, required=True)
    rank_exploration_tier.add_argument("--memory-limit", default="3GB")
    rank_exploration_tier.add_argument("--threads", type=int, default=2)
    rank_exploration_tier.add_argument(
        "--release-format-policy",
        type=Path,
        default=None,
        help="optional release-format-scoring-index.json; also gates the editorial entries",
    )
    rank_exploration_tier.add_argument(
        "--masters-root",
        type=Path,
        default=None,
        help="optional parsed masters snapshot root; original album year + genre/style "
        "non-studio exclusion for both the editorial and candidate sides",
    )
    rank_exploration_tier.add_argument(
        "--studio-album-exclusions",
        type=Path,
        default=None,
        help="optional studio-album-master-exclusions-v1.json; curated master-ID deny-list",
    )

    build_public_album_catalog = subparsers.add_parser(
        "build-public-album-catalog",
        help=(
            "the ONLY correct way to produce the committed public catalog "
            "(apps/web/public/data/catalog/albums.v1.json). Every policy input "
            "(masters, release-format policy, studio-album exclusions) is REQUIRED and "
            "cross-checked for a matching snapshot_date; fails immediately rather than "
            "silently building an under-gated catalog (ADR 0038, ADR 0043)"
        ),
    )
    build_public_album_catalog.add_argument("--onehop-root", type=Path, required=True)
    build_public_album_catalog.add_argument(
        "--editorial-albums",
        type=Path,
        default=None,
        help=(
            "editorial {artist, title} list. Without --approved-pool, omitting this falls "
            "back to data/albums/top-albums-v1.json (historical default, unchanged). With "
            "--approved-pool there is NO fallback: pass it explicitly to keep the "
            "'editorial' label of the top-albums albums; its matches must be in the pool"
        ),
    )
    build_public_album_catalog.add_argument(
        "--approved-pool",
        type=Path,
        default=None,
        help=(
            "data/albums/approved-pool-v1.json (ADR 0072). When given, the build FAILS "
            "if it would publish an album outside the pool or omit a pool album; "
            "--candidates auto-fill toward --target-count is disabled and the "
            "--editorial-albums default fallback does not apply. Without it the build is "
            "UNCHECKED and a warning is printed"
        ),
    )
    build_public_album_catalog.add_argument(
        "--already-published-catalog",
        type=Path,
        default=None,
        help=(
            "apps/web/public/data/catalog/albums.v1.json (a PREVIOUS build's output) -- "
            "when expanding an already-live catalog, its albums[] are preserved verbatim "
            "as a pre-resolved lane (label 'already_published'), never re-derived from "
            "--editorial-albums/--candidates against a possibly-different corpus "
            "generation. Real measured need: re-running match_albums and the "
            "score-ranked candidate fill against a widened one-hop corpus does not "
            "reproduce the same result set even from the same inputs (a wider corpus "
            "changes editorial text-match resolution and shifts which candidates rank "
            "into the fill) -- omitting this flag risks silently dropping or replacing "
            "already-published albums on every catalog expansion. Optional; omit only "
            "for a genuinely first-ever catalog build with nothing yet published"
        ),
    )
    build_public_album_catalog.add_argument(
        "--personal-seed",
        type=Path,
        default=None,
        help=(
            "data/albums/editorial-seed-v1.json -- Phase 7 Bucket A, already-resolved "
            "(never text-matched, never per-artist deduped: see ADR 0065). Optional; "
            "omit to build a catalog with editorial-albums + candidates only"
        ),
    )
    build_public_album_catalog.add_argument(
        "--graph-rich-selection",
        type=Path,
        default=None,
        help=(
            "select-graph-rich-candidates output -- Phase 7 Bucket B, exact "
            "marginal-value picks, already resolved. Optional; omit to build without "
            "a graph-rich lane"
        ),
    )
    build_public_album_catalog.add_argument(
        "--coverage-gap-candidates",
        type=Path,
        default=None,
        help=(
            'JSON {"snapshot_date": "YYYYMMDD", "candidates": [...]} -- Phase 7 Bucket '
            "C, already-resolved coverage-gap picks with gap rationale (same contract "
            "build-expansion-review-packet's --coverage-gap-candidates takes). "
            "Optional; omit to build without a coverage-gap lane"
        ),
    )
    build_public_album_catalog.add_argument(
        "--candidates", type=Path, required=True, help="rank-album-candidates output"
    )
    build_public_album_catalog.add_argument("--target-count", type=int, required=True)
    build_public_album_catalog.add_argument("--output", type=Path, required=True)
    build_public_album_catalog.add_argument("--memory-limit", default="1GB")
    build_public_album_catalog.add_argument("--threads", type=int, default=2)
    build_public_album_catalog.add_argument(
        "--release-format-policy",
        type=Path,
        required=True,
        help="release-format-scoring-index.json; REQUIRED, gates every editorial and "
        "candidate entry -- no fallback that admits an ungated album",
    )
    build_public_album_catalog.add_argument(
        "--masters-root",
        type=Path,
        required=True,
        help="parsed masters snapshot root; REQUIRED for original album years and the "
        "genre/style non-studio (soundtrack/stage) exclusion",
    )
    build_public_album_catalog.add_argument(
        "--studio-album-exclusions",
        type=Path,
        required=True,
        help="studio-album-master-exclusions-v1.json; REQUIRED curated master-ID deny-list "
        "(the human-curation backstop for non-studio masters with no structured signal)",
    )
    build_public_album_catalog.add_argument(
        "--featured-albums",
        type=Path,
        default=None,
        help=(
            "optional data/albums/featured-v1.json -- when given, activates catalog "
            "schema v2 (ADR 0069): every album gains featured/selection_source/"
            "expansion_round fields and the catalog gains catalog_schema_version. "
            "Omit for a v1-shaped catalog (assemble_album_catalog's own "
            "featured_master_ids=None default) -- purely additive, never required"
        ),
    )
    build_public_album_catalog.add_argument(
        "--expansion-round",
        type=int,
        default=0,
        help=(
            "which round added the NEW albums in this build (0 for the original "
            "already-published backbone/first-ever build) -- only recorded per album "
            "when --featured-albums activates schema v2; ignored otherwise"
        ),
    )

    build_catalog_audit = subparsers.add_parser(
        "build-album-catalog-audit",
        help=(
            "build a committed, machine-readable, one-row-per-INCLUDED-album inclusion "
            "audit of the canonical public catalog -- NOT an accept-and-reject ledger; "
            "excluded masters never get a row here (see "
            "data/albums/studio-album-master-exclusions-v1.json for those decisions). "
            "Writes docs/data/studio-album-catalog-inclusion-audit-v1.json (ADR 0043)"
        ),
    )
    build_catalog_audit.add_argument(
        "--catalog", type=Path, required=True, help="apps/web/public/data/catalog/albums.v1.json"
    )
    build_catalog_audit.add_argument("--onehop-root", type=Path, required=True)
    build_catalog_audit.add_argument("--masters-root", type=Path, required=True)
    build_catalog_audit.add_argument("--release-format-policy", type=Path, required=True)
    build_catalog_audit.add_argument("--studio-album-exclusions", type=Path, required=True)
    build_catalog_audit.add_argument("--output", type=Path, required=True)
    build_catalog_audit.add_argument("--memory-limit", default="1GB")
    build_catalog_audit.add_argument("--threads", type=int, default=2)

    validate_catalog_audit = subparsers.add_parser(
        "validate-album-catalog-audit",
        help=(
            "prove exact 1:1 correspondence between a catalog and its INCLUSION audit "
            "artifact -- validates only the one-row-per-included-album guarantee, not "
            "any claim about excluded candidates. Defaults to the real committed catalog "
            "and audit paths; the audit lives under docs/data/, not "
            "apps/web/public/data/, so it is a separate `make check` step from "
            "validate-public-artifacts rather than folded into it."
        ),
    )
    validate_catalog_audit.add_argument(
        "--catalog", type=Path, default=Path("apps/web/public/data/catalog/albums.v1.json")
    )
    validate_catalog_audit.add_argument(
        "--audit",
        type=Path,
        default=Path("docs/data/studio-album-catalog-inclusion-audit-v1.json"),
    )

    build_art_registry = subparsers.add_parser(
        "build-album-art-registry",
        help=(
            "OPERATOR/coordination-host only: build the public album-art registry "
            "(apps/web/public/data/catalog/album-art.v1.json) by hotlinking Discogs cover "
            "art per canonical album. Rate-limited, cache-first/resumable, hotlink URLs only "
            "(no image bytes stored); DISCOGS_TOKEN from env. Presentation-only -- never "
            "embedded in frozen game content (ADR 0044/0045)"
        ),
    )
    build_art_registry.add_argument(
        "--catalog", type=Path, required=True, help="apps/web/public/data/catalog/albums.v1.json"
    )
    build_art_registry.add_argument("--output", type=Path, required=True)
    build_art_registry.add_argument(
        "--cache-dir", type=Path, default=Path("data/private/discogs-api-cache")
    )
    build_art_registry.add_argument("--request-delay", type=float, default=1.1)
    build_art_registry.add_argument(
        "--generated-at",
        required=True,
        help="explicit ISO datetime for this build (never the wall clock), e.g. "
        "2026-07-22T00:00:00+00:00",
    )

    validate_art_registry = subparsers.add_parser(
        "validate-album-art-registry",
        help=(
            "validate an album-art registry against the canonical catalog it claims to belong "
            "to (catalog_version agreement, album-id membership, approved https hosts, "
            "art_version recomputation, no private/token data)"
        ),
    )
    validate_art_registry.add_argument("--registry", type=Path, required=True)
    validate_art_registry.add_argument("--catalog", type=Path, required=True)

    build_contributor_index = subparsers.add_parser(
        "build-contributor-index",
        help=(
            "build the public contributor index "
            "(apps/web/public/data/contributors/index.v1.json) entirely from two "
            "already-published artifacts (challenge.v3.json + routes/{universe,rounds}.v1.json) "
            "-- no fresh full-corpus graph query. Deterministic given the same inputs "
            "(ADR 0048)"
        ),
    )
    build_contributor_index.add_argument(
        "--challenge", type=Path, required=True, help="apps/web/public/data/challenge.v3.json"
    )
    build_contributor_index.add_argument(
        "--routes-universe",
        type=Path,
        required=True,
        help="apps/web/public/data/routes/universe.v1.json",
    )
    build_contributor_index.add_argument(
        "--routes-rounds",
        type=Path,
        required=True,
        help="apps/web/public/data/routes/rounds.v1.json",
    )
    build_contributor_index.add_argument(
        "--catalog", type=Path, required=True, help="apps/web/public/data/catalog/albums.v1.json"
    )
    build_contributor_index.add_argument(
        "--evidence-release-registry",
        type=Path,
        required=True,
        help="apps/web/public/data/evidence/release-registry.v1.json -- supplies "
        "decade_activity's real per-evidence-release years (ADR 0058 Slice 8)",
    )
    build_contributor_index.add_argument("--output", type=Path, required=True)
    build_contributor_index.add_argument(
        "--generated-at",
        required=True,
        help="explicit ISO datetime for this build (never the wall clock), e.g. "
        "2026-08-03T00:00:00+00:00",
    )

    validate_contributor_index = subparsers.add_parser(
        "validate-contributor-index",
        help=(
            "validate a contributor index against the canonical catalog it claims to "
            "belong to (catalog_version agreement, album-id membership, "
            "contributor_index_version recomputation, no private/inference-implying data)"
        ),
    )
    validate_contributor_index.add_argument("--index", type=Path, required=True)
    validate_contributor_index.add_argument("--catalog", type=Path, required=True)

    build_album_hop_distances = subparsers.add_parser(
        "build-album-hop-distances",
        help=(
            "build the public album-hop-distances artifact "
            "(apps/web/public/data/contributors/album-hop-distances.v1.json) -- a "
            "companion to contributor-index-v1 (ADR 0048 addendum) carrying each "
            "contributor's minimum documented-credit hop distance to every endpoint "
            "album they help connect, entirely from two already-published artifacts "
            "(challenge.v3.json + routes/rounds.v1.json). A separate artifact rather "
            "than a new contributor-index-v1 field, since that index's contract is "
            "validated as an exact key set -- widening it in place would be a real "
            "breaking change hiding behind an unchanged schema_version"
        ),
    )
    build_album_hop_distances.add_argument(
        "--challenge", type=Path, required=True, help="apps/web/public/data/challenge.v3.json"
    )
    build_album_hop_distances.add_argument(
        "--routes-rounds",
        type=Path,
        required=True,
        help="apps/web/public/data/routes/rounds.v1.json",
    )
    build_album_hop_distances.add_argument(
        "--catalog", type=Path, required=True, help="apps/web/public/data/catalog/albums.v1.json"
    )
    build_album_hop_distances.add_argument(
        "--contributor-index",
        type=Path,
        required=True,
        help="apps/web/public/data/contributors/index.v1.json -- the already-published "
        "companion artifact, read (never rebuilt) to cross-validate that every entry's "
        "artist_id is a real published contributor",
    )
    build_album_hop_distances.add_argument("--output", type=Path, required=True)
    build_album_hop_distances.add_argument(
        "--generated-at",
        required=True,
        help="explicit ISO datetime for this build (never the wall clock), e.g. "
        "2026-08-03T00:00:00+00:00",
    )

    validate_album_hop_distances = subparsers.add_parser(
        "validate-album-hop-distances",
        help=(
            "validate an album-hop-distances artifact against the canonical catalog "
            "and contributor index it claims to belong to (catalog_version agreement, "
            "album-id/artist-id membership, no duplicate (artist_id, album_id) pairs, "
            "album_hop_distances_version recomputation)"
        ),
    )
    validate_album_hop_distances.add_argument("--artifact", type=Path, required=True)
    validate_album_hop_distances.add_argument("--catalog", type=Path, required=True)
    validate_album_hop_distances.add_argument("--contributor-index", type=Path, required=True)

    build_pathfinding_graph = subparsers.add_parser(
        "build-pathfinding-graph",
        help=(
            "OPERATOR/coordination-host only: build the public pathfinding graph "
            "(apps/web/public/data/pathfinding/graph.v4.json) -- a compact CSR adjacency "
            "scoped to a bounded 1-hop ego network around the canonical catalog's primary "
            "artists (ADR 0050's measured scope decision), plus one virtual album-anchor "
            "node per catalog album for real record-to-record search endpoints (ADR 0058). "
            "Needs the real one-hop working set with edges built (--onehop-root); never a "
            "Pi job"
        ),
    )
    build_pathfinding_graph.add_argument("--onehop-root", type=Path, required=True)
    build_pathfinding_graph.add_argument(
        "--catalog", type=Path, required=True, help="apps/web/public/data/catalog/albums.v1.json"
    )
    build_pathfinding_graph.add_argument(
        "--album-credit-membership",
        type=Path,
        required=True,
        help="apps/web/public/data/albums/credit-membership.v1.json",
    )
    build_pathfinding_graph.add_argument("--output", type=Path, required=True)
    build_pathfinding_graph.add_argument("--memory-limit", default="3GB")
    build_pathfinding_graph.add_argument("--threads", type=int, default=4)
    build_pathfinding_graph.add_argument(
        "--generated-at",
        required=True,
        help="explicit ISO datetime for this build (never the wall clock)",
    )
    build_pathfinding_graph.add_argument(
        "--schema-version",
        type=int,
        default=4,
        choices=(3, 4),
        help=(
            "4 (default): today's published graph.v4.json shape (graph-expansion "
            "Phase 1, ADR 0071) -- dictionary-encodes edge_role_a/edge_role_b as "
            "indices into a new roles array. 3: the retired pre-dictionary-encoding "
            "shape, kept available for reproducing it on demand; no real build should "
            "pass it."
        ),
    )
    build_pathfinding_graph.add_argument(
        "--quiet",
        action="store_true",
        help="suppress the coarse per-phase progress lines this otherwise prints to stderr",
    )

    validate_pathfinding_graph = subparsers.add_parser(
        "validate-pathfinding-graph",
        help=(
            "validate a pathfinding graph against the canonical catalog it claims to "
            "belong to (catalog_version agreement, CSR structural invariants, "
            "pathfinding_graph_version recomputation)"
        ),
    )
    validate_pathfinding_graph.add_argument("--graph", type=Path, required=True)
    validate_pathfinding_graph.add_argument("--catalog", type=Path, required=True)

    build_prominence = subparsers.add_parser(
        "build-prominence",
        help=(
            "build the public prominence sidecar "
            "(apps/web/public/data/pathfinding/prominence.v1.json, graph-expansion "
            "Phase 1, plan section 8) -- node-aligned precomputed ranking signals "
            "(degree, albums_1hop/2hop, evidence_releases, role_diversity, "
            "first/last_year, rank) for Explore's neighbor ordering. Built entirely "
            "from two already-published artifacts (--pathfinding-graph, "
            "--evidence-release-registry); never a fresh one-hop corpus query, so "
            "this can run anywhere, including CI"
        ),
    )
    build_prominence.add_argument(
        "--pathfinding-graph",
        type=Path,
        required=True,
        help="apps/web/public/data/pathfinding/graph.v4.json",
    )
    build_prominence.add_argument(
        "--evidence-release-registry",
        type=Path,
        required=True,
        help="apps/web/public/data/evidence/release-registry.v1.json",
    )
    build_prominence.add_argument("--output", type=Path, required=True)
    build_prominence.add_argument(
        "--generated-at",
        required=True,
        help="explicit ISO datetime for this build (never the wall clock)",
    )

    validate_prominence = subparsers.add_parser(
        "validate-prominence",
        help=(
            "validate a prominence sidecar against the pathfinding graph it claims "
            "to belong to (catalog_version/pathfinding_graph_version/node_ids "
            "agreement, structural invariants, prominence_version recomputation)"
        ),
    )
    validate_prominence.add_argument("--prominence", type=Path, required=True)
    validate_prominence.add_argument("--pathfinding-graph", type=Path, required=True)

    build_search_index = subparsers.add_parser(
        "build-search-index",
        help=(
            "build the public site-search index "
            "(apps/web/public/data/search/index.v1.json, graph-expansion "
            "Phase 1, plan section 7) -- a flat list of searchable albums "
            "and contributors, built entirely from two already-published "
            "artifacts (--catalog, --contributor-index); never a fresh "
            "corpus query, so this can run anywhere, including CI. Every "
            "entry's state is 'present' -- 'candidate' entries need "
            "catalog/candidates.v1.json, a Phase 3 dependency this doesn't "
            "have yet"
        ),
    )
    build_search_index.add_argument(
        "--catalog", type=Path, required=True, help="apps/web/public/data/catalog/albums.v1.json"
    )
    build_search_index.add_argument(
        "--contributor-index",
        type=Path,
        required=True,
        help="apps/web/public/data/contributors/index.v1.json",
    )
    build_search_index.add_argument("--output", type=Path, required=True)
    build_search_index.add_argument(
        "--generated-at",
        required=True,
        help="explicit ISO datetime for this build (never the wall clock)",
    )

    validate_search_index = subparsers.add_parser(
        "validate-search-index",
        help=(
            "validate a search index against the catalog and contributor "
            "index it claims to be built from (catalog_version/"
            "contributor_index_version agreement, every catalog album and "
            "every contributor indexed exactly once, search_index_version "
            "recomputation)"
        ),
    )
    validate_search_index.add_argument("--search-index", type=Path, required=True)
    validate_search_index.add_argument("--catalog", type=Path, required=True)
    validate_search_index.add_argument("--contributor-index", type=Path, required=True)

    build_album_credit_membership = subparsers.add_parser(
        "build-album-credit-membership",
        help=(
            "OPERATOR/coordination-host only: build the public album-credit-membership "
            "artifact (apps/web/public/data/albums/credit-membership.v1.json) -- the "
            "single canonical answer to 'who's credited on album X', reusing each "
            "catalog album's own main_release_id verbatim (ADR 0058). Needs the real "
            "one-hop working set with edges built (--onehop-root); never a Pi job"
        ),
    )
    build_album_credit_membership.add_argument("--onehop-root", type=Path, required=True)
    build_album_credit_membership.add_argument(
        "--catalog", type=Path, required=True, help="apps/web/public/data/catalog/albums.v1.json"
    )
    build_album_credit_membership.add_argument("--output", type=Path, required=True)
    build_album_credit_membership.add_argument("--memory-limit", default="3GB")
    build_album_credit_membership.add_argument("--threads", type=int, default=4)
    build_album_credit_membership.add_argument(
        "--generated-at",
        required=True,
        help="explicit ISO datetime for this build (never the wall clock)",
    )
    build_album_credit_membership.add_argument(
        "--quiet",
        action="store_true",
        help="suppress the coarse per-phase progress lines this otherwise prints to stderr",
    )

    validate_album_credit_membership = subparsers.add_parser(
        "validate-album-credit-membership",
        help=(
            "validate an album-credit-membership artifact against the canonical catalog "
            "it claims to belong to (catalog_version agreement, main_release_id "
            "agreement, album_credit_membership_version recomputation, no private/"
            "inference-implying data)"
        ),
    )
    validate_album_credit_membership.add_argument("--membership", type=Path, required=True)
    validate_album_credit_membership.add_argument("--catalog", type=Path, required=True)

    build_evidence_release_registry = subparsers.add_parser(
        "build-evidence-release-registry",
        help=(
            "OPERATOR/coordination-host only: build the public evidence-release registry "
            "(apps/web/public/data/evidence/release-registry.v1.json) -- a deduplicated "
            "lookup of every release id that can appear as evidence anywhere in the "
            "product (union of challenge.v3.json, routes/rounds.v1.json, and the "
            "pathfinding graph's evidence_release_ids). Needs the real one-hop working "
            "set (--onehop-root) to resolve release ids only reachable via the "
            "pathfinding graph; never a Pi job (ADR 0058)"
        ),
    )
    build_evidence_release_registry.add_argument("--onehop-root", type=Path, required=True)
    build_evidence_release_registry.add_argument(
        "--challenge", type=Path, required=True, help="apps/web/public/data/challenge.v3.json"
    )
    build_evidence_release_registry.add_argument(
        "--routes-rounds",
        type=Path,
        required=True,
        help="apps/web/public/data/routes/rounds.v1.json",
    )
    build_evidence_release_registry.add_argument(
        "--pathfinding-graph",
        type=Path,
        required=True,
        help=(
            "apps/web/public/data/pathfinding/graph.v4.json (v1/v2/v3 retired, ADR 0058/0068/0071)"
        ),
    )
    build_evidence_release_registry.add_argument(
        "--album-art",
        type=Path,
        required=True,
        help="apps/web/public/data/catalog/album-art.v1.json",
    )
    build_evidence_release_registry.add_argument(
        "--catalog", type=Path, required=True, help="apps/web/public/data/catalog/albums.v1.json"
    )
    build_evidence_release_registry.add_argument("--output", type=Path, required=True)
    build_evidence_release_registry.add_argument("--memory-limit", default="3GB")
    build_evidence_release_registry.add_argument("--threads", type=int, default=4)
    build_evidence_release_registry.add_argument(
        "--generated-at",
        required=True,
        help="explicit ISO datetime for this build (never the wall clock)",
    )

    validate_evidence_release_registry = subparsers.add_parser(
        "validate-evidence-release-registry",
        help=(
            "validate an evidence-release registry against the canonical catalog it "
            "claims to belong to (catalog_version agreement, parallel-array structural "
            "invariants, evidence_release_registry_version recomputation, cover-art "
            "hotlink host)"
        ),
    )
    validate_evidence_release_registry.add_argument("--registry", type=Path, required=True)
    validate_evidence_release_registry.add_argument("--catalog", type=Path, required=True)

    validate_public_artifacts = subparsers.add_parser(
        "validate-public-artifacts",
        help=(
            "validate the whole real public-artifact publication set in one pass -- "
            "catalog, album-art registry, Connection Guesser, daily manifest, Record "
            "Routes, the album-centered challenge -- against their individual contracts. "
            "Defaults to the real committed paths under apps/web/public/data/; every "
            "input is a committed public file, never private data, a token, or the home "
            "fleet. This is the CI gate that catches a defect in an already-committed "
            "artifact that no other check exercises (npm run check only validates the "
            "synthetic test fixture, not real published data)."
        ),
    )
    validate_public_artifacts.add_argument(
        "--catalog", type=Path, default=Path("apps/web/public/data/catalog/albums.v1.json")
    )
    validate_public_artifacts.add_argument(
        "--album-art", type=Path, default=Path("apps/web/public/data/catalog/album-art.v1.json")
    )
    validate_public_artifacts.add_argument(
        "--connection-universe",
        type=Path,
        default=Path("apps/web/public/data/game/universe.v1.json"),
    )
    validate_public_artifacts.add_argument(
        "--connection-rounds",
        type=Path,
        default=Path("apps/web/public/data/game/rounds.v1.json"),
    )
    validate_public_artifacts.add_argument(
        "--daily-manifest",
        type=Path,
        default=Path("apps/web/public/data/game/daily-manifest.v1.json"),
    )
    validate_public_artifacts.add_argument(
        "--routes-universe",
        type=Path,
        default=Path("apps/web/public/data/routes/universe.v1.json"),
    )
    validate_public_artifacts.add_argument(
        "--routes-rounds", type=Path, default=Path("apps/web/public/data/routes/rounds.v1.json")
    )
    validate_public_artifacts.add_argument(
        "--challenge", type=Path, default=Path("apps/web/public/data/challenge.v3.json")
    )
    validate_public_artifacts.add_argument(
        "--contributor-index",
        type=Path,
        default=Path("apps/web/public/data/contributors/index.v1.json"),
    )
    validate_public_artifacts.add_argument(
        "--album-hop-distances",
        type=Path,
        default=Path("apps/web/public/data/contributors/album-hop-distances.v1.json"),
    )
    validate_public_artifacts.add_argument(
        "--pathfinding-graph",
        type=Path,
        default=Path("apps/web/public/data/pathfinding/graph.v4.json"),
    )
    validate_public_artifacts.add_argument(
        "--prominence",
        type=Path,
        default=Path("apps/web/public/data/pathfinding/prominence.v1.json"),
    )
    validate_public_artifacts.add_argument(
        "--album-credit-membership",
        type=Path,
        default=Path("apps/web/public/data/albums/credit-membership.v1.json"),
    )
    validate_public_artifacts.add_argument(
        "--evidence-release-registry",
        type=Path,
        default=Path("apps/web/public/data/evidence/release-registry.v1.json"),
    )
    validate_public_artifacts.add_argument(
        "--search-index",
        type=Path,
        default=Path("apps/web/public/data/search/index.v1.json"),
    )
    validate_public_artifacts.add_argument(
        "--approved-pool",
        type=Path,
        default=Path("data/albums/approved-pool-v1.json"),
        help="the owner-approved album pool; the catalog's master set must equal it",
    )
    validate_public_artifacts.add_argument(
        "--daily-manifest-pin",
        type=Path,
        default=Path("data/integrity/daily-manifest-pin-v1.json"),
        help="the committed pin over already-played daily dates (Atlas F4a)",
    )
    validate_public_artifacts.add_argument(
        "--payload-budgets",
        type=Path,
        default=Path("data/integrity/payload-budgets-v1.json"),
        help="committed payload-size budgets checked against --data-root (Atlas F4b)",
    )
    validate_public_artifacts.add_argument(
        "--data-root", type=Path, default=Path("apps/web/public/data")
    )

    promote_collection = subparsers.add_parser(
        "promote-collection",
        help=(
            "OPERATOR-RUN, never automatic (ADR 0074): turn the review packet's private "
            "collection-selection export into a public Collection artifact over the committed "
            "catalog and graph.v4. Stages under local/ unless --publish-to is given."
        ),
    )
    promote_collection.add_argument("--selection", type=Path, required=True)
    promote_collection.add_argument("--study", type=Path, required=True)
    promote_collection.add_argument(
        "--catalog", type=Path, default=Path("apps/web/public/data/catalog/albums.v1.json")
    )
    promote_collection.add_argument(
        "--graph", type=Path, default=Path("apps/web/public/data/pathfinding/graph.v4.json")
    )
    promote_collection.add_argument("--collection-id", required=True)
    promote_collection.add_argument(
        "--approval",
        type=Path,
        required=True,
        help=(
            "the owner's PRIVATE approval file (kind collection-approval): cluster, exact "
            "ordered records, journey order, playable on/off -- see docs/REVIEW_PACKET.md"
        ),
    )
    promote_collection.add_argument("--title", default=None)
    promote_collection.add_argument("--intro", default=None)
    promote_collection.add_argument(
        "--text-file",
        type=Path,
        default=None,
        help="owner-written public text: JSON {title, intro, attribution?}",
    )
    promote_collection.add_argument("--generated-at", required=True)
    promote_collection.add_argument(
        "--output-dir", type=Path, default=Path("local/collections-staging")
    )
    promote_collection.add_argument(
        "--publish-to",
        type=Path,
        default=None,
        help="the public data root (apps/web/public/data); writes <root>/collections/",
    )

    diff_artifact_version = subparsers.add_parser(
        "diff-artifact-version",
        help=(
            "structurally diff two artifact JSON files -- the publication train's "
            "semantic-diff step (docs/PUBLIC_PRIVATE_BOUNDARY.md's pre-publication "
            "checklist), replacing a manual byte-for-byte diff against the prior "
            "committed file with a real command. Never fetches anything live -- both "
            "inputs are local paths, typically the currently-committed artifact and a "
            "freshly regenerated candidate."
        ),
    )
    diff_artifact_version.add_argument(
        "--old", type=Path, required=True, help="the currently-committed artifact"
    )
    diff_artifact_version.add_argument(
        "--new", type=Path, required=True, help="a freshly regenerated candidate artifact"
    )

    fetch_dataset_parser = subparsers.add_parser(
        "fetch-dataset",
        help="fetch and verify a served dataset into a local, disposable cache (ADR 0025)",
    )
    fetch_dataset_parser.add_argument(
        "--base-url", help="dataset root URL, e.g. http://host:8791/discogs/snapshot=20260601"
    )
    fetch_dataset_parser.add_argument("--dest", type=Path, required=True)
    fetch_dataset_parser.add_argument("--verify-only", action="store_true")
    fetch_dataset_parser.add_argument("--max-total-bytes", type=int, default=None)
    fetch_dataset_parser.add_argument("--headroom-bytes", type=int, default=1_000_000_000)
    fetch_dataset_parser.add_argument("--timeout", type=float, default=60.0)
    fetch_dataset_parser.add_argument("--overwrite", action="store_true")

    verify_dataset_parser = subparsers.add_parser(
        "verify-dataset", help="re-verify a local dataset cache against its own manifest.json"
    )
    verify_dataset_parser.add_argument("--dest", type=Path, required=True)

    export_snapshot = subparsers.add_parser(
        "export-graph-snapshot",
        help="export a materialized co-credit adjacency snapshot (see graph-snapshot-v1.md)",
    )
    export_snapshot.add_argument(
        "--dataset", type=Path, required=True, help="a parsed dataset root"
    )
    export_snapshot.add_argument("--output-root", type=Path, required=True)
    export_snapshot.add_argument("--max-artists-per-release", type=int, default=50)
    export_snapshot.add_argument("--memory-limit", default="1GB")
    export_snapshot.add_argument("--threads", type=int, default=2)
    export_snapshot.add_argument(
        "--temp-dir", type=Path, default=None, help="DuckDB spill directory"
    )
    export_snapshot.add_argument("--overwrite", action="store_true")

    import_cohort = subparsers.add_parser(
        "import-cohort-source",
        help=(
            "extract album candidates from a saved cohort-source HTML page "
            "(curated source ingestion; no live fetching)"
        ),
    )
    import_cohort.add_argument(
        "--input",
        type=Path,
        required=True,
        help="saved HTML file (never committed; keep under data/private/source-html/)",
    )
    import_cohort.add_argument("--output", type=Path, required=True)
    import_cohort.add_argument(
        "--source-url",
        required=True,
        help="URL the page was saved from; recorded as provenance only, never re-fetched",
    )
    import_cohort.add_argument("--source-title", required=True)
    import_cohort.add_argument("--saved-at", default=date.today().isoformat())
    import_cohort.add_argument("--operator-note", default="")

    resolve_cohort = subparsers.add_parser(
        "resolve-cohort",
        help="resolve extracted cohort candidates against a real parsed Discogs dataset",
    )
    resolve_cohort.add_argument(
        "--extracted", type=Path, required=True, help="album-cohort-extracted-v1.json"
    )
    resolve_cohort.add_argument(
        "--dataset", type=Path, required=True, help="a parsed dataset root (not one-hop)"
    )
    resolve_cohort.add_argument("--output", type=Path, required=True)
    resolve_cohort.add_argument("--memory-limit", default="1GB")
    resolve_cohort.add_argument("--threads", type=int, default=2)
    resolve_cohort.add_argument("--max-artists-per-release", type=int, default=50)
    resolve_cohort.add_argument(
        "--temp-dir", type=Path, default=None, help="DuckDB spill directory"
    )
    resolve_cohort.add_argument(
        "--max-workers",
        type=int,
        default=1,
        help="resolve candidates concurrently across this many DuckDB cursors; default 1 "
        "preserves the original sequential behavior",
    )

    score_connectivity = subparsers.add_parser(
        "score-cohort-connectivity",
        help="compute real graph paths between every pair of resolved cohort albums",
    )
    score_connectivity.add_argument(
        "--resolved", type=Path, required=True, help="album-cohort-resolved-v1.json"
    )
    score_connectivity.add_argument(
        "--dataset", type=Path, required=True, help="a one-hop dataset root"
    )
    score_connectivity.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="writes connectivity.json, playable-pairs.json, review-report.md here",
    )
    score_connectivity.add_argument("--max-hops", type=int, default=3)
    score_connectivity.add_argument(
        "--max-pairs",
        type=int,
        default=1000,
        help="abort with a clear message rather than silently sampling/truncating "
        "if the cohort's pair count would exceed this",
    )
    score_connectivity.add_argument("--memory-limit", default="1GB")
    score_connectivity.add_argument("--threads", type=int, default=2)
    score_connectivity.add_argument("--max-artists-per-release", type=int, default=50)
    score_connectivity.add_argument(
        "--temp-dir", type=Path, default=None, help="DuckDB spill directory"
    )
    score_connectivity.add_argument(
        "--release-format-policy",
        type=Path,
        default=None,
        help="local studio-album-v1 policy JSON; omit for legacy title-only scoring",
    )
    score_connectivity.add_argument(
        "--max-frontier-expansion",
        type=int,
        default=300,
        help="degree threshold above which an artist is excluded from BFS expansion "
        "(still reachable as a target, and never applied to a cohort seed itself); "
        "with reach scoring (ADR 0033) this bounds time, not memory, so it can be "
        "raised per cohort/dataset. Since ADR 0035 this is an artist's exact "
        "credit_edges degree, not the old credit-row proxy, so equivalent caps are "
        "much smaller -- Pink Floyd's degree is 540, Stevie Wonder's 4,844",
    )
    score_connectivity.add_argument(
        "--pair-timeout-seconds",
        type=float,
        default=30.0,
        help="wall-clock budget for each cohort artist's own reach expansion; on timeout "
        "every pair needing that artist's search is reported status=skipped rather "
        "than hanging or guessing; real hub-heavy cohorts need 120-180 (see "
        "docs/OPERATOR_SETUP.md)",
    )
    score_connectivity.add_argument(
        "--max-workers",
        type=int,
        default=1,
        help="accepted for compatibility; local scoring now runs inside DuckDB where "
        "--threads is the effective parallelism lever (ADR 0033)",
    )
    score_connectivity.add_argument(
        "--max-reach-rows",
        type=int,
        default=2_000_000,
        help="per-seed bound on materialized reach rows; a seed exceeding it is reported "
        "skipped/reach_too_large rather than ground on (worst real seed measured "
        "445k rows at depth 2)",
    )
    score_connectivity.add_argument(
        "--skip-preflight",
        action="store_true",
        help="skip the MemAvailable check that refuses a --memory-limit above half of "
        "this host's available RAM (the measured swap-death mode of a real run)",
    )

    promote_cohort = subparsers.add_parser(
        "promote-playable-cohort",
        help="promote a human-reviewed selection of connectivity pairs into a small, "
        "public playable-cohort artifact",
    )
    promote_cohort.add_argument(
        "--resolved", type=Path, required=True, help="album-cohort-resolved-v1.json"
    )
    promote_cohort.add_argument(
        "--connectivity", type=Path, required=True, help="album-cohort-connectivity-v1.json"
    )
    promote_cohort.add_argument(
        "--selection",
        type=Path,
        required=True,
        help="operator-authored selection file naming approved pairs (private-only, "
        "conventionally under data/private/cohort-review/)",
    )
    promote_cohort.add_argument(
        "--cohort-id", required=True, help="stable identifier for this cohort"
    )
    promote_cohort.add_argument("--output", type=Path, required=True)

    validate_playable = subparsers.add_parser(
        "validate-playable-cohort", help="validate a playable-cohort-v1 artifact"
    )
    validate_playable.add_argument("--input", type=Path, required=True)

    validate_connectivity_parser = subparsers.add_parser(
        "validate-connectivity", help="validate an album-cohort-connectivity-v1 artifact"
    )
    validate_connectivity_parser.add_argument("--input", type=Path, required=True)

    draft_review = subparsers.add_parser(
        "draft-cohort-review",
        help="draft a private selection-file template from connectivity.json for human "
        "review (never pre-approves anything)",
    )
    draft_review.add_argument(
        "--connectivity", type=Path, required=True, help="album-cohort-connectivity-v1.json"
    )
    draft_review.add_argument("--output", type=Path, required=True)

    editorial_review = subparsers.add_parser(
        "draft-cohort-editorial-review",
        help="write a local suggestions-only editorial packet from scored cohort artifacts",
    )
    editorial_review.add_argument("--resolved", type=Path, required=True)
    editorial_review.add_argument("--connectivity", type=Path, required=True)
    editorial_review.add_argument("--output-json", type=Path, required=True)
    editorial_review.add_argument("--output-markdown", type=Path, required=True)
    editorial_review.add_argument(
        "--api-cache-dir", type=Path, default=Path("data/private/discogs-api-cache")
    )
    editorial_review.add_argument(
        "--enrich-images",
        action="store_true",
        help=(
            "explicitly fetch missing release metadata into the private API cache "
            "before writing hotlinks"
        ),
    )
    editorial_review.add_argument("--request-delay", type=float, default=1.1)
    editorial_review.add_argument(
        "--dataset",
        type=Path,
        help=(
            "one-hop dataset root; when given, every hop is explained with its "
            "release title, the shared recording, and each artist's credited role, "
            "so a curator can judge a connection without opening Discogs"
        ),
    )

    status = subparsers.add_parser(
        "cohort-pipeline-status",
        help=(
            "read-only status summary for a cohort rehearsal; prints the next action, runs nothing"
        ),
    )
    status.add_argument("--source-id", required=True)
    status.add_argument(
        "--analysis-dir",
        type=Path,
        default=None,
        help="analysis root (default: local/analysis/cohorts/<source-id>)",
    )
    status.add_argument(
        "--review-dir",
        type=Path,
        default=Path("data/private/cohort-review"),
        help="private review directory (default: data/private/cohort-review)",
    )
    status.add_argument(
        "--promoted-artifact",
        type=Path,
        default=None,
        help="promoted cohort artifact (default: data/albums/cohorts/<source-id>-playable-v1.json)",
    )
    status.add_argument(
        "--web-manifest",
        type=Path,
        default=Path("apps/web/public/data/cohorts/index.json"),
        help="web manifest (default: apps/web/public/data/cohorts/index.json)",
    )
    status.add_argument(
        "--web-import-map",
        type=Path,
        default=Path("apps/web/src/data/cohortArtifacts.ts"),
        help="static web import map (default: apps/web/src/data/cohortArtifacts.ts)",
    )
    status.add_argument(
        "--jobs-dir",
        type=Path,
        default=Path("local/jobs"),
        help="optional Pi job-record directory (default: local/jobs)",
    )
    status.add_argument(
        "--json", action="store_true", help="print the machine-readable report instead of text"
    )

    preflight = subparsers.add_parser(
        "cohort-pipeline-preflight",
        help="read-only readiness check for a real cohort rehearsal; prints the exact "
        "next commands, runs nothing",
    )
    preflight.add_argument("--source-id", required=True)
    preflight.add_argument(
        "--source-html", type=Path, required=True, help="the operator's manually saved page"
    )
    preflight.add_argument(
        "--parsed-dataset", type=Path, required=True, help="a parsed dataset root (not one-hop)"
    )
    preflight.add_argument(
        "--onehop-dataset", type=Path, required=True, help="a one-hop dataset root"
    )
    preflight.add_argument(
        "--source-url", required=True, help="URL the page was saved from; provenance only"
    )
    preflight.add_argument("--source-title", required=True)
    preflight.add_argument(
        "--json", action="store_true", help="print the machine-readable report instead of text"
    )
    from .round_runner import register_round_parser

    register_round_parser(subparsers)
    from .theme_supply_cli import register_theme_supply_parsers

    register_theme_supply_parsers(subparsers)
    return parser


def _load_published_collections(data_root: Path) -> dict[str, Any] | None:
    """The published Collections (ADR 0074) under `<data_root>/collections/`:
    `None` when the directory does not exist (nothing published, which is
    valid). Every entry is accounted for (see `load_collections_directory`)."""
    from networked_players_contracts.collection import load_collections_directory

    return load_collections_directory(data_root / "collections")


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "round":
        from .round_runner import round_main

        return round_main(args)
    if args.command in (
        "validate-round-seed-spec",
        "build-theme-candidates",
        "build-rewiden-seed",
    ):
        from .theme_supply_cli import run_theme_supply_command

        return run_theme_supply_command(args)
    if args.command == "manifest":
        kwargs = {}
        if args.base_url:
            kwargs["base_url"] = args.base_url
        manifest = build_manifest(
            args.snapshot,
            terms_reviewed_at=args.terms_reviewed_at,
            **kwargs,
        )
        manifest.write(args.output)
        print(args.output)
        return 0

    if args.command == "download":
        manifest = SnapshotManifest.read(args.manifest)
        item = manifest.object_for(DumpKind(args.kind))
        result = download_file(
            item.url,
            args.raw_dir / manifest.snapshot_date / item.filename,
            expected_size=item.size_bytes,
            expected_sha256=item.sha256,
        )
        item.size_bytes = result.size_bytes
        item.sha256 = result.sha256
        item.etag = result.etag
        item.downloaded_at = datetime.now(UTC).isoformat()
        manifest.write(args.manifest)
        print(json.dumps({"path": str(result.path), "sha256": result.sha256}, indent=2))
        return 0

    if args.command == "parse-releases":
        import sys

        from .discogs.parquet import parse_release_dump
        from .discogs.resume import ResumeRefused

        try:
            dataset_manifest = parse_release_dump(
                args.input,
                args.output_root,
                snapshot_date=args.snapshot,
                source_url=args.source_url,
                chunk_releases=args.chunk_releases,
                max_releases=args.max_releases,
                overwrite=args.overwrite,
                resume=args.resume,
                input_manifest=args.input_manifest,
            )
        except ResumeRefused as error:
            print(f"parse-releases refused: {error}", file=sys.stderr)
            return 2
        print(json.dumps(dataset_manifest, indent=2, sort_keys=True))
        return 0

    if args.command == "parse-masters":
        from .discogs.masters import iter_masters
        from .discogs.parquet import write_master_dataset

        master_records = iter_masters(
            args.input,
            snapshot_date=args.snapshot,
            source_url=args.source_url,
            max_masters=args.max_masters,
        )
        masters_manifest = write_master_dataset(
            master_records,
            args.output_root,
            snapshot_date=args.snapshot,
            source_url=args.source_url,
            chunk_masters=args.chunk_masters,
            overwrite=args.overwrite,
        )
        print(json.dumps(masters_manifest, indent=2, sort_keys=True))
        return 0

    if args.command == "parse-artist-relations":
        from .discogs.artists import iter_artist_relations
        from .discogs.parquet import write_artist_relations_dataset

        relation_records = iter_artist_relations(
            args.input,
            snapshot_date=args.snapshot,
            source_url=args.source_url,
            max_artists=args.max_artists,
        )
        relations_manifest = write_artist_relations_dataset(
            relation_records,
            args.output_root,
            snapshot_date=args.snapshot,
            source_url=args.source_url,
            chunk_artists=args.chunk_artists,
            overwrite=args.overwrite,
        )
        print(json.dumps(relations_manifest, indent=2, sort_keys=True))
        return 0

    if args.command == "build-artist-family-exclusions":
        from .discogs.artist_family import (
            build_artist_family_exclusions,
            write_artist_family_exclusions,
        )

        artist_ids = json.loads(args.artist_ids_file.read_text())
        exclusions = build_artist_family_exclusions(
            args.dataset, artist_ids=artist_ids, snapshot_date=args.snapshot
        )
        write_artist_family_exclusions(exclusions, args.output)
        print(
            json.dumps(
                {"output": str(args.output), "entry_count": len(exclusions["entries"])},
                indent=2,
                sort_keys=True,
            )
        )
        return 0

    if args.command == "validate":
        from .discogs.validation import validate_dataset

        print(json.dumps(validate_dataset(args.dataset), indent=2, sort_keys=True))
        return 0

    if args.command == "validate-masters":
        from .discogs.validation import validate_master_dataset

        print(json.dumps(validate_master_dataset(args.dataset), indent=2, sort_keys=True))
        return 0

    if args.command == "classify-release-formats":
        from .discogs.release_format_policy import (
            build_release_format_policy,
            write_release_format_policy,
        )

        policy = build_release_format_policy(
            args.dataset,
            policy_name=args.policy,
            release_ids=(
                None if args.release_ids is None else json.loads(args.release_ids.read_text())
            ),
            master_ids=(
                None if args.master_ids is None else json.loads(args.master_ids.read_text())
            ),
            memory_limit=args.memory_limit,
            threads=args.threads,
        )
        write_release_format_policy(policy, args.output)
        counts: dict[str, int] = {}
        for item in policy["classifications"]:
            counts[item["decision"]] = counts.get(item["decision"], 0) + 1
        print(json.dumps({"output": str(args.output), "counts": counts}, indent=2, sort_keys=True))
        return 0

    if args.command == "compare-release-format-policy":
        from .discogs.release_format_policy import build_format_policy_shadow_report

        policy = json.loads(args.policy.read_text())
        report = build_format_policy_shadow_report(args.dataset, policy)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
        print(json.dumps({"output": str(args.output), "counts": report["counts"]}, indent=2))
        return 0

    if args.command == "classify-roles":
        from networked_players_graph_core.role_taxonomy import (
            corpus_coverage_report_from_dataset,
        )

        report = corpus_coverage_report_from_dataset(args.dataset, top_unknown=args.top_unknown)
        if args.output is not None:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0

    if args.command == "build-release-format-scoring-index":
        from .discogs.release_format_policy import (
            build_release_format_scoring_index,
            write_release_format_scoring_index,
        )

        index = build_release_format_scoring_index(json.loads(args.policy.read_text()))
        write_release_format_scoring_index(index, args.output)
        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "allowed_release_count": index["allowed_release_count"],
                },
                indent=2,
            )
        )
        return 0

    if args.command == "import-seed":
        from .discogs.seed import import_seed_csv

        seed = import_seed_csv(args.input, source=args.source)
        seed.write(args.output)
        payload = {"path": str(args.output), "release_id_count": len(seed.release_ids)}
        print(json.dumps(payload, indent=2))
        return 0

    if args.command == "expand-one-hop":
        from .discogs.onehop import expand_one_hop

        onehop_manifest = expand_one_hop(
            args.seed,
            args.dataset,
            args.output_root,
            additional_seed_path=args.additional_seed,
            memory_limit=args.memory_limit,
            threads=args.threads,
            temp_dir=args.temp_dir,
            max_retained_releases=args.max_retained_releases,
            overwrite=args.overwrite,
            quiet=args.quiet,
        )
        print(json.dumps(onehop_manifest, indent=2, sort_keys=True))
        return 0

    if args.command == "build-scoring-corpus":
        from .discogs.scoring_corpus import build_scoring_corpus

        _require_local_only_output(
            args.output_root,
            command="build-scoring-corpus",
            why="the corpus embeds full-corpus rows for private candidate pools",
        )
        scoring_manifest = build_scoring_corpus(
            args.onehop_root,
            args.full_root,
            args.masters_root,
            args.candidates,
            args.output_root,
            memory_limit=args.memory_limit,
            threads=args.threads,
            overwrite=args.overwrite,
            quiet=args.quiet,
        )
        print(json.dumps(scoring_manifest, indent=2, sort_keys=True))
        return 0

    if args.command == "resolve-editorial-albums":
        from networked_players_graph_core.editorial_seed import (
            EDITORIAL_SEED_KIND,
            EDITORIAL_SEED_SCHEMA_VERSION,
            editorial_seed_failures,
            resolve_editorial_albums,
        )
        from networked_players_graph_core.graph import CreditGraph

        from .discogs.release_format_policy import load_master_exclusions

        source_manifest = json.loads((args.dataset / "manifest.json").read_text())
        snapshot_date = str(source_manifest["snapshot_date"])

        # Both auxiliary inputs are optional here (unlike build-public-album-
        # catalog, where they're required and this same cross-check already
        # applies) -- but "optional" must not mean "unchecked when given."
        # Stale masters can silently change the emitted main release, title,
        # year, or genre decision; stale exclusions can reject the wrong IDs.
        # Fail closed exactly like the required-input path does, rather than
        # trusting whatever snapshot happens to be sitting at the given path.
        if args.masters_root is not None:
            masters_manifest_path = args.masters_root / "manifest.json"
            if not masters_manifest_path.is_file():
                raise ValueError(
                    f"--masters-root manifest is required and must exist: "
                    f"{masters_manifest_path} not found."
                )
            masters_snapshot = str(
                json.loads(masters_manifest_path.read_text()).get("snapshot_date") or ""
            )
            if not masters_snapshot or masters_snapshot != snapshot_date:
                raise ValueError(
                    f"--masters-root snapshot_date {masters_snapshot!r} does not match "
                    f"--dataset snapshot_date {snapshot_date!r} -- mismatched-snapshot "
                    "inputs refused"
                )

        editorial_exclusions: frozenset[int] = frozenset()
        if args.studio_album_exclusions is not None:
            exclusions_payload = json.loads(args.studio_album_exclusions.read_text())
            exclusions_snapshot = str(exclusions_payload.get("snapshot_date") or "")
            if not exclusions_snapshot or exclusions_snapshot != snapshot_date:
                raise ValueError(
                    f"--studio-album-exclusions snapshot_date {exclusions_snapshot!r} does "
                    f"not match --dataset snapshot_date {snapshot_date!r} -- "
                    "mismatched-snapshot inputs refused"
                )
            editorial_exclusions = load_master_exclusions(args.studio_album_exclusions)

        queries = json.loads(args.queries.read_text())["queries"]

        with CreditGraph.open(
            args.dataset,
            memory_limit=args.memory_limit,
            threads=args.threads,
            build_edges=False,
        ) as graph:
            if args.masters_root is not None:
                graph.attach_masters(args.masters_root)
            resolution = resolve_editorial_albums(
                graph, queries, master_exclusions=editorial_exclusions
            )

        # Never publish the `eligibility` diagnostic dict: it belongs in the
        # console summary and the optional --unresolved-output, not the
        # committed contract, which promises exactly the documented key set
        # (data/contracts/editorial-seed-v1.md) -- policy re-applies at build
        # time regardless of what this command already observed.
        published_albums = [
            {key: value for key, value in album.items() if key != "eligibility"}
            for album in resolution["resolved"]
        ]
        payload = {
            "schema_version": EDITORIAL_SEED_SCHEMA_VERSION,
            "kind": EDITORIAL_SEED_KIND,
            "snapshot_date": snapshot_date,
            "generated_by": f"networked-players-catalog resolve-editorial-albums {__version__}",
            "generated_at": datetime.now(UTC).isoformat(),
            "note": args.note,
            "albums": published_albums,
        }
        failures = editorial_seed_failures(payload)
        if failures:
            raise ValueError(f"refusing to write an invalid editorial seed: {failures}")
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")

        if args.unresolved_output is not None:
            args.unresolved_output.parent.mkdir(parents=True, exist_ok=True)
            args.unresolved_output.write_text(
                json.dumps({"unresolved": resolution["unresolved"]}, indent=2, sort_keys=True)
                + "\n"
            )

        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "resolved_count": len(resolution["resolved"]),
                    "unresolved_count": len(resolution["unresolved"]),
                },
                indent=2,
            )
        )
        return 0

    if args.command == "build-demo-challenge":
        import sys

        from .discogs.api_client import ApiClient, ReleaseCache, fetch_releases, load_token
        from .discogs.demo_challenge import build_challenge, parse_api_release
        from .discogs.seed import SeedManifest

        seed = SeedManifest.read(args.seed)
        client = ApiClient(token=load_token(), request_delay_seconds=args.request_delay)
        cache = ReleaseCache(args.cache_dir)

        def _progress(index: int, total: int, from_cache: bool) -> None:
            print(f"[{index}/{total}] {'cache' if from_cache else 'fetch'}", file=sys.stderr)

        raw = fetch_releases(seed.release_ids, client=client, cache=cache, on_progress=_progress)
        releases_by_id = {
            rid: parse_api_release(payload, snapshot_date=args.snapshot)
            for rid, payload in raw.items()
        }

        challenge = build_challenge(
            releases_by_id,
            snapshot_date=args.snapshot,
            generated_by=f"networked-players-catalog build-demo-challenge {__version__}",
            max_paths=args.max_paths,
            seed_count=args.seed_artists,
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(challenge, indent=2) + "\n")
        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "releases_fetched": len(raw),
                    "releases_published": len(challenge["releases"]),
                    "paths_published": len(challenge["paths"]),
                },
                indent=2,
            )
        )
        return 0

    if args.command == "build-challenge-from-dump":
        import sys

        from networked_players_graph_core.challenge import (
            build_challenge_v2,
            build_challenge_v2_from_matched,
            carry_forward_scope_outcomes,
            resolved_album_from_dict,
            stamp_challenge_version,
            validate_challenge,
        )
        from networked_players_graph_core.graph import CreditGraph

        onehop_manifest_path = args.onehop_root / "manifest.json"
        onehop_manifest = json.loads(onehop_manifest_path.read_text())
        # Prefer the dataset's own top-level snapshot_date -- always present
        # and, for a format-migrated dataset (e.g. discogs-onehop-v3), the
        # only one present; expansion.source_snapshot_date is kept as a
        # fallback for older manifests that predate this preference.
        snapshot_date = str(
            onehop_manifest.get("snapshot_date")
            or onehop_manifest["expansion"]["source_snapshot_date"]
        )
        albums_payload = json.loads(args.albums.read_text())
        albums = albums_payload["albums"]
        # An ID-resolved album (e.g. build-album-catalog's output) carries
        # artist_id directly; re-matching it by name string would reopen the
        # exact collision risk resolving it once already closed.
        albums_are_resolved = bool(albums) and "artist_id" in albums[0]
        catalog_version = albums_payload.get("catalog_version") if albums_are_resolved else None
        # Two paths per album: with the stratified pair order, the first
        # N-1 candidates touch every album once and the next N-2 touch each
        # again, so 2N is the smallest budget that gives every album more
        # than a single path even when a few candidate searches come back
        # empty. A fixed number (the old default was 12) cannot track the
        # catalog as it grows.
        # Previously published artist pairs, kept at the front of the candidate
        # order so the paths they document stay documented -- the ADR 0048
        # addendum's real guarantee (a published path ENDPOINT persists), not
        # total contributor-index membership, which is explicitly allowed to
        # churn. Measured on the real Round 1 rebuild before this existed:
        # 112 of 530 contributor pages would have 404'd.
        carry_forward_artist_pairs: frozenset[tuple[int, int]] = frozenset()
        challenge_previous_block = None
        challenge_previous_label = None
        previous = None
        if args.carry_forward_challenge is not None:
            previous = json.loads(args.carry_forward_challenge.read_text())
            carry_forward_artist_pairs = frozenset(
                (
                    min(int(p["from_artist_id"]), int(p["to_artist_id"])),
                    max(int(p["from_artist_id"]), int(p["to_artist_id"])),
                )
                for p in previous.get("paths", [])
                if p.get("from_artist_id") is not None and p.get("to_artist_id") is not None
            )
            # The same file already in hand also records what that build ran
            # with -- no second flag, and therefore no way for two previous
            # artifacts to disagree.
            challenge_previous_block = read_previous_build_parameters(
                previous, flag="--carry-forward-challenge", at="provenance"
            )
            challenge_previous_label = str(args.carry_forward_challenge)

        challenge_resolved = resolve_build_parameters(
            supplied={
                "max_hops": args.max_hops,
                "max_frontier_expansion": args.max_frontier_expansion,
            },
            previous=challenge_previous_block,
            defaults=CHALLENGE_DEFAULT_BUILD_PARAMETERS,
        )

        # Two paths per album normally. When carrying pairs forward, the budget
        # must additionally cover them or the carry-forward silently does
        # nothing: every album's first pair is protected ahead of the carried
        # set, so the floor is one-per-album PLUS the carried pairs.
        derived_max_paths_floor = max(
            2 * len(albums), len(albums) + len(carry_forward_artist_pairs)
        )
        max_paths_source = "derived"
        if args.max_paths is not None:
            max_paths = args.max_paths
            max_paths_source = "cli"
            if max_paths < derived_max_paths_floor:
                print(
                    f"  WARNING: --max-paths {max_paths} is below this catalog's own floor of "
                    f"{derived_max_paths_floor} ({len(albums)} albums + "
                    f"{len(carry_forward_artist_pairs)} carried pairs) -- some albums or "
                    "carried pairs will go undocumented",
                    file=sys.stderr,
                )
        elif challenge_previous_block is not None and "max_paths" in challenge_previous_block:
            # A raw inherited value from a SMALLER catalog would silently
            # under-provision the budget -- a fresh instance of the same
            # failure class. Treat it as a floor contribution, never a
            # replacement.
            inherited_max_paths = int(challenge_previous_block["max_paths"])
            max_paths = max(derived_max_paths_floor, inherited_max_paths)
            max_paths_source = (
                "inherited" if max_paths == inherited_max_paths else "inherited, raised to floor"
            )
        else:
            max_paths = derived_max_paths_floor

        print(
            format_build_parameters_report(
                challenge_resolved,
                command="build-challenge-from-dump",
                previous_label=challenge_previous_label,
            ),
            file=sys.stderr,
        )
        print(f"  max_paths  {max_paths!r} ({max_paths_source})", file=sys.stderr)

        is_family_excluded: Callable[[int, int], bool] | None = None
        if args.artist_family_exclusions is not None:
            from .discogs.artist_family import is_family_excluded_pair

            exclusions = json.loads(args.artist_family_exclusions.read_text())

            def is_family_excluded(a: int, b: int) -> bool:
                return is_family_excluded_pair(a, b, exclusions)

        allowed_release_ids = None
        if args.release_format_policy is not None:
            policy_payload = json.loads(args.release_format_policy.read_text())
            allowed_release_ids = frozenset(policy_payload["allowed_release_ids"])

        from .discogs.release_format_policy import load_master_exclusions

        master_exclusions = load_master_exclusions(args.studio_album_exclusions)

        with CreditGraph.open(
            args.onehop_root,
            memory_limit=args.memory_limit,
            threads=args.threads,
            max_artists_per_release=args.max_artists_per_release,
        ) as graph:
            if args.masters_root is not None:
                graph.attach_masters(args.masters_root)

            # The resolved value may already be None -- an INHERITED null,
            # meaning a previous build deliberately disabled the bound (the
            # runbook passes `--max-frontier-expansion 0`, which stamps null).
            # Only a real int gets the "0 or negative disables" conversion;
            # None passes straight through rather than being re-defaulted.
            resolved_frontier = challenge_resolved["max_frontier_expansion"].value
            max_frontier_expansion = (
                None
                if resolved_frontier is None or resolved_frontier <= 0
                else int(resolved_frontier)
            )
            resolved_max_hops = int(challenge_resolved["max_hops"].value)
            if albums_are_resolved:
                matched = [resolved_album_from_dict(a) for a in albums]
                if allowed_release_ids is not None:
                    # Defense in depth: assemble_album_catalog already gated
                    # these, but never trust an upstream artifact blindly.
                    matched = [m for m in matched if m.main_release_id in allowed_release_ids]
                if master_exclusions:
                    matched = [m for m in matched if m.master_id not in master_exclusions]
                artifact, report = build_challenge_v2_from_matched(
                    graph,
                    matched,
                    [],
                    snapshot_date=snapshot_date,
                    generated_by=(
                        f"networked-players-catalog build-challenge-from-dump {__version__}"
                    ),
                    max_paths=max_paths,
                    carry_forward_artist_pairs=carry_forward_artist_pairs,
                    # The graph builder's own source: every catalog album's
                    # primary artist, BEFORE the defence-in-depth filters above.
                    seed_artist_ids=frozenset(int(a["artist_id"]) for a in albums),
                    max_hops=resolved_max_hops,
                    max_workers=args.max_workers,
                    is_family_excluded=is_family_excluded,
                    max_frontier_expansion=max_frontier_expansion,
                    catalog_version=catalog_version,
                    in_memory=args.in_memory_search,
                    quiet=args.quiet,
                )
            else:
                artifact, report = build_challenge_v2(
                    graph,
                    albums,
                    snapshot_date=snapshot_date,
                    generated_by=(
                        f"networked-players-catalog build-challenge-from-dump {__version__}"
                    ),
                    max_paths=max_paths,
                    carry_forward_artist_pairs=carry_forward_artist_pairs,
                    max_hops=resolved_max_hops,
                    max_workers=args.max_workers,
                    is_family_excluded=is_family_excluded,
                    allowed_release_ids=allowed_release_ids,
                    master_exclusions=master_exclusions,
                    max_frontier_expansion=max_frontier_expansion,
                    in_memory=args.in_memory_search,
                    quiet=args.quiet,
                )

        if args.enrich_images:
            from .discogs.album_art import enrich_challenge_albums
            from .discogs.api_client import ApiClient, ReleaseCache, load_token

            client = ApiClient(token=load_token(), request_delay_seconds=args.request_delay)
            cache = ReleaseCache(args.cache_dir)
            report["albums_enriched"] = enrich_challenge_albums(
                artifact, client=client, cache=cache
            )
            # Enrichment edits published content (`cover_image`), so the
            # content version must be recomputed after it, not before.
            stamp_challenge_version(artifact)

        validate_challenge(artifact)
        if previous is not None:
            report["carry_forward_scope"] = carry_forward_scope_outcomes(
                previous,
                artifact,
                frozenset(
                    int(a["artist_id"])
                    for a in (albums if albums_are_resolved else artifact["albums"])
                ),
            )
            print(
                f"  carry-forward scope audit: {report['carry_forward_scope']}",
                file=sys.stderr,
            )
        if args.verify_hops_against_graph is not None:
            from networked_players_contracts import challenge_hops_missing_from_graph

            hop_failures = challenge_hops_missing_from_graph(
                artifact, json.loads(args.verify_hops_against_graph.read_text())
            )
            if hop_failures:
                print(
                    f"ERROR: {len(hop_failures)} challenge hop(s) are not edges of "
                    f"{args.verify_hops_against_graph}:",
                    file=sys.stderr,
                )
                for failure in hop_failures[:20]:
                    print(f"  {failure}", file=sys.stderr)
                return 1
            report["hops_verified_against_graph"] = str(args.verify_hops_against_graph)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(artifact, indent=2) + "\n")
        print(
            f"Wrote {args.output}. Before publishing, walk the prepublish checklist in "
            "docs/PUBLIC_PRIVATE_BOUNDARY.md -- validate_challenge() checks structure and "
            "known leak patterns, not editorial judgment.",
            file=sys.stderr,
        )
        parameters = build_parameters_summary(challenge_resolved)
        # The artifact records the normalized limit (0 means none, stamped null).
        parameters["max_frontier_expansion"]["value"] = max_frontier_expansion
        report["build_parameters"] = {
            **parameters,
            "max_paths": {"value": max_paths, "source": max_paths_source},
        }
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0

    if args.command == "check-challenge-hops-in-graph":
        from networked_players_contracts import challenge_hops_missing_from_graph

        hop_failures = challenge_hops_missing_from_graph(
            json.loads(args.challenge.read_text()),
            json.loads(args.pathfinding_graph.read_text()),
        )
        print(json.dumps({"ok": not hop_failures, "failures": hop_failures}, indent=2))
        return 1 if hop_failures else 0

    if args.command == "validate-challenge":
        from networked_players_graph_core.challenge import validate_challenge

        challenge_artifact = json.loads(args.input.read_text())
        validate_challenge(challenge_artifact)
        print(json.dumps({"ok": True}, indent=2))
        return 0

    if args.command == "build-rounds-from-dump":
        from networked_players_graph_core.challenge import match_albums, resolved_album_from_dict
        from networked_players_graph_core.graph import CreditGraph
        from networked_players_graph_core.rounds import build_rounds_v1, validate_rounds_artifact
        from networked_players_graph_core.rounds_generator import generate_round_pool

        onehop_manifest = json.loads((args.onehop_root / "manifest.json").read_text())
        # Prefer the dataset's own top-level snapshot_date -- always present
        # and, for a format-migrated dataset (e.g. discogs-onehop-v3), the
        # only one present; expansion.source_snapshot_date is kept as a
        # fallback for older manifests that predate this preference.
        snapshot_date = str(
            onehop_manifest.get("snapshot_date")
            or onehop_manifest["expansion"]["source_snapshot_date"]
        )
        albums = json.loads(args.albums.read_text())["albums"]
        albums_are_resolved = bool(albums) and "artist_id" in albums[0]

        rounds_is_family_excluded: Callable[[int, int], bool] | None = None
        if args.artist_family_exclusions is not None:
            from .discogs.artist_family import is_family_excluded_pair

            rounds_exclusions = json.loads(args.artist_family_exclusions.read_text())

            def rounds_is_family_excluded(a: int, b: int) -> bool:
                return is_family_excluded_pair(a, b, rounds_exclusions)

        allowed_release_ids = None
        if args.release_format_policy is not None:
            policy_payload = json.loads(args.release_format_policy.read_text())
            allowed_release_ids = frozenset(policy_payload["allowed_release_ids"])

        from .discogs.release_format_policy import load_master_exclusions

        master_exclusions = load_master_exclusions(args.studio_album_exclusions)

        with CreditGraph.open(
            args.onehop_root,
            memory_limit=args.memory_limit,
            threads=args.threads,
            max_artists_per_release=args.max_artists_per_release,
        ) as graph:
            if args.masters_root is not None:
                graph.attach_masters(args.masters_root)

            if albums_are_resolved:
                matched = [resolved_album_from_dict(a) for a in albums]
                if allowed_release_ids is not None:
                    # Defense in depth: assemble_album_catalog already gated
                    # these, but never trust an upstream artifact blindly.
                    matched = [m for m in matched if m.main_release_id in allowed_release_ids]
                if master_exclusions:
                    matched = [m for m in matched if m.master_id not in master_exclusions]
                missed: list[dict[str, str]] = []
            else:
                matched, missed = match_albums(
                    graph,
                    albums,
                    allowed_release_ids=allowed_release_ids,
                    master_exclusions=master_exclusions,
                )
            if len(matched) < 2:
                raise ValueError(
                    f"only {len(matched)} album(s) matched with distinct artists "
                    "(need at least 2); widen the album list or check the snapshot"
                )

            rounds_json, diagnostics = generate_round_pool(
                graph,
                matched,
                one_hop_target=args.one_hop_target,
                two_hop_target=args.two_hop_target,
                is_family_excluded=rounds_is_family_excluded,
                allowed_release_ids=allowed_release_ids,
                max_endpoint_share=args.max_endpoint_share,
                max_bridge_share=args.max_bridge_share,
            )
            if not rounds_json:
                raise ValueError("no eligible rounds were found between any matched albums")

            universe, rounds = build_rounds_v1(
                graph,
                matched,
                rounds_json,
                snapshot_date=snapshot_date,
                generated_by=f"networked-players-catalog build-rounds-from-dump {__version__}",
                pool_version=args.pool_version,
            )

        validate_rounds_artifact(universe, rounds)
        args.output_universe.parent.mkdir(parents=True, exist_ok=True)
        args.output_rounds.parent.mkdir(parents=True, exist_ok=True)
        args.output_universe.write_text(json.dumps(universe, indent=2) + "\n")
        args.output_rounds.write_text(json.dumps(rounds, indent=2) + "\n")
        print(
            json.dumps(
                {
                    "output_universe": str(args.output_universe),
                    "output_rounds": str(args.output_rounds),
                    "albums_matched": len(matched),
                    "albums_missed": len(missed),
                    "diagnostics": diagnostics,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0

    if args.command == "validate-rounds":
        from networked_players_graph_core.rounds import validate_rounds_artifact

        universe = json.loads(args.universe.read_text())
        rounds = json.loads(args.rounds.read_text())
        validate_rounds_artifact(universe, rounds)
        print(json.dumps({"ok": True}, indent=2))
        return 0

    if args.command == "build-connection-rounds":
        import sys

        from networked_players_graph_core.connection_rounds import (
            build_connection_universe_and_rounds,
            generate_connection_round_pool,
            validate_connection_rounds_artifact,
        )
        from networked_players_graph_core.graph import CreditGraph

        catalog = json.loads(args.albums.read_text())
        albums = catalog["albums"]
        snapshot_date = catalog["snapshot_date"]
        catalog_version = catalog["catalog_version"]

        # Resolve build parameters BEFORE opening the graph (same ordering
        # and semantics as build-record-routes), so a malformed previous
        # artifact fails in a second rather than after a long scan.
        cr_previous_block = None
        cr_previous_label = None
        if args.previous_connection_universe is not None:
            cr_previous_block = read_previous_build_parameters(
                json.loads(args.previous_connection_universe.read_text()),
                flag="--previous-connection-universe",
                at="provenance",
            )
            cr_previous_label = str(args.previous_connection_universe)
            if cr_previous_block is None:
                # An artifact built before parameters were stamped has nothing
                # to inherit; say so, or "(default)" below reads as inherited.
                print(
                    f"build-connection-rounds: {cr_previous_label} carries no "
                    "build_parameters block; nothing inherited, code defaults apply to "
                    "every parameter not given on the command line",
                    file=sys.stderr,
                )
        cr_resolved = resolve_build_parameters(
            supplied={
                "one_hop_target": args.one_hop_target,
                "two_hop_target": args.two_hop_target,
                "max_endpoint_share": args.max_endpoint_share,
                "max_bridge_share": args.max_bridge_share,
            },
            previous=cr_previous_block,
            defaults=CONNECTION_ROUNDS_DEFAULT_BUILD_PARAMETERS,
        )
        print(
            format_build_parameters_report(
                cr_resolved,
                command="build-connection-rounds",
                previous_label=cr_previous_label,
            ),
            file=sys.stderr,
        )
        cr_parameters = build_parameter_values(cr_resolved)

        connection_is_family_excluded: Callable[[int, int], bool] | None = None
        if args.artist_family_exclusions is not None:
            from .discogs.artist_family import is_family_excluded_pair

            exclusions = json.loads(args.artist_family_exclusions.read_text())

            def connection_is_family_excluded(a: int, b: int) -> bool:
                return is_family_excluded_pair(a, b, exclusions)

        with CreditGraph.open(
            args.onehop_root,
            memory_limit=args.memory_limit,
            threads=args.threads,
            build_edges=False,
        ) as graph:
            rounds_json, diagnostics, performer_index = generate_connection_round_pool(
                graph,
                albums,
                is_family_excluded=connection_is_family_excluded,
                **cr_parameters,
            )
            if not rounds_json:
                raise ValueError("no eligible connection rounds were found between any album pair")

            universe, rounds = build_connection_universe_and_rounds(
                albums,
                rounds_json,
                performer_index,
                snapshot_date=snapshot_date,
                generated_by=f"networked-players-catalog build-connection-rounds {__version__}",
                catalog_version=catalog_version,
                build_parameters=cr_parameters,
            )

        validate_connection_rounds_artifact(universe, rounds)
        args.output_universe.parent.mkdir(parents=True, exist_ok=True)
        args.output_rounds.parent.mkdir(parents=True, exist_ok=True)
        args.output_universe.write_text(json.dumps(universe, indent=2) + "\n")
        args.output_rounds.write_text(json.dumps(rounds, indent=2) + "\n")
        diagnostics["build_parameters"] = build_parameters_summary(cr_resolved)
        print(json.dumps(diagnostics, indent=2))
        return 0

    if args.command == "validate-connection-rounds":
        from networked_players_graph_core.connection_rounds import (
            validate_connection_rounds_artifact,
        )

        universe = json.loads(args.universe.read_text())
        rounds = json.loads(args.rounds.read_text())
        validate_connection_rounds_artifact(universe, rounds)
        print(json.dumps({"ok": True}, indent=2))
        return 0

    if args.command == "build-record-routes":
        # Local, matching this function's existing convention -- `main()`
        # already binds `sys` locally in several other branches, which makes
        # it a function-scoped name throughout, so a module-level import
        # would raise UnboundLocalError here rather than resolving.
        import sys

        from networked_players_graph_core.challenge import resolved_album_from_dict
        from networked_players_graph_core.graph import CreditGraph
        from networked_players_graph_core.record_routes import (
            build_record_routes_pool,
            validate_record_routes_artifact,
        )

        from .discogs.release_format_policy import load_master_exclusions

        catalog = json.loads(args.albums.read_text())
        rr_albums = catalog["albums"]
        rr_snapshot = catalog["snapshot_date"]
        rr_catalog_version = catalog["catalog_version"]

        # Resolve build parameters BEFORE opening the graph, so a malformed
        # previous artifact fails in a second rather than after a long scan.
        rr_previous_block = None
        rr_previous_label = None
        rr_previous_counts: dict[str, Any] | None = None
        if args.previous_routes_universe is not None:
            rr_previous_payload = json.loads(args.previous_routes_universe.read_text())
            rr_previous_block = read_previous_build_parameters(
                rr_previous_payload, flag="--previous-routes-universe", at="provenance"
            )
            rr_previous_label = str(args.previous_routes_universe)
            if isinstance(rr_previous_payload.get("counts"), dict):
                rr_previous_counts = rr_previous_payload["counts"]
        rr_resolved = resolve_build_parameters(
            supplied={
                "one_hop_target": args.one_hop_target,
                "two_hop_target": args.two_hop_target,
                "max_endpoint_share": args.max_endpoint_share,
                "max_bridge_share": args.max_bridge_share,
            },
            previous=rr_previous_block,
            defaults=RECORD_ROUTES_DEFAULT_BUILD_PARAMETERS,
        )
        print(
            format_build_parameters_report(
                rr_resolved,
                command="build-record-routes",
                previous_label=rr_previous_label,
            ),
            file=sys.stderr,
        )
        if rr_previous_counts is not None:
            # The line that would have caught Round 1 outright: what the
            # previous build actually produced, next to what this one targets.
            print(
                f"  previous build produced one_hop={rr_previous_counts.get('one_hop')} "
                f"two_hop={rr_previous_counts.get('two_hop')}; this build targets "
                f"one_hop={rr_resolved['one_hop_target'].value} "
                f"two_hop={rr_resolved['two_hop_target'].value}",
                file=sys.stderr,
            )
        rr_parameters = build_parameter_values(rr_resolved)

        rr_family_excluded: Callable[[int, int], bool] | None = None
        if args.artist_family_exclusions is not None:
            from .discogs.artist_family import is_family_excluded_pair

            rr_exclusions = json.loads(args.artist_family_exclusions.read_text())

            def rr_family_excluded(a: int, b: int) -> bool:
                return is_family_excluded_pair(a, b, rr_exclusions)

        rr_allowed_release_ids = None
        if args.release_format_policy is not None:
            rr_allowed_release_ids = frozenset(
                json.loads(args.release_format_policy.read_text())["allowed_release_ids"]
            )
        rr_master_exclusions = load_master_exclusions(args.studio_album_exclusions)

        with CreditGraph.open(
            args.onehop_root,
            memory_limit=args.memory_limit,
            threads=args.threads,
            max_artists_per_release=args.max_artists_per_release,
        ) as graph:
            if args.masters_root is not None:
                graph.attach_masters(args.masters_root)
            rr_matched = [resolved_album_from_dict(a) for a in rr_albums]
            if rr_allowed_release_ids is not None:
                rr_matched = [m for m in rr_matched if m.main_release_id in rr_allowed_release_ids]
            if rr_master_exclusions:
                rr_matched = [m for m in rr_matched if m.master_id not in rr_master_exclusions]
            if len(rr_matched) < 2:
                raise ValueError("need at least 2 matched albums to build Record Routes")

            rr_universe, rr_rounds, rr_diag = build_record_routes_pool(
                graph,
                rr_matched,
                snapshot_date=rr_snapshot,
                generated_by=f"networked-players-catalog build-record-routes {__version__}",
                catalog_version=rr_catalog_version,
                is_family_excluded=rr_family_excluded,
                allowed_release_ids=rr_allowed_release_ids,
                **rr_parameters,
            )

        validate_record_routes_artifact(rr_universe, rr_rounds)
        args.output_universe.parent.mkdir(parents=True, exist_ok=True)
        args.output_rounds.parent.mkdir(parents=True, exist_ok=True)
        args.output_universe.write_text(json.dumps(rr_universe, indent=2) + "\n")
        args.output_rounds.write_text(json.dumps(rr_rounds, indent=2) + "\n")
        rr_diag["build_parameters"] = build_parameters_summary(rr_resolved)
        print(json.dumps(rr_diag, indent=2))
        return 0

    if args.command == "validate-record-routes":
        from networked_players_graph_core.record_routes import validate_record_routes_artifact

        rr_universe = json.loads(args.universe.read_text())
        rr_rounds = json.loads(args.rounds.read_text())
        validate_record_routes_artifact(rr_universe, rr_rounds)
        print(json.dumps({"ok": True}, indent=2))
        return 0

    if args.command == "build-daily-manifest":
        from networked_players_graph_core.daily_manifest import build_daily_manifest

        rounds = json.loads(args.rounds.read_text())
        round_ids = [r["id"] for r in rounds["rounds"]]
        daily_manifest = build_daily_manifest(
            round_ids,
            pool_version=rounds["pool_version"],
            start_date=args.start_date,
            days=args.days,
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(daily_manifest, indent=2) + "\n")
        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "days_requested": args.days,
                    "days_scheduled": len(daily_manifest["schedule"]),
                    "first_date": daily_manifest["schedule"][0]["date"],
                    "last_date": daily_manifest["schedule"][-1]["date"],
                },
                indent=2,
            )
        )
        return 0

    if args.command == "extend-daily-manifest":
        from networked_players_graph_core.daily_manifest import extend_daily_manifest

        daily_manifest = json.loads(args.manifest.read_text())
        rounds = json.loads(args.rounds.read_text())
        if rounds["pool_version"] != daily_manifest["pool_version"]:
            raise ValueError(
                f"rounds pool_version {rounds['pool_version']!r} does not match "
                f"manifest pool_version {daily_manifest['pool_version']!r}"
            )
        round_ids = [r["id"] for r in rounds["rounds"]]
        extended = extend_daily_manifest(daily_manifest, round_ids, days=args.days)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(extended, indent=2) + "\n")
        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "days_before": len(daily_manifest["schedule"]),
                    "days_after": len(extended["schedule"]),
                    "last_date": extended["schedule"][-1]["date"],
                },
                indent=2,
            )
        )
        return 0

    if args.command == "validate-daily-manifest":
        from networked_players_graph_core.daily_manifest import validate_daily_manifest

        daily_manifest = json.loads(args.manifest.read_text())
        rounds = json.loads(args.rounds.read_text())
        valid_round_ids = {r["id"] for r in rounds["rounds"]}
        validate_daily_manifest(daily_manifest, valid_round_ids=valid_round_ids)
        print(json.dumps({"ok": True}, indent=2))
        return 0

    if args.command == "build-connection-daily-manifest":
        from networked_players_graph_core.connection_daily_manifest import (
            build_connection_daily_manifest,
            schedule_diagnostics,
            validate_connection_daily_manifest,
        )

        conn_rounds = json.loads(args.rounds.read_text())
        conn_daily_manifest = build_connection_daily_manifest(
            conn_rounds, start_date=args.start_date, days=args.days, generated_at=args.generated_at
        )
        validate_connection_daily_manifest(conn_daily_manifest, conn_rounds)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(conn_daily_manifest, indent=2) + "\n")
        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "days_requested": args.days,
                    "days_scheduled": len(conn_daily_manifest["schedule"]),
                    "first_date": conn_daily_manifest["schedule"][0]["date"],
                    "last_date": conn_daily_manifest["schedule"][-1]["date"],
                    "diagnostics": schedule_diagnostics(conn_daily_manifest, conn_rounds),
                },
                indent=2,
            )
        )
        return 0

    if args.command == "extend-connection-daily-manifest":
        from networked_players_graph_core.connection_daily_manifest import (
            extend_connection_daily_manifest,
            schedule_diagnostics,
            validate_connection_daily_manifest,
        )

        conn_daily_manifest = json.loads(args.manifest.read_text())
        conn_rounds = json.loads(args.rounds.read_text())
        days_before = len(conn_daily_manifest["schedule"])
        conn_daily_extended = extend_connection_daily_manifest(
            conn_daily_manifest, conn_rounds, days=args.days, generated_at=args.generated_at
        )
        validate_connection_daily_manifest(conn_daily_extended, conn_rounds)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(conn_daily_extended, indent=2) + "\n")
        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "days_before": days_before,
                    "days_after": len(conn_daily_extended["schedule"]),
                    "last_date": conn_daily_extended["schedule"][-1]["date"],
                    "diagnostics": schedule_diagnostics(conn_daily_extended, conn_rounds),
                },
                indent=2,
            )
        )
        return 0

    if args.command == "extend-connection-daily-manifest-v2":
        from networked_players_graph_core.connection_daily_manifest import (
            extend_connection_daily_manifest_v2,
            schedule_diagnostics,
            validate_connection_daily_manifest_v2,
        )

        v2_manifest = json.loads(args.manifest.read_text())
        newest_rounds = json.loads(args.rounds.read_text())
        extend_existing_generation_rounds: dict[str, Any] = {}
        for pair in args.existing_rounds:
            if "=" not in pair:
                raise ValueError(f"--existing-rounds must be GENERATION_ID=PATH, got {pair!r}")
            generation_id, path_str = pair.split("=", 1)
            extend_existing_generation_rounds[generation_id] = json.loads(
                Path(path_str).read_text()
            )

        days_before = len(v2_manifest["schedule"])
        extended = extend_connection_daily_manifest_v2(
            v2_manifest, newest_rounds, days=args.days, generated_at=args.generated_at
        )
        newest_generation_id = extended["generations"][-1]["generation_id"]
        extend_rounds_by_generation = {
            **extend_existing_generation_rounds,
            newest_generation_id: newest_rounds,
        }
        validate_connection_daily_manifest_v2(extended, extend_rounds_by_generation)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(extended, indent=2) + "\n")
        # Diagnostics only cover the newest generation's own entries -- the
        # only ones this rounds artifact can resolve; an older generation's
        # entries are unaffected by this extension and are reported by
        # connection-daily-manifest-diagnostics against their own pool.
        newest_only = {
            **extended,
            "schedule": [
                e for e in extended["schedule"] if e["generation"] == newest_generation_id
            ],
        }
        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "days_before": days_before,
                    "days_after": len(extended["schedule"]),
                    "last_date": extended["schedule"][-1]["date"],
                    "generation": newest_generation_id,
                    "diagnostics": schedule_diagnostics(newest_only, newest_rounds),
                },
                indent=2,
            )
        )
        return 0

    if args.command == "validate-connection-daily-manifest":
        from networked_players_graph_core.connection_daily_manifest import (
            validate_connection_daily_manifest,
        )

        conn_daily_manifest = json.loads(args.manifest.read_text())
        conn_rounds = json.loads(args.rounds.read_text())
        validate_connection_daily_manifest(conn_daily_manifest, conn_rounds)
        print(json.dumps({"ok": True}, indent=2))
        return 0

    if args.command == "upgrade-connection-daily-manifest-to-v2":
        from networked_players_graph_core.connection_daily_manifest import (
            upgrade_connection_daily_manifest_to_v2,
        )

        v1_manifest = json.loads(args.manifest.read_text())
        v2_manifest = upgrade_connection_daily_manifest_to_v2(
            v1_manifest, generation_id=args.generation_id, rounds_url=args.rounds_url
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(v2_manifest, indent=2) + "\n")
        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "schema_version": v2_manifest["schema_version"],
                    "generation_count": len(v2_manifest["generations"]),
                    "schedule_length": len(v2_manifest["schedule"]),
                },
                indent=2,
            )
        )
        return 0

    if args.command == "freeze-connection-daily-manifest-generation":
        import hashlib

        from networked_players_graph_core.connection_daily_manifest import (
            repoint_connection_daily_manifest_generation,
        )

        manifest_payload = json.loads(args.manifest.read_text())
        # Read BYTES, never json.dumps of the parsed value: a frozen pool is
        # published byte-identically (ADR 0066's own precedent for gen-1), and
        # apps/web/.prettierignore's generations/**/rounds.json glob exists on
        # the assumption these files are never re-serialized.
        source_bytes = args.source_rounds.read_bytes()
        frozen_rounds = json.loads(source_bytes)

        # The one failure the pure function structurally cannot catch: a copy
        # published where the manifest does not point is a 404 in the browser
        # and an unverifiable generation in validate-public-artifacts.
        url_suffix = args.rounds_url.lstrip("/")
        if not args.frozen_output.as_posix().endswith(url_suffix):
            raise ValueError(
                f"--frozen-output {args.frozen_output} does not end with --rounds-url "
                f"{args.rounds_url!r}: the frozen pool would be published at a path the "
                "manifest does not name"
            )

        # Verify everything before writing anything.
        repointed = repoint_connection_daily_manifest_generation(
            manifest_payload,
            frozen_rounds,
            generation_id=args.generation_id,
            rounds_url=args.rounds_url,
        )

        frozen_written = True
        if args.frozen_output.exists():
            if args.frozen_output.read_bytes() != source_bytes:
                raise ValueError(
                    f"{args.frozen_output} already exists with DIFFERENT bytes -- a frozen "
                    "pool is immutable by definition; refusing to overwrite it"
                )
            frozen_written = False

        previous_url = next(
            g["rounds_url"]
            for g in manifest_payload["generations"]
            if g["generation_id"] == args.generation_id
        )
        verified = sum(
            1 for e in manifest_payload["schedule"] if e["generation"] == args.generation_id
        )

        args.frozen_output.parent.mkdir(parents=True, exist_ok=True)
        args.frozen_output.write_bytes(source_bytes)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(repointed, indent=2) + "\n")
        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "frozen_output": str(args.frozen_output),
                    "frozen_output_written": frozen_written,
                    "frozen_output_sha256": hashlib.sha256(source_bytes).hexdigest(),
                    "generation_id": args.generation_id,
                    "previous_rounds_url": previous_url,
                    "rounds_url": args.rounds_url,
                    "verified_entries": verified,
                    "generations": [g["generation_id"] for g in repointed["generations"]],
                },
                indent=2,
            )
        )
        return 0

    if args.command == "migrate-connection-daily-manifest-generation":
        from networked_players_graph_core.connection_daily_manifest import (
            migrate_connection_daily_manifest_generation,
            validate_connection_daily_manifest_v2,
        )

        v2_manifest = json.loads(args.manifest.read_text())
        new_rounds_artifact = json.loads(args.new_rounds.read_text())

        existing_generation_rounds: dict[str, Any] = {}
        for pair in args.existing_rounds:
            if "=" not in pair:
                raise ValueError(f"--existing-rounds must be GENERATION_ID=PATH, got {pair!r}")
            generation_id, path_str = pair.split("=", 1)
            existing_generation_rounds[generation_id] = json.loads(Path(path_str).read_text())

        days_before = len(v2_manifest["schedule"])
        migrated = migrate_connection_daily_manifest_generation(
            v2_manifest,
            new_rounds_artifact,
            cutover_date=args.cutover_date,
            new_generation_id=args.new_generation_id,
            new_rounds_url=args.new_rounds_url,
            days=args.days,
            generated_at=args.generated_at,
            existing_generation_rounds=existing_generation_rounds,
        )
        validate_connection_daily_manifest_v2(
            migrated, {**existing_generation_rounds, args.new_generation_id: new_rounds_artifact}
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(migrated, indent=2) + "\n")
        kept_count = sum(
            1 for e in migrated["schedule"] if e["generation"] != args.new_generation_id
        )
        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "days_before": days_before,
                    "days_after": len(migrated["schedule"]),
                    "kept_entries": kept_count,
                    "new_entries": len(migrated["schedule"]) - kept_count,
                    "cutover_date": args.cutover_date,
                    "generations": [g["generation_id"] for g in migrated["generations"]],
                },
                indent=2,
            )
        )
        return 0

    if args.command == "validate-connection-daily-manifest-v2":
        from networked_players_graph_core.connection_daily_manifest import (
            validate_connection_daily_manifest_v2,
        )

        v2_manifest = json.loads(args.manifest.read_text())
        rounds_by_generation: dict[str, Any] = {}
        for pair in args.rounds:
            if "=" not in pair:
                raise ValueError(f"--rounds must be GENERATION_ID=PATH, got {pair!r}")
            generation_id, path_str = pair.split("=", 1)
            rounds_by_generation[generation_id] = json.loads(Path(path_str).read_text())
        validate_connection_daily_manifest_v2(v2_manifest, rounds_by_generation)
        print(json.dumps({"ok": True}, indent=2))
        return 0

    if args.command == "connection-daily-manifest-diagnostics":
        from networked_players_graph_core.connection_daily_manifest import schedule_diagnostics

        conn_daily_manifest = json.loads(args.manifest.read_text())
        conn_rounds = json.loads(args.rounds.read_text())
        print(json.dumps(schedule_diagnostics(conn_daily_manifest, conn_rounds), indent=2))
        return 0

    if args.command == "connection-daily-manifest-status":
        from networked_players_graph_core.connection_daily_manifest import schedule_expiry_status

        conn_daily_manifest = json.loads(args.manifest.read_text())
        as_of = args.as_of or datetime.now(UTC).date().isoformat()
        status = schedule_expiry_status(
            conn_daily_manifest, as_of=as_of, warn_within_days=args.warn_within_days
        )
        print(json.dumps(status, indent=2))
        return 1 if status["already_expired"] else 0

    if args.command == "advance-daily-manifest-pin":
        import sys

        from networked_players_contracts import advance_pin

        pin_manifest = json.loads(args.manifest.read_text())
        existing_pin = json.loads(args.pin.read_text()) if args.pin.exists() else None
        as_of = args.as_of or datetime.now(UTC).date().isoformat()
        try:
            new_pin = advance_pin(pin_manifest, existing_pin, args.through, as_of=as_of)
        except ValueError as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        args.pin.parent.mkdir(parents=True, exist_ok=True)
        args.pin.write_text(json.dumps(new_pin, indent=2, sort_keys=True) + "\n")
        print(json.dumps({"ok": True, "pinned_through": new_pin["pinned_through"]}, indent=2))
        return 0

    if args.command == "measure-role-mode-candidates":
        from networked_players_graph_core.graph import CreditGraph
        from networked_players_graph_core.role_mode_candidates import measure_candidates

        catalog = json.loads(args.albums.read_text())
        albums = catalog["albums"]

        with CreditGraph.open(
            args.onehop_root,
            memory_limit=args.memory_limit,
            threads=args.threads,
            build_edges=False,
        ) as graph:
            report = measure_candidates(graph, albums)

        if args.output is not None:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0

    if args.command == "rank-album-candidates":
        from networked_players_graph_core.analysis import rank_album_candidates

        from .discogs.release_format_policy import load_master_exclusions

        already_published: frozenset[int] = frozenset()
        if args.exclude_published_catalog is not None:
            catalog_payload = json.loads(args.exclude_published_catalog.read_text())
            # A published album may be resolved only by main_release_id, with
            # no Discogs master (MatchedAlbum.master_id: int | None;
            # validate_album_catalog does not require one) -- skip those
            # rather than crashing the whole ranking run on int(None). They
            # simply can't be excluded by master_id, which is the only key
            # rank_album_candidates groups candidates by in the first place.
            already_published = frozenset(
                int(a["master_id"])
                for a in catalog_payload.get("albums", [])
                if a.get("master_id") is not None
            )

        candidates = rank_album_candidates(
            args.dataset,
            limit=args.limit,
            memory_limit=args.memory_limit,
            threads=args.threads,
            release_format_policy=args.release_format_policy,
            masters_root=args.masters_root,
            master_exclusions=load_master_exclusions(args.studio_album_exclusions),
            already_published_master_ids=already_published,
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(candidates, indent=2) + "\n")
        summary = {"output": str(args.output), "candidate_count": len(candidates)}
        print(json.dumps(summary, indent=2))
        return 0

    if args.command == "build-album-catalog":
        from networked_players_graph_core.analysis import (
            assemble_album_catalog,
            validate_album_catalog,
        )
        from networked_players_graph_core.graph import CreditGraph

        from .discogs.release_format_policy import load_master_exclusions

        editorial_albums = json.loads(args.editorial_albums.read_text())["albums"]
        candidates = json.loads(args.candidates.read_text())
        allowed_release_ids = None
        if args.release_format_policy is not None:
            policy_payload = json.loads(args.release_format_policy.read_text())
            allowed_release_ids = frozenset(policy_payload["allowed_release_ids"])
        master_exclusions = load_master_exclusions(args.studio_album_exclusions)

        onehop_manifest = json.loads((args.onehop_root / "manifest.json").read_text())
        snapshot_date = str(
            onehop_manifest.get("snapshot_date")
            or onehop_manifest["expansion"]["source_snapshot_date"]
        )

        with CreditGraph.open(
            args.onehop_root,
            memory_limit=args.memory_limit,
            threads=args.threads,
            build_edges=False,
        ) as graph:
            if args.masters_root is not None:
                graph.attach_masters(args.masters_root)
            catalog = assemble_album_catalog(
                graph,
                editorial_albums,
                candidates,
                target_count=args.target_count,
                allowed_release_ids=allowed_release_ids,
                master_exclusions=master_exclusions,
                snapshot_date=snapshot_date,
                generated_by=f"networked-players-catalog build-album-catalog {__version__}",
            )

        validate_album_catalog(catalog)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(catalog, indent=2) + "\n")
        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "catalog_version": catalog["catalog_version"],
                    "editorial_count": catalog["editorial_count"],
                    "editorial_missed": len(catalog["editorial_missed"]),
                    "candidate_count_added": catalog["candidate_count_added"],
                    "total_albums": len(catalog["albums"]),
                },
                indent=2,
            )
        )
        return 0

    if args.command == "select-graph-rich-candidates":
        from networked_players_graph_core.marginal_evaluation import greedy_marginal_selection

        _require_local_only_output(
            args.output,
            command="select-graph-rich-candidates",
            why=(
                "this is Bucket B's selection evidence, an editorial-selection input, "
                "never itself a publication step -- publication stays the real "
                "catalog-build path"
            ),
        )

        dataset_manifest_path = args.dataset / "manifest.json"
        if not dataset_manifest_path.is_file():
            raise ValueError(
                f"--dataset manifest is required and must exist: {dataset_manifest_path} not found."
            )
        dataset_manifest = json.loads(dataset_manifest_path.read_text())
        dataset_snapshot = str(
            dataset_manifest.get("snapshot_date")
            or (dataset_manifest.get("expansion") or {}).get("source_snapshot_date")
            or ""
        )

        def _snapshot_checked_albums(path: Path, *, label: str) -> list[dict[str, Any]]:
            payload = json.loads(path.read_text())
            payload_snapshot = str(payload.get("snapshot_date") or "")
            if not dataset_snapshot or not payload_snapshot or payload_snapshot != dataset_snapshot:
                raise ValueError(
                    f"--dataset snapshot_date {dataset_snapshot!r} does not match "
                    f"{label} snapshot_date {payload_snapshot!r} -- mismatched-snapshot "
                    "inputs refused (a stale or mismatched source can silently change "
                    "which albums are evaluated and selected)"
                )
            return list(payload["albums"])

        baseline_albums = _snapshot_checked_albums(
            args.baseline_catalog, label="--baseline-catalog"
        )
        if args.additional_baseline is not None:
            baseline_albums += _snapshot_checked_albums(
                args.additional_baseline, label="--additional-baseline"
            )

        baseline_release_ids = {
            int(a["main_release_id"])
            for a in baseline_albums
            if a.get("main_release_id") is not None
        }
        baseline_artist_ids = {
            int(a["artist_id"]) for a in baseline_albums if a.get("artist_id") is not None
        }

        finalists = json.loads(args.finalists.read_text())
        submitted_count = len(finalists)
        policy_rejections: dict[str, int] = {}
        if args.expansion_policy is not None or args.scored_candidates is not None:
            from networked_players_graph_core.expansion_policy import (
                filter_to_automatic_lane,
                load_automatic_lane_policy,
            )

            if args.expansion_policy is None or args.scored_candidates is None:
                raise ValueError(
                    "--expansion-policy and --scored-candidates must be given together: "
                    "the policy defines the roster band, the scored candidates supply the "
                    "roster_size it gates on"
                )
            scored_payload = json.loads(args.scored_candidates.read_text())
            finalists, policy_rejections = filter_to_automatic_lane(
                finalists,
                scored_payload.get("candidates", []),
                policy=load_automatic_lane_policy(args.expansion_policy),
            )

        selected = greedy_marginal_selection(
            args.dataset,
            baseline_release_ids=frozenset(baseline_release_ids),
            baseline_artist_ids=frozenset(baseline_artist_ids),
            finalists=finalists,
            count=args.count,
            memory_limit=args.memory_limit,
            threads=args.threads,
        )

        payload = {
            "snapshot_date": dataset_snapshot,
            "baseline_release_count": len(baseline_release_ids),
            "baseline_artist_count": len(baseline_artist_ids),
            "submitted_finalist_count": submitted_count,
            "finalist_count": len(finalists),
            "policy_rejections": policy_rejections,
            "requested_count": args.count,
            "selected_count": len(selected),
            "selected": selected,
        }
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "submitted_finalist_count": submitted_count,
                    "finalist_count": len(finalists),
                    "policy_rejections": policy_rejections,
                    "selected_count": len(selected),
                },
                indent=2,
            )
        )
        return 0

    if args.command == "build-collection-candidates":
        from networked_players_graph_core.collection_candidates import (
            derive_collection_candidates,
        )
        from networked_players_graph_core.graph import CreditGraph

        from .discogs.release_format_policy import load_master_exclusions
        from .discogs.seed import SeedManifest

        _require_local_only_output(
            args.output,
            command="build-collection-candidates",
            why=(
                "this list is private collection membership (graph-expansion Phase 2, "
                "plan section 4) -- the picks made FROM it are public as 'editorial', "
                "the list itself never is"
            ),
        )
        if args.master_ids_output is not None:
            _require_local_only_output(
                args.master_ids_output,
                command="build-collection-candidates",
                why="the master-id sidecar is the same membership data in another shape",
            )

        # The seed is opened here and reduced to release ids immediately; by
        # contract it carries nothing else (data/contracts/discogs-seed-v1.md).
        seed_release_ids = SeedManifest.read(args.seed).release_ids

        published_master_ids: frozenset[int] = frozenset()
        if args.already_published_catalog is not None:
            catalog_payload = json.loads(args.already_published_catalog.read_text())
            published_master_ids = frozenset(
                int(a["master_id"])
                for a in catalog_payload.get("albums", [])
                if a.get("master_id") is not None
            )
        allowed_release_ids = frozenset(
            json.loads(args.release_format_policy.read_text())["allowed_release_ids"]
        )

        with CreditGraph.open(
            args.onehop_root, memory_limit=args.memory_limit, threads=args.threads
        ) as graph:
            graph.attach_masters(args.masters_root)
            collection_candidates = derive_collection_candidates(
                graph,
                seed_release_ids,
                allowed_release_ids=allowed_release_ids,
                master_exclusions=load_master_exclusions(args.studio_album_exclusions),
                already_published_master_ids=published_master_ids,
                quiet=args.quiet,
            )

        eligible = [row for row in collection_candidates if row["eligibility"] == "eligible"]
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(collection_candidates, indent=2) + "\n")
        if args.master_ids_output is not None:
            args.master_ids_output.parent.mkdir(parents=True, exist_ok=True)
            args.master_ids_output.write_text(
                json.dumps({"master_ids": [row["master_id"] for row in eligible]}, indent=2) + "\n"
            )
        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "candidate_count": len(collection_candidates),
                    "eligible_count": len(eligible),
                },
                indent=2,
            )
        )
        return 0

    if args.command == "check-contributor-continuity":
        from networked_players_graph_core.contributor_continuity import (
            contributor_continuity_report,
        )

        report = contributor_continuity_report(
            previous_challenge=json.loads(args.previous_challenge.read_text()),
            current_challenge=json.loads(args.current_challenge.read_text()),
            previous_index=json.loads(args.previous_contributor_index.read_text()),
            current_index=json.loads(args.current_contributor_index.read_text()),
        )
        print(json.dumps(report, indent=2))
        return 0 if report["ok"] else 1

    if args.command == "build-relationship-pool":
        from networked_players_graph_core.pathfinding_graph import (
            edge_eligible_membership_artist_ids,
        )
        from networked_players_graph_core.relationship_pool import build_relationship_pool

        from .discogs.release_format_policy import load_master_exclusions

        _require_local_only_output(
            args.output,
            command="build-relationship-pool",
            why=(
                "this is a pre-decision candidate pool (graph-expansion Phase 2) -- "
                "the policy that shapes it is public, the pool itself is not"
            ),
        )

        # The catalog's own performers, gated by the SAME ADR 0068 rule the
        # scorer's roster_size uses -- credit-membership is deliberately
        # inclusive (sleeve designers, engineers), so using it raw would let a
        # mastering engineer's whole discography into the pool.
        membership_payload = json.loads(args.album_credit_membership.read_text())
        catalog_performer_ids: set[int] = set()
        for album in membership_payload.get("albums", []):
            catalog_performer_ids |= edge_eligible_membership_artist_ids(album)

        pool_master_exclusions = load_master_exclusions(args.studio_album_exclusions)
        pool_published_master_ids: frozenset[int] = frozenset()
        if args.already_published_catalog is not None:
            catalog_payload = json.loads(args.already_published_catalog.read_text())
            pool_published_master_ids = frozenset(
                int(a["master_id"])
                for a in catalog_payload.get("albums", [])
                if a.get("master_id") is not None
            )
        pool_allowed_release_ids = frozenset(
            json.loads(args.release_format_policy.read_text())["allowed_release_ids"]
        )

        pool = build_relationship_pool(
            args.onehop_root,
            catalog_performer_ids=catalog_performer_ids,
            masters_root=args.masters_root,
            allowed_release_ids=pool_allowed_release_ids,
            minimum_overlap=args.minimum_overlap,
            master_exclusions=pool_master_exclusions,
            already_published_master_ids=pool_published_master_ids,
            limit=args.limit,
            memory_limit=args.memory_limit,
            threads=args.threads,
            quiet=args.quiet,
        )

        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(pool, indent=2) + "\n")
        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "catalog_performer_count": len(catalog_performer_ids),
                    "pool_size": len(pool),
                },
                indent=2,
            )
        )
        return 0

    if args.command == "score-expansion-candidates":
        from networked_players_graph_core.graph import CreditGraph
        from networked_players_graph_core.score_expansion_candidates import (
            score_expansion_candidates,
        )

        from .discogs.release_format_policy import load_master_exclusions

        _require_local_only_output(
            args.output,
            command="score-expansion-candidates",
            why=(
                "this is a private, pre-decision scoring row set (graph-expansion "
                "Phase 2, plan section 5.2) -- the policy is public, this data is not"
            ),
        )

        candidates = json.loads(args.candidates.read_text())
        all_candidate_count = len(candidates)
        if (args.shard_count is None) != (args.shard_index is None):
            raise SystemExit("--shard-count and --shard-index must be given together")
        if args.shard_count is not None:
            from networked_players_graph_core.sharded_scoring import (
                plan_score_shards,
                shard_candidates,
            )

            if not 0 <= args.shard_index < args.shard_count:
                raise SystemExit("--shard-index must be in [0, --shard-count)")
            shard_plan = plan_score_shards("cli-shard", candidates, args.shard_count)
            candidates = shard_candidates(shard_plan, candidates, args.shard_index)
        pathfinding_graph = json.loads(args.pathfinding_graph.read_text())
        existing_node_ids = frozenset(
            int(node_id) for node_id in pathfinding_graph["node_ids"] if int(node_id) > 0
        )
        allowed_release_ids = frozenset(
            json.loads(args.release_format_policy.read_text())["allowed_release_ids"]
        )
        master_exclusions = load_master_exclusions(args.studio_album_exclusions)
        editorial_master_ids: frozenset[int] = frozenset()
        if args.editorial_master_ids is not None:
            editorial_master_ids |= frozenset(
                int(m) for m in json.loads(args.editorial_master_ids.read_text())["master_ids"]
            )
        if args.editorial_seed is not None:
            editorial_seed = json.loads(args.editorial_seed.read_text())
            editorial_master_ids |= frozenset(
                int(album["master_id"])
                for album in editorial_seed["albums"]
                if album.get("master_id") is not None
            )
        private_seed_master_ids: frozenset[int] = frozenset()
        if args.private_seed_master_ids is not None:
            private_seed_master_ids = frozenset(
                int(m) for m in json.loads(args.private_seed_master_ids.read_text())["master_ids"]
            )
        underrepresented_buckets: frozenset[tuple[str, str]] = frozenset()
        if args.underrepresented_buckets is not None:
            buckets_payload = json.loads(args.underrepresented_buckets.read_text())
            # Accept measure-coverage-gaps' real output (a dict whose
            # `underrepresented` key holds the list) as well as the bare list.
            if isinstance(buckets_payload, dict):
                buckets_payload = buckets_payload.get("underrepresented")
            if not isinstance(buckets_payload, list):
                raise ValueError(
                    "--underrepresented-buckets must be a JSON list of {dimension, bucket, "
                    "count} objects or a measure-coverage-gaps output with an "
                    "'underrepresented' list"
                )
            underrepresented_buckets = frozenset(
                (str(entry["dimension"]), str(entry["bucket"])) for entry in buckets_payload
            )

        # The scorer only reads evidence (master/release lookups and
        # `credit_rows_for_releases`); bridge_span uses the pathfinding graph
        # JSON. Nothing traverses, so skip materialising `credit_edges`.
        with CreditGraph.open(
            args.onehop_root,
            memory_limit=args.memory_limit,
            threads=args.threads,
            build_edges=False,
        ) as graph:
            graph.attach_masters(args.masters_root)
            scored_candidates = score_expansion_candidates(
                graph,
                candidates,
                existing_node_ids=existing_node_ids,
                allowed_release_ids=allowed_release_ids,
                master_exclusions=master_exclusions,
                editorial_master_ids=editorial_master_ids,
                private_seed_master_ids=private_seed_master_ids,
                pathfinding_graph=pathfinding_graph,
                underrepresented_buckets=underrepresented_buckets,
                quiet=args.quiet,
            )

        payload = {
            "candidate_count": len(candidates),
            "eligible_count": sum(
                1 for row in scored_candidates if row["eligibility"] == "eligible"
            ),
            "candidates": scored_candidates,
        }
        if args.shard_count is not None:
            from networked_players_graph_core.sharded_scoring import (
                file_sha256,
                inputs_fingerprint,
                scorer_code_identity,
            )

            onehop_manifest = args.onehop_root / "manifest.json"
            masters_manifest = args.masters_root / "manifest.json"
            payload["shard"] = {
                "index": args.shard_index,
                "count": args.shard_count,
                "of_candidate_count": all_candidate_count,
                "candidates_sha256": file_sha256(args.candidates),
                # Content hash of every scoring input; merge refuses mixed values.
                "inputs_sha256": inputs_fingerprint(
                    {
                        "candidates": args.candidates,
                        "pathfinding_graph": args.pathfinding_graph,
                        "release_format_policy": args.release_format_policy,
                        "studio_album_exclusions": args.studio_album_exclusions,
                        "editorial_master_ids": args.editorial_master_ids,
                        "editorial_seed": args.editorial_seed,
                        "private_seed_master_ids": args.private_seed_master_ids,
                        "underrepresented_buckets": args.underrepresented_buckets,
                        # The datasets (their manifests pin the snapshot) and the code.
                        "onehop_manifest": onehop_manifest if onehop_manifest.is_file() else None,
                        "masters_manifest": (
                            masters_manifest if masters_manifest.is_file() else None
                        ),
                    },
                    extra={
                        "catalog_version": __version__,
                        "scorer_code": scorer_code_identity(),
                    },
                ),
            }
        write_atomic(args.output, (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode())
        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "candidate_count": payload["candidate_count"],
                    "eligible_count": payload["eligible_count"],
                },
                indent=2,
            )
        )
        return 0

    if args.command == "merge-scored-shards":
        from networked_players_graph_core.sharded_scoring import (
            file_sha256,
            merge_scored_shards,
            plan_score_shards,
            scoring_payload,
        )
        from networked_players_platform.sharding import GatherError

        _require_local_only_output(
            args.output,
            command="merge-scored-shards",
            why="this is the private scoring row set, merged from shards",
        )
        all_candidates = json.loads(args.candidates.read_text())
        merge_plan = plan_score_shards("cli-shard", all_candidates, args.shard_count)
        received: list[tuple[int, Any]] = []
        candidates_digest = file_sha256(args.candidates)
        seen_inputs: dict[str, Path] = {}
        for shard_path in args.shard_outputs:
            shard_payload = json.loads(shard_path.read_text())
            meta = shard_payload.get("shard")
            if (
                not meta
                or meta.get("count") != args.shard_count
                or meta.get("of_candidate_count") != len(all_candidates)
            ):
                raise SystemExit(
                    f"{shard_path} is not a shard output of this {args.shard_count}-way split"
                )
            shard_index = meta.get("index")
            if not isinstance(shard_index, int) or not 0 <= shard_index < args.shard_count:
                raise SystemExit(
                    f"{shard_path} has shard index {shard_index!r}, outside [0, {args.shard_count})"
                )
            if meta.get("candidates_sha256") != candidates_digest:
                raise SystemExit(f"{shard_path} was scored from a different candidates file")
            inputs_digest = meta.get("inputs_sha256")
            if not inputs_digest:
                raise SystemExit(f"{shard_path} records no scoring-input hash; re-score it")
            seen_inputs[inputs_digest] = shard_path
            if len(seen_inputs) > 1:
                raise SystemExit(
                    "merge refused: shards were scored with different inputs "
                    f"(graph/policy/exclusions/buckets): {sorted(map(str, seen_inputs.values()))}"
                )
            if not shard_payload["candidates"] and not merge_plan.shard(int(meta["index"])).keys:
                continue  # a legitimately empty shard: nothing to gather
            received.append((int(meta["index"]), shard_payload["candidates"]))
        try:
            merged = merge_scored_shards(merge_plan, received)
        except GatherError as exc:
            raise SystemExit(f"merge refused: {exc}") from exc
        merged_payload = scoring_payload(merged, len(all_candidates))
        write_atomic(
            args.output, (json.dumps(merged_payload, indent=2, sort_keys=True) + "\n").encode()
        )
        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "candidate_count": merged_payload["candidate_count"],
                    "eligible_count": merged_payload["eligible_count"],
                    "shards_merged": len(received),
                },
                indent=2,
            )
        )
        return 0

    if args.command == "build-review-packet":
        import sys

        from . import review_packet as rp

        def _load(path: Path | None) -> Any:
            return json.loads(path.read_text()) if path is not None else None

        try:
            rp.require_review_output(args.output)
            if args.mode == "round":
                if args.scored_candidates is None or args.round_number is None:
                    raise rp.ReviewPacketError("round mode needs --scored-candidates and --round")
                data = rp.build_round_data(
                    _load(args.scored_candidates),
                    round_number=args.round_number,
                    catalog=_load(args.catalog),
                    review_packet=_load(args.review_packet),
                    approved_pool=_load(args.approved_pool),
                    guidance=_load(args.guidance),
                    generated_at=args.generated_at,
                )
            else:
                if args.study is None:
                    raise rp.ReviewPacketError("collection mode needs --study")
                data = rp.build_collection_data(_load(args.study), generated_at=args.generated_at)
        except rp.ReviewPacketError as error:
            print(f"build-review-packet: {error}", file=sys.stderr)
            return 2
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rp.render_html(data))
        print(json.dumps({"output": str(args.output), "mode": args.mode}, indent=2))
        return 0

    if args.command == "build-expansion-review-packet":
        from .expansion_review import build_expansion_review_packet

        _require_private_only_output(
            args.output,
            command="build-expansion-review-packet",
            why=(
                "this packet combines candidate-ranking detail across all three "
                "buckets and is a pre-decision editorial-review input, never a "
                "committed or public artifact -- see docs/PUBLIC_PRIVATE_BOUNDARY.md"
            ),
        )

        packet = build_expansion_review_packet(
            generated_at=args.generated_at,
            current_catalog=json.loads(args.catalog.read_text()),
            personal_seed=json.loads(args.personal_seed.read_text()),
            graph_rich_selection=json.loads(args.graph_rich_selection.read_text()),
            coverage_gap=json.loads(args.coverage_gap_candidates.read_text()),
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(packet, indent=2, sort_keys=True) + "\n")
        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "proposed_addition_count": packet["proposed_addition_count"],
                    "warning_count": len(packet["warnings"]),
                },
                indent=2,
            )
        )
        return 0

    if args.command == "measure-coverage-gaps":
        import duckdb

        from networked_players_graph_core.coverage_gaps import (
            catalog_composition,
            identify_underrepresented,
        )

        _require_local_only_output(
            args.output,
            command="measure-coverage-gaps",
            why=(
                "this is a measurement input to Bucket C's editorial selection, never "
                "itself a selection or a public artifact -- publication stays the real "
                "catalog-build path"
            ),
        )

        catalog_payload = json.loads(args.catalog.read_text())
        catalog_snapshot = str(catalog_payload.get("snapshot_date") or "")

        masters_manifest_path = args.masters_root / "manifest.json"
        if not masters_manifest_path.is_file():
            raise ValueError(
                f"--masters-root manifest is required and must exist: "
                f"{masters_manifest_path} not found."
            )
        masters_snapshot = str(
            json.loads(masters_manifest_path.read_text()).get("snapshot_date") or ""
        )
        if not catalog_snapshot or not masters_snapshot or masters_snapshot != catalog_snapshot:
            raise ValueError(
                f"--masters-root snapshot_date {masters_snapshot!r} does not match "
                f"--catalog snapshot_date {catalog_snapshot!r} -- mismatched-snapshot "
                "inputs refused (a stale masters snapshot can silently change the "
                "measured year, genre, or style for any album)"
            )

        albums = catalog_payload["albums"]
        master_ids = sorted({int(a["master_id"]) for a in albums if a.get("master_id") is not None})

        masters_glob = str(Path(args.masters_root) / "table=masters" / "*.parquet")
        connection = duckdb.connect()

        masters_by_id: dict[int, dict[str, object]] = {}
        if master_ids:
            placeholders = ", ".join(str(mid) for mid in master_ids)
            rows = connection.execute(
                f"SELECT master_id, year, genres, styles FROM read_parquet('{masters_glob}') "
                f"WHERE master_id IN ({placeholders})"
            ).fetchall()
            masters_by_id = {
                int(mid): {"year": year, "genres": genres or [], "styles": styles or []}
                for mid, year, genres, styles in rows
            }

        # The real Discogs genre/style vocabulary from the FULL masters
        # table (not just this catalog's own masters) -- without this, a
        # genre with zero catalog representation never has a key in
        # `composition` at all, so it can never be reported as an
        # underrepresented bucket; the strongest possible coverage gap would
        # be invisible. Decades are derived the same way, from the real
        # observed year range, rather than an arbitrary hardcoded span.
        vocab_rows = connection.execute(
            f"""
            SELECT DISTINCT unnest(genres) AS g FROM read_parquet('{masters_glob}')
            WHERE genres IS NOT NULL
            """
        ).fetchall()
        genre_vocabulary = frozenset(row[0] for row in vocab_rows if row[0])
        vocab_rows = connection.execute(
            f"""
            SELECT DISTINCT unnest(styles) AS s FROM read_parquet('{masters_glob}')
            WHERE styles IS NOT NULL
            """
        ).fetchall()
        style_vocabulary = frozenset(row[0] for row in vocab_rows if row[0])
        year_bounds = connection.execute(
            f"SELECT min(year), max(year) FROM read_parquet('{masters_glob}') WHERE year > 0"
        ).fetchone()
        decade_vocabulary: frozenset[str] = frozenset()
        if year_bounds and year_bounds[0] is not None and year_bounds[1] is not None:
            decade_vocabulary = frozenset(
                f"{decade}s"
                for decade in range(
                    (int(year_bounds[0]) // 10) * 10, (int(year_bounds[1]) // 10) * 10 + 10, 10
                )
            )

        composition = catalog_composition(albums, masters_by_id)
        findings = identify_underrepresented(
            composition,
            min_count=args.min_count,
            known_vocabulary={
                "decades": decade_vocabulary,
                "genres": genre_vocabulary,
                "styles": style_vocabulary,
            },
        )
        payload = {
            "catalog_version": catalog_payload.get("catalog_version"),
            "album_count": len(albums),
            "masters_resolved": len(masters_by_id),
            "composition": {
                dimension: dict(sorted(counts.items())) for dimension, counts in composition.items()
            },
            "underrepresented": findings,
        }
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        print(json.dumps({"output": str(args.output), "gap_count": len(findings)}, indent=2))
        return 0

    if args.command == "validate-album-catalog":
        from networked_players_graph_core.analysis import validate_album_catalog

        catalog = json.loads(args.input.read_text())
        validate_album_catalog(catalog)
        print(json.dumps({"ok": True}, indent=2))
        return 0

    if args.command == "review-album-candidates":
        from networked_players_graph_core.candidate_review import review_album_candidates
        from networked_players_graph_core.graph import CreditGraph

        # This command's own --help has always promised "local-only output",
        # and its input is the collection-seeded one-hop corpus, so its
        # per-candidate detail (titles, master ids, counts) is
        # collection-membership-adjacent per docs/PUBLIC_PRIVATE_BOUNDARY.md.
        # Nothing enforced the promise until now, while its sibling
        # `rank-exploration-tier` already did -- same guard, same wording.
        _require_local_only_output(
            args.output,
            command="review-album-candidates",
            why=(
                "this report is derived from the private collection-seeded one-hop corpus, "
                "so its per-candidate detail is collection-membership-adjacent and stays "
                "local-only (docs/PUBLIC_PRIVATE_BOUNDARY.md)"
            ),
        )

        candidates = json.loads(args.candidates.read_text())
        pathfinding_graph = json.loads(args.pathfinding_graph.read_text())
        published_graph_artist_ids = frozenset(
            int(nid) for nid in pathfinding_graph["node_ids"] if int(nid) > 0
        )

        with CreditGraph.open(
            args.dataset,
            memory_limit=args.memory_limit,
            threads=args.threads,
            build_edges=False,
        ) as graph:
            report = review_album_candidates(
                graph,
                candidates,
                published_graph_artist_ids=published_graph_artist_ids,
            )

        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2) + "\n")
        print(
            json.dumps(
                {"output": str(args.output), "candidate_count": report["candidate_count"]},
                indent=2,
            )
        )
        return 0

    if args.command == "rank-exploration-tier":
        from networked_players_graph_core.analysis import (
            assemble_album_catalog,
            exploration_corpus_version,
        )
        from networked_players_graph_core.graph import CreditGraph

        from .discogs.release_format_policy import load_master_exclusions

        _require_local_only_output(
            args.output,
            command="rank-exploration-tier",
            why=(
                "an exploration tier is a measurement-only artifact, never a publication "
                "candidate on its own (ADR 0049)"
            ),
        )

        editorial_albums = json.loads(args.editorial_albums.read_text())["albums"]
        candidates = json.loads(args.candidates.read_text())
        allowed_release_ids = None
        if args.release_format_policy is not None:
            policy_payload = json.loads(args.release_format_policy.read_text())
            allowed_release_ids = frozenset(policy_payload["allowed_release_ids"])
        master_exclusions = load_master_exclusions(args.studio_album_exclusions)

        onehop_manifest = json.loads((args.onehop_root / "manifest.json").read_text())
        snapshot_date = str(
            onehop_manifest.get("snapshot_date")
            or onehop_manifest["expansion"]["source_snapshot_date"]
        )

        with CreditGraph.open(
            args.onehop_root,
            memory_limit=args.memory_limit,
            threads=args.threads,
            build_edges=False,
        ) as graph:
            if args.masters_root is not None:
                graph.attach_masters(args.masters_root)
            tier = assemble_album_catalog(
                graph,
                editorial_albums,
                candidates,
                target_count=args.target_count,
                allowed_release_ids=allowed_release_ids,
                master_exclusions=master_exclusions,
                snapshot_date=snapshot_date,
                generated_by=f"networked-players-catalog rank-exploration-tier {__version__}",
            )

        # Never catalog_version -- an exploration tier must never be
        # confused with, or accidentally pass validation against, the real
        # editorial/game catalog (ADR 0049).
        del tier["catalog_version"]
        tier["exploration_corpus_version"] = exploration_corpus_version(
            tier["albums"], snapshot_date
        )
        tier["note"] = (
            "MEASUREMENT ONLY. Never published under apps/web/public/data/. "
            "See ADR 0049 and docs/EXPLORATION_TIER_COMPARISON.md."
        )

        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(tier, indent=2) + "\n")
        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "exploration_corpus_version": tier["exploration_corpus_version"],
                    "editorial_count": tier["editorial_count"],
                    "editorial_missed": len(tier["editorial_missed"]),
                    "candidate_count_added": tier["candidate_count_added"],
                    "total_albums": len(tier["albums"]),
                },
                indent=2,
            )
        )
        return 0

    if args.command == "build-public-album-catalog":
        import sys

        from networked_players_graph_core.analysis import (
            assemble_album_catalog,
            load_featured_master_ids,
            validate_album_catalog,
        )
        from networked_players_graph_core.graph import CreditGraph

        from .discogs.release_format_policy import load_master_exclusions

        onehop_manifest_path = args.onehop_root / "manifest.json"
        if not onehop_manifest_path.is_file():
            raise ValueError(
                f"--onehop-root manifest is required and must exist: {onehop_manifest_path} "
                "not found."
            )
        onehop_manifest = json.loads(onehop_manifest_path.read_text())
        snapshot_date = str(
            onehop_manifest.get("snapshot_date")
            or (onehop_manifest.get("expansion") or {}).get("source_snapshot_date")
            or ""
        )
        if not snapshot_date:
            raise ValueError(
                f"--onehop-root manifest {onehop_manifest_path} has no valid, non-empty "
                "snapshot_date (checked snapshot_date and expansion.source_snapshot_date) -- "
                "unknown snapshot metadata is refused just like a mismatched one."
            )

        if not args.release_format_policy.is_file():
            raise ValueError(
                f"--release-format-policy is required and must exist: {args.release_format_policy} "
                "not found. The public catalog command never falls back to an ungated build."
            )
        policy_payload = json.loads(args.release_format_policy.read_text())
        if policy_payload.get("kind") != "release-format-scoring-index":
            raise ValueError(
                f"--release-format-policy {args.release_format_policy} has kind "
                f"{policy_payload.get('kind')!r}, expected 'release-format-scoring-index' -- "
                "malformed or wrong-artifact input refused"
            )
        allowed_release_ids = policy_payload.get("allowed_release_ids")
        if not allowed_release_ids:
            raise ValueError(
                f"--release-format-policy {args.release_format_policy} has no "
                "allowed_release_ids -- malformed or empty policy, refusing to build an "
                "effectively-ungated catalog"
            )
        policy_snapshot = str(policy_payload.get("snapshot_date") or "")
        if not policy_snapshot:
            raise ValueError(
                f"--release-format-policy {args.release_format_policy} has no valid, "
                "non-empty snapshot_date -- unknown snapshot metadata is refused just like a "
                "mismatched one."
            )
        if policy_snapshot != snapshot_date:
            raise ValueError(
                f"--release-format-policy snapshot_date {policy_snapshot!r} does not match "
                f"--onehop-root snapshot_date {snapshot_date!r} -- mismatched-snapshot inputs "
                "refused"
            )

        if not args.masters_root.is_dir():
            raise ValueError(
                f"--masters-root is required and must exist: {args.masters_root} not found. "
                "The public catalog command never builds without parsed masters (original "
                "years, genre/style non-studio exclusion)."
            )
        masters_manifest_path = args.masters_root / "manifest.json"
        if not masters_manifest_path.is_file():
            raise ValueError(
                f"--masters-root manifest is required and must exist: {masters_manifest_path} "
                "not found -- a masters directory with unknown snapshot metadata is refused "
                "just like a mismatched one."
            )
        masters_manifest = json.loads(masters_manifest_path.read_text())
        masters_snapshot = str(masters_manifest.get("snapshot_date") or "")
        if not masters_snapshot:
            raise ValueError(
                f"--masters-root manifest {masters_manifest_path} has no valid, non-empty "
                "snapshot_date -- unknown snapshot metadata is refused just like a mismatched "
                "one."
            )
        if masters_snapshot != snapshot_date:
            raise ValueError(
                f"--masters-root snapshot_date {masters_snapshot!r} does not match "
                f"--onehop-root snapshot_date {snapshot_date!r} -- mismatched-snapshot "
                "inputs refused"
            )

        if not args.studio_album_exclusions.is_file():
            raise ValueError(
                f"--studio-album-exclusions is required and must exist: "
                f"{args.studio_album_exclusions} not found. The public catalog command never "
                "builds without the curated non-studio-master deny-list."
            )
        exclusions_payload = json.loads(args.studio_album_exclusions.read_text())
        if exclusions_payload.get("policy") != "studio-album-v1":
            raise ValueError(
                f"--studio-album-exclusions {args.studio_album_exclusions} has policy "
                f"{exclusions_payload.get('policy')!r}, expected 'studio-album-v1' -- "
                "malformed or wrong-artifact input refused"
            )
        exclusions_snapshot = str(exclusions_payload.get("snapshot_date") or "")
        if not exclusions_snapshot:
            raise ValueError(
                f"--studio-album-exclusions {args.studio_album_exclusions} has no valid, "
                "non-empty snapshot_date -- unknown snapshot metadata is refused just like a "
                "mismatched one."
            )
        if exclusions_snapshot != snapshot_date:
            raise ValueError(
                f"--studio-album-exclusions snapshot_date {exclusions_snapshot!r} does not "
                f"match --onehop-root snapshot_date {snapshot_date!r} -- mismatched-snapshot "
                "inputs refused"
            )
        exclusions_list = exclusions_payload.get("exclusions")
        if not isinstance(exclusions_list, list):
            raise ValueError(
                f"--studio-album-exclusions {args.studio_album_exclusions} has a missing or "
                "non-array 'exclusions' field -- malformed exclusions structure refused (an "
                "empty array is valid; a missing/wrong-typed field is not)."
            )
        for exclusion_index, item in enumerate(exclusions_list):
            if not isinstance(item, dict) or not isinstance(item.get("master_id"), int):
                raise ValueError(
                    f"--studio-album-exclusions {args.studio_album_exclusions} "
                    f"exclusions[{exclusion_index}] is malformed: every entry must be an "
                    "object with an integer master_id."
                )
        master_exclusions = load_master_exclusions(args.studio_album_exclusions)

        approved_pool_payload: dict[str, Any] | None = None
        editorial_albums_path = args.editorial_albums
        if args.approved_pool is not None:
            from networked_players_contracts.approved_pool import approved_pool_failures

            loaded_pool = json.loads(args.approved_pool.read_text())
            # A file holding `null` (or any non-object) must never be read as
            # "no pool": `assemble_album_catalog` treats None as unchecked, which
            # would re-enable auto-fill while this branch had already skipped the
            # UNCHECKED warning.
            pool_shape_failures = (
                approved_pool_failures(loaded_pool)
                if isinstance(loaded_pool, dict)
                else ["approved pool must be a JSON object"]
            )
            if pool_shape_failures:
                raise ValueError(
                    f"--approved-pool {args.approved_pool} is malformed: {pool_shape_failures}"
                )
            approved_pool_payload = loaded_pool
        else:
            print(
                "build-public-album-catalog: UNCHECKED BUILD, no --approved-pool given; this "
                "build is UNCHECKED against the owner-approved album pool (ADR 0072) and may "
                "publish unapproved albums or silently drop approved ones",
                file=sys.stderr,
            )
            if editorial_albums_path is None:
                editorial_albums_path = Path("data/albums/top-albums-v1.json")
        editorial_albums = (
            json.loads(editorial_albums_path.read_text())["albums"]
            if editorial_albums_path is not None
            else []
        )
        candidates = json.loads(args.candidates.read_text())

        pre_resolved_albums: list[dict[str, Any]] = []
        if args.personal_seed is not None:
            from networked_players_graph_core.editorial_seed import editorial_seed_failures

            personal_seed_payload = json.loads(args.personal_seed.read_text())
            # Full contract validation, not just kind/snapshot_date: the seed
            # file's own contract (data/contracts/editorial-seed-v1.md)
            # promises an exact key set and no leaked diagnostic fields, but
            # nothing enforced that promise at THIS consumption point before
            # now -- an out-of-contract field could otherwise ride an
            # accepted OR a rejected pre-resolved entry straight into the
            # committed public catalog artifact.
            seed_failures = editorial_seed_failures(personal_seed_payload)
            if seed_failures:
                raise ValueError(
                    f"--personal-seed {args.personal_seed} failed contract validation: "
                    f"{seed_failures}"
                )
            personal_seed_snapshot = str(personal_seed_payload.get("snapshot_date") or "")
            if personal_seed_snapshot != snapshot_date:
                raise ValueError(
                    f"--personal-seed snapshot_date {personal_seed_snapshot!r} does not "
                    f"match --onehop-root snapshot_date {snapshot_date!r} -- "
                    "mismatched-snapshot inputs refused"
                )
            pre_resolved_albums = list(personal_seed_payload.get("albums", []))

        def _normalize_pre_resolved_entry(raw: dict[str, Any], *, source: str) -> dict[str, Any]:
            # Whitelist to exactly the fields `assemble_album_catalog`'s
            # pre-resolved path reads -- NEVER `{**raw}`. Bucket B/C's own
            # output carries scoring/rationale fields (`score`,
            # `marginal_new_edges`, `gap_dimension`, ...) that must never
            # ride an accepted entry into the committed public catalog
            # artifact (the same class of leak PR #152 fixed for Bucket A's
            # `pre_resolved_missed`, applied here at the point of entry
            # instead). `artist_name`/`sample_title` (rank-album-candidates'
            # own field names) are normalized to `artist`/`title` here so
            # `assemble_album_catalog` sees one uniform pre-resolved shape
            # regardless of which lane an entry came from.
            for required in ("main_release_id", "artist_id"):
                if raw.get(required) is None:
                    raise ValueError(f"{source} entry missing required field {required!r}: {raw}")
            artist = raw.get("artist") or raw.get("artist_name")
            title = raw.get("title") or raw.get("sample_title")
            # Required, not merely preferred: `_pre_resolved_to_matched_album`
            # does `str(album["artist"])` / `str(album["title"])` with no
            # further check, so a missing display field would otherwise
            # become the literal string "None" -- a malformed input must
            # fail closed here, not produce a valid-looking public catalog
            # entry with a user-visible "None" artist or title.
            if not artist:
                raise ValueError(
                    f"{source} entry missing required field 'artist'/'artist_name': {raw}"
                )
            if not title:
                raise ValueError(
                    f"{source} entry missing required field 'title'/'sample_title': {raw}"
                )
            return {
                "master_id": raw.get("master_id"),
                "main_release_id": raw["main_release_id"],
                "artist_id": raw["artist_id"],
                "artist": artist,
                "title": title,
                "year": raw.get("year"),
            }

        additional_pre_resolved: list[tuple[str, list[dict[str, Any]], bool]] = []
        # Parsed once and reused: this file is read for the preservation lane,
        # for each album's original expansion_round, and for the build-parameter
        # comparison below. It used to be read from disk twice.
        already_published_payload: dict[str, Any] | None = None
        if args.already_published_catalog is not None:
            already_published_payload = json.loads(args.already_published_catalog.read_text())
            already_published_albums = already_published_payload.get("albums")
            if not isinstance(already_published_albums, list):
                raise ValueError(
                    f"--already-published-catalog {args.already_published_catalog} has no "
                    "'albums' array"
                )
            # Deliberately NO snapshot_date cross-check against --onehop-root: this
            # lane exists precisely to preserve content resolved from a PAST
            # snapshot/corpus generation unchanged, not to re-verify it against
            # the current one. Every entry still passes through the same
            # eligibility re-check and normalization as every other lane, so a
            # since-excluded master or artist collision is still caught, just
            # never for the reason "the snapshot generation moved on."
            #
            # enforce_artist_uniqueness=False: real bug found in review -- a
            # personal-seed (Bucket A) entry deliberately adding a second
            # album by an artist who already has a DIFFERENT album live today
            # (e.g. the seed's own "Revolver" alongside the published "Abbey
            # Road", both The Beatles) would otherwise lock that artist_id
            # first and cause this preservation lane to reject the
            # already-published album it exists to protect. This lane's own
            # entries are therefore never rejected for an artist collision;
            # they still lock their artist_id for LATER lanes (Bucket B/C),
            # same as every other lane.
            additional_pre_resolved.append(
                (
                    "already_published",
                    [
                        _normalize_pre_resolved_entry(entry, source="--already-published-catalog")
                        for entry in already_published_albums
                    ],
                    False,
                )
            )

        if args.graph_rich_selection is not None:
            graph_rich_payload = json.loads(args.graph_rich_selection.read_text())
            graph_rich_snapshot = str(graph_rich_payload.get("snapshot_date") or "")
            if graph_rich_snapshot != snapshot_date:
                raise ValueError(
                    f"--graph-rich-selection snapshot_date {graph_rich_snapshot!r} does not "
                    f"match --onehop-root snapshot_date {snapshot_date!r} -- "
                    "mismatched-snapshot inputs refused"
                )
            selected = graph_rich_payload.get("selected")
            if not isinstance(selected, list):
                raise ValueError(
                    f"--graph-rich-selection {args.graph_rich_selection} has no 'selected' array"
                )
            additional_pre_resolved.append(
                (
                    "graph_rich",
                    [
                        _normalize_pre_resolved_entry(entry, source="--graph-rich-selection")
                        for entry in selected
                    ],
                    True,
                )
            )

        if args.coverage_gap_candidates is not None:
            coverage_gap_payload = json.loads(args.coverage_gap_candidates.read_text())
            coverage_gap_snapshot = str(coverage_gap_payload.get("snapshot_date") or "")
            if coverage_gap_snapshot != snapshot_date:
                raise ValueError(
                    f"--coverage-gap-candidates snapshot_date {coverage_gap_snapshot!r} does "
                    f"not match --onehop-root snapshot_date {snapshot_date!r} -- "
                    "mismatched-snapshot inputs refused"
                )
            gap_candidates = coverage_gap_payload.get("candidates")
            if not isinstance(gap_candidates, list):
                raise ValueError(
                    f"--coverage-gap-candidates {args.coverage_gap_candidates} has no "
                    "'candidates' array"
                )
            additional_pre_resolved.append(
                (
                    "coverage_gap",
                    [
                        _normalize_pre_resolved_entry(entry, source="--coverage-gap-candidates")
                        for entry in gap_candidates
                    ],
                    True,
                )
            )

        # Report-and-guard only -- this builder inherits NOTHING, deliberately.
        # `--target-count` is required (so it has no silent-default failure
        # mode to prevent) and is the round size the owner decides each round;
        # `expansion_round` must ADVANCE each round, so inheriting it would
        # make the next round restamp the previous one. Both are compared and
        # reported instead. The `editorial_backbone_used` bool is a fact about
        # whether a lane ran, not a reusable value.
        catalog_previous_block = None
        if already_published_payload is not None:
            catalog_previous_block = read_previous_build_parameters(
                already_published_payload, flag="--already-published-catalog", at="top_level"
            )
        print("build-public-album-catalog: build parameters", file=sys.stderr)
        if catalog_previous_block is None:
            print(
                "  no previous build_parameters recorded -- nothing to compare against; "
                f"target_count={args.target_count} expansion_round={args.expansion_round}",
                file=sys.stderr,
            )
        else:
            previous_target = catalog_previous_block.get("target_count")
            previous_round = catalog_previous_block.get("expansion_round")
            print(
                f"  target_count     {args.target_count} (previous {previous_target})",
                file=sys.stderr,
            )
            print(
                f"  expansion_round  {args.expansion_round} (previous {previous_round})",
                file=sys.stderr,
            )
            if isinstance(previous_target, int) and args.target_count <= previous_target:
                # assemble_album_catalog computes
                # `remaining_slots = max(0, target_count - already_kept)`, so a
                # target at or below the published count adds zero candidates
                # and produces a valid-looking no-op expansion.
                print(
                    f"  WARNING: --target-count {args.target_count} is not above the previous "
                    f"build's {previous_target}; no candidate slots remain, so this build can "
                    "only reproduce or shrink the catalog, never expand it",
                    file=sys.stderr,
                )
            if isinstance(previous_round, int):
                # Most specific first: "the flag was omitted" is also
                # "the round went backwards", and it is the louder, more
                # actionable diagnosis of the two.
                if args.expansion_round == 0 and previous_round > 0:
                    print(
                        "  WARNING: --expansion-round was not passed (0) but the previous "
                        f"build recorded round {previous_round} -- new albums will be stamped "
                        "as part of the original backbone. This is the PR #238 bug class",
                        file=sys.stderr,
                    )
                elif args.expansion_round < previous_round:
                    print(
                        f"  WARNING: --expansion-round {args.expansion_round} is BEHIND the "
                        f"previous build's {previous_round} -- rounds are meant to advance",
                        file=sys.stderr,
                    )
                elif args.expansion_round == previous_round:
                    print(
                        f"  note: same round ({args.expansion_round}) as the previous build -- "
                        "expected only for a same-round rebuild",
                        file=sys.stderr,
                    )

        with CreditGraph.open(
            args.onehop_root,
            memory_limit=args.memory_limit,
            threads=args.threads,
            build_edges=False,
        ) as graph:
            graph.attach_masters(args.masters_root)
            catalog = assemble_album_catalog(
                graph,
                editorial_albums,
                candidates,
                target_count=args.target_count,
                pre_resolved_albums=pre_resolved_albums,
                additional_pre_resolved=additional_pre_resolved,
                allowed_release_ids=frozenset(allowed_release_ids),
                master_exclusions=master_exclusions,
                snapshot_date=snapshot_date,
                generated_by=(
                    f"networked-players-catalog build-public-album-catalog {__version__}"
                ),
                featured_master_ids=(
                    load_featured_master_ids(args.featured_albums)
                    if args.featured_albums is not None
                    else None
                ),
                expansion_round=args.expansion_round,
                approved_pool=approved_pool_payload,
                # Albums already live keep the round they originally arrived
                # in; only genuinely new ones get this build's round number.
                # A previously-published v1 catalog carries no per-album round,
                # so its albums map to 0 -- the documented value for the
                # original backbone.
                previously_published_rounds={
                    int(a["master_id"]): int(a.get("expansion_round") or 0)
                    for a in (
                        already_published_payload.get("albums", [])
                        if already_published_payload is not None
                        else []
                    )
                    if a.get("master_id") is not None
                },
            )

        validate_album_catalog(catalog)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(catalog, indent=2) + "\n")
        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "catalog_version": catalog["catalog_version"],
                    "editorial_count": catalog["editorial_count"],
                    "editorial_missed": len(catalog["editorial_missed"]),
                    "pre_resolved_count": catalog["pre_resolved_count"],
                    "pre_resolved_missed": len(catalog["pre_resolved_missed"]),
                    "pre_resolved_buckets": catalog["pre_resolved_buckets"],
                    "candidate_count_added": catalog["candidate_count_added"],
                    "total_albums": len(catalog["albums"]),
                    "catalog_schema_version": catalog.get("catalog_schema_version"),
                },
                indent=2,
            )
        )
        return 0

    if args.command == "build-album-catalog-audit":
        from networked_players_graph_core.catalog_audit import build_album_catalog_audit
        from networked_players_graph_core.graph import CreditGraph

        from .discogs.release_format_policy import load_master_exclusions

        catalog = json.loads(args.catalog.read_text())
        policy_payload = json.loads(args.release_format_policy.read_text())
        allowed_release_ids = frozenset(policy_payload["allowed_release_ids"])
        master_exclusions = load_master_exclusions(args.studio_album_exclusions)

        with CreditGraph.open(
            args.onehop_root,
            memory_limit=args.memory_limit,
            threads=args.threads,
            build_edges=False,
        ) as graph:
            graph.attach_masters(args.masters_root)
            audit = build_album_catalog_audit(
                graph,
                catalog,
                allowed_release_ids=allowed_release_ids,
                master_exclusions=master_exclusions,
            )

        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(audit, indent=2) + "\n")
        flags = sum(1 for row in audit["albums"] if row["automated_flags"])
        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "catalog_version": audit["catalog_version"],
                    "album_count": len(audit["albums"]),
                    "rows_with_automated_flags": flags,
                },
                indent=2,
            )
        )
        return 0

    if args.command == "validate-album-catalog-audit":
        from networked_players_graph_core.catalog_audit import validate_album_catalog_audit

        catalog = json.loads(args.catalog.read_text())
        audit = json.loads(args.audit.read_text())
        validate_album_catalog_audit(catalog, audit)
        print(json.dumps({"ok": True}, indent=2))
        return 0

    if args.command == "build-album-art-registry":
        from networked_players_contracts.album_art import album_art_failures

        from .discogs.album_art import build_album_art_registry
        from .discogs.api_client import ApiClient, ReleaseCache, load_token

        art_catalog = json.loads(args.catalog.read_text())
        art_client = ApiClient(token=load_token(), request_delay_seconds=args.request_delay)
        art_cache = ReleaseCache(args.cache_dir)
        registry = build_album_art_registry(
            art_catalog,
            client=art_client,
            cache=art_cache,
            generated_at=args.generated_at,
            source=(
                "Discogs API /releases/{id} images, hotlinked from i.discogs.com "
                "(no image bytes stored). See docs/DATA_AND_RIGHTS.md."
            ),
            license_note=(
                "Cover art is presentational only, never evidence. Hotlinked from Discogs' "
                "own CDN; the repository never downloads, stores, or rehosts image bytes."
            ),
        )
        failures = album_art_failures(registry, art_catalog)
        if failures:
            raise ValueError(
                "refusing to write an invalid album-art registry: " + "; ".join(failures)
            )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(registry, indent=2) + "\n")
        total = len(art_catalog["albums"])
        enriched = len(registry["albums"])
        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "catalog_version": registry["catalog_version"],
                    "art_version": registry["art_version"],
                    "albums_total": total,
                    "albums_with_art": enriched,
                    "coverage_pct": round(100.0 * enriched / total, 1) if total else 0.0,
                },
                indent=2,
            )
        )
        return 0

    if args.command == "validate-album-art-registry":
        from networked_players_contracts.album_art import album_art_failures

        registry = json.loads(args.registry.read_text())
        art_catalog = json.loads(args.catalog.read_text())
        failures = album_art_failures(registry, art_catalog)
        if failures:
            raise ValueError("; ".join(failures))
        print(json.dumps({"ok": True, "albums_with_art": len(registry["albums"])}, indent=2))
        return 0

    if args.command == "build-contributor-index":
        from networked_players_contracts.contributor_index import contributor_index_failures
        from networked_players_graph_core.contributor_index import build_contributor_index

        catalog = json.loads(args.catalog.read_text())
        index = build_contributor_index(
            challenge=json.loads(args.challenge.read_text()),
            routes_universe=json.loads(args.routes_universe.read_text()),
            routes_rounds=json.loads(args.routes_rounds.read_text()),
            catalog=catalog,
            evidence_release_registry=json.loads(args.evidence_release_registry.read_text()),
            generated_at=args.generated_at,
        )
        failures = contributor_index_failures(index, catalog)
        if failures:
            raise ValueError(
                "refusing to write an invalid contributor index: " + "; ".join(failures)
            )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(index, indent=2) + "\n")
        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "catalog_version": index["catalog_version"],
                    "contributor_index_version": index["contributor_index_version"],
                    "contributors": len(index["contributors"]),
                },
                indent=2,
            )
        )
        return 0

    if args.command == "validate-contributor-index":
        from networked_players_contracts.contributor_index import contributor_index_failures

        index = json.loads(args.index.read_text())
        catalog = json.loads(args.catalog.read_text())
        failures = contributor_index_failures(index, catalog)
        if failures:
            raise ValueError("; ".join(failures))
        print(json.dumps({"ok": True, "contributors": len(index["contributors"])}, indent=2))
        return 0

    if args.command == "build-album-hop-distances":
        from networked_players_contracts.album_hop_distances import album_hop_distances_failures
        from networked_players_graph_core.contributor_index import build_album_hop_distances

        catalog = json.loads(args.catalog.read_text())
        challenge = json.loads(args.challenge.read_text())
        routes_rounds = json.loads(args.routes_rounds.read_text())
        contributor_index = json.loads(args.contributor_index.read_text())
        artifact = build_album_hop_distances(
            challenge=challenge,
            routes_rounds=routes_rounds,
            catalog=catalog,
            generated_at=args.generated_at,
            contributor_index=contributor_index,
        )
        failures = album_hop_distances_failures(artifact, catalog, contributor_index)
        if failures:
            raise ValueError(
                "refusing to write an invalid album-hop-distances artifact: " + "; ".join(failures)
            )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(artifact, indent=2) + "\n")
        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "catalog_version": artifact["catalog_version"],
                    "album_hop_distances_version": artifact["album_hop_distances_version"],
                    "entries": len(artifact["entries"]),
                },
                indent=2,
            )
        )
        return 0

    if args.command == "validate-album-hop-distances":
        from networked_players_contracts.album_hop_distances import album_hop_distances_failures

        artifact = json.loads(args.artifact.read_text())
        catalog = json.loads(args.catalog.read_text())
        contributor_index = json.loads(args.contributor_index.read_text())
        failures = album_hop_distances_failures(artifact, catalog, contributor_index)
        if failures:
            raise ValueError("; ".join(failures))
        print(json.dumps({"ok": True, "entries": len(artifact["entries"])}, indent=2))
        return 0

    if args.command == "build-pathfinding-graph":
        from networked_players_contracts.pathfinding_graph import pathfinding_graph_failures
        from networked_players_graph_core.graph import CreditGraph, EvidenceReleasePreference
        from networked_players_graph_core.pathfinding_graph import build_pathfinding_graph

        catalog = json.loads(args.catalog.read_text())
        album_credit_membership = json.loads(args.album_credit_membership.read_text())
        onehop_manifest = json.loads((args.onehop_root / "manifest.json").read_text())
        snapshot_date = str(onehop_manifest["snapshot_date"])

        # The pathfinding graph is the ONE consumer that opts into a ranked
        # evidence release (ADR 0059). Its edges are shown to a player as
        # "here is why we say these two worked together", so the lowest
        # Discogs database id -- which is what `min(release_id)` means, and
        # which skews toward early-listed 12" singles, mashups and
        # bootlegs -- is the wrong representative. Every other consumer
        # (challenge, record routes, cohort connectivity) keeps the
        # historical collapse untouched, so this changes no artifact but
        # this one. The pair SET is identical either way; only which
        # release evidences each pair moves.
        evidence_preference = EvidenceReleasePreference(
            preferred_release_ids=tuple(
                int(album["main_release_id"])
                for album in catalog["albums"]
                if album.get("main_release_id") is not None
            )
        )

        with CreditGraph.open(
            args.onehop_root,
            memory_limit=args.memory_limit,
            threads=args.threads,
            evidence_release_preference=evidence_preference,
        ) as graph:
            pathfinding_graph = build_pathfinding_graph(
                graph,
                catalog,
                album_credit_membership,
                snapshot_date=snapshot_date,
                generated_at=args.generated_at,
                schema_version=args.schema_version,
                quiet=args.quiet,
            )

        failures = pathfinding_graph_failures(pathfinding_graph, catalog)
        if failures:
            raise ValueError(
                "refusing to write an invalid pathfinding graph: " + "; ".join(failures)
            )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(pathfinding_graph, indent=2) + "\n")
        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "catalog_version": pathfinding_graph["catalog_version"],
                    "pathfinding_graph_version": pathfinding_graph["pathfinding_graph_version"],
                    "nodes": len(pathfinding_graph["node_ids"]),
                    "edges": len(pathfinding_graph["neighbors"]) // 2,
                    "album_virtual_nodes": len(pathfinding_graph["album_virtual_nodes"]),
                },
                indent=2,
            )
        )
        return 0

    if args.command == "validate-pathfinding-graph":
        from networked_players_contracts.pathfinding_graph import pathfinding_graph_failures

        graph_payload = json.loads(args.graph.read_text())
        catalog = json.loads(args.catalog.read_text())
        failures = pathfinding_graph_failures(graph_payload, catalog)
        if failures:
            raise ValueError("; ".join(failures))
        print(
            json.dumps(
                {"ok": True, "nodes": len(graph_payload["node_ids"])},
                indent=2,
            )
        )
        return 0

    if args.command == "build-prominence":
        from networked_players_contracts.prominence import prominence_failures
        from networked_players_graph_core.prominence import build_prominence

        pathfinding_graph = json.loads(args.pathfinding_graph.read_text())
        evidence_release_registry = json.loads(args.evidence_release_registry.read_text())

        prominence = build_prominence(
            pathfinding_graph=pathfinding_graph,
            evidence_release_registry=evidence_release_registry,
            generated_at=args.generated_at,
        )

        failures = prominence_failures(prominence, pathfinding_graph)
        if failures:
            raise ValueError(
                "refusing to write an invalid prominence sidecar: " + "; ".join(failures)
            )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(prominence, indent=2) + "\n")
        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "catalog_version": prominence["catalog_version"],
                    "pathfinding_graph_version": prominence["pathfinding_graph_version"],
                    "prominence_version": prominence["prominence_version"],
                    "nodes": len(prominence["node_ids"]),
                },
                indent=2,
            )
        )
        return 0

    if args.command == "validate-prominence":
        from networked_players_contracts.prominence import prominence_failures

        prominence_payload = json.loads(args.prominence.read_text())
        pathfinding_graph = json.loads(args.pathfinding_graph.read_text())
        failures = prominence_failures(prominence_payload, pathfinding_graph)
        if failures:
            raise ValueError("; ".join(failures))
        print(
            json.dumps(
                {"ok": True, "nodes": len(prominence_payload["node_ids"])},
                indent=2,
            )
        )
        return 0

    if args.command == "build-search-index":
        from networked_players_contracts.search_index import search_index_failures
        from networked_players_graph_core.search_index import build_search_index

        catalog = json.loads(args.catalog.read_text())
        contributor_index = json.loads(args.contributor_index.read_text())

        search_index = build_search_index(
            catalog=catalog,
            contributor_index=contributor_index,
            generated_at=args.generated_at,
        )

        failures = search_index_failures(search_index, catalog, contributor_index)
        if failures:
            raise ValueError("refusing to write an invalid search index: " + "; ".join(failures))
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(search_index, indent=2) + "\n")
        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "catalog_version": search_index["catalog_version"],
                    "search_index_version": search_index["search_index_version"],
                    "entries": len(search_index["entries"]),
                },
                indent=2,
            )
        )
        return 0

    if args.command == "validate-search-index":
        from networked_players_contracts.search_index import search_index_failures

        search_index_payload = json.loads(args.search_index.read_text())
        catalog = json.loads(args.catalog.read_text())
        contributor_index = json.loads(args.contributor_index.read_text())
        failures = search_index_failures(search_index_payload, catalog, contributor_index)
        if failures:
            raise ValueError("; ".join(failures))
        print(
            json.dumps(
                {"ok": True, "entries": len(search_index_payload["entries"])},
                indent=2,
            )
        )
        return 0

    if args.command == "build-album-credit-membership":
        from networked_players_contracts.album_credit_membership import (
            album_credit_membership_failures,
        )
        from networked_players_graph_core.album_credit_membership import (
            build_album_credit_membership,
        )
        from networked_players_graph_core.graph import CreditGraph

        catalog = json.loads(args.catalog.read_text())
        onehop_manifest = json.loads((args.onehop_root / "manifest.json").read_text())
        onehop_snapshot = str(
            onehop_manifest.get("snapshot_date")
            or onehop_manifest["expansion"]["source_snapshot_date"]
        )
        # The artifact is stamped with the catalog's date, so credits from
        # another month would be published under a date they don't have.
        if onehop_snapshot != str(catalog["snapshot_date"]):
            raise ValueError(
                f"snapshot mismatch: {args.onehop_root} is {onehop_snapshot}, "
                f"the catalog is {catalog['snapshot_date']}"
            )
        with CreditGraph.open(
            args.onehop_root, memory_limit=args.memory_limit, threads=args.threads
        ) as graph:
            membership = build_album_credit_membership(
                graph, catalog, generated_at=args.generated_at, quiet=args.quiet
            )

        failures = album_credit_membership_failures(membership, catalog)
        if failures:
            raise ValueError(
                "refusing to write an invalid album-credit-membership artifact: "
                + "; ".join(failures)
            )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(membership, indent=2) + "\n")
        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "catalog_version": membership["catalog_version"],
                    "album_credit_membership_version": membership[
                        "album_credit_membership_version"
                    ],
                    "albums": len(membership["albums"]),
                },
                indent=2,
            )
        )
        return 0

    if args.command == "validate-album-credit-membership":
        from networked_players_contracts.album_credit_membership import (
            album_credit_membership_failures,
        )

        membership = json.loads(args.membership.read_text())
        catalog = json.loads(args.catalog.read_text())
        failures = album_credit_membership_failures(membership, catalog)
        if failures:
            raise ValueError("; ".join(failures))
        print(json.dumps({"ok": True, "albums": len(membership["albums"])}, indent=2))
        return 0

    if args.command == "build-evidence-release-registry":
        from networked_players_contracts.evidence_release_registry import (
            evidence_release_registry_failures,
        )
        from networked_players_graph_core.evidence_release_registry import (
            build_evidence_release_registry,
        )
        from networked_players_graph_core.graph import CreditGraph

        catalog = json.loads(args.catalog.read_text())
        challenge = json.loads(args.challenge.read_text())
        routes_rounds = json.loads(args.routes_rounds.read_text())
        pathfinding_graph = json.loads(args.pathfinding_graph.read_text())
        album_art = json.loads(args.album_art.read_text())
        with CreditGraph.open(
            args.onehop_root, memory_limit=args.memory_limit, threads=args.threads
        ) as graph:
            registry = build_evidence_release_registry(
                graph,
                challenge=challenge,
                routes_rounds=routes_rounds,
                pathfinding_graph=pathfinding_graph,
                album_art=album_art,
                catalog=catalog,
                generated_at=args.generated_at,
            )

        failures = evidence_release_registry_failures(registry, catalog)
        if failures:
            raise ValueError(
                "refusing to write an invalid evidence-release registry: " + "; ".join(failures)
            )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(registry, indent=2) + "\n")
        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "catalog_version": registry["catalog_version"],
                    "evidence_release_registry_version": registry[
                        "evidence_release_registry_version"
                    ],
                    "release_ids": len(registry["release_ids"]),
                },
                indent=2,
            )
        )
        return 0

    if args.command == "validate-evidence-release-registry":
        from networked_players_contracts.evidence_release_registry import (
            evidence_release_registry_failures,
        )

        registry = json.loads(args.registry.read_text())
        catalog = json.loads(args.catalog.read_text())
        failures = evidence_release_registry_failures(registry, catalog)
        if failures:
            raise ValueError("; ".join(failures))
        print(json.dumps({"ok": True, "release_ids": len(registry["release_ids"])}, indent=2))
        return 0

    if args.command == "validate-public-artifacts":
        from networked_players_contracts import (
            public_artifacts_failures,
            public_artifacts_lineage_partially_declared,
            public_artifacts_lineage_undeclared,
        )

        daily_manifest_payload = json.loads(args.daily_manifest.read_text())
        # A schema-v2 manifest (ADR 0066) spans multiple frozen generations;
        # each entry must be verified against ITS OWN generation's pool, so
        # resolve every generations[].rounds_url to the real file on disk.
        # The published URLs are site-absolute ("/data/game/..."), which map
        # under apps/web/public/. A generation whose file is missing is left
        # out deliberately -- the v2 validator then reports it as unverifiable
        # rather than silently checking it against the wrong pool.
        manifest_rounds_by_generation: dict[str, Any] | None = None
        if daily_manifest_payload.get("schema_version") == 2:
            web_public_root = args.daily_manifest.resolve().parents[2]
            manifest_rounds_by_generation = {}
            for generation in daily_manifest_payload.get("generations") or []:
                generation_id = generation.get("generation_id")
                rounds_url = generation.get("rounds_url") or ""
                if not generation_id or not rounds_url.startswith("/data/"):
                    continue
                candidate = web_public_root / rounds_url.lstrip("/")
                if candidate.is_file():
                    manifest_rounds_by_generation[generation_id] = json.loads(candidate.read_text())

        # Loaded once so the lineage report below sees exactly what the
        # failure check saw.
        public_artifacts = dict(
            catalog=json.loads(args.catalog.read_text()),
            album_art=json.loads(args.album_art.read_text()),
            connection_universe=json.loads(args.connection_universe.read_text()),
            connection_rounds=json.loads(args.connection_rounds.read_text()),
            daily_manifest=daily_manifest_payload,
            daily_manifest_rounds_by_generation=manifest_rounds_by_generation,
            routes_universe=json.loads(args.routes_universe.read_text()),
            routes_rounds=json.loads(args.routes_rounds.read_text()),
            challenge=json.loads(args.challenge.read_text()),
            contributor_index=json.loads(args.contributor_index.read_text()),
            album_hop_distances=json.loads(args.album_hop_distances.read_text()),
            pathfinding_graph=json.loads(args.pathfinding_graph.read_text()),
            prominence=json.loads(args.prominence.read_text()),
            album_credit_membership=json.loads(args.album_credit_membership.read_text()),
            evidence_release_registry=json.loads(args.evidence_release_registry.read_text()),
            search_index=json.loads(args.search_index.read_text()),
            approved_pool=json.loads(args.approved_pool.read_text()),
            # None when no collections have been published (ADR 0074).
            collections=_load_published_collections(args.data_root),
        )
        report = public_artifacts_failures(
            **public_artifacts,
            daily_manifest_pin=json.loads(args.daily_manifest_pin.read_text()),
        )
        from networked_players_contracts import payload_budget_report

        budget_report = payload_budget_report(
            args.data_root, json.loads(args.payload_budgets.read_text())
        )
        report["payload_budgets"] = budget_report["failures"]
        ok = all(not failures for failures in report.values())
        print(
            json.dumps(
                {
                    "ok": ok,
                    "failures": report,
                    # Byte counts of published artifacts (publishable, not
                    # performance data); warnings are data, never failures.
                    "payload_budgets": {
                        "measured": budget_report["measured"],
                        "warnings": budget_report["warnings"],
                    },
                    # Data, not a failure (ADR 0072 section 1, "Stated limit"):
                    # live artifacts built before declared lineage existed pass
                    # but are listed until their next rebuild stamps inputs.
                    "lineage": {
                        "undeclared_inputs": public_artifacts_lineage_undeclared(
                            **public_artifacts
                        ),
                        "partially_declared_inputs": public_artifacts_lineage_partially_declared(
                            **public_artifacts
                        ),
                    },
                },
                indent=2,
            )
        )
        return 0 if ok else 1

    if args.command == "promote-collection":
        from .collection_promote import run_promote_collection

        return run_promote_collection(args)

    if args.command == "diff-artifact-version":
        from networked_players_contracts.artifact_diff import artifact_diff

        old = json.loads(args.old.read_text())
        new = json.loads(args.new.read_text())
        report = artifact_diff(old, new)
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0 if report["identical"] else 1

    if args.command == "fetch-dataset":
        import sys

        from .discogs.dataset_fetch import fetch_dataset, verify_dataset

        if args.verify_only:
            fetch_result = verify_dataset(args.dest)
        else:
            if not args.base_url:
                print("--base-url is required unless --verify-only is set", file=sys.stderr)
                return 2
            fetch_result = fetch_dataset(
                args.base_url,
                args.dest,
                max_total_bytes=args.max_total_bytes,
                headroom_bytes=args.headroom_bytes,
                timeout_seconds=args.timeout,
                overwrite=args.overwrite,
            )
        print(json.dumps(fetch_result, indent=2))
        return 0

    if args.command == "verify-dataset":
        from .discogs.dataset_fetch import verify_dataset

        print(json.dumps(verify_dataset(args.dest), indent=2))
        return 0

    if args.command == "export-graph-snapshot":
        from networked_players_graph_core.snapshot import export_graph_snapshot

        snapshot_manifest = export_graph_snapshot(
            args.dataset,
            args.output_root,
            memory_limit=args.memory_limit,
            threads=args.threads,
            max_artists_per_release=args.max_artists_per_release,
            temp_dir=args.temp_dir,
            overwrite=args.overwrite,
        )
        print(json.dumps(snapshot_manifest, indent=2, sort_keys=True))
        return 0

    if args.command == "import-cohort-source":
        from .cohort_source.extract import extract_candidates_from_file
        from .cohort_source.source import build_cohort_source_meta

        source = build_cohort_source_meta(
            source_url=args.source_url,
            page_title=args.source_title,
            saved_at=args.saved_at,
            operator_note=args.operator_note,
            raw_html_path=args.input,
        )
        extracted = extract_candidates_from_file(args.input, source=source)
        extracted.write(args.output)
        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "candidate_count": len(extracted.candidates),
                    "low_confidence_count": sum(
                        c.confidence == "low" for c in extracted.candidates
                    ),
                    "missing_link_count": sum(
                        c.master_id is None and c.release_id is None for c in extracted.candidates
                    ),
                },
                indent=2,
            )
        )
        return 0

    if args.command == "resolve-cohort":
        from networked_players_graph_core.cohort_resolve import (
            build_resolved_cohort,
            write_resolved_cohort,
        )
        from networked_players_graph_core.graph import CreditGraph

        extracted = json.loads(args.extracted.read_text())
        dataset_manifest = json.loads((args.dataset / "manifest.json").read_text())

        with CreditGraph.open(
            args.dataset,
            memory_limit=args.memory_limit,
            threads=args.threads,
            max_artists_per_release=args.max_artists_per_release,
            temp_dir=args.temp_dir,
        ) as graph:
            resolved_artifact = build_resolved_cohort(
                graph,
                extracted,
                dataset_snapshot_date=str(dataset_manifest["snapshot_date"]),
                max_workers=args.max_workers,
            )

        write_resolved_cohort(resolved_artifact, args.output)
        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "resolved_count": len(resolved_artifact["resolved"]),
                    "unresolved_count": len(resolved_artifact["unresolved"]),
                },
                indent=2,
            )
        )
        return 0

    if args.command == "score-cohort-connectivity":
        import sys

        from networked_players_graph_core.cohort_scoring import score_cohort_to_directory

        from .cohort_preflight import memory_limit_preflight_failure

        if not args.skip_preflight:
            preflight_failure = memory_limit_preflight_failure(args.memory_limit)
            if preflight_failure is not None:
                print(preflight_failure, file=sys.stderr)
                return 1

        dataset_manifest = json.loads((args.dataset / "manifest.json").read_text())
        if "expansion" not in dataset_manifest:
            print(
                f"ERROR: {args.dataset} is a full snapshot, not a bounded scoring corpus. "
                "Pass the one-hop corpus.",
                file=sys.stderr,
            )
            return 1

        summary = score_cohort_to_directory(
            resolved_path=args.resolved,
            dataset_path=args.dataset,
            output_dir=args.output_dir,
            memory_limit=args.memory_limit,
            threads=args.threads,
            max_artists_per_release=args.max_artists_per_release,
            temp_dir=args.temp_dir,
            max_hops=args.max_hops,
            max_pairs=args.max_pairs,
            max_frontier_expansion=args.max_frontier_expansion,
            pair_timeout_seconds=args.pair_timeout_seconds,
            max_workers=args.max_workers,
            max_reach_rows=args.max_reach_rows,
            release_format_policy=args.release_format_policy,
        )
        print(json.dumps(summary, indent=2, sort_keys=True))
        return 0

    if args.command == "promote-playable-cohort":
        import sys

        from networked_players_graph_core.cohort_promote import (
            promote_playable_cohort,
            write_playable_cohort,
        )

        resolved = json.loads(args.resolved.read_text())
        connectivity = json.loads(args.connectivity.read_text())
        selection = json.loads(args.selection.read_text())

        playable_artifact = promote_playable_cohort(
            resolved, connectivity, selection, cohort_id=args.cohort_id
        )
        write_playable_cohort(playable_artifact, args.output)
        print(
            f"Wrote {args.output}. Before committing, walk the prepublish checklist in "
            "docs/PUBLIC_PRIVATE_BOUNDARY.md -- validate_playable_cohort() checks structure "
            "and known leak patterns, not editorial judgment.",
            file=sys.stderr,
        )
        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "album_count": len(playable_artifact["albums"]),
                    "pair_count": len(playable_artifact["pairs"]),
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0

    if args.command == "validate-playable-cohort":
        from networked_players_graph_core.cohort_promote import validate_playable_cohort

        playable_artifact = json.loads(args.input.read_text())
        validate_playable_cohort(playable_artifact)
        print(json.dumps({"ok": True}, indent=2))
        return 0

    if args.command == "validate-connectivity":
        from networked_players_graph_core.cohort_connectivity import validate_connectivity

        connectivity_artifact = json.loads(args.input.read_text())
        validate_connectivity(connectivity_artifact)
        print(json.dumps({"ok": True}, indent=2))
        return 0

    if args.command == "draft-cohort-review":
        from networked_players_graph_core.cohort_promote import draft_selection_template

        connectivity = json.loads(args.connectivity.read_text())
        template = draft_selection_template(connectivity)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(template, indent=2, sort_keys=True) + "\n")

        clean_count = sum(1 for c in template["candidate_pairs"] if not c["warnings"])
        print(
            json.dumps(
                {
                    "output": str(args.output),
                    "candidate_count": len(template["candidate_pairs"]),
                    "clean_count": clean_count,
                    "flagged_count": len(template["candidate_pairs"]) - clean_count,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0

    if args.command == "draft-cohort-editorial-review":
        from .cohort_editorial import build_editorial_packet, write_editorial_packet

        resolved = json.loads(args.resolved.read_text())
        connectivity = json.loads(args.connectivity.read_text())
        if args.enrich_images:
            from .discogs.api_client import ApiClient, ReleaseCache, fetch_releases, load_token

            release_ids = sorted(
                {int(album["release_id"]) for album in resolved.get("resolved", [])}
            )
            fetch_releases(
                release_ids,
                client=ApiClient(token=load_token(), request_delay_seconds=args.request_delay),
                cache=ReleaseCache(args.api_cache_dir),
            )
        from networked_players_graph_core.graph import CreditGraph

        from .cohort_editorial import EvidenceLookup

        evidence_graph: CreditGraph | None = None
        lookup: EvidenceLookup | None = None
        if args.dataset is not None:
            # `build_edges=False`: explaining hops that were already found needs
            # evidence rows, not traversal, and skips the ~2.5 minute
            # credit_edges materialization.
            evidence_graph = CreditGraph.open(args.dataset, build_edges=False)
            opened = evidence_graph

            def lookup_evidence(
                release_id: int, artist_ids: set[int]
            ) -> tuple[dict[str, object] | None, list[dict[str, object]]]:
                return opened.release(release_id), opened.credit_rows(release_id, artist_ids)

            lookup = lookup_evidence
        try:
            packet = build_editorial_packet(
                resolved,
                connectivity,
                args.api_cache_dir,
                evidence_lookup=lookup,
            )
        finally:
            if evidence_graph is not None:
                evidence_graph.close()
        write_editorial_packet(packet, args.output_json, args.output_markdown)
        print(
            json.dumps(
                {
                    "output_json": str(args.output_json),
                    "output_markdown": str(args.output_markdown),
                    "suggested_count": len(packet["suggested_pairs"]),
                    "review_required_count": packet["review_required_count"],
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0

    if args.command == "cohort-pipeline-status":
        from .cohort_status import build_status_report, format_status_report

        report = build_status_report(
            source_id=args.source_id,
            analysis_dir=args.analysis_dir,
            review_dir=args.review_dir,
            promoted_artifact=args.promoted_artifact,
            web_manifest=args.web_manifest,
            web_import_map=args.web_import_map,
            jobs_dir=args.jobs_dir,
        )
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            print(format_status_report(report))
        return 0

    if args.command == "cohort-pipeline-preflight":
        from .cohort_preflight import build_preflight_report, format_preflight_report

        report = build_preflight_report(
            source_id=args.source_id,
            source_html=args.source_html,
            parsed_dataset=args.parsed_dataset,
            onehop_dataset=args.onehop_dataset,
            source_url=args.source_url,
            source_title=args.source_title,
        )
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            print(format_preflight_report(report))
        return 0 if report["ready"] else 1

    raise AssertionError(f"unhandled command: {args.command}")
