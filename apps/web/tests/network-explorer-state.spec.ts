// Unit specs for the Network Explorer's pure state derivation (ADR 0052) --
// a small fixture graph, no browser needed.

import { expect, test } from "@playwright/test";
import {
  ALBUM_ANCHOR_SENTINEL,
  buildArtistIndex,
} from "../src/game/pathfindingGraph";
import type { PathfindingGraph } from "../src/game/pathfindingGraph";
import {
  MAX_NEIGHBORS,
  buildView,
  isDimmed,
} from "../src/game/networkExplorer";
import type { Contributor } from "../src/data/contributors";

// A star graph: center 100 connects to 200, 300, 400.
function starGraph(): PathfindingGraph {
  return {
    schema_version: 1,
    catalog_version: "catalog-v1-test",
    snapshot_date: "20260601",
    generated_at: "2026-08-03T00:00:00+00:00",
    source: "test",
    license: "test",
    node_ids: new Int32Array([100, 200, 300, 400]),
    names: ["Alice", "Bob", "Cara", "Dan"],
    offsets: new Int32Array([0, 3, 4, 5, 6]),
    neighbors: new Int32Array([1, 2, 3, 0, 0, 0]),
    evidence_release_ids: new Int32Array([1, 2, 3, 1, 2, 3]),
    edge_role_a: [
      "Producer",
      "Producer",
      "Producer",
      "Guitar",
      "Bass",
      "Drums",
    ],
    edge_role_b: [
      "Guitar",
      "Bass",
      "Drums",
      "Producer",
      "Producer",
      "Producer",
    ],
    pathfinding_graph_version: "pathfinding-graph-v1-20260601-test",
  };
}

// Same star graph as starGraph(), but on a v2 schema with one extra virtual
// album-anchor node (-1) bidirectionally connected to the center (100) --
// exactly the shape a real catalog artist gets in graph.v3.json (ADR 0058)
// once they're credited on any catalog album.
function starGraphWithAlbumAnchor(): PathfindingGraph {
  return {
    schema_version: 2,
    catalog_version: "catalog-v1-test",
    snapshot_date: "20260601",
    generated_at: "2026-08-09T00:00:00+00:00",
    source: "test",
    license: "test",
    node_ids: new Int32Array([-1, 100, 200, 300, 400]),
    names: ["First Light (album anchor)", "Alice", "Bob", "Cara", "Dan"],
    offsets: new Int32Array([0, 1, 5, 6, 7, 8]),
    neighbors: new Int32Array([1, 0, 2, 3, 4, 1, 1, 1]),
    evidence_release_ids: new Int32Array([10, 10, 1, 2, 3, 1, 2, 3]),
    edge_role_a: [
      ALBUM_ANCHOR_SENTINEL,
      "Producer",
      "Producer",
      "Producer",
      "Producer",
      "Guitar",
      "Bass",
      "Drums",
    ],
    edge_role_b: [
      "Producer",
      ALBUM_ANCHOR_SENTINEL,
      "Guitar",
      "Bass",
      "Drums",
      "Producer",
      "Producer",
      "Producer",
    ],
    pathfinding_graph_version: "pathfinding-graph-v2-20260601-test",
    album_virtual_nodes: [
      { album_id: "master-1", virtual_artist_id: -1, main_release_id: 10 },
    ],
  };
}

function contributor(
  overrides: Partial<Contributor> & { artist_id: number },
): Contributor {
  return {
    name: `Artist ${overrides.artist_id}`,
    role_categories: ["engineering"],
    role_text_examples: [],
    albums: [],
    decade_activity: [],
    connection_count: 1,
    neighboring_contributor_ids: [],
    evidence: [],
    interesting_next_step: null,
    ...overrides,
  };
}

test("buildView centers on the requested artist and includes its neighbors", () => {
  const graph = starGraph();
  const index = buildArtistIndex(graph);
  const view = buildView(graph, index, new Map(), 100);
  expect(view).not.toBeNull();
  expect(view?.center.artistId).toBe(100);
  expect(view?.center.isCenter).toBe(true);
  expect(view?.neighbors.map((n) => n.artistId).sort()).toEqual([
    200, 300, 400,
  ]);
  expect(view?.truncated).toBe(false);
});

test("buildView returns null for an artist outside the graph", () => {
  const graph = starGraph();
  const index = buildArtistIndex(graph);
  expect(buildView(graph, index, new Map(), 999999)).toBeNull();
});

test("buildView ranks neighbors by degree and truncates beyond the cap", () => {
  // Reuse the star graph but request a cap of 2 -- the higher-degree
  // neighbors (by connection_count) should be kept.
  const graph = starGraph();
  const index = buildArtistIndex(graph);
  const byId = new Map<number, Contributor>([
    [200, contributor({ artist_id: 200, connection_count: 5 })],
    [300, contributor({ artist_id: 300, connection_count: 50 })],
    [400, contributor({ artist_id: 400, connection_count: 1 })],
  ]);
  const view = buildView(graph, index, byId, 100, 2);
  expect(view?.neighbors.map((n) => n.artistId)).toEqual([300, 200]);
  expect(view?.truncated).toBe(true);
});

// graph-expansion Phase 1 (plan §8): prominence's rank field, when
// supplied, ranks neighbors instead of connection_count -- a real
// behavior change, not just an additional optional param.
test("buildView ranks by the supplied prominence rank over connection_count", () => {
  const graph = starGraph();
  const index = buildArtistIndex(graph);
  // connection_count alone would rank 300 highest; the prominence map
  // inverts that -- 200 must win instead, proving rank is actually used,
  // not just accepted and ignored.
  const byId = new Map<number, Contributor>([
    [200, contributor({ artist_id: 200, connection_count: 1 })],
    [300, contributor({ artist_id: 300, connection_count: 50 })],
    [400, contributor({ artist_id: 400, connection_count: 25 })],
  ]);
  const rankByArtistId = new Map<number, number>([
    [200, 900],
    [300, 10],
    [400, 500],
  ]);
  const view = buildView(graph, index, byId, 100, 2, rankByArtistId);
  expect(view?.neighbors.map((n) => n.artistId)).toEqual([200, 400]);
});

test("buildView falls back to connection_count for an artist absent from the prominence map", () => {
  const graph = starGraph();
  const index = buildArtistIndex(graph);
  const byId = new Map<number, Contributor>([
    [200, contributor({ artist_id: 200, connection_count: 5 })],
    [300, contributor({ artist_id: 300, connection_count: 50 })],
    [400, contributor({ artist_id: 400, connection_count: 1 })],
  ]);
  // A prominence map that only covers ONE of the three neighbors (400,
  // explicitly ranked below where its own connection_count of 1 would
  // have placed it) -- the other two must still rank sensibly via the
  // connection_count fallback, not collapse to a tie at 0. 300 (rank 50)
  // beats 200 (falls back to its connection_count, 5) beats 400 (explicit
  // rank 5, tied with 200's fallback -- broken by the lower artistId).
  const rankByArtistId = new Map<number, number>([[400, 5]]);
  const view = buildView(graph, index, byId, 100, 2, rankByArtistId);
  expect(view?.neighbors.map((n) => n.artistId)).toEqual([300, 200]);
});

test("buildView breaks a rank tie on artistId ascending, deterministically", () => {
  const graph = starGraph();
  const index = buildArtistIndex(graph);
  const rankByArtistId = new Map<number, number>([
    [200, 10],
    [300, 10],
    [400, 10],
  ]);
  const view = buildView(graph, index, new Map(), 100, 3, rankByArtistId);
  expect(view?.neighbors.map((n) => n.artistId)).toEqual([200, 300, 400]);
});

// Paging (plan §6): calling buildView again with a larger cap must return
// the SAME leading neighbors in the SAME order, with new ones only ever
// appended -- the property "show more" depends on to avoid a visibly
// reshuffled neighborhood on every click.
test("buildView's ranking is stable across growing caps -- paging never reorders already-shown neighbors", () => {
  const graph = starGraph();
  const index = buildArtistIndex(graph);
  const rankByArtistId = new Map<number, number>([
    [200, 5],
    [300, 20],
    [400, 10],
  ]);
  const firstPage = buildView(graph, index, new Map(), 100, 1, rankByArtistId);
  const secondPage = buildView(graph, index, new Map(), 100, 2, rankByArtistId);
  const thirdPage = buildView(graph, index, new Map(), 100, 3, rankByArtistId);
  expect(firstPage?.neighbors.map((n) => n.artistId)).toEqual([300]);
  expect(secondPage?.neighbors.map((n) => n.artistId)).toEqual([300, 400]);
  expect(thirdPage?.neighbors.map((n) => n.artistId)).toEqual([300, 400, 200]);
  expect(thirdPage?.truncated).toBe(false);
});

test("buildView never surfaces a v2 graph's virtual album-anchor node as a neighbor", () => {
  const graph = starGraphWithAlbumAnchor();
  const index = buildArtistIndex(graph);
  const view = buildView(graph, index, new Map(), 100);
  expect(view).not.toBeNull();
  // Alice (100) is adjacent to the album anchor (-1) plus her three real
  // collaborators -- only the three real collaborators should ever appear.
  expect(view?.neighbors.map((n) => n.artistId).sort()).toEqual([
    200, 300, 400,
  ]);
  expect(view?.neighbors.some((n) => n.artistId < 0)).toBe(false);
  expect(
    view?.edges.some(
      (e) =>
        e.roleCenter === ALBUM_ANCHOR_SENTINEL ||
        e.roleNeighbor === ALBUM_ANCHOR_SENTINEL,
    ),
  ).toBe(false);
  expect(view?.truncated).toBe(false);
});

test("buildView returns null for a negative centerArtistId (a virtual album anchor)", () => {
  // Defense-in-depth (post-Phase-4 audit F8): the neighbor-side guard above
  // already keeps a virtual album anchor out of the neighbor list; this
  // guards buildView's own centerArtistId parameter the same way. -1 is a
  // real, resolvable node in this v2 fixture (it's in node_ids), so without
  // the guard this would previously have built a "view" centered on the
  // synthetic album node itself. Every real caller (explorerStage.ts) only
  // ever passes a real, positive artist id today -- this has no effect on
  // any currently-reachable input.
  const graph = starGraphWithAlbumAnchor();
  const index = buildArtistIndex(graph);
  expect(buildView(graph, index, new Map(), -1)).toBeNull();
});

test("MAX_NEIGHBORS is the default cap", () => {
  const graph = starGraph();
  const index = buildArtistIndex(graph);
  const view = buildView(graph, index, new Map(), 100);
  expect(view?.neighbors.length).toBeLessThanOrEqual(MAX_NEIGHBORS);
});

// A deterministic PRNG (mulberry32), not Math.random(), so a failure is
// reproducible from the seed alone.
function mulberry32(seed: number): () => number {
  let a = seed;
  return () => {
    a |= 0;
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

// A single center connected to `degree` neighbors, each real artist ids
// starting at 1000 -- large enough to exercise selectTopK's bounded-heap
// path (graph-expansion Phase 1, ADR 0070 addendum's recenter-cost
// investigation), not just its small-input full-sort fallback.
function hubGraph(degree: number): PathfindingGraph {
  const nodeIds = [100, ...Array.from({ length: degree }, (_, i) => 1000 + i)];
  const names = ["Hub", ...Array.from({ length: degree }, (_, i) => `N${i}`)];
  const neighbors: number[] = [];
  const evidenceReleaseIds: number[] = [];
  const edgeRoleA: string[] = [];
  const edgeRoleB: string[] = [];
  // The center's own row: every neighbor, in node_ids order (index 1..degree).
  for (let i = 0; i < degree; i++) {
    neighbors.push(i + 1);
    evidenceReleaseIds.push(i);
    edgeRoleA.push("Producer");
    edgeRoleB.push("Guitar");
  }
  // Each neighbor's own row: just the center back (index 0) -- irrelevant
  // to buildView(centered on 100), included only so offsets stay coherent.
  const offsets = [0, degree];
  for (let i = 0; i < degree; i++) {
    neighbors.push(0);
    evidenceReleaseIds.push(i);
    edgeRoleA.push("Guitar");
    edgeRoleB.push("Producer");
    offsets.push(offsets[offsets.length - 1] + 1);
  }
  return {
    schema_version: 1,
    catalog_version: "catalog-v1-test",
    snapshot_date: "20260601",
    generated_at: "2026-08-03T00:00:00+00:00",
    source: "test",
    license: "test",
    node_ids: new Int32Array(nodeIds),
    names,
    offsets: new Int32Array(offsets),
    neighbors: new Int32Array(neighbors),
    evidence_release_ids: new Int32Array(evidenceReleaseIds),
    edge_role_a: edgeRoleA,
    edge_role_b: edgeRoleB,
    pathfinding_graph_version: "pathfinding-graph-v1-20260601-test",
  };
}

// selectTopK (a bounded max-heap, ADR 0070 addendum's fix for buildView's
// full-sort-then-slice cost on a real hub's raw degree) must select and
// order EXACTLY what a naive full-sort-then-slice would, for any rank
// distribution -- this is the real correctness bar a heap-based rewrite
// has to clear, not just "looks plausible on one small fixture."
test("buildView's top-K selection matches a naive full sort, across many random rank distributions and cap sizes", () => {
  const rng = mulberry32(20260904);
  const degree = 300;
  const graph = hubGraph(degree);
  const index = buildArtistIndex(graph);
  for (let trial = 0; trial < 20; trial++) {
    const rankByArtistId = new Map<number, number>();
    for (let i = 0; i < degree; i++) {
      rankByArtistId.set(1000 + i, Math.floor(rng() * 1000));
    }
    // A naive reference: every real neighbor id, full-sorted the exact way
    // buildView documents (rank descending, tie-break artistId ascending).
    const expectedFullOrder = Array.from(
      { length: degree },
      (_, i) => 1000 + i,
    ).sort((a, b) => {
      const byRank =
        (rankByArtistId.get(b) ?? 0) - (rankByArtistId.get(a) ?? 0);
      return byRank !== 0 ? byRank : a - b;
    });
    for (const cap of [1, 5, 24, degree - 1, degree, degree + 10]) {
      const view = buildView(graph, index, new Map(), 100, cap, rankByArtistId);
      const expected = expectedFullOrder.slice(0, cap);
      expect(view?.neighbors.map((n) => n.artistId)).toEqual(expected);
    }
  }
});

test("isDimmed never dims the center", () => {
  const center = {
    artistId: 100,
    name: "Alice",
    roleCategories: [],
    isCenter: true,
  };
  expect(isDimmed(center, new Set(["vocals"]))).toBe(false);
});

test("isDimmed leaves nodes undimmed when no filter is active", () => {
  const node = {
    artistId: 200,
    name: "Bob",
    roleCategories: ["engineering"],
    isCenter: false,
  };
  expect(isDimmed(node, new Set())).toBe(false);
});

test("isDimmed dims a neighbor whose categories don't match the active filter", () => {
  const node = {
    artistId: 200,
    name: "Bob",
    roleCategories: ["engineering"],
    isCenter: false,
  };
  expect(isDimmed(node, new Set(["vocals"]))).toBe(true);
});

test("isDimmed does not dim a neighbor matching the active filter", () => {
  const node = {
    artistId: 200,
    name: "Bob",
    roleCategories: ["vocals", "strings"],
    isCenter: false,
  };
  expect(isDimmed(node, new Set(["vocals"]))).toBe(false);
});

// The 2026-08-31 background-engineering dimming branch was REMOVED with the
// ADR 0068 cutover to graph.v3.json. It existed to de-emphasize edges the
// broad graph contained (a neighbor reachable from this center only via a
// Mastered By/Mixed By credit) but the product did not want to promote. A
// performer-gated graph cannot contain such an edge at all, so the branch
// became unreachable -- and worse than dead: an edge whose role text
// mentions mixing ALONGSIDE a real performance credit is now a legitimate
// performer edge, and dimming it would be actively wrong.
//
// These tests pin the replacement contract: dimming depends on the role
// filter and center-exemption only.

test("isDimmed no longer dims a neighbor whose role text mentions mastering", () => {
  const node = {
    artistId: 200,
    name: "Bob",
    roleCategories: ["engineering"],
    isCenter: false,
  };
  // Reaches this center via what used to be a "background-only" pairing.
  // In graph.v3.json such an edge cannot exist; if one is somehow present,
  // it is a real documented edge and must render normally.
  expect(isDimmed(node, new Set())).toBe(false);
});

test("isDimmed still dims on an active role filter the node does not match", () => {
  const node = {
    artistId: 200,
    name: "Bob",
    roleCategories: ["engineering"],
    isCenter: false,
  };
  expect(isDimmed(node, new Set(["vocals"]))).toBe(true);
  expect(isDimmed(node, new Set(["engineering"]))).toBe(false);
});

test("isDimmed still exempts the center from every filter", () => {
  const center = {
    artistId: 100,
    name: "Alice",
    roleCategories: [],
    isCenter: true,
  };
  expect(isDimmed(center, new Set(["vocals"]))).toBe(false);
});

test("a neighbor's filter categories come from the connection on screen", () => {
  const graph = starGraphWithAlbumAnchor();
  const view = buildView(
    graph,
    buildArtistIndex(graph),
    new Map([[200, contributor({ artist_id: 200 })]]),
    100,
  );
  const byId = new Map(view?.neighbors.map((n) => [n.artistId, n]));
  // Bob's index entry says "engineering"; this connection credits a guitar.
  expect(byId.get(200)?.roleCategories).toEqual(["strings"]);
  // Dan has no index entry at all.
  expect(byId.get(400)?.roleCategories).toEqual(["percussion_keys"]);
});
