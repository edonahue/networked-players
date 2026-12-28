# Operator setup

How to run a Discogs ingestion slice on a real machine. This is operator work for the
optional **workstation** or the **coordination host** — never a Raspberry Pi worker (a full
raw release dump exceeds the Pi 3B's bounds). The pipeline itself is documented in the
[catalog package](../packages/catalog/README.md); this runbook covers the surrounding
storage layout, sizing, and run/cleanup workflow.

## Prerequisites

See [README → Develop](../README.md#develop): `uv`, Python 3.12+, and the `libxml2`/
`libxslt` dev headers. Then `make setup`.

## Storage layout

All large and machine-specific data lives under the git-ignored `local/` directory:

```text
local/
  manifests/   discogs-<snapshot>.json     versioned dump manifests (small, JSON)
  raw/discogs/<snapshot>/*.xml.gz           downloaded compressed dumps (large)
  processed/discogs/snapshot=<snapshot>/    normalized Parquet + dataset manifest.json
```

`local/**` is already ignored by `.gitignore`, as are `*.xml.gz`, `*.parquet`, and
`*.duckdb`. Nothing here is committed. Create the directories with `scripts/run-ingest.sh`
(it makes them) or by hand.

### Storage layout on this host

On the ZimaBoard 832 coordination host, `local/` is an `/etc/fstab` bind mount onto
`/mnt/data/networked-players/local/` on a dedicated 1TB NVMe mounted at `/mnt/data` —
see [ADR 0013](decisions/0013-nvme-storage-layout.md) for the mount layout, why it's
manual (not CasaOS's Storage app), why a bind mount rather than a symlink (a `git
rebase` was found to silently delete an untracked symlink sitting where a
previously-tracked file used to live), and the coordination stack's Postgres/Redis
volume migration. `ls -la local` on this host shows a normal directory; every script
and CLI path reference above works unchanged, since a bind mount is transparent to
every tool, including git.

## Free space and sizing

See [data sizing](DATA_SIZING.md) for the full budget. In short: one compressed dump set is
~12–15 GB, the project Parquet is ~10–25 GB, and DuckDB spill / staging can temporarily add
25–75 GB. **Do not start a full ingest with less than ~250 GB free.** Steady state is
roughly 100–250 GB. Never retain expanded XML — the parser streams directly from gzip.

Check free space before a full run:

```bash
df -h local
```

## End-to-end run

`make ingest` runs the wrapper below; or run `scripts/run-ingest.sh` directly. The wrapper
is a thin, commented sequence over the four CLI commands — read it before a first run.

Start with a bounded slice (`MAX_RELEASES`) to validate the machine before a full pass:

```bash
# A 10k-release smoke slice for May 2026:
SNAPSHOT=20260501 MAX_RELEASES=10000 make ingest

# A full pass (omit MAX_RELEASES):
SNAPSHOT=20260501 make ingest
```

The underlying steps (run on a workstation or the coordination host) are:

```bash
uv run networked-players-catalog manifest  --snapshot 20260501 --output local/manifests/discogs-20260501.json
uv run networked-players-catalog download   --manifest local/manifests/discogs-20260501.json --kind releases --raw-dir local/raw/discogs
uv run networked-players-catalog parse-releases \
  --input local/raw/discogs/20260501/discogs_20260501_releases.xml.gz \
  --snapshot 20260501 \
  --source-url "https://data.discogs.com/?download=data%2F2026%2Fdiscogs_20260501_releases.xml.gz" \
  --output-root local/processed/discogs --max-releases 10000
uv run networked-players-catalog validate --dataset local/processed/discogs/snapshot=20260501
```

(`scripts/run-ingest.sh` reads the real URL back out of the generated manifest rather than
hardcoding it a second time, so `--source-url` always matches whatever was actually fetched.)

**Data access note:** Discogs serves monthly dumps from `data.discogs.com` (a
Cloudflare-fronted download proxy, not a direct S3 path) — `manifest.py`'s `object_url()`
constructs this automatically. An older direct-S3 URL scheme (`discogs-data-dumps.s3.us-west-2.amazonaws.com`)
returned a bucket-level `AccessDenied` as of 2026-07-01, confirmed not network- or
snapshot-specific; if Discogs' hosting changes again and downloads start failing, obtain
the current official URL from [Discogs' data page](https://www.discogs.com/data/) and
either edit the manifest JSON's `url`/`source_url` directly, or pass `manifest`'s
`--base-url` flag.

## Measure each run

Record actual figures (per AGENTS.md: identify observed vs projected):

```bash
du -h local/raw/discogs/20260501/*
du -h -d 3 local/processed/discogs/snapshot=20260501
find local/processed/discogs/snapshot=20260501 -name '*.parquet' -printf '%s %p\n' | sort -n
```

The download manifest records exact compressed bytes + SHA-256; the dataset `manifest.json`
records row counts and per-Parquet-file bytes/hashes.

## Retention and cleanup

Per the [1 TB NVMe policy](DATA_SIZING.md#recommended-1-tb-nvme-policy): keep the current
and previous compressed dump set and normalized dataset (for rollback), one staging area,
and ≥20% free. After a failed or interrupted run, remove stale partial files before
retrying:

```bash
# Stale resumable-download parts:
find local/raw/discogs -name '*.part' -delete
# An incomplete processed dataset (re-parse is idempotent with --overwrite):
rm -rf local/processed/discogs/snapshot=<snapshot>
```

**After an interrupted parse (staging directory left behind)**
(`local/processed/discogs/.snapshot=<snapshot>.tmp-*`): a hard kill (power loss, OOM,
`kill -9`, Ctrl-C) skips the writer's own cleanup, so the staging directory can survive
with hours of real, good output. Parts are written atomically and a `progress.json`
record is kept, so first check whether it can be resumed:

```bash
SNAPSHOT=<snapshot> ./scripts/check-ingest-recovery.sh
```

The JSON report verifies every recorded part (size + sha256), says whether a live writer
currently holds the staging directory's lock (`writer_lock_held`; if so `resume_safe` is false --
the original ingest is still running, so do not resume or delete), lists the unrecorded files a
resume would delete, and gives a recommendation. If safe, re-run the **same** parse with `--resume`
(identical `--chunk-releases` / `--max-releases`; with the wrapper scripts: `RESUME=1` plus the same
`SNAPSHOT` / `MAX_RELEASES`). The wrapper reuses the existing download manifest under `RESUME=1` (a
regenerated manifest would drop the recorded sha256) and passes it as `--input-manifest` when it
carries the dump's sha256; if the original run recorded a sha256, a resume without it is refused. The
multi-GB dump is never re-hashed.

Resume re-reads the dump from the start and discards the already-persisted prefix, so it
saves the transform/write work of the completed portion, not the decompress/parse work of
skipping it. The input check is a digest over the ordered release *ids* plus file name/size
(and the manifest sha256 when recorded), not over release content. Resume refuses (leaving the
directory alone) for no or several staging directories, a live writer holding the lock, a
missing/corrupt record, an altered part, changed parameters or pyarrow version, any failure while
re-reading the already-persisted prefix (e.g. a truncated dump), or a different input; in those
cases fix the cause, or delete the staging directory and re-run without `--resume`. A failure
*after* the prefix on a resumed run (or disk-full on any run with committed parts) also keeps the
committed parts; only a fresh run's non-environmental failure (e.g. malformed XML) or a failure
with nothing committed deletes the staging directory (full table in
[DISCOGS_INGESTION.md](DISCOGS_INGESTION.md#atomic-parts-and-resumable-release-parsing)). A plain
re-run without `--resume` also refuses while a staging directory exists. A staging directory from
a build before this feature has no `progress.json` and is not resumable; delete it.

## Lessons from the first real bring-up (2026-07-01)

Bringing the NVMe online and running the pipeline against real data for the first
time surfaced several real, reproducible issues that synthetic tests couldn't have
caught. Recorded here as a single scannable reference; each links to the commit or
ADR with full detail, so this section stays a summary, not the only copy.

- **`git rebase`/`checkout` can silently delete an untracked symlink** sitting where
  a previously-tracked file used to live, with `git status` staying clean throughout
  (an ignored path's absence isn't a "change"). Hit this for real when `local/` was
  briefly a symlink; fixed by switching to a bind mount instead — see
  [ADR 0013](decisions/0013-nvme-storage-layout.md).
- **Two Compose files in the same directory share a project name if neither sets one
  explicitly**, even if they're logically unrelated (`docker-compose.coordination.yml`
  vs. `docker-compose.portainer.yml` in `infra/swarm/`). `docker compose down`
  without `--remove-orphans` is safe; adding that flag to silence the resulting
  warning would stop the other stack's containers. Documented as an inline caution in
  both compose files rather than fixed, since fixing it would force a Portainer
  first-login reset.
- **CasaOS's `local-storage.service` catalogs every block device from its own
  periodic scan**, independent of how (or whether) it's mounted — manually mounting a
  drive via `/etc/fstab` doesn't hide it from the CasaOS Storage UI, it just skips
  CasaOS's own one-click format/eject controls.
- **Discogs moved public dump hosting off the direct S3 bucket path** to a
  Cloudflare-fronted `data.discogs.com` proxy with a query-string download scheme
  (`?download=<url-encoded key>`), confirmed via a generic `AccessDenied` on both the
  object and the bucket root — not network- or snapshot-specific, not something a
  retry fixes. See the "Data access note" above.
- **A shell pre-flight check can silently die instead of degrading gracefully.**
  `check-ingest-feasibility.sh` originally used `curl -sIL` (HEAD) to probe object
  size; under `set -euo pipefail`, a `grep` finding no `content-length:` line (e.g.
  the 403 above) killed the script before its own intended "treat as unsafe" fallback
  ever ran. Separately, `data.discogs.com` never returns `Content-Length` on `HEAD`
  at all (confirmed) and doesn't honor `Range` requests either — the fix is a
  headers-only `GET` (`urlopen()` without calling `.read()`), fast regardless of
  object size.
- **A helper script's own `uv sync` can silently degrade the dev environment.**
  `check-ingest-feasibility.sh` called plain `uv sync` (no `--extra dev`), which
  uninstalled `ruff`/`mypy`/`pytest` if they'd already been installed via
  `make setup`, breaking `make check` for the rest of the session with no warning.
- **A hardcoded URL/constant duplicated across scripts drifts.** The old S3 URL was
  hardcoded independently in `manifest.py`, `run-ingest.sh`, *and*
  `check-ingest-feasibility.sh`; fixing the first two still left the third pointing
  at the dead host. All three now read the URL back from the generated manifest (the
  single source of truth) instead of reconstructing it.
- **A free-space check can measure the wrong filesystem after a storage migration.**
  `check-ingest-feasibility.sh`'s pre-flight check ran `df -Pk .` from the repo root
  (the eMMC) even after `local/` moved to the NVMe — comparing an ~11GB object against
  the eMMC's ~11GB free instead of the NVMe's ~869GB free, which would have reported
  `NOT SAFE` for a completely wrong reason. Fixed by checking `local` explicitly for
  the dump-size gate, while still correctly checking the repo root for `uv sync`'s own
  eMMC-resident `.venv` headroom.

## Real one-hop expansion (Gate B)

**Host: master/coordination only.** Do not run any of this on the x86 worker or a Pi —
those only ever receive a *replicated* one-hop dataset (see "Replicating datasets to
worker caches" below), never produce one themselves. For a graph-expansion Phase 2
*round* specifically (not this initial bring-up), see `docs/EXPANSION_PIPELINE.md` for
the per-round host assignment (coordination host runs this; `zimaworker1` runs that
round's other concurrent work) and this command's real progress/timing output.

### Preconditions

- Clean tree, latest `main` pulled.
- `make check` green — your call whether to run it first; not required to proceed.
- A completed parsed dataset exists at `local/processed/discogs/snapshot=<SNAPSHOT>`
  (from a prior full ingest — see "End-to-end run" above) and its own `validate` already
  passed.
- The private seed file exists at `data/private/discogs-seed.json` (produced by
  `import-seed`; never committed — `data/private/` is git-ignored).
- Free space checked (see "Free space and sizing" above).
- No conflicting job currently running against `local/` (no ingest, no `catalog-data`
  server, no backup/restore).

### 1. Preflight (read-only, safe to run any time)

```bash
cd ~/networked-players
git status
git pull
make check   # optional -- skip if you've already confirmed it's green
ls -d local/processed/discogs/snapshot=*      # confirm the parsed dataset exists
ls data/private/discogs-seed.json             # confirm the seed file exists
df -h local
```

Stop if the tree isn't clean, `make check` fails (if you chose to run it), the snapshot
directory or seed file is missing, or free space looks thin against `docs/DATA_SIZING.md`.

If you're resuming a cohort rehearsal that already started, `uv run networked-players-catalog
cohort-pipeline-status --source-id <source-id>` is the companion read-only command. Use
preflight before the first run; use status when you need the current checkpoint, the missing
artifacts, and the next step without mentally re-checking every path.

### 2. Run the real expansion

```bash
SNAPSHOT=20260601 make expand-onehop ARGS='--max-retained-releases 500000'
```

Substitute your real completed snapshot date. `--max-retained-releases` is a built-in
abort guard — if the expansion would retain more releases than this, it aborts and
writes nothing rather than silently producing an oversized dataset; pick a number
comfortably above what you expect, and tighten it once you've seen a real count. Add
`--overwrite` only if `local/processed/discogs-onehop/snapshot=<date>` already exists and
you mean to replace it.

Expected: a manifest-shaped JSON printed to stdout, ending in an `expansion` object with
non-zero `frontier_artist_count` and `retained_release_count`. That object also includes
`seed_release_count` and `seed_sha256` — expected fields, not a leak (see "What must
never be committed" below).

### 3. Validate it

```bash
uv run networked-players-catalog validate --dataset local/processed/discogs-onehop/snapshot=20260601
```

Expected: JSON with zero `orphan_*` / `invalid_linked_artist_ids` counts, same shape as
validating the raw parse.

### 4. Inspect size and manifest (local-only, read-only)

```bash
du -h -d 2 local/processed/discogs-onehop/snapshot=20260601
find local/processed/discogs-onehop/snapshot=20260601 -name '*.parquet' -printf '%s %p\n' | sort -n
python3 -m json.tool < local/processed/discogs-onehop/snapshot=20260601/manifest.json | head -40
```

### 5. Capture notes (local-only; never commit)

```bash
mkdir -p local/notes
{
  echo "date: $(date -Is)"
  echo "snapshot: 20260601"
  echo "wall clock: <fill in>"
} >> local/notes/gate-b-onehop-runs.md
```

### Stop conditions

- `data/private/discogs-seed.json` is missing — re-run `import-seed` first; don't
  fabricate one.
- The source `snapshot=<date>` dataset is missing, or its own `validate` previously
  failed.
- `df -h local` shows low headroom against `docs/DATA_SIZING.md`.
- `expand-one-hop` aborts on `--max-retained-releases` — this is a safety stop, not a
  bug; investigate why the retained count is so high before raising the bound.
- `validate` on the one-hop output reports any `orphan_*` or `invalid_linked_artist_ids`
  count above zero.
- The one-hop output size is wildly larger than expected relative to the source parse.
- Any command prints a real IP, hostname, or path you don't recognize — stop and check
  `--dataset`/`--output-root` before continuing.
- The host is under memory/CPU/thermal stress (`make cluster-health` or the benchmark
  tooling) — lower `--memory-limit`/`--threads`, or stop.

### Safe-to-stop checkpoints

- Before step 2 — nothing has changed yet.
- After step 2, before step 3 — the one-hop dataset exists on disk but is unvalidated;
  safe to leave indefinitely, just don't treat it as trustworthy yet.
- After step 3 validates clean — **this is Gate B, done.** Safe to stop here
  indefinitely; nothing later is time-sensitive.
- Before any replication (below) or real challenge-artifact generation — both are
  separate, later, opt-in steps.

### Expected outputs

- `local/processed/discogs-onehop/snapshot=<date>/manifest.json`
- `local/processed/discogs-onehop/snapshot=<date>/table={releases,tracks,credits,frontier_artists,seed_releases}/`
- A clean `validate` result
- Your own notes under `local/notes/` (git-ignored)

### Recovery guidance

`expand-one-hop` stages into `.snapshot=<date>.tmp-<uuid>` and only atomically renames it
into place at the very end, so an interrupted run (kill, power loss, Ctrl-C) never leaves
a partial `snapshot=<date>` directory. If interrupted: remove any lingering
`local/processed/discogs-onehop/.snapshot=<date>.tmp-*` directory and just re-run the same
command (no `--overwrite` needed, since no complete output exists yet). Use `--overwrite`
only when a complete `snapshot=<date>` directory already exists and you deliberately want
to replace it (seed changed, or you're widening `--max-retained-releases`). Safe to
delete: any lingering `.tmp-*` staging directory, or the whole `snapshot=<date>` output —
it's fully reproducible from the source parse plus the seed.

**What must never be committed:** anything under `local/` or `data/private/` (both
already git-ignored) — including the manifest's `seed_sha256` and `seed_release_count`
fields, which are expected to exist locally but must never be pasted into a commit,
issue, or shared chat log.

### Explicit non-goals for this runbook

Do not do any of the following as part of Gate B — each is a separate, later, opt-in
step already documented elsewhere:

- Replicate the resulting one-hop dataset to the x86 worker or a Pi (see "Replicating
  datasets to worker caches" immediately below).
- Run a Pi cache trial.
- Generate a real `challenge.v3.json` (`build-challenge-from-dump`).
- Retire `/demo/`.
- Deploy.

## Real cohort rehearsal (first source)

**Host: developer machine or master/coordination for steps 1-2 and 5-7 (no dataset
needed); whichever host has the relevant dataset locally for steps 3-4 — prefer the x86
worker for a real one-hop dataset (see "Replicating datasets to worker caches" below).
Never a Pi for steps 3-4.**

This walks through `docs/COHORT_SOURCE_INGESTION.md`'s pipeline against a real,
operator-saved source for the first time. See `data/contracts/album-cohort-extracted-v1.md`
/ `-resolved-v1.md` / `-connectivity-v1.md` / `playable-cohort-v1.md` for what each step
actually produces; this section is the operational sequence, not the schema reference.

### Preconditions

- A source page manually saved by the operator (however they choose) — **no command in
  this pipeline fetches anything live, ever, by design**, per
  [ADR 0028](decisions/0028-curated-cohort-source-ingestion.md).
- The saved page placed at `data/private/source-html/<source-id>.html`. There is no
  separate "source notes" file any command reads — jot down the source URL/title yourself
  however you like; they're just the values you'll pass to step 2's flags directly.
- A completed, `validate`-clean parsed dataset for resolution (step 3), and a completed,
  `validate`-clean one-hop dataset for scoring (step 4) — see "Real one-hop expansion
  (Gate B)" above if the one-hop dataset doesn't exist yet.
- `make check` green — your call whether to run it first; not required to proceed.

### 0. Automated preflight (read-only, safe to run any time)

```bash
uv run networked-players-catalog cohort-pipeline-preflight \
  --source-id <source-id> \
  --source-html data/private/source-html/<source-id>.html \
  --parsed-dataset local/processed/discogs/snapshot=<SNAPSHOT> \
  --onehop-dataset local/processed/discogs-onehop/snapshot=<SNAPSHOT> \
  --source-url "<the real URL you saved it from>" \
  --source-title "<the page's own title>"
```

This is read-only: it checks that the saved page and both dataset roots exist (a dataset
root check means the directory plus its `manifest.json`, not that the dataset's contents
are valid — `validate`/`verify-dataset` are still what confirms that), warns about any
step's output file that already exists and would be overwritten by a re-run, and prints
the exact commands for steps 2-7 below with `--source-url`/`--source-title` already
shell-quoted. It runs none of those commands itself. Exit code is `0` when every required
input is present, `1` otherwise — useful in a script, but reading the printed report is the
point. Pass `--json` for machine-readable output instead.

### 1. Manual preflight (read-only, safe to run any time)

```bash
cd ~/networked-players
ls data/private/source-html/<source-id>.html      # confirm the saved page exists
ls -d local/processed/discogs/snapshot=*          # confirm a parsed dataset exists
ls -d local/processed/discogs-onehop/snapshot=*   # confirm a one-hop dataset exists
```

Stop if the saved page or either dataset is missing. Step 0's automated check above covers
the same ground; this is here for a quick manual look without picking snapshot flags.

### 2. Import

```bash
uv run networked-players-catalog import-cohort-source \
  --input data/private/source-html/<source-id>.html \
  --output local/analysis/cohorts/<source-id>/extracted.json \
  --source-url "<the real URL you saved it from>" \
  --source-title "<the page's own title>"
```

Expected: `album-cohort-extracted-v1.json`-shaped output with a non-zero `candidate_count`.
A `low_confidence_count`/`missing_link_count` above zero isn't an error — it's real,
honest signal for review later, never silently fixed up.

### 3. Resolve (needs the parsed dataset)

```bash
uv run networked-players-catalog resolve-cohort \
  --extracted local/analysis/cohorts/<source-id>/extracted.json \
  --dataset local/processed/discogs/snapshot=<SNAPSHOT> \
  --output local/analysis/cohorts/<source-id>/resolved.json
```

Run on whichever host has `local/processed/discogs/snapshot=<SNAPSHOT>` — the
master/coordination host for its own authoritative copy, or SSH to
`<x86-worker-ssh-target>` if resolving against its replicated cache instead.

### 4. Score (needs the one-hop dataset)

Before scoring a real cohort with format-aware evidence, generate the local
classification and inspect the title-policy transition. These commands do not
publish anything and do not call the API:

```bash
uv run networked-players-catalog classify-release-formats \
  --dataset local/processed/discogs-onehop/snapshot=20260601 \
  --output local/analysis/cohorts/<source-id>/release-format-policy.json

uv run networked-players-catalog compare-release-format-policy \
  --dataset local/processed/discogs-onehop/snapshot=20260601 \
  --policy local/analysis/cohorts/<source-id>/release-format-policy.json \
  --output local/analysis/cohorts/<source-id>/format-policy-shadow.json

uv run networked-players-catalog build-release-format-scoring-index \
  --policy local/analysis/cohorts/<source-id>/release-format-policy.json \
  --output local/analysis/cohorts/<source-id>/release-format-scoring-index.json
```

Review the disagreement list before adding the compact scoring index through
`--release-format-policy`. The policy requires an explicit Album descriptor and excludes
Compilation, Sampler, Single, EP, Live, Remix, Bootleg, Soundtrack, and Box Set
evidence. Missing or ambiguous format data remains review-required.

```bash
uv run networked-players-catalog score-cohort-connectivity \
  --resolved local/analysis/cohorts/<source-id>/resolved.json \
  --dataset local/processed/discogs-onehop/snapshot=<SNAPSHOT> \
  --output-dir local/analysis/cohorts/<source-id>/ \
  --release-format-policy local/analysis/cohorts/<source-id>/release-format-policy.json \
  --memory-limit 3GB --threads 3 --pair-timeout-seconds 180
```

Prefer the capability platform for a real one-hop dataset. The selected x86 worker must
advertise the matching `cohort.score` runtime digest (ADR 0073; a docs-only commit does not
change it), workload version, memory policy, tags, and verified dataset manifest. Build and
deploy the clean commit first (see
`infra/ansible/README.md`), then submit from the coordination host:

```bash
make score-cohort-on-worker ARGS="--source-id <source-id> --snapshot-date <SNAPSHOT>"
# Optional policy pin: --worker-id <opaque-worker-id> --memory-limit 2GB --threads 3
```

The controller creates a unique local and remote run directory, hashes `resolved.json`,
requires the worker's exact dataset-manifest identity, and enqueues only to a fresh matching
advertisement. The worker checks the runtime digest and input hashes, writes to staging,
and publishes a completed result atomically. The controller fetches and verifies every
output hash before promoting `connectivity.json`, `playable-pairs.json`,
`review-report.md`, and `scoring-diagnostics.json` into the usual analysis directory.
Existing analysis outputs are preserved unless `--replace` is explicit.

The direct `score-cohort-connectivity` command remains an emergency/local development
path. Normal real scoring should not run on the coordination host.

**Settings for a real, hub-heavy cohort on a dedicated x86 worker.** Scoring is now
memory-bounded — all search state lives in DuckDB, so `--memory-limit` genuinely caps the
whole computation ([ADR 0033](decisions/0033-memory-bounded-cohort-scoring.md)). On the
dedicated worker use `--memory-limit 2GB --threads 3` and, because a real cohort's seeds are all
hubs, raise `--pair-timeout-seconds` to `180` (the 30 s default is for tests/tiny cohorts
and will skip every hub seed). Keep `--temp-dir` on the volume the dataset lives on if
that differs from the process CWD. A preflight refuses a `--memory-limit` above half of
the host's available RAM — the measured swap-death mode of the first real run. **Never raise `--memory-limit` to "make it pass"
without reading `scoring-diagnostics.json` first** (written next to `connectivity.json`):
it shows per-seed reach sizes, timings, and peak RSS, so you can see *where* memory or
time went rather than guessing.

Guardrails ([ADR 0033](decisions/0033-memory-bounded-cohort-scoring.md)): a hub seed that
still can't finish in the budget produces `status: "skipped"` pairs
(`seed_expansion_timeout`, `frontier_too_large`, or `reach_too_large`) — honest, expected
output, not a bug to work around. Because the frontier cap is now a *time* knob rather than
a memory one, raising `--max-frontier-expansion` (e.g. toward ~2000) is a safe way to
convert `frontier_too_large` skips into results if the diagnostics show headroom.

### 5. Draft a review template

```bash
uv run networked-players-catalog draft-cohort-review \
  --connectivity local/analysis/cohorts/<source-id>/connectivity.json \
  --output data/private/cohort-review/<source-id>-selection.template.json
```

Produces a private file with an always-empty `approved_pairs[]` and a `candidate_pairs[]`
listing every `status: "found"` pair (clean pairs first), ready for step 6. Never
pre-approves anything.

For a more compact, diversity-aware shortlist, optionally generate a local-only editorial
packet before manual review:

```bash
uv run networked-players-catalog draft-cohort-editorial-review \
  --resolved local/analysis/cohorts/<source-id>/resolved.json \
  --connectivity local/analysis/cohorts/<source-id>/connectivity.json \
  --output-json local/analysis/cohorts/<source-id>/editorial-review.json \
  --output-markdown local/analysis/cohorts/<source-id>/editorial-review.md
```

This ranks suggestions using transparent difficulty, credit-quality, warning, and
repetition signals, and caps endpoint repetition in the suggested shortlist. It is a
curation aid only: it does not approve pairs, replace the selection template, or publish
anything. Keep both outputs under `local/`, never in public or private committed data.

### 5a. Local curator UI (optional, private only)

After the editorial packet exists, use the small local curator to browse all ranked pairs,
view cached Discogs cover thumbnails, select/reject pairs, and leave private notes:

```bash
make curator SOURCE_ID=<source-id>
```

Dark mode is the default; the browser remembers the light/dark choice locally. The server
binds to loopback by default. For a trusted LAN device, make exposure explicit:

```bash
make curator SOURCE_ID=<source-id> ARGS="--host 0.0.0.0 --reviewed-by <your-name>"
```

It writes only `data/private/cohort-review/<source-id>-selection.json` in the same
promotion-compatible format used by step 6. It is not part of `apps/web`, Cloudflare, or
the public static build. Cover thumbnails are hotlinked from Discogs only when their saved
release metadata is present in the private API cache. To explicitly fetch missing metadata
into that cache, rerun `draft-cohort-editorial-review` with `--enrich-images`; that is a
rate-limited, token-gated coordination-host action, never a Pi or browser action.

### 6. Human review (manual — no command does this step)

Open `<source-id>-selection.template.json`, read `review-report.md` (from step 4) and
`candidate_pairs[]` alongside each other, and for every pair you're genuinely satisfied
with, move its `{album_a_id, album_b_id}` from `candidate_pairs[]` into `approved_pairs[]`.
Set `reviewed_by`/`reviewed_at`, and a `review_note` if you want one published. Save as
`data/private/cohort-review/<source-id>-selection.json` — **not** the `.template.json`
file itself; promoting the raw template produces zero promoted pairs by construction (its
`approved_pairs[]` starts empty), so there's no way to accidentally publish an unreviewed
cohort this way, but keep the two files distinct regardless.

### 7. Promote (only after step 6)

```bash
uv run networked-players-catalog promote-playable-cohort \
  --resolved local/analysis/cohorts/<source-id>/resolved.json \
  --connectivity local/analysis/cohorts/<source-id>/connectivity.json \
  --selection data/private/cohort-review/<source-id>-selection.json \
  --cohort-id <source-id> \
  --output data/albums/cohorts/<source-id>-playable-v1.json
```

Writes `data/albums/cohorts/<source-id>-playable-v1.json` — see
`data/contracts/playable-cohort-v1.md`. **This file is the only output of this whole
rehearsal meant to ever be committed, and only after you've actually reviewed it and
decided to.** Nothing in this runbook commits it for you.

### Stop conditions

- The saved source page or either dataset is missing.
- `resolve-cohort` reports a high `unresolved_count` relative to `candidate_count` — check
  `warnings[]` in `resolved.json` before proceeding; a systematically bad extraction won't
  fix itself downstream.
- `score-cohort-connectivity` reports many `"skipped"` pairs — real, honest output, but
  worth investigating (read `scoring-diagnostics.json`, then try a larger
  `--pair-timeout-seconds`/`--max-frontier-expansion`/`--max-reach-rows`) before treating
  the review report as complete.
- Any command prints a real IP, hostname, or path you don't recognize — stop and check
  `--dataset`/`--output`/`--output-dir` before continuing.

### Safe-to-stop checkpoints

- After any of steps 2-5 — each writes one plain JSON file and can be re-run idempotently;
  nothing is time-sensitive.
- Before step 7 — this is the only step whose output might ever leave `local/`/
  `data/private/`. Perfectly safe to stop indefinitely at step 6 and come back to review
  later.

### Expected outputs

- `local/analysis/cohorts/<source-id>/{extracted.json, resolved.json, connectivity.json,
  playable-pairs.json, review-report.md}` — all local-only, git-ignored, never committed.
- `data/private/cohort-review/<source-id>-selection.template.json` and
  `-selection.json` — private, git-ignored, never committed.
- `data/albums/cohorts/<source-id>-playable-v1.json` — **only after step 7, and only if
  you decide to commit it.**

### Recovery guidance

Every step's output is a single plain JSON file (or, for step 4, a small directory of
them) — if a step's output looks wrong, delete just that file/directory and re-run that
one step; there's no staged/atomic-rename machinery to worry about here the way Gate B's
expansion has, since none of these steps run long enough to need it.

### Explicit non-goals for this runbook

- Fetching the source page live, at any point, under any flag — it doesn't exist in this
  pipeline, by design, not by omission (ADR 0028).
- Automatically promoting anything — step 7 always requires a selection file with at least
  one entry a human put there themselves.
- Running the Pi ambient validation job as part of this rehearsal — see "Pi ambient
  cohort-artifact checks" below; it's a separate, optional, later re-check, not a step in
  producing or reviewing a cohort.
- Making the promoted artifact web-visible — the site has no v1 cohort pages (retired in
  Campaign Atlas S3); public sets are Collections, published with `promote-collection`.

## Pi ambient cohort-artifact checks

A bounded, validation-only ambient job re-checks an already-produced
`connectivity.json` or `playable-cohort-v1.json` on the fleet — no dataset, no
`CreditGraph`, no network, safe to run at any time regardless of when the artifact was
produced. This is purely a second, independent safety check (the same structural and
leak/tone checks `validate-connectivity`/`validate-playable-cohort` already run locally);
it is never required, and nothing in the rehearsal above depends on it.

Runs through the ADR 0034 capability platform's `artifact.validate` workload
(`connectivity`/`playable-cohort` validators) via `scripts/submit_artifact_check.py` —
see "Pi ambient artifact checks" below for the shared mechanics (fan-out, dispatch,
results). The cohort artifact is a per-invocation operator path, not a fixed one known in
advance, so `--artifact` is always a path **on this machine**, staged fresh (content-
addressed, verified) for that one run — no separate deploy step, unlike the fixed-artifact
checks below.

**Size bound.** `--artifact` must be at most 8 MiB (`scripts/submit_artifact_check.py`'s
`MAX_AD_HOC_ARTIFACT_BYTES`) — checked locally, before any fleet contact, so an oversized
file is rejected before it ever reaches a worker. This validator is for bounded,
human-reviewed cohorts, not dataset-scale input; there is no flag to raise or bypass this
limit.

```bash
./infra/swarm/deploy-jobs-broker.sh                     # if not already running
./scripts/submit_artifact_check.py --validator connectivity \
  --artifact local/analysis/cohorts/<source-id>/connectivity.json
./scripts/submit_artifact_check.py --validator playable-cohort \
  --artifact data/albums/cohorts/<source-id>-playable-v1.json
```

Results are written to `local/jobs/<validator>-check-<timestamp>.json` (never committed).

## Public catalog regen

**Host: master/coordination only** — needs the full one-hop dataset, parsed masters, and
the release-format policy locally.

> **For a real graph-expansion round (adding new albums via the Bucket A/B/C editorial /
> graph-value / coverage-gap lanes), use `docs/EXPANSION_PIPELINE.md`'s "Round log"
> runbook instead of this section.** This section predates that pipeline (its own example
> still references the retired `discogs-onehop-v3` root and covers only a same-size
> candidate-fill regen, not a catalog-growing round) and is kept here for that narrower
> case; it is not being rewritten to cover expansion rounds.

### Preconditions

- Clean tree, latest `main` pulled; `make check` green (optional).
- A completed one-hop dataset at `local/processed/discogs-onehop-v3/snapshot=<date>`.
  **Use the v3 root, not `discogs-onehop/`.** Corrected 2026-08-27: the v1 root has no
  `table=release_formats`, and `graph.py` deliberately substitutes an empty
  `release_formats` view when that table is absent rather than failing. Every
  format-descriptor-derived signal downstream — `evidence_caveats` on candidate reports
  most visibly — then comes back empty for structural reasons that look exactly like a
  clean result. The 2026-08-17 readiness run (PR #143) hit this and recorded "zero
  caveats across 200 candidates" as a finding; see the correction in
  `docs/archive/NEXT_PATH_BRIEF.md`. A run against v1 is not wrong so much as blind, and nothing
  in the output says so.
- Parsed masters at `<masters-root>/snapshot=<date>` (see "Masters parse" in
  `docs/DATA_SIZING.md`).
- A release-format policy (`release-format-scoring-index.json`) built for the same
  snapshot (see `docs/RELEASE_FORMAT_RESEARCH.md`).
- `data/albums/studio-album-master-exclusions-v1.json` (checked in) and
  `data/albums/top-albums-v1.json` (checked in, the editorial backbone).

### 1. Rank candidates (read-only against the dataset; writes local-only output)

```bash
uv run networked-players-catalog rank-album-candidates \
  --dataset local/processed/discogs-onehop-v3/snapshot=20260601 \
  --output local/analysis/album-catalog-regen/candidates.json \
  --limit 200 \
  --release-format-policy <path-to-release-format-scoring-index.json> \
  --masters-root <masters-root>/snapshot=20260601 \
  --studio-album-exclusions data/albums/studio-album-master-exclusions-v1.json
```

### 2. Build the public catalog

```bash
uv run networked-players-catalog build-public-album-catalog \
  --onehop-root local/processed/discogs-onehop-v3/snapshot=20260601 \
  --candidates local/analysis/album-catalog-regen/candidates.json \
  --target-count "$(python3 -c 'import json,sys; print(len(json.load(open(sys.argv[1]))["albums"]))' apps/web/public/data/catalog/albums.v1.json)" \
  --output apps/web/public/data/catalog/albums.v1.json \
  --release-format-policy <path-to-release-format-scoring-index.json> \
  --masters-root <masters-root>/snapshot=20260601 \
  --studio-album-exclusions data/albums/studio-album-master-exclusions-v1.json
```

`--target-count` is read from the currently-committed catalog rather than hardcoded, so a
routine regen reproduces the published size instead of silently resizing it. Pass an
explicit number **only** when deliberately growing or shrinking the catalog, and say so in
the PR — that is an editorial decision, not a regen detail. (Corrected 2026-08-27: this
step previously hardcoded `--target-count 140`, which would have quietly shrunk any
already-expanded catalog back to 140 on the next routine regen.)

`build-public-album-catalog` requires every policy input and fails closed if one is
missing or its `snapshot_date` disagrees with the one-hop dataset's — never fall back to
the EXPLORATORY `build-album-catalog` command for the committed artifact (see its own
help text). Note the currently-committed `albums.v1.json` records
`"generated_by": "networked-players-catalog build-album-catalog 0.1.0"` — i.e. it predates
this instruction and was built with the exploratory command. The next regen must use
`build-public-album-catalog` and the stamped `generated_by` should change accordingly.

### 3. Validate

```bash
uv run networked-players-catalog validate-album-catalog --input apps/web/public/data/catalog/albums.v1.json
```

Expected: `{"ok": true}`. If you also maintain the inclusion audit
(`docs/data/studio-album-catalog-inclusion-audit-v1.json`), rebuild and validate it too
(`build-album-catalog-audit`/`validate-album-catalog-audit`, same policy inputs).

### Stop conditions

- Any policy input's `snapshot_date` disagrees with the one-hop dataset's.
- `validate-album-catalog` reports any failure.
- The album count drops well below the prior published catalog without a known, reviewed
  reason (a policy tightening, a new exclusion) — investigate before publishing.

### Safe-to-stop checkpoints

- After step 1 — `candidates.json` is local-only, safe to leave indefinitely.
- After step 3 validates clean — safe to stop; the new catalog is not live until it's
  committed, deployed, and every downstream artifact (Connection Guesser, Record Routes,
  album-art registry) is regenerated against its new `catalog_version` (see the
  version-relationship reference below).

### Expected outputs

- `apps/web/public/data/catalog/albums.v1.json`, with a new `catalog_version`.
- A clean `validate-album-catalog` result.

### Recovery guidance

Fully reproducible from the source dataset plus policy inputs — if something looks wrong,
re-run rather than hand-editing the output. Re-running with identical inputs is
deterministic (candidate ranking and catalog assembly are both pure functions of their
inputs).

### Explicit non-goals for this runbook

A new `catalog_version` invalidates every downstream real artifact's provenance check —
regenerating the catalog alone does not update the Connection Guesser, Record Routes, or
album-art registry. Each of those is its own separate runbook below; run them in that
order (catalog → art registry → Connection Guesser → Record Routes → daily manifest) so
each regeneration reads the catalog version the one before it just produced.

## Image-enrichment refresh

**Host: master/coordination only** — this is the one runbook here that makes real,
rate-limited outbound HTTP requests (the Discogs API), so it must never run on a
Pi/x86 worker or as an unattended fleet job.

### Preconditions

- `DISCOGS_TOKEN` set in the environment (never committed).
- The canonical catalog (`apps/web/public/data/catalog/albums.v1.json`) already reflects
  the catalog version you want art for.

### 1. Build the registry (rate-limited, cache-first, resumable)

```bash
export DISCOGS_TOKEN=<your-token>
uv run networked-players-catalog build-album-art-registry \
  --catalog apps/web/public/data/catalog/albums.v1.json \
  --output apps/web/public/data/catalog/album-art.v1.json \
  --cache-dir data/private/discogs-api-cache \
  --generated-at 2026-07-22T00:00:00+00:00
```

`--generated-at` is explicit, never the wall clock (same convention as the daily
manifest). The on-disk cache under `--cache-dir` (`data/private/`, git-ignored) makes a
re-run after an interruption resume rather than re-fetch from scratch — only successful
payloads are cached, so a transient failure is retried, not silently treated as "no
image."

### 2. Validate

```bash
uv run networked-players-catalog validate-album-art-registry \
  --registry apps/web/public/data/catalog/album-art.v1.json \
  --catalog apps/web/public/data/catalog/albums.v1.json
```

Expected: `{"ok": true, "albums_with_art": <n>}`. Compare `<n>` against the catalog's
total album count for real coverage.

### Stop conditions

- `DISCOGS_TOKEN` missing or rejected (401/403) — do not retry aggressively; check the
  token before re-running.
- Sustained 429s well beyond the built-in throttle/backoff — stop and investigate rather
  than tightening the delay downward.
- `validate-album-art-registry` reports a `catalog_version` mismatch — the catalog moved
  since this registry was built; regenerate against the current catalog, don't force it.

### Safe-to-stop checkpoints

- Any time — the on-disk cache means an interrupted run loses no completed work; just
  re-run the same command to resume.

### Expected outputs

- `apps/web/public/data/catalog/album-art.v1.json`, hotlink URLs only (no image bytes).
- The raw per-release API cache stays under `data/private/`, never committed, never
  published.

### Recovery guidance

Delete a specific cached entry under `--cache-dir` to force a refetch of just that
release; delete the whole cache directory to force a full refetch (still rate-limited).

### Explicit non-goals for this runbook

Never rehost, proxy, or commit image bytes — hotlink URLs only. Never raise the request
rate to "go faster." Never run this on a schedule without a human watching the first
completion.

## Connection Guesser regen

**Host: master/coordination only.**

### Preconditions

- A completed one-hop dataset and the current canonical catalog
  (`apps/web/public/data/catalog/albums.v1.json`), same `catalog_version` you intend to
  publish against.
- Optionally, `local/analysis/.../artist-family-exclusions-v1.json` (drops trivial
  group/frontperson pairs).

### 1. Build

```bash
uv run networked-players-catalog build-connection-rounds \
  --onehop-root local/processed/discogs-onehop/snapshot=20260601 \
  --albums apps/web/public/data/catalog/albums.v1.json \
  --artist-family-exclusions <path-to-artist-family-exclusions-v1.json> \
  --one-hop-target 300 --two-hop-target 200 \
  --memory-limit 2GB --threads 4 \
  --output-universe apps/web/public/data/game/universe.v1.json \
  --output-rounds apps/web/public/data/game/rounds.v1.json
```

Real achieved counts (not padded targets) print as diagnostics — a shortfall against the
target is expected and honest, not a bug (see `docs/DATA_SIZING.md`'s real-data launch
section for the reasoning).

### 2. Validate

```bash
uv run networked-players-catalog validate-connection-rounds \
  --universe apps/web/public/data/game/universe.v1.json \
  --rounds apps/web/public/data/game/rounds.v1.json
```

### 3. Diff against the prior publish before committing

Before replacing the committed artifacts, diff the new pair against the currently
published one (round ids, endpoints, answer sets, order) — see "Rollback" below for the
same byte-for-byte-diff discipline this project already uses for corrective regenerations.

### Stop conditions

- `validate-connection-rounds` reports any failure.
- `catalog_version` in the output provenance doesn't match the catalog you intended to
  build against.
- The round count collapses well below the prior publish without a known cause.

### Safe-to-stop checkpoints

- After step 2 validates clean — safe to stop; not live until committed and deployed.

### Expected outputs

- `apps/web/public/data/game/universe.v1.json` / `rounds.v1.json`, with new
  `pool_version`/`artifact_version`.

### Recovery guidance

Fully reproducible from the same inputs (deterministic given a fixed graph snapshot,
album list, exclusion artifact). Re-run rather than hand-editing.

### Explicit non-goals for this runbook

A new `rounds.v1.json` invalidates the daily manifest's version-agreement check — the
daily manifest must be extended (never rebuilt from scratch mid-flight) against the new
artifact separately; see "Daily-schedule extension" below. Never publish a regenerated
pool without extending or re-anchoring the daily manifest in the same change.

## Daily-schedule extension

**Host: anywhere** — pure Python, JSON-in/JSON-out, no dataset needed.

The real committed manifest is **schema v2** (ADR 0066, multi-generation) since the
Round 1 catalog expansion. Check `"schema_version"` in the manifest before picking a
path below — v1 (`extend-connection-daily-manifest`) only works on a manifest that has
never been through `upgrade-connection-daily-manifest-to-v2`; once it has, only the v2
form below can extend it (it reads a top-level `catalog_version` a v2 manifest doesn't
have, and fails closed with a clear error rather than silently misreading the file).

### Preconditions

- v1: the currently published manifest and its paired `rounds.v1.json` (same
  generation — extension fails closed on any version mismatch).
- v2: the currently published manifest and the **newest** generation's own rounds
  artifact (`generations[-1].rounds_url`, normally the live `rounds.v1.json`) — older,
  already-frozen generations are untouched by extension and need no rounds artifact to
  extend, only to validate (see step 3).

### 1. Check remaining runway (read-only, safe to run any time)

```bash
uv run networked-players-catalog connection-daily-manifest-status \
  --manifest apps/web/public/data/game/daily-manifest.v1.json \
  --warn-within-days 14
```

Schema-agnostic — reads only `schedule` dates, so this works unchanged on v1 or v2.
Exits 1 only if the schedule has already run out (`already_expired`); exits 0 while
merely inside the warning window, so this is safe to run as a periodic check without
treating "getting close" as a hard failure.

`.github/workflows/daily-manifest-status.yml` runs this same check weekly (and on
`workflow_dispatch`) and additionally fails the workflow — a red check in the Actions tab —
once `needs_extension_soon` is true, not just once expired: an unattended early-warning
signal for the runway, so extension (step 2 below) doesn't get discovered only after it's
already too late. It never extends anything itself.

### 2. Extend

**v2 (the real committed manifest today):**

```bash
uv run networked-players-catalog extend-connection-daily-manifest-v2 \
  --manifest apps/web/public/data/game/daily-manifest.v1.json \
  --rounds apps/web/public/data/game/rounds.v1.json \
  --existing-rounds gen-1=apps/web/public/data/game/generations/gen-1/rounds.json \
  --existing-rounds gen-2=apps/web/public/data/game/generations/gen-2/rounds.json \
  --days 90 \
  --output apps/web/public/data/game/daily-manifest.v1.json \
  --generated-at 2026-09-07T00:00:00+00:00
```

Extends only the **newest** generation (`--rounds` must be exactly that generation's own
pool, verified by provenance triple before anything is written). Every existing entry
belonging to the newest generation is re-verified against `--rounds` first — a silently
changed round is caught, not propagated. Older, frozen generations are never touched or
rewritten. `--existing-rounds` (repeat once per older generation, `GENERATION_ID=PATH`)
is only needed for the post-write validation in step 3 to cover the whole manifest, not
just the newest generation's new entries — omit it and only the newest generation gets
checked. `--generated-at` is explicit, never the wall clock.

**v1 (only if the manifest has never been upgraded to v2):**

```bash
uv run networked-players-catalog extend-connection-daily-manifest \
  --manifest apps/web/public/data/game/daily-manifest.v1.json \
  --rounds apps/web/public/data/game/rounds.v1.json \
  --days 90 \
  --output apps/web/public/data/game/daily-manifest.v1.json \
  --generated-at 2026-07-22T00:00:00+00:00
```

### 3. Validate

**v2:**

```bash
uv run networked-players-catalog validate-connection-daily-manifest-v2 \
  --manifest apps/web/public/data/game/daily-manifest.v1.json \
  --rounds gen-1=apps/web/public/data/game/generations/gen-1/rounds.json \
  --rounds gen-2=apps/web/public/data/game/generations/gen-2/rounds.json \
  --rounds gen-3=apps/web/public/data/game/rounds.v1.json
```

Repeat `--rounds` once per generation actually named in `generations[]`; a generation
with no supplied artifact is *reported*, not silently skipped.

**v1:**

```bash
uv run networked-players-catalog validate-connection-daily-manifest \
  --manifest apps/web/public/data/game/daily-manifest.v1.json \
  --rounds apps/web/public/data/game/rounds.v1.json
```

### 4. Advance the played-dates pin

`data/integrity/daily-manifest-pin-v1.json` pins every already-played date (hash over
`(date, generation, round_id, round_fingerprint)`), so a past date cannot be re-pointed at
another valid round; `validate-public-artifacts` (and so `make check`) fails naming the
first differing date. Advancing it is part of every extension, in the same change:

```bash
uv run networked-players-catalog advance-daily-manifest-pin \
  --manifest apps/web/public/data/game/daily-manifest.v1.json \
  --pin data/integrity/daily-manifest-pin-v1.json \
  --through 2026-11-09
```

Choose a date that is safely in the past (strictly before today, UTC). Never pin a future
date: those may still be rewritten at a generation cutover (ADR 0066). The command refuses
to move backwards, to pin beyond the manifest's last date, to pin today or later, and to
advance while the already-pinned prefix no longer matches the manifest. A cutover only
rewrites dates after the pin, so it needs no pin change.

### Stop conditions

- Extension raises on a version mismatch — the paired rounds artifact is a different
  generation than the manifest (v1: the whole manifest; v2: the newest generation) was
  built against; regenerate the Connection Guesser pool is not the fix here, reconcile
  which generation is actually live first (v2: freeze and repoint the outgoing
  generation with `freeze-connection-daily-manifest-generation` before regenerating
  `rounds.v1.json` — see "Connection Guesser regen" above; skipping this is the Round 1
  incident).
- Extension raises on pool exhaustion ("no repeat policy is implemented yet") — the
  eligible one-hop pool needs to grow (regenerate the Connection Guesser pool with a
  higher `--one-hop-target`) before more dates can be scheduled.
- The validator reports any failure.

### Safe-to-stop checkpoints

- Step 1 is always safe, any time.
- After step 3 validates clean — safe to stop; the extension only appended new dates
  under the newest generation, every prior date is byte-for-byte unchanged (confirm with
  a diff before committing).

### Expected outputs

- An updated `daily-manifest.v1.json`: prior entries unchanged, new entries appended
  under the newest generation, new `generated_at`.

### Recovery guidance

Confirm `after["schedule"][:len(before)] == before["schedule"]` before committing — the
existing extension tests assert this invariant; treat any diff outside the appended tail
as a stop condition, not something to force through.

### Explicit non-goals for this runbook

Never reassign an already-published date. Never rebuild the manifest from scratch to
"fix" it — extension is the only supported append path once the first daily is live.
Introducing a genuinely different pool generation (as opposed to more dates on the
current one) is `migrate-connection-daily-manifest-generation`'s job, not extension's —
see "Connection Guesser regen" above.

## Record Routes regen

**Host: master/coordination only.**

### Preconditions

- A completed one-hop dataset, the current canonical catalog, and (for real two-hop
  bridge-release gating) the release-format policy and studio-album exclusions used to
  build the catalog itself — see `docs/DATA_SIZING.md`'s "Record Routes real-data
  generation" entry for why the format policy matters here (it gates the *hidden* middle
  record, not just the endpoints).

### 1. Build

```bash
uv run networked-players-catalog build-record-routes \
  --onehop-root local/processed/discogs-onehop/snapshot=20260601 \
  --albums apps/web/public/data/catalog/albums.v1.json \
  --artist-family-exclusions <path-to-artist-family-exclusions-v1.json> \
  --release-format-policy <path-to-release-format-scoring-index.json> \
  --studio-album-exclusions data/albums/studio-album-master-exclusions-v1.json \
  --masters-root <masters-root>/snapshot=20260601 \
  --one-hop-target 300 --two-hop-target 200 \
  --memory-limit 2GB --threads 4 \
  --output-universe apps/web/public/data/routes/universe.v1.json \
  --output-rounds apps/web/public/data/routes/rounds.v1.json
```

### 2. Validate

```bash
uv run networked-players-catalog validate-record-routes \
  --universe apps/web/public/data/routes/universe.v1.json \
  --rounds apps/web/public/data/routes/rounds.v1.json
```

### Stop conditions

- `validate-record-routes` reports any failure.
- `catalog_version` in the output provenance doesn't match the catalog you intended to
  build against.
- The run takes dramatically longer than `docs/DATA_SIZING.md`'s recorded figure for a
  comparable dataset size — stop and investigate rather than assuming it will finish;
  see that doc's "Performance: batched credit-row prefetch" note for the class of bug
  this project has already hit once here.

### Safe-to-stop checkpoints

- After step 2 validates clean — safe to stop; not live until committed and deployed.

### Expected outputs

- `apps/web/public/data/routes/universe.v1.json` / `rounds.v1.json`, with new
  `pool_version`/`artifact_version` and content-derived `route-<hash>` ids.

### Recovery guidance

Fully reproducible from the same inputs. Re-run rather than hand-editing.

### Explicit non-goals for this runbook

Record Routes has no daily schedule of its own today (see ADR 0046's revisit trigger) —
this runbook does not touch `daily-manifest.v1.json`.

## After a merge to `main`: the post-deploy smoke check

Cloudflare Workers Builds deploys every push to `main` through its own Git integration.
`.github/workflows/post-deploy-smoke.yml` runs on the same push: it waits for that commit's
"Workers Builds" check run to succeed, then confirms every JSON artifact under
`apps/web/public/data/` is being served byte-for-byte by the live site and that a handful of
routes answer 200. It only reads the public site — it never deploys, retries or rolls back.
A red run means the live site is not serving the commit that was merged; act on it with the
rollback procedure below, not by re-running the check until it passes.

Required status checks on `main` are the `python` and `web` jobs (unique job ids, so each can
be named as a required check). The smoke check runs after the merge and cannot gate it.

## Rollback

A round rollback has one extra rule, recorded in
[ADR 0072](decisions/0072-campaign-atlas-lineage-approved-pool-collections.md) §4: never
revert the daily manifest past a cutover date that has already passed — that would rewrite
dates players have already seen. Revert the round's other artifacts, keep the new daily
generation frozen in place, and schedule forward.

There is no scripted revert command for any real artifact in this project — rollback is
git-history-based. **Drilled for real on 2026-08-08** (ADR 0058 Slice 11, owner-approved):
`git revert -m 1 <mergeSHA>` on the album-credit-membership artifact's original merge
(PR #89) — the revert PR (#96) passed CI and deployed, the artifact genuinely 404'd on the
live site (`https://networked-players.com/data/albums/credit-membership.v1.json`) while
every real page (`/`, `/play/connect/`, `/explore/`, `/contributors/`, `/albums/`) kept
returning 200 with zero regression, then a second PR (#97, `git revert` of the revert)
restored it — confirmed live again (200) after that merge and deploy. A plain `git revert
-m 1` hit 5 merge conflicts in shared files (`cli.py`, `public_artifacts.py`,
`workloads.py`, two test files) that later slices had extended after the original merge;
each was hand-resolved by keeping every later slice's own additions and removing only the
artifact being reverted — the restore PR, reverting the revert with nothing else having
touched `main` in between, applied with zero conflicts. See PRs #96/#97 for the real,
exercised diffs. This replaces the previous "never drilled" state named in
`docs/ROADMAP.md` §6/§8 for one real artifact; it does not by itself prove every other
artifact's revert would be conflict-free — a heavily-extended artifact's own revert may
need the same hand-resolution this one did.

The general procedure remains the same precedent already used twice for real corrective
regenerations (ADR 0043's corrective-slice-4.5/4.6 addenda):

1. **Fix the root cause** first (a code bug, a bad exclusion, a stale policy input) —
   never hand-edit a published artifact to paper over a symptom.
2. **Regenerate deterministically** using the relevant runbook above.
3. **Diff the new artifact against the prior publish** on every semantic field (ids,
   endpoints, answer sets, schedule dates/order, evidence) before committing — a real
   fix should change only what the fix targets; an unexpected diff elsewhere is a stop
   condition, not something to force through.
4. **Publish via a normal PR**, reviewed and merged like any other change. If a bad
   artifact already reached `main` and deployed, `git revert -m 1 <mergeSHA>` on `main`
   (never force-push) is the actual rollback mechanism — Cloudflare's auto-deploy then
   promotes the reverted SHA.

### Explicit non-goals

Never hand-edit a committed artifact's JSON directly. Never reassign an already-published
daily-manifest date, even to fix a mistake — extend forward instead, and treat the
mistake as a known, documented gap in that date's history rather than rewriting it.

## Pi ambient artifact checks (catalog, album-art, Connection Guesser, daily manifest, Record Routes, contributor index, pathfinding graph, album-credit-membership, evidence-release registry)

Nine more bounded, validation-only ambient jobs, all dispatched through the ADR 0034
capability platform's `artifact.validate` workload (`packages/platform`, see
[ADR 0056](decisions/0056-unify-pi-fleet-checks-onto-capability-platform.md)) via
`scripts/submit_artifact_check.py --validator <name>`: no dataset, no `CreditGraph`, no
network, safe to run at any time regardless of when the artifact was produced. Each is a
second, independent safety check re-running the same dependency-free validator the
`validate-*` CLI commands above already run locally — never required, and this is also
where a privacy re-scan happens for free, since every `*_failures` validator already
includes the forbidden-substring/phrase scan as part of its contract check.

**Fan-out is real, not sharded.** `submit_artifact_check.py` dispatches the same check
independently onto *every* worker in the targeted inventory group (`pi_workers` by
default) — one `RunRequest` per worker, and the script exits non-zero unless every
targeted worker's result is valid. This proves each worker's own environment
independently validates, not just one representative Pi. Pass `--limit <hostname>` (e.g.
`ARGS="--limit worker-01"` via the `make *-check-distributed` targets) to target a single
worker instead, for debugging. No separate deploy step exists any more — the current
published artifact(s) are staged fresh (content-addressed, checksum-verified) for each
run, so there is nothing to keep in sync between a "deploy" step and a "check" step.

```bash
./infra/swarm/deploy-jobs-broker.sh                     # if not already running
./scripts/submit_artifact_check.py --validator catalog
./scripts/submit_artifact_check.py --validator album-art
./scripts/submit_artifact_check.py --validator connection-rounds
./scripts/submit_artifact_check.py --validator daily-manifest
./scripts/submit_artifact_check.py --validator record-routes
./scripts/submit_artifact_check.py --validator contributor-index
./scripts/submit_artifact_check.py --validator pathfinding-graph
./scripts/submit_artifact_check.py --validator album-credit-membership
./scripts/submit_artifact_check.py --validator evidence-release-registry

# or via make (same ARGS="--limit worker-01" pattern for debugging one worker):
make catalog-check-distributed
```

> **Deploy current contracts BEFORE checking a schema-bumped artifact.** Each worker
> validates with the `networked_players_contracts` in its platform **release venv**
> (installed per commit by `make platform-deploy`; `equip-workers.yml` only touches the
> legacy `worker-venv` and does not refresh it). Since ADR 0073 the validation report and
> `make platform-status` name the contracts digest that ran, so staleness is attributable.
> Publish a
> registry with a `schema_version` the fleet's copy predates and every Pi reports a
> confident, wrong failure (`schema_version must be 1`) against a perfectly good
> artifact. This bit the ADR 0059 evidence-registry v2 bump. Deploy first, confirm with
> `make platform-status`, then check — and treat a fleet-wide failure that CI's `validate-public-artifacts` passed as
> a staleness suspect before believing it about the artifact.

Every validator except `catalog` reads two or more artifacts (`connection-rounds` and
`record-routes` also take the catalog as an optional third input, which the default
submission supplies, so the fleet runs the same catalog-lineage checks as
`validate-public-artifacts`; a worker whose `networked-players-platform` predates that
accepts only two inputs and rejects the default submission, so redeploy the platform
runtime first, which also installs the release's contracts); the real default paths (matching
the published artifact locations exactly) live in `submit_artifact_check.py`'s
`_DEFAULT_ARTIFACTS` table — pass `--artifact <path>` (twice, in order) to override for a
not-yet-published candidate. Results are written to
`local/jobs/<validator>-check-<timestamp>.json` (never committed).

### First real fleet observations

The five original fixed-artifact checks (catalog, album-art, connection-rounds,
daily-manifest, record-routes) plus cohort-artifact staging were first run for real at
commit `13d90de` (2026-07-25) on the 3 active Pi workers, all passing independently. The
migration onto the ADR 0034 capability platform (2026-08-04) was itself real-verified the
same way: all 7 fixed-artifact validators plus one ad hoc validator dispatched for real
against the live fleet, including a real redundant-fan-out run of `catalog` across all 3
Pi workers independently. These are observed results for their date and worker set, not a
standing uptime guarantee — see [ADR 0018](decisions/0018-benchmark-results-local-only.md).

**Gap closed (2026-08-09):** `album-credit-membership` and `evidence-release-registry`
(added by ADR 0058) were first run for real against Pi-fleet hardware at commit `1d32ade`
(the post-Phase-4 cleanup audit's PR sequence, #102-#107) — both passing independently on
all 3 active Pi workers (`worker-01`/`worker-02`/`worker-03`), the same `make
*-check-distributed` targets above. This required a fresh `make platform-build` +
`make platform-deploy ARGS="--limit pi_workers"` first: the fleet's previously-deployed
runtime commit predated the merge, and the ADR 0034 scheduler (exact-commit matching at the
time; since ADR 0073 it matches a runtime digest instead) correctly refused to dispatch
a job to a worker whose advertised runtime didn't match (by design — see
`packages/platform/src/networked_players_platform/scheduler.py`). All nine ambient
validators now have a real, dated fleet-run record.

## Platform runtime digest, retries and job control (ADR 0073, proposed)

Status: implemented and unit-tested; **not yet deployed or exercised against the real broker
or fleet.** Nothing below has been run on real workers.

### What changed

- **Eligibility is by runtime digest, not git commit.** A worker advertises one SHA-256 per
  workload over every file (except bytecode) of the packages in that workload's import
  closure; `uv.lock` is provenance only and does not affect it. `make platform-build` first
  verifies that the digests of the wheels it built equal the checkout's (it refuses to build
  otherwise), then records them in `local/platform/releases/<commit>/release.json`; submit
  scripts compute the same digest from the checkout. A docs-only or web-only commit therefore leaves the fleet eligible; any
  change to executed code or the lock does not. The git commit is still recorded on every
  request and result as provenance. See ADR 0073 for what the digest does not cover (notably
  worker third-party installs, which were never pinned, before or after this change).
- **Skew is explained.** `make platform-status` prints, per worker: advertisement schema,
  recorded commit, contracts version and contracts content digest, and for each workload the
  digest plus `match`/`mismatch`/`no-digest` against this checkout. A submit that finds no
  eligible worker fails with every worker's reasons (stale heartbeat, digest mismatch with both
  digests, missing workload, architecture/tags/memory, dataset identity).
- **Validation reports attribute themselves.** `validation-report.json` (schema 2, contract
  `platform-validation-report-v2`) records `contracts_version`, `contracts_digest`,
  `runtime_digest`, the worker's built `runtime_commit`, `submitted_commit`, `worker_id` and
  `attempt`; the artifact-check script's local record also lists every attempt and orphan. The contracts
  package version is a constant (`0.1.0`, never bumped), so the content digest is what
  distinguishes a stale worker from a bad artifact: compare `contracts_digest` with
  `make platform-status` output for this checkout.
- **Retries are honoured.** Submit scripts use the workload's declared `max_retries`
  (`--max-retries N` overrides; `0` disables). Each attempt is a fresh run id
  (`<id>`, `<id>-a2`, ...), run directory and RQ job; the executor's no-reuse rule is
  untouched. **A worker is lost** only when RQ's own record of it (`rq:worker:<name>`) has
  been absent, or its `last_heartbeat` older than 420 seconds (RQ's default worker TTL), and
  then stays that way for 60 further continuous seconds, so detection takes roughly 7 to 8
  minutes after an idle worker dies (less for a busy one, whose record RQ refreshes more
  often). The advertisement (a separate heartbeat unit) never decides this: a failing
  heartbeat with a live RQ worker never causes a stop or a retry, and a dead RQ worker with a
  fresh advertisement is detected, reported as `RQ worker process absent` by `platform-status`
  and by selection, and not scheduled onto. On loss the client cancels a queued job, or stops
  a started one only after re-confirming the lapse, then retries on another eligible worker
  and prints the orphan. Only lost workers and killed work-horses retry; a workload that
  raised does not, and a SIGKILLed or abandoned job (indistinguishable from an out-of-memory
  kill) retries only on a worker with a strictly larger `max_job_memory_mb`.
  **The client deadline (job timeout + 60 s) is a decision point, not a give-up**: loss
  detection can take longer than a short workload's deadline, so after it the client decides
  by job status and RQ liveness. A job still queued is cancelled and re-dispatched; a started
  job whose worker heartbeated within 90 s is a genuine timeout (stop requested, not
  retried); a started job with undecidable liveness is watched until the loss window closes
  (deadline + 420 s + 60 s + 30 s), then treated as lost.
  `submit_artifact_check.py` pins each attempt to its own worker (redundant fan-out), so a
  lost worker there is reported, not re-routed.
- **Job control**: `make platform-jobs ARGS="list"` (add `--worker <id>`, `--state failed`,
  `--limit N`), `ARGS="status <job>"`, `ARGS="cancel <job>"`, `ARGS="logs <job>"`. Read-only
  except `cancel`; nothing connects to a worker. Output contains worker ids and stays on your
  terminal.

### What `jobs cancel` can and cannot do

- Queued job: removed from the queue in Redis; always works; nothing ran.
- Started job: asks the owning RQ worker to kill that job's work-horse process (RQ
  `send_stop_job_command`). It is asynchronous, is lost if the worker is down (the job then
  sits in RQ's started registry), and cannot reach into the job: the partial
  `.output.staging` and run directory stay on the worker (`jobs logs` prints where). On a
  1 GB Pi, killing the horse is the only lever; there is no graceful in-job cancellation.
- Finished/failed/canceled jobs are refused. Cancel never deletes remote files.

### Rollout order for a mixed fleet

Schema-1 workers advertise no digests and are refused with an explicit reason until
redeployed; nothing silently matches them. Conversely, a submitting checkout from before
this change rejects schema-2 advertisements and fails closed (it can select no worker), so
update the submitting checkout before or with the deploy. Order: **build, deploy to all
workers, verify the release venv's contracts with `platform-status`, then submit.**

Which venv matters: platform workloads (`artifact.validate` and the rest) run from the
**release venv** `~/.local/share/networked-players/platform/releases/<commit>/venv`, created
fresh per commit by `deploy-platform-runtime.yml` from the wheels in that release (the
worker and heartbeat units start `current/venv/bin/networked-players-platform`). The
contracts that validate artifacts are therefore the ones `make platform-build` packaged and
`make platform-deploy` installed. `equip-workers.yml` installs contracts into a different,
legacy `worker-venv`, used only by the old copied job bodies; reinstalling there does **not**
change what `artifact.validate` runs, and `platform-status` does not measure it. The
contracts digest `make platform-status` prints is computed from the release venv.

### Rollout checklist (operator, to be run later; nothing here has been run)

1. From a clean checkout of the merged commit: `make platform-build`. Confirm
   `local/platform/releases/<commit>/release.json` lists `runtime_digests`, `uv_lock_sha256`
   and `contracts_digest`, and that `verify-wheels` printed `wheel digests match the
   checkout`.
2. `make platform-deploy` for **every** worker group (Pi workers and x86 workers), not just
   `pi_workers`. The playbook now sets `PLATFORM_RELEASE_JSON` in each worker's `worker.env`
   and restarts the worker and heartbeat units.
3. Contracts need no separate step for platform workloads: the deploy in step 2 installs the
   release's own contracts wheel into the new per-commit release venv. (Only the legacy
   `worker-venv` used by old copied job bodies is touched by `equip-workers.yml`; skip it
   unless you still run those.) Do not treat an `equip-workers` run as having refreshed
   what `artifact.validate` uses.
4. `make platform-status`: every worker should show schema 2, an `RQ worker:` timestamp (not
   `ABSENT`), and for each workload `match`; contracts digest `match`. This is the
   confirmation that the release venv, not the legacy one, holds the current contracts. Investigate any `mismatch`/`no-digest` before submitting.
5. Submit one cheap check (`make catalog-check-distributed`) and confirm the written
   `local/jobs/*.json` report carries `contracts_version`, `contracts_digest`,
   `runtime_commit` and `worker_id`.
6. Push a docs-only commit, re-run `make platform-status`, and confirm nothing became a
   mismatch (this is the property the ADR exists for).
7. Only after the real runs, move ADR 0073 from Proposed to Accepted.

### Sharded dispatch (Atlas I2; nothing deployed or run)

- Preview a split without submitting: `uv run networked-players-platform shards plan
  --keys-file <candidates.json> --shard-count N --job-id <id> [--workload-id W --broker-url
  ...]`, or `uv run python scripts/submit_sharded_score.py --candidates ... --shard-count N
  --dry-run`. Both are read-only and print "DRY RUN: nothing submitted".
- Pick N so each shard's input (shard candidates plus shared inputs) stays under the 256 MB
  cap, which is an estimate of input bytes, not a memory bound: resident size on a Pi is
  roughly 3x the input, so size shards to the 1 GB budget and the workers'
  `max_job_memory_mb`; never raise a memory limit to fit.
- Sharded scoring refuses a duplicate `master_id` in the candidates (single-node
  `score-expansion-candidates` accepts it and scores it twice); dedupe first.
- Shards are never stacked on one worker; with fewer free workers than shards the rest wait.
- A real submission needs the worker-side `candidate.score-shard` workload, which is **not**
  registered or deployed yet (ADR 0073 addendum); it fails closed until it is. Rollout
  therefore stays: build, deploy to all workers, `platform-status`, then submit.
- Gather or re-gather fetched shard outputs with `networked-players-catalog
  merge-scored-shards`; it refuses a missing, duplicated or mismatched shard and writes
  atomically. A lost worker's shard is retried on another eligible worker within the
  workload's declared `max_retries`.

## Public artifact and version-relationship reference

| Artifact | Real path | Version field(s) | Derived from | Dependency-free validator | `artifact.validate` name | Consumers |
| --- | --- | --- | --- | --- | --- | --- |
| Public catalog | `apps/web/public/data/catalog/albums.v1.json` | `catalog_version` | One-hop dataset + masters + release-format policy + editorial list | `networked_players_contracts.catalog::public_album_catalog_failures` | `catalog` | Every other real artifact below |
| Approved-album pool (ADR 0072 §2) | `data/albums/approved-pool-v1.json` | none of its own; compared with the catalog's master set, rounds and `selection_source` labels | Seeded from the catalog by `scripts/seed_approved_pool.py`; appended only by an owner-approved round | `networked_players_contracts.approved_pool::approved_pool_failures` and `approved_pool_catalog_failures` (two-way: catalog masters == pool masters) | none (not a Pi-validated artifact) | `build-public-album-catalog --approved-pool`, `validate-public-artifacts` |
| Album-art registry | `apps/web/public/data/catalog/album-art.v1.json` | `art_version` (+ `catalog_version` it was built against) | Discogs API, keyed by the catalog's `main_release_id`s | `networked_players_contracts.album_art::album_art_failures` | `album-art` | Album browser, both game modes' frontend art resolution |
| Connection Guesser | `apps/web/public/data/game/{universe,rounds}.v1.json` | `pool_version`, `artifact_version` (+ `catalog_version`) | One-hop dataset + catalog + artist-family exclusions | `networked_players_contracts.connection_rounds::connection_rounds_failures` | `connection-rounds` | `/play/daily/`, the daily manifest |
| Connection-daily-manifest | `apps/web/public/data/game/daily-manifest.v1.json` | `pool_version`, `artifact_version` (+ `catalog_version`), all must match the paired rounds artifact exactly | The Connection Guesser rounds artifact, scheduled | `networked_players_contracts.connection_daily_manifest::connection_daily_manifest_failures` | `daily-manifest` | `/play/daily/` |
| Record Routes | `apps/web/public/data/routes/{universe,rounds}.v1.json` | `pool_version`, `artifact_version` (+ `catalog_version`) | One-hop dataset + catalog + release-format policy (bridge gating) | `networked_players_contracts.record_routes::record_routes_failures` | `record-routes` | `/play/routes/` |
| Contributor index | `apps/web/public/data/contributors/index.v1.json` | `contributor_index_version` (+ `catalog_version`) | Already-published `challenge.v3.json` + Record Routes + evidence-release-registry artifacts | `networked_players_contracts.contributor_index::contributor_index_failures` | `contributor-index` | `/contributors/[id]/` pages, album page contributor links |
| Album-hop-distances (ADR 0048 addendum) | `apps/web/public/data/contributors/album-hop-distances.v1.json` | `album_hop_distances_version` (+ `catalog_version`) | Already-published `challenge.v3.json` + Record Routes, cross-validated against the companion contributor-index artifact's own `artist_id`s | `networked_players_contracts.album_hop_distances::album_hop_distances_failures` | none -- validated via `validate-public-artifacts` (CI/`make check`) only, no per-artifact Pi check | `/contributors/[id]/` pages (hop-distance labels on non-direct album connections) |
| Album-credit-membership | `apps/web/public/data/albums/credit-membership.v1.json` | `album_credit_membership_version` (+ `catalog_version`) | One-hop dataset + catalog, each album's own `main_release_id` | `networked_players_contracts.album_credit_membership::album_credit_membership_failures` | `album-credit-membership` | Build-time input to the pathfinding graph's virtual album-anchor nodes only -- never fetched by the browser |
| Evidence-release registry (v2, ADR 0059) | `apps/web/public/data/evidence/release-registry.v1.json` | `evidence_release_registry_version` (+ `catalog_version`) | One-hop dataset + catalog + challenge/routes/pathfinding-graph release ids, plus `release_formats.descriptions` for the v2 caveat flags | `networked_players_contracts.evidence_release_registry::evidence_release_registry_failures` | `evidence-release-registry` | Connect Two Records, Network Explorer (real per-hop evidence cards) |
| Pathfinding graph (ADR 0058/0059/0068/0071) | `apps/web/public/data/pathfinding/graph.v4.json` | `pathfinding_graph_version` (+ `catalog_version`, `graph_policy_version`) | `build-pathfinding-graph` (schema-version 4 by default) -- role-dictionary-encodes `edge_role_a`/`edge_role_b` (real measured effect: raw −41.5%, gzip −24.0% vs. the retired v3 shape, with byte-identical edges; see `data/contracts/pathfinding-graph-v4.md`) | `networked_players_contracts.pathfinding_graph::pathfinding_graph_failures` (schema-version-aware, accepts v1/v2/v3/v4) | `pathfinding-graph` | Connect Two Records, Network Explorer, the private research workbench, `scripts/submit_artifact_check.py`'s fleet default |
| Prominence sidecar (graph-expansion Phase 1, plan section 8) | `apps/web/public/data/pathfinding/prominence.v1.json` | `prominence_version` (+ `catalog_version`, `pathfinding_graph_version`) | `build-prominence` -- node-aligned precomputed ranking signals (degree, albums_1hop/2hop, evidence_releases, role_diversity, first/last_year, rank) from the already-published pathfinding graph + evidence-release registry, never a fresh one-hop corpus query; see `data/contracts/prominence-v1.md` | `networked_players_contracts.prominence::prominence_failures` (validated against the pathfinding graph, not the catalog) | `prominence` | Network Explorer (`explorerStage.ts` neighbor ranking + paging) |
| Search index (graph-expansion Phase 1, plan section 7) | `apps/web/public/data/search/index.v1.json` | `search_index_version` (+ `catalog_version`, `contributor_index_version`) | `build-search-index` -- a flat list of searchable albums + contributors from the already-published catalog + contributor index, never a fresh corpus query; every entry's `state` is `present` (`candidate` entries need `catalog/candidates.v1.json`, a Phase 3 dependency); see `data/contracts/search-index-v1.md` | `networked_players_contracts.search_index::search_index_failures` (validated against both the catalog and the contributor index) | `search-index` | Connect Two Records' album picker (`siteSearch.ts`) -- a header search on Explore/Browse pages is separate, later work |
| Album-centered challenge (ADR 0012/0068) | `apps/web/public/data/challenge.v3.json` | `provenance.catalog_version`, `provenance.graph_policy_version` (new) | One-hop dataset + catalog, performer-gated -- `CHALLENGE_SCHEMA_VERSION` stays 2 (shape unchanged); `graph_policy_version`, not the schema version, is what distinguishes it | `networked_players_contracts.challenge::challenge_failures` | none -- validated via `validate-public-artifacts` (CI/`make check`) only, a one-shot static artifact with no independent `artifact_version` to re-verify | Homepage, `/albums/` grid + detail pages, `/contributors/` |

### `build-pathfinding-graph` spills to disk — check free space first

Building `credit_edges` over the real one-hop corpus does not fit in the CLI's default
`--memory-limit 3GB` and DuckDB spills the remainder to `<dataset-root>/.graph-core-tmp`.
This is **not new** in ADR 0059 — measured locally on the coordination host, the
historical `min(release_id)` collapse already spilled several GB, and the ranked
evidence collapse adds roughly a third more on top. The run completes either way.

`CreditGraph.open` leaves `max_temp_directory_size` unset by default, so that spill is
bounded only by free space on the volume holding the dataset. On a shared host a
disk-full there takes down everything else on the same filesystem. Before a
regeneration:

- confirm the dataset volume has **at least ~10 GB free** (measured locally; re-measure
  on your own host rather than trusting this figure), or
- raise `--memory-limit` to trade spill for RAM, or
- pass an explicit `max_temp_directory_size` so a pathological run fails its own query
  instead of the filesystem.

Reproduce the measurement with the script pattern in
`local/research/phase5-regen/` (git-ignored, per ADR 0018 benchmark results stay local).

### Album-centered challenge regen (`challenge.v3.json`) and its cascade

`make build-challenge` (coordination host only; the one-hop corpus root and the
studio-album exclusions are wired in the target, pass extra flags via `ARGS=`)
rebuilds `challenge.v3.json` from the committed public catalog. Since the
graph-expansion Phase 0 pair-order fix, `_candidate_album_pairs` walks the
catalog per-album round-robin (every album claims its nearest unused partner
before any album gets a second) and `--max-paths` defaults to `2 * albums`, so
a regeneration is expected to touch **every** catalog album — the build report's
`albums_in_paths` must equal `albums_matched`, and
`apps/web/tests/album-grid-dedup.spec.ts` asserts the same against the
committed artifact. If a rebuild leaves an album out, fix the build (an
undersized `--max-paths`, a family exclusion that isolates an album), do not
loosen the test.

The challenge is a build-time input to three other artifacts, which must be
regenerated in this order after it (the `catalog_version` and the pathfinding
graph are untouched by a challenge-only rebuild):

1. `build-evidence-release-registry` (adds the new paths' release ids),
2. `build-contributor-index` (the set of `/contributors/` pages *is* "people on
   challenge and route hops", so it churns with pair selection — diff the
   `artist_id` set before/after and record it under `local/benchmarks/`),
3. `build-album-hop-distances` (cross-validated against the new contributor index),

then `validate-public-artifacts`, Prettier (below), and the Pi fan-out
(`make evidence-release-registry-check-distributed`,
`make contributor-index-check-distributed`) from a clean, committed checkout.

### After any artifact build: run Prettier

Every JSON artifact under `apps/web/public/data/` is committed in
**Prettier's** formatting, not the builders' `json.dumps(indent=2)` output.
The two differ only in array line-wrapping — semantically identical, ~10%
apart on raw bytes — but `npm run format:check` is a required CI gate, so a
freshly-built artifact fails CI until it is reformatted:

```bash
cd apps/web && npx prettier --write public/data/<the-file-you-just-built>.json
```

Do this before committing, and re-run the artifact validator afterwards.
Prettier rewrites whitespace only, so the content hash in the artifact's
own `*_version` field is unaffected.

Every `pool_version`/`artifact_version` pair above (the challenge artifact has neither)
follows the same identity model established for the Connection Guesser (ADR 0043): a
`pool_version` changes only on membership change; an `artifact_version` changes on ANY
published-field change, including reordering. Regenerate in the order the table implies
(catalog first, everything else after) whenever the catalog itself changes.

## Resource expectations

Real elapsed-time/memory/throughput figures for each of the runbooks above are recorded
in `docs/DATA_SIZING.md` (public, method + real observed numbers where a real run has
happened) and, for anything not yet summarized there, in `local/benchmarks/`/`local/jobs/`
(git-ignored, per ADR 0018 — ad hoc job-result numbers stay local, never transcribed into
a committed doc). Check `docs/DATA_SIZING.md` first; it is kept current for every real
generation run referenced by the runbooks above.

## Replicating datasets to worker caches (ADR 0025)

The master/coordination host's `local/processed/` is always the authoritative
copy. A worker's local cache is a disposable, verified replica — never
treated as a source of truth, and safe to delete and re-fetch at any time.

### Replicate to the x86 worker (full dataset, masters, or one-hop)

```bash
cd ~/networked-players
make deploy-catalog-data                     # prints the LAN URL to use below

make replicate-x86 DATASET=discogs         SNAPSHOT=20260601 CATALOG_DATA_URL=http://<lan-ip>:8791
make replicate-x86 DATASET=discogs-masters SNAPSHOT=20260601 CATALOG_DATA_URL=http://<lan-ip>:8791
make replicate-x86 DATASET=discogs-onehop  SNAPSHOT=20260601 CATALOG_DATA_URL=http://<lan-ip>:8791

make deploy-catalog-data ARGS=--down
```

### Verify an existing cache without re-fetching

```bash
make replicate-x86 DATASET=discogs SNAPSHOT=20260601 ARGS='-e verify_only=true'
```

### rsync fallback (x86 only, for a slow HTTP pull)

```bash
./scripts/replicate-rsync.sh discogs 20260601 <x86-worker-ssh-target> <remote-cache-root>
# then verify, per the reminder the script prints:
make replicate-x86 DATASET=discogs SNAPSHOT=20260601 ARGS='-e verify_only=true --limit <x86-worker-alias>'
```

### Replicate the one-hop dataset to a Pi (opt-in, always bounded)

Pi workers can only ever cache the one-hop dataset — `replicate-dataset-pi.yml`
has no `dataset` variable at all, and always enforces a pre-download byte
guard (2 GiB default) against the served manifest's total size. Trial against
one Pi first:

```bash
make deploy-catalog-data
make replicate-pi SNAPSHOT=20260601 CATALOG_DATA_URL=http://<lan-ip>:8791 ARGS='--limit <one-pi-alias>'
make deploy-catalog-data ARGS=--down
```

### Staleness

Datasets are immutable by convention, so a worker cache never goes stale
*across* snapshots — a new snapshot is just a new directory. **Re-ingesting
the same snapshot date does invalidate any cache built from it**; nothing
detects this automatically, so re-run the replication above after any such
re-ingest.

## Which host runs what

- **Workstation / coordination host:** manifest, download, full parse, validation, canonical
  artifact retention. The Swarm manager; never a worker.
- **x86 worker (`x86_workers`, ADR 0022/0023):** a dedicated x86_64 Swarm worker; may hold a
  replicated dataset cache (see "Worker dataset cache" above) and takes on heavier RQ/Dask
  fleet work than the Pi's, at a higher-capability tier — never a full raw-dump download of
  its own, and never promoted to manager.
- **Raspberry Pi 3B workers:** only bounded, immutable, checksummed partitions — never the
  full raw dump. See [HARDWARE.md](HARDWARE.md) and the catalog package's resource posture.
- **Cohort resolution/scoring** ("Real cohort rehearsal" above) follows the same
  dataset-locality rule as one-hop expansion: run on whichever host has the relevant
  dataset locally, preferring the x86 worker for a real one-hop dataset.
  `draft-cohort-review`/`promote-playable-cohort` need no dataset at all (pure Python,
  JSON-in/JSON-out) and can run anywhere, including a developer machine. Pi workers run
  neither step.

## Backup and recovery

Two independent recovery concerns, with different risk profiles — see
[ADR 0016](decisions/0016-state-backup-and-recovery.md) for the full reasoning.
Both back up to `local/backups/` (already git-ignored; never committed).

### Coordination stack (Postgres/Redis)

Low-stakes: a dev-loop database with no real consumers yet. Zero-downtime,
logical backup via `pg_dump`/Redis `BGSAVE`. No root needed *if* your user is
in the `docker` group; both scripts fall back to `sudo` automatically if not
(true on this host today — expect a `[sudo] password for ...:` prompt).

```bash
make backup-coordination
# writes local/backups/coordination/<timestamp>/{postgres.sql,redis-dump.rdb,manifest.json}

make restore-coordination BACKUP_DIR=local/backups/coordination/<timestamp>
# requires the stack already up (./infra/swarm/deploy-coordination.sh)
```

Run a backup before anything that touches the stack destructively (a schema
change, a Docker daemon restart, etc.). **Real round-trip test, confirmed
2026-07-02:**

```bash
sudo docker compose -f infra/swarm/docker-compose.coordination.yml exec redis redis-cli SET test-marker hello
make backup-coordination
make restore-coordination BACKUP_DIR=local/backups/coordination/<the-new-timestamp>
sudo docker compose -f infra/swarm/docker-compose.coordination.yml exec redis redis-cli GET test-marker
# -> "hello"
```

### Swarm manager state (CA/raft)

Higher-stakes: this is the only Swarm manager. There's no logical-export
equivalent for the raft store, so the backup briefly stops the Docker daemon
— which also stops the coordination stack (see ADR 0014's `unless-stopped`
finding). The backup script re-deploys the coordination stack automatically
afterward, but expect a real, brief outage while it runs.

```bash
make backup-swarm-manager
# writes local/backups/swarm-manager/<timestamp>/swarm-state.tar.gz (chmod 600)

# Verify without restoring:
tar -tzf local/backups/swarm-manager/<timestamp>/swarm-state.tar.gz

# Only if you actually need to restore -- replaces the manager's identity:
make restore-swarm-manager BACKUP_FILE=local/backups/swarm-manager/<timestamp>/swarm-state.tar.gz
```

The restore script keeps the pre-restore state at `/var/lib/docker/swarm.bak`
rather than deleting it, but still stops Docker while it runs. Because this
is currently the only Swarm manager (no fallback to recover from a botched
restore), treat a live restore test as a deliberate decision, not a routine
check — a backup plus a `tar -tzf` integrity check is enough validation for
routine use. **Confirmed 2026-07-02:** a real backup ran cleanly (Docker
stopped, archive made, Docker restarted, coordination stack and Portainer
auto-redeployed, `docker node ls` still showed the manager healthy
afterward), and the archive's `tar -tzf` listing showed the expected
`raft/`, `certificates/`, `worker/`, `docker-state.json`, `state.json`. A
live restore was deliberately not tested, per the reasoning above.

**Both are local-only.** Neither backup copies data off this host — a total
loss of `/mnt/data` loses these too. Off-host replication isn't built yet
(see ADR 0016's Consequences).
