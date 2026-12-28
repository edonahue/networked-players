// Network Explorer (Phase 2 Slice G): a focused, bounded, non-force-directed
// expandable graph around one album or contributor at a time. Pure, DOM-free
// state derivation over the same pathfinding graph Connect Two Records uses
// (ADR 0050/0052) -- no new backend artifact, no unbounded growth: every
// view shows the center plus a capped neighbor radius, never the whole
// graph, and clicking a neighbor REPLACES the view (recenters) rather than
// adding to it.

import type { PathfindingGraph } from "./pathfindingGraph";
import type { Contributor } from "../data/contributors";
import {
  performanceCategories,
  type PerformanceCategory,
} from "./roleTaxonomy";

export const MAX_NEIGHBORS = 24;

export interface ExplorerNode {
  artistId: number;
  name: string;
  roleCategories: string[];
  isCenter: boolean;
}

export interface ExplorerEdge {
  neighborArtistId: number;
  releaseId: number;
  roleCenter: string;
  roleNeighbor: string;
}

export interface ExplorerView {
  center: ExplorerNode;
  neighbors: ExplorerNode[];
  edges: ExplorerEdge[];
  /** True when this center has more real neighbors than `MAX_NEIGHBORS` --
   * shown so the UI can say "showing 24 of 61", never imply completeness. */
  truncated: boolean;
  /** The real total neighbor count before truncation -- always
   * `neighbors.length` when `truncated` is false, always the count "showing
   * 24 of 61" needs when it's true. Exposed unconditionally rather than
   * only when truncated, so a caller never has to special-case which field
   * holds the real total. */
  totalNeighborCount: number;
}

/** Rank descending (prominence/degree), tying on `neighborArtistId`
 * ascending for a deterministic total order -- extracted so `selectTopK`
 * can reuse the exact same ordering a full sort would produce. */
function compareCandidates(
  a: { neighborArtistId: number },
  b: { neighborArtistId: number },
  rankOf: (artistId: number) => number,
): number {
  const byRank = rankOf(b.neighborArtistId) - rankOf(a.neighborArtistId);
  return byRank !== 0 ? byRank : a.neighborArtistId - b.neighborArtistId;
}

/** Sifts `heap[start]` down into a max-heap-of-"worst" (root is always the
 * single worst-ranked element currently kept), per `worseThan`. */
function siftDown<T>(
  heap: T[],
  start: number,
  worseThan: (a: T, b: T) => boolean,
): void {
  let i = start;
  for (;;) {
    const left = 2 * i + 1;
    const right = 2 * i + 2;
    let worst = i;
    if (left < heap.length && worseThan(heap[left], heap[worst])) worst = left;
    if (right < heap.length && worseThan(heap[right], heap[worst]))
      worst = right;
    if (worst === i) return;
    [heap[i], heap[worst]] = [heap[worst], heap[i]];
    i = worst;
  }
}

/** The top `k` candidates per `compareCandidates`, in that same sorted
 * order -- without sorting a center node's full raw degree only to discard
 * everything past the display cap (graph-expansion Phase 1, ADR 0070
 * addendum's recenter-cost investigation: a real, if small at today's real
 * hub degrees, `O(d log d)` cost on the center's own uncapped neighbor
 * count). A bounded max-heap-of-the-worst-kept gets this to `O(d log k)`:
 * each of the `d` candidates does one O(1) comparison against the current
 * worst-kept, and only the rare candidate that's actually better pays for
 * a `log k` sift-down, instead of every candidate paying `log d` in a full
 * sort. Falls back to a plain full sort when there's nothing to trim
 * (`candidates.length <= k`), since every candidate is kept either way. */
function selectTopK<T extends { neighborArtistId: number }>(
  candidates: T[],
  k: number,
  rankOf: (artistId: number) => number,
): T[] {
  if (candidates.length <= k) {
    return [...candidates].sort((a, b) => compareCandidates(a, b, rankOf));
  }
  const worseThan = (a: T, b: T) => compareCandidates(a, b, rankOf) > 0;
  const heap: T[] = candidates.slice(0, k);
  for (let i = Math.floor(heap.length / 2) - 1; i >= 0; i--) {
    siftDown(heap, i, worseThan);
  }
  for (let i = k; i < candidates.length; i++) {
    const candidate = candidates[i];
    if (worseThan(heap[0], candidate)) {
      heap[0] = candidate;
      siftDown(heap, 0, worseThan);
    }
  }
  return heap.sort((a, b) => compareCandidates(a, b, rankOf));
}

function roleCategoriesFor(
  artistId: number,
  contributorByArtistId: Map<number, Contributor>,
): string[] {
  return contributorByArtistId.get(artistId)?.role_categories ?? [];
}

/** Display categories of `roleTaxonomy.ts` in the contributor index's own,
 * coarser vocabulary, which the filter chips use. */
const INDEX_CATEGORY: Record<PerformanceCategory, string> = {
  vocals: "vocals",
  "guitar-bass": "strings",
  strings: "strings",
  keys: "percussion_keys",
  "drums-percussion": "percussion_keys",
  "horns-winds": "brass_woodwind",
  other: "performance",
};

/** What the shown connection credits this neighbor with, so a filter speaks
 * about the line on screen. Only a small part of the graph's artists has a
 * contributor index entry, and that entry sums up other connections; it is
 * used only when the credit names no performance at all. */
function neighborCategories(
  roleNeighbor: string,
  artistId: number,
  contributorByArtistId: Map<number, Contributor>,
): string[] {
  const fromEdge = performanceCategories(roleNeighbor).map(
    (category) => INDEX_CATEGORY[category],
  );
  return fromEdge.length > 0
    ? [...new Set(fromEdge)]
    : roleCategoriesFor(artistId, contributorByArtistId);
}

/** The bounded neighborhood of one artist in the pathfinding graph, ranked
 * by `rankByArtistId` (graph-expansion Phase 1's prominence sidecar --
 * `albums_2hop`/`decade_span`-weighted, deliberately not raw degree, so a
 * hub doesn't drown out a genuinely structural bridge) when supplied, so
 * the neighbors most worth seeing first surface before the display cap.
 * Falls back to the contributor index's own `connection_count` when no
 * prominence data is available (a fetch failure, or a graph the prominence
 * sidecar hasn't been generated for yet) -- degraded ranking, never a
 * missing view. Either way, ties break on `neighborArtistId` ascending, a
 * deterministic total order rather than relying on `Array.prototype.sort`'s
 * stability alone: `maxNeighbors` grows across repeated calls as a visitor
 * pages in more of the same neighborhood (`explorerStage.ts`'s "show more"),
 * and a reshuffled tie order between those calls would make already-shown
 * neighbors silently change position. Returns null if the artist isn't in
 * this graph's scope at all. */
export function buildView(
  graph: PathfindingGraph,
  artistIndex: Map<number, number>,
  contributorByArtistId: Map<number, Contributor>,
  centerArtistId: number,
  maxNeighbors: number = MAX_NEIGHBORS,
  rankByArtistId: ReadonlyMap<number, number> | null = null,
): ExplorerView | null {
  // Defense-in-depth, mirroring the neighbor-side guard below: a v2 graph's
  // node_ids legitimately contains negative virtual album-anchor ids
  // (ADR 0058), so artistIndex.get would otherwise happily resolve one and
  // build a "view" centered on a synthetic album node rather than a real
  // contributor. Every real caller (explorerStage.ts) only ever passes a
  // real, positive artist id today -- this guard has no effect on any
  // currently-reachable input, only on a future caller that might not
  // uphold that.
  if (centerArtistId < 0) return null;
  const centerIndex = artistIndex.get(centerArtistId);
  if (centerIndex === undefined) return null;

  const start = graph.offsets[centerIndex];
  const end = graph.offsets[centerIndex + 1];
  const candidates: {
    neighborArtistId: number;
    releaseId: number;
    roleCenter: string;
    roleNeighbor: string;
  }[] = [];
  for (let slot = start; slot < end; slot++) {
    const neighborIndex = graph.neighbors[slot];
    const neighborArtistId = graph.node_ids[neighborIndex];
    // v2 graphs (ADR 0058) add one synthetic, negative-id virtual node per
    // catalog album, bidirectionally edge-connected to every real credited
    // contributor -- Explorer walks real people's real neighborhoods, never
    // a virtual album anchor. Real Discogs artist_ids are always positive,
    // so this also doubles as a defensive check against the sentinel role
    // ever leaking through on a v2 graph.
    if (neighborArtistId < 0) continue;
    candidates.push({
      neighborArtistId,
      releaseId: graph.evidence_release_ids[slot],
      roleCenter: graph.edge_role_a[slot],
      roleNeighbor: graph.edge_role_b[slot],
    });
  }

  const degreeOf = (artistId: number) =>
    contributorByArtistId.get(artistId)?.connection_count ?? 0;
  const rankOf = (artistId: number) =>
    rankByArtistId?.get(artistId) ?? degreeOf(artistId);

  const shown = selectTopK(candidates, maxNeighbors, rankOf);
  const center: ExplorerNode = {
    artistId: centerArtistId,
    name: graph.names[centerIndex],
    roleCategories: roleCategoriesFor(centerArtistId, contributorByArtistId),
    isCenter: true,
  };
  const neighbors: ExplorerNode[] = shown.map((edge) => ({
    artistId: edge.neighborArtistId,
    name:
      graph.names[artistIndex.get(edge.neighborArtistId) ?? -1] ??
      `Artist ${edge.neighborArtistId}`,
    roleCategories: neighborCategories(
      edge.roleNeighbor,
      edge.neighborArtistId,
      contributorByArtistId,
    ),
    isCenter: false,
  }));
  const edges: ExplorerEdge[] = shown.map((edge) => ({
    neighborArtistId: edge.neighborArtistId,
    releaseId: edge.releaseId,
    roleCenter: edge.roleCenter,
    roleNeighbor: edge.roleNeighbor,
  }));

  return {
    center,
    neighbors,
    edges,
    truncated: candidates.length > maxNeighbors,
    totalNeighborCount: candidates.length,
  };
}

/** A node is dimmed (not removed -- evidence stays visible even
 * de-emphasized) when a role filter is active and the node matches none of
 * the active categories. The center is exempt.
 *
 * The second reason this used to dim for -- a background-engineering-only
 * edge (Mastered By/Recorded By/Mixed By), added 2026-08-31 -- was removed
 * with the ADR 0068 cutover to `graph.v3.json`. That check existed to
 * de-emphasize edges the broad graph contained but the product did not want
 * to promote; a performer-gated graph cannot contain such an edge at all,
 * so the branch could only ever have been dead code that still cost a
 * predicate call per neighbor. Dimming a real performer edge because its
 * role text also mentions mixing would now be actively wrong. */
export function isDimmed(
  node: ExplorerNode,
  activeCategories: ReadonlySet<string>,
): boolean {
  if (node.isCenter) return false;
  if (activeCategories.size > 0) {
    if (
      !node.roleCategories.some((category) => activeCategories.has(category))
    ) {
      return true;
    }
  }
  return false;
}
