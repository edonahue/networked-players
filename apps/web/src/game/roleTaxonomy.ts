// Narrow TypeScript ports of real role-text token sets, each powering one
// filtered-search toggle on Connect Two Records: Rhythm Section
// (drums/bass) and Guitar Paths (guitar), both shipped in a Phase 2
// follow-up slice once role_mode_candidates.py's real measurement cleared
// the launch floor for them (170/455 and 109/196 candidate pairs
// respectively). A third mode, Behind the Glass (ADR 0053,
// PRODUCTION/ENGINEERING), was RETIRED by ADR 0068: it required
// producer/engineer credits on BOTH sides of every hop, and the
// performer-gated graph.v3.json contains no such edge, so it could only
// ever have reported "no path". This is
// deliberately NOT a full RoleCategory port -- each function answers one
// bounded question, mirroring role_mode_candidates.py's Python-side
// predicates exactly: Rhythm Section/Guitar Paths mirror eligibility.py's
// fine-grained `_ROLE_CATEGORY_BY_TOKEN` display-category tokens instead,
// since role_taxonomy.py's coarser STRINGS/PERCUSSION_KEYS buckets bundle
// guitar with bass/banjo/violin and drums with keys/organ -- too broad for
// an instrument-specific mode. Keep every token set in lockstep with its
// Python source by inspection -- a real 2026-08-04 gap where this drifted
// (Python's role_taxonomy.py gained "programmed by"/"drum programming"
// without this file being updated, silently changing real Behind-the-Glass
// eligibility Python-side while the shipped client stayed stale) is now
// covered by pinned parity cases in apps/web/tests/game-roletaxonomy.spec.ts,
// mirroring pathfindingGraph.ts's own BFS-parity pattern
// (pathfinding-bfs-parity.spec.ts) -- a manually-pinned golden value, not an
// automated cross-runner harness, so it still requires updating both sides
// by hand, but a forgotten update now fails a real test instead of silently
// shipping.

// eligibility.py's _ROLE_CATEGORY_BY_TOKEN entries mapping to "drums" or
// "bass" -- "percussion" is a separate display category and deliberately
// excluded, matching role_mode_candidates.py's _RHYTHM_SECTION_TOKENS
// (which selects on the "drums"/"bass" category values, not "percussion").
const RHYTHM_SECTION_TOKENS = new Set([
  "drums",
  "bass",
  "bass guitar",
  "double bass",
  "upright bass",
]);

// eligibility.py's _ROLE_CATEGORY_BY_TOKEN entries mapping to "guitar".
const GUITAR_TOKENS = new Set([
  "guitar",
  "acoustic guitar",
  "electric guitar",
  "lead guitar",
  "rhythm guitar",
  "slide guitar",
  "steel guitar",
  "pedal steel",
]);

// Verbatim port of eligibility.py's `_PERFORMER_ROLE_TOKENS` -- the full
// instrument/vocal token set, not one of the three narrow filter-mode sets
// above. Added for ADR 0059's recommended-route ranking, which needs a
// general "did a real performer bridge this hop" signal distinct from any
// one filter mode's instrument-specific question. Kept in step with the
// Python source by inspection, the same convention this file's header
// already documents, with its own pinned parity cases in
// apps/web/tests/game-roletaxonomy.spec.ts.
const PERFORMER_TOKENS = new Set([
  // Voice
  "vocals",
  "lead vocals",
  "co-lead vocals",
  "backing vocals",
  "background vocals",
  "additional vocals",
  "choir",
  "chorus",
  "voice",
  "rap",
  "spoken word",
  // Voice, range-qualified, and other explicit performance credits (ADR
  // 0068 real-corpus audit, 2026-09-01 -- kept in lockstep with
  // eligibility.py's own additions, same real corpus counts).
  "soprano vocals",
  "tenor vocals",
  "alto vocals",
  "baritone vocals",
  "bass vocals",
  "human beatbox",
  "whistling",
  "featuring",
  // Ensemble / generic self-declared performance (ADR 0068 audit).
  "performer",
  "musician",
  "instruments",
  "orchestra",
  "strings",
  // Found via PR 2's shadow-build diagnostic against the real one-hop
  // corpus (124,760 rows), not the original PR 1 audit -- the identical
  // case as "strings": a real collective brass-section performance credit.
  "horns",
  "soloist",
  // Turntablism (ADR 0068 audit).
  "turntables",
  "scratches",
  // Fretted / plucked / bowed strings
  "guitar",
  "acoustic guitar",
  "electric guitar",
  "lead guitar",
  "rhythm guitar",
  "slide guitar",
  "steel guitar",
  "pedal steel",
  "bass",
  "bass guitar",
  "double bass",
  "upright bass",
  "banjo",
  "mandolin",
  "ukulele",
  "sitar",
  "violin",
  "viola",
  "cello",
  "fiddle",
  "harp",
  // Fretted / plucked / bowed strings, additional real instruments (ADR
  // 0068 audit).
  "concertmaster",
  "zither",
  "dulcimer",
  "bouzouki",
  "kora",
  "autoharp",
  "dobro",
  // Percussion / keys
  "drums",
  "percussion",
  "congas",
  "bongos",
  "timpani",
  "tabla",
  "piano",
  "electric piano",
  "organ",
  "hammond organ",
  "keyboards",
  "synthesizer",
  "synth",
  "accordion",
  "harpsichord",
  "celesta",
  "vibraphone",
  "marimba",
  "xylophone",
  // Percussion / keys, additional real instruments (ADR 0068 audit).
  "tambourine",
  "cowbell",
  "steel drums",
  "theremin",
  "moog",
  "mellotron",
  "clavinet",
  "rhodes",
  "wurlitzer",
  "vocoder",
  "talk box",
  // Brass
  "trumpet",
  "trombone",
  "tuba",
  "french horn",
  "cornet",
  "flugelhorn",
  // Woodwind
  "saxophone",
  "alto saxophone",
  "tenor saxophone",
  "baritone saxophone",
  "soprano saxophone",
  "clarinet",
  "flute",
  "piccolo",
  "oboe",
  "bassoon",
  "bagpipes",
  "harmonica",
  // Woodwind / breath-performed, additional real instruments (ADR 0068
  // audit).
  "recorder",
  "didgeridoo",
  "whistle",
  "melodica",
  "kazoo",
]);

/** The credits in `roleText`, normalized. Bracketed notes go first: a note
 * can hold commas of its own ("Guitar [Acoustic, Uncredited]"), and splitting
 * before removing it would leave no part that reads "guitar". */
function roleComponents(roleText: string): string[] {
  return roleText
    .replace(/\[[^[\]]*\]/g, "")
    .split(",")
    .map((component) =>
      component
        .replace(/\[.*\]/g, "")
        .trim()
        .toLowerCase(),
    );
}

function matchesAnyComponent(roleText: string, tokens: Set<string>): boolean {
  if (!roleText) return false;
  return roleComponents(roleText).some((component) => tokens.has(component));
}

/** True when at least one comma-separated component of `roleText`
 * classifies as PRODUCTION or ENGINEERING. Fail-closed: empty/unrecognized
 * text never qualifies, matching eligibility_engineering.py's default. */

/** True when at least one comma-separated component of `roleText` is a
 * drums or bass credit. Fail-closed, same default as the other predicates
 * here. */
export function isRhythmSectionRole(roleText: string): boolean {
  return matchesAnyComponent(roleText, RHYTHM_SECTION_TOKENS);
}

/** True when at least one comma-separated component of `roleText` is a
 * guitar credit (any variant -- acoustic, electric, lead, slide, etc). */
export function isGuitarRole(roleText: string): boolean {
  return matchesAnyComponent(roleText, GUITAR_TOKENS);
}

/** True when at least one comma-separated component of `roleText` is a
 * recognized instrument/vocal token -- did a real performer sing or play
 * on this credit, as opposed to producing, engineering, composing, or a
 * packaging/business role. `None`/empty is always false: unlike the
 * edge-eligibility denylist, billing alone is not proof of performance.
 * Mirrors eligibility.py's `is_performer_role`. */
export function isPerformerRole(roleText: string): boolean {
  return matchesAnyComponent(roleText, PERFORMER_TOKENS);
}

/** Total token count, exported only so a test can assert it against
 * eligibility.py's `len(_PERFORMER_ROLE_TOKENS)`. This is a real, if
 * partial, cross-language drift guard: it does not name which token
 * changed the way the pinned per-token parity cases above do, but it
 * fails whenever either side's set grows or shrinks without a matching
 * edit on the other -- including a token neither side's pinned cases
 * happen to cover (round-4 Codex review finding on PR #203: the pinned
 * cases alone cannot catch that). Reproduce the Python side with:
 *   uv run python -c "from networked_players_graph_core.eligibility \
 *     import _PERFORMER_ROLE_TOKENS; print(len(_PERFORMER_ROLE_TOKENS))" */
export const PERFORMER_TOKEN_COUNT = PERFORMER_TOKENS.size;

/** Edge filter for `findPath`: both endpoints must be a drums/bass credit
 * on the bridging release -- a "Rhythm Section" connection end to end. */
export function rhythmSectionEdgeFilter(roleA: string, roleB: string): boolean {
  return isRhythmSectionRole(roleA) && isRhythmSectionRole(roleB);
}

/** Edge filter for `findPath`: both endpoints must be a guitar credit on
 * the bridging release -- a "Guitar Paths" connection end to end. */
export function guitarPathsEdgeFilter(roleA: string, roleB: string): boolean {
  return isGuitarRole(roleA) && isGuitarRole(roleB);
}

/** Display-only grouping of performer credits for the album page's roster
 * ("Who played on this record"). Not a port of any Python classification and
 * not used by pathfinding: it only decides which heading a credit sits under.
 * Membership in PERFORMER_TOKENS (isPerformerRole) stays the sole gate for
 * "is this a performance credit". */
export type PerformanceCategory =
  | "vocals"
  | "guitar-bass"
  | "keys"
  | "drums-percussion"
  | "strings"
  | "horns-winds"
  | "other";

export const PERFORMANCE_CATEGORY_ORDER: PerformanceCategory[] = [
  "vocals",
  "guitar-bass",
  "keys",
  "drums-percussion",
  "strings",
  "horns-winds",
  "other",
];

export const PERFORMANCE_CATEGORY_LABEL: Record<PerformanceCategory, string> = {
  vocals: "Vocals",
  "guitar-bass": "Guitar and bass",
  keys: "Keys and synths",
  "drums-percussion": "Drums and percussion",
  strings: "Strings",
  "horns-winds": "Horns and woodwinds",
  other: "Other performers",
};

const CATEGORY_TOKENS: Record<
  Exclude<PerformanceCategory, "other">,
  Set<string>
> = {
  vocals: new Set([
    "vocals",
    "lead vocals",
    "co-lead vocals",
    "backing vocals",
    "background vocals",
    "additional vocals",
    "choir",
    "chorus",
    "voice",
    "rap",
    "spoken word",
    "soprano vocals",
    "tenor vocals",
    "alto vocals",
    "baritone vocals",
    "bass vocals",
    "human beatbox",
    "whistling",
    "featuring",
    "vocoder",
    "talk box",
  ]),
  "guitar-bass": new Set([
    ...GUITAR_TOKENS,
    "bass",
    "bass guitar",
    "double bass",
    "upright bass",
    "banjo",
    "mandolin",
    "ukulele",
    "sitar",
    "zither",
    "dulcimer",
    "bouzouki",
    "kora",
    "autoharp",
    "dobro",
  ]),
  keys: new Set([
    "piano",
    "electric piano",
    "organ",
    "hammond organ",
    "keyboards",
    "synthesizer",
    "synth",
    "accordion",
    "harpsichord",
    "celesta",
    "theremin",
    "moog",
    "mellotron",
    "clavinet",
    "rhodes",
    "wurlitzer",
  ]),
  "drums-percussion": new Set([
    "drums",
    "percussion",
    "congas",
    "bongos",
    "timpani",
    "tabla",
    "vibraphone",
    "marimba",
    "xylophone",
    "tambourine",
    "cowbell",
    "steel drums",
    "turntables",
    "scratches",
  ]),
  strings: new Set([
    "violin",
    "viola",
    "cello",
    "fiddle",
    "harp",
    "concertmaster",
    "strings",
    "orchestra",
  ]),
  "horns-winds": new Set([
    "horns",
    "trumpet",
    "trombone",
    "tuba",
    "french horn",
    "cornet",
    "flugelhorn",
    "saxophone",
    "alto saxophone",
    "tenor saxophone",
    "baritone saxophone",
    "soprano saxophone",
    "clarinet",
    "flute",
    "piccolo",
    "oboe",
    "bassoon",
    "bagpipes",
    "harmonica",
    "recorder",
    "didgeridoo",
    "whistle",
    "melodica",
    "kazoo",
  ]),
};

/** The display category of the first performer component in `roleText`, or
 * `null` when no component is a performer token (a non-performance credit).
 * Components that are performer tokens but not in a named instrument family
 * (e.g. "performer", "musician", "soloist") land in "other". */
export function performanceCategory(
  roleText: string | null,
): PerformanceCategory | null {
  return performanceCategories(roleText)[0] ?? null;
}

/** Every display category among the performer components in `roleText`, each
 * once, in the order they are credited. */
export function performanceCategories(
  roleText: string | null,
): PerformanceCategory[] {
  if (!roleText) return [];
  const found = new Set<PerformanceCategory>();
  for (const component of roleComponents(roleText)) {
    if (!PERFORMER_TOKENS.has(component)) continue;
    found.add(
      PERFORMANCE_CATEGORY_ORDER.find(
        (category) =>
          category !== "other" && CATEGORY_TOKENS[category].has(component),
      ) ?? "other",
    );
  }
  return [...found];
}
