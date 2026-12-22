# AGENTS.md — agent guide for tuna-os/bst-ci

Shared **reusable GitHub Actions workflows** for the BuildStream desktop-image
repos — currently [`tromso`](https://github.com/tuna-os/tromso),
[`brussels`](https://github.com/tuna-os/brussels) (formerly `xfce-linux`) and
[`ohio`](https://github.com/tuna-os/ohio) call `multirunner-build.yml`, and
[`athens`](https://github.com/tuna-os/athens) calls `lint-bst.yml`. Open to
any other BuildStream desktop-image repo in or out of the org.

Human docs: [`README.md`](README.md) (usage, inputs, chunking rationale),
[`CONTRIBUTING.md`](CONTRIBUTING.md).

## This repo has no product — its consumers are the product

Nothing here builds an image. It publishes an interface that other repos call:

```yaml
jobs:
  multirunner:
    uses: tuna-os/bst-ci/.github/workflows/multirunner-build.yml@<sha>  # a commit SHA, not a branch
    with:
      image_name: your-image
      bst_target: oci/your-image.bst
      num_chunks: '10'      # optional
      core_split: '200'     # optional
```

That makes the `workflow_call` input blocks in
`.github/workflows/multirunner-build.yml` and `.github/workflows/lint-bst.yml`
a **public API**. Renaming an input, tightening a default, or changing what a
step emits breaks the callers. They pin a reviewed `main` commit SHA in
`uses:` (tromso and brussels mark it `# main` and Renovate bumps that digest;
athens has no Renovate config, so its pin moves only by hand). A change here
therefore reaches a consumer when its pin moves, not at its next run, and
there is no version number to warn it.
Treat the callers as the compatibility contract and check them before
changing the interface.

## Why it exists

The multi-runner chunked-build pipeline — plan → core → parallel dependency
chunks, sharing CAS state via GHCR-hosted zstd tarballs — was identical in
every desktop repo except image name, target and chunk count, and was being
hand-copied. Every CI fix had to be applied twice and it was easy to forget
one. Consolidating it here is the whole point, which is why:

> **Consumers must not carry their own copy of `scripts/ci-build-matrix.py`.**
> `multirunner-build.yml` checks this repo out into `.bst-ci/` alongside the
> caller's checkout and runs it from there. tromso and brussels both used to
> vendor it; both had their copies removed once the workflow stopped needing
> them. Re-adding one silently reintroduces the drift this repo exists to stop.

`ci-build-matrix.py` runs inside the pinned `bst2` container and splits
uncached elements into a core set plus `num_chunks` round-robin chunks with
composite cache keys. It carries no repo-specific assumptions — keep it that
way. It imports `scripts/graph_plan.py` (from its own directory) for the
dependency graph: `bst show` runs with `graph_plan.SHOW_FORMAT`, and the
planning job publishes a report-only comparison with a single-owner plan
(#142). The matrix, chunk names and cache keys must stay the same as from the
old one-line format; `test_framed_output_gives_the_same_matrix` pins that.

`scripts/estimate_build.py` and `.github/workflows/estimate-build.yml`
estimate a build from `bst show`, `bst artifact show` and
`data/build-times.json` without building. The estimate copies
ci-build-matrix.py's split (`graph_plan.round_robin`). When the planner
changes, change the estimate too, or the report describes a plan that no
longer runs.
`plan_from_remotes` is one such change: ci-build-matrix.py leaves out what
`bst artifact show` reports on a remote (`PLAN_AVAILABILITY`), and
`estimate_build.py --plan-from-remotes` models the same plan. Both read that
output with `graph_plan.read_availability`.
`plan_strategy: single_owner` is another: ci-build-matrix.py takes core and
the chunks from `graph_plan.plan_graph` (`single_owner_split`), and
`estimate()` models the same plan in its `so_*` fields.
`early_chunks` is a third: `split_early` in ci-build-matrix.py and
`so_early`/`so_late` in `estimate()` split each chunk the same way. The
`build_early` and `build_deps` jobs run the same steps, written out twice
(zizmor cannot audit a YAML anchor that holds its suppression comments).
Change them in `build_deps`, then copy them to `build_early`;
`tests/pytest/test_chunk_jobs_match.py` fails until the two are the same.

`scripts/follow_junctions.py` and `.github/workflows/follow-junctions.yml`
keep a caller's junction refs and patch queues the same as
projectbluefin/dakota's newest green `testing` build. Then junction elements
come from Dakota's public cache. The script only changes files; the workflow
finds the Dakota commit and opens the pull request. The script takes every
upstream path through `upstream_path()`, which refuses a symbolic link: the
upstream tree is another project's commit, and a link in it can name a file
of the runner (the job's token is in `/proc/self/environ`).
`scripts/alignment_check.py` says which junction elements no remote has and
which project change causes each. The planning job reports it, and
`estimate-build.yml` fails a pull request on a cause that the caller's
`.github/dakota-alignment-allow.txt` does not list (`alignment_fatal`).

An archive can have several CAS layers (`archive --shards`, the `cas_shards`
input); every reader must take `cas_layers()`, not only the first layer.
`scripts/chunkify.sh` is the one chunkify for every caller image. Fix chunkify
there, not in a caller's Justfile.
`scripts/cached_stages.py` decides which stages get a job: a stage whose
exact archive is on GHCR gets none. `matrix_keys` still lists every chunk.
`scripts/cas_transport.py` owns the GHCR CAS archive transport: the
`cache-<image><arch>-<stage>:<tag>` reference format, the
`application/vnd.buildstream.cas.tar.zst` media type, the archive/restore
exclude list, the streamed restore, the workspace-scoped builder stop and the
push retry policy. `tests/pytest/test_cas_transport.py` covers it offline
with stub `oras`, `podman` and `zstd`, and with a loopback HTTP registry for
the blob download. Every CAS step of `multirunner-build.yml`'s build jobs
calls `cas_transport.py`; the jobs check the script out at
`job.workflow_sha` into `.bst-ci/`. No step may use `.bst-ci/` before that
checkout (`tests/pytest/test_scripts_checkout_order.py`, #246). They call
`ref` for the GHCR reference (also in the chunk jobs' `cache_check`), `exists`,
`restore`, `stop-builders`, `archive` (and `snapshot` when
`delta_chunk_archives` is set) and `push`. Put a change to the reference
format, the archive excludes or the push in the script only. Call `ref`
with `--`: on aarch64 `ARCH_SUFFIX` starts with a dash.

The restore does not use `oras blob fetch`. GHCR cuts a multi-gigabyte blob
download mid-stream ("stream error: stream ID 1; PROTOCOL_ERROR"), `oras`
cannot continue it, and that failed brussels' nightly from 2026-11-02 to
2026-11-24. `stream_blob` continues with HTTP `Range` and the restore checks
the SHA-256 of the stream against the layer digest. Do not go back to a
download that cannot resume.

The restore does not use `tar` either. `cas_transport.untar` hashes each CAS
object and drops one that does not match its name; `scripts/cas_untar.py` is
its command line for the workflow restore. Cut restores before #130
left truncated objects, each archive carried them on, and a short libLLVM
killed clang with SIGBUS (brussels run 45560680452). BuildStream trusts the
name, so nothing else finds such an object.

Only the default branch writes the rolling `latest` tag and the unprefixed
exact-key tags (`cache_tag`/`cache_key_prefix` from the planning job's
`Select cache scope` step). Any other ref writes `ref-<sha256(ref)[:16]>` and
`ref-<hash>-<key>`, and restores its own scope before it falls back to
`latest`. Keep every cache reader and writer on that scope, including
`cached_stages.py`, the early-chunk restores and the core key tag.
`tests/pytest/test_cache_scope.py` checks this contract. The caller's
`build_final` must read the `cache_tag` output and restore the scope before
the default branch's tags; that change belongs in the caller's PR that moves
its pin.

`scripts/element_cache.py` is the per-element cache (`element_cache`,
#187): one GHCR tag per artifact key at `bst-cache-<image><arch>`, pushed by a
background `watch` in every build job and pulled by a caller's final job. It
reads BuildStream's artifact protos with its own wire-format reader (no
protobuf module in the runner's Python). The fields it needs are the ones
`Artifact.query_cache` checks in BuildStream 2.7; check them again when the
bst2 image moves to a new BuildStream minor version. It pushes only keys in
the plan (`plan-keys.txt` from ci-build-matrix.py), plus unplanned elements of
the graph (`graph-keys.txt`) that the job itself built, and never on
`pull_request` runs. Jobs read those files from the `plan-report` artifact
(`plan_artifact` output). Do not pass the keys through `env:`: at about 1,100
elements they pass Linux's 128 KiB limit for one variable (#239).

`scripts/bst_parallel_query.py` replaces two BuildStream internals:
`Stream._resolve_cached_remotely` (parallel checks) and
`ArtifactCache.check_remotes_for_element`, which asks only a remote's index.
The replacement also asks the storage for the content, as
`ArtifactCache.pull` in BuildStream 2.7 needs it (#239). The public caches
answer UNIMPLEMENTED to `FindMissingBlobs`; that is no proof of missing
content, so their file blobs stay unchecked (#244). Check both again when
the bst2 image moves to a new BuildStream minor version.

`canary.yml` (#186) is the integration test that this repository can run
itself. Its project is `tests/canary`, but `project.conf`,
`buildstream-ci.conf` and `Justfile` sit at the repository root because
`multirunner-build.yml` builds the caller's root project. Do not delete them
as clutter. `cache-retention.yml` (#188) reports old cache versions and
deletes nothing.

`scripts/cas_bootstrap.py` is the read-only side for a developer machine: it
downloads those archives with an anonymous pull token, checks the layer
digest, and extracts them into a local BuildStream cache. It imports the
reference format, the media type, the exclude list and the verified
extraction (`untar`) from `cas_transport.py`, so a change to those reaches
both. Consumers fetch exactly `cas_bootstrap.py` and `cas_transport.py`, so
keep anything the bootstrap needs in those two files. It must never get a
push path; `tests/pytest/test_cas_bootstrap.py` asserts that. Consumers fetch
it at a pinned commit with a SHA-256 check (tromso: `just/local-cache.just`),
so its command line is a public interface like the workflow inputs.

## Checks

```bash
python3 -m pytest tests/pytest -v    # offline, no BuildStream needed
ruff check .                         # config in ruff.toml, enforced in CI
```

> **`ruff` is enforced in CI** (`.github/workflows/test.yml`, job `test`),
> alongside `yamllint`, `actionlint` and `pytest` in the same job —
> `test.yml` runs all four, not only pytest. `ruff check .` is clean on `main`.

One more workflow gates PRs:

- **`actions-security.yml`**: job `lockfile` runs `gh actions-lock --verify`
  against `.github/workflows/actions.lock`, and job `zizmor` fails on any
  workflow security finding. The lockfile is generated: after adding a
  workflow or changing any `uses:` line, run `gh actions-lock --no-narrow` and
  commit the lockfile in the same PR. Pin external actions to a full commit
  SHA with a `# vX.Y.Z` comment; without `--no-narrow` the tool changes the
  SHAs back to tags.

`yamllint` in CI uses a relaxed inline config, so a bare `yamllint` reports
errors CI does not. [`CONTRIBUTING.md`](CONTRIBUTING.md) has the CI-equivalent
command and the local commands for the workflow above.

`scripts/lint_bst.py` lints BuildStream element files. `test.yml` runs the
suite; `multirunner-build.yml` is the reusable workflow itself and is
exercised by its consumers rather than from here — which is the awkward part
of this repo: **its real integration test is someone else's CI run.** When
changing the workflow, the honest verification is a run in tromso or
brussels, not a green check here.

## Scope

Export, sign and push stay in the **calling** repo — see "Scope" in the README.
This repo owns the build-and-cache half only. Resist absorbing the publish
half; the two consumers sign differently.

## Working alongside Hive

This repository is worked by Hive, an automated agent fleet that claims
issues labelled `stage/010-actionable` + `approved-direction`. If you are
an agent that is not Hive, feed and unblock that pipeline rather than
running a parallel one. Canonical guidance:
<https://github.com/tuna-os/.github/blob/main/AGENTS.md#working-alongside-hive>

- Don't implement or open a PR covering a `stage/010-actionable` +
  `approved-direction` issue unless James explicitly directs you to;
  skip anything with a live `hive:claim`, `stage/020-claimed`, or
  `stage/030-pr-in-progress`.
- Shape Hive-ready issues (problem, evidence, scope, acceptance
  checklist) instead of writing parallel PRs, and never add
  `approved-direction` to your own filings — that is a human signal.
- An open PR covering an issue locks Hive out of it
  (`stage/040-covered-by-pr`), even if red or abandoned: land promptly
  or close it and release the issue. Resolve review threads promptly.
- Be CI-light: never re-run a full suite to check greenness (cancelled
  ≠ failed), don't push no-op branch updates, batch related changes.
- Label honestly (`epic` is never-claim; `stage/045-needs-decision`
  parks for a maintainer ruling) and don't strip Hive's `stage/*`,
  `agent/*`, or `hive/*` labels.
- Security-sensitive work (auth, crypto, canonicalisation,
  account-recovery, sec-check findings) stays human-gated: shape the
  issue, flag the risk, and stop.
