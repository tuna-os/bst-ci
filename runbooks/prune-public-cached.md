# Runbook: leave publicly cached artifacts out of the CAS tarballs

bst-ci#152, step 2. The core and chunk archives hold every artifact a job
staged, including ones that Dakota's, GNOME's and freedesktop-sdk's public
caches already have. Restoring them is 45–55% of an Ohio/Brussels run. This
runbook drops those objects from the archives. It is an **experiment**: a
restored CAS then lacks blobs, and BuildStream must pull them from the public
remote on demand. The script half is merged; the workflow half is below for a
maintainer to apply, off by default. Nothing here changes a caller until it
passes `prune_public_cached: true`.

## What the script does

```
python3 scripts/element_cache.py public-objects <cache_dir> <public_refs_file> <out_list>
```

- `public_refs_file`: one artifact ref path per line, relative to `cache_dir`
  (`artifacts/refs/<project>/<element>/<key>`): the local artifacts that a
  public remote also has.
- `out_list`: CAS objects (`cas/objects/xx/yyyy…`) that only those artifacts
  need. It is the format `cas_transport.py archive --base-list` reads, so the
  archive leaves them out. Refs are always archived.
- An object that any other local artifact (one not listed) also needs is
  never listed, so nothing built here is pruned. A ref with the same content
  as a listed one (the weak-key alias) counts as the listed artifact.
- A missing or unparsable listed ref, or an incomplete unlisted artifact,
  exits 1 and writes no list. Prints the object and byte counts.

## Workflow patch for `.github/workflows/multirunner-build.yml`

Apply by hand; workers may not edit workflows.

1. Input, next to `delta_chunk_archives`:

```yaml
      prune_public_cached:
        description: >-
          Leave artifacts that a public remote in buildstream-ci.conf already
          has out of the core and chunk CAS archives (bst-ci#152 step 2).
          build_final then pulls them from the public caches. Experimental.
        required: false
        type: boolean
        default: false
```

and in the top-level `env:` block: `PRUNE_PUBLIC_CACHED: ${{ inputs.prune_public_cached }}`.

2. A step in `build_core`, directly before `Archive and Push Core CAS` (and the
   same step in `build_deps` before the chunk archive step, after the chunk's
   build). It needs the caller's `buildstream-ci.conf`; without it, it does
   nothing and the archive is unchanged.

```yaml
      - name: List publicly cached artifacts
        id: public
        if: always() && env.PRUNE_PUBLIC_CACHED == 'true' && steps.build.outputs.cas_unchanged != 'true'
        run: |
          set -euo pipefail
          if [ ! -f buildstream-ci.conf ]; then
            echo "::warning::prune_public_cached needs buildstream-ci.conf; archiving everything"
            exit 0
          fi
          # Ask the remotes with an EMPTY cache, so "available" means a public
          # remote has the element (the local cache would answer "cached").
          scratch="$RUNNER_TEMP/empty-cas"; mkdir -p "$scratch"
          arch_opt=()
          if [ -n "${BST_ARCH:-}" ]; then arch_opt=(-o arch "$BST_ARCH"); fi
          podman run --rm --privileged --device /dev/fuse \
            --security-opt apparmor=unconfined --cap-add SYS_ADMIN \
            -v "${{ github.workspace }}:/src:rw" \
            -v "$scratch:/root/.cache/buildstream:rw" -w /src "$BST2_IMAGE" \
            python3 /src/.bst-ci/scripts/bst_parallel_query.py \
              --no-interactive --config /src/buildstream-ci.conf "${arch_opt[@]}" \
              artifact show --deps all --format '%{state} %{full-name} %{full-key}' \
              $TARGETS $EXTRA_CORE_TARGETS > "$RUNNER_TEMP/public-show.txt"
          # Map "available <element>.bst <key>" to the local ref path, keeping
          # only refs this cache holds. REVERIFY on the first run: the path is
          # artifacts/refs/<project>/<element, "/" -> "-", no .bst>/<key>.
          : > "$RUNNER_TEMP/public-refs.txt"
          while read -r state element key; do
            [ "$state" = available ] || continue
            name="${element%.bst}"; name="${name//\//-}"
            for ref in "$HOME"/.cache/buildstream/artifacts/refs/*/"$name/$key"; do
              [ -f "$ref" ] && echo "${ref#"$HOME"/.cache/buildstream/}" >> "$RUNNER_TEMP/public-refs.txt"
            done
          done < "$RUNNER_TEMP/public-show.txt"
          python3 .bst-ci/scripts/element_cache.py public-objects \
            "$HOME/.cache/buildstream" "$RUNNER_TEMP/public-refs.txt" "$RUNNER_TEMP/public-objects.list" \
            | tee -a "$GITHUB_STEP_SUMMARY"
```

   If the step fails, fail the job: an archive made after a partial list must
   not be pushed. (The script already writes no list on error.)

3. `--base-list` on the archive, only when the input is true.
   - Core (`Archive and Push Core CAS`): before the `archive` call add
     ```bash
     base_list=()
     if [ -f "$RUNNER_TEMP/public-objects.list" ]; then
       base_list=(--base-list "$RUNNER_TEMP/public-objects.list")
     fi
     ```
     and append `"${base_list[@]}"` to the `cas_transport.py archive` command.
   - Chunk (`build_deps`, the `base_list=()` block near `DELTA_CHUNK_ARCHIVES`):
     `--base-list` takes one file, so join both lists:
     ```bash
     if [ -f "$RUNNER_TEMP/public-objects.list" ]; then
       cat "$RUNNER_TEMP/public-objects.list" ${base_list:+"$RUNNER_TEMP/core-objects.list"} \
         > "$RUNNER_TEMP/archive-base.list"
       base_list=(--base-list "$RUNNER_TEMP/archive-base.list")
     fi
     ```
     (`core-objects.list` exists only with `delta_chunk_archives`.)

The `build_final` job needs no change if its `buildstream-ci.conf` lists the
public remotes: BuildStream pulls the missing blobs when it exports. Check that
it does before the experiment.

## The Ohio experiment

1. Open a **draft** PR in `tuna-os/ohio` that pins `uses:
   tuna-os/bst-ci/.github/workflows/multirunner-build.yml@<ref with the patch>`
   and passes `prune_public_cached: true`. Do not merge it.
2. Run it twice: once cold (no stage archive on GHCR for the new tags) and once
   warm, as the schedule would. Run a baseline with the input `false` at the
   same ref for comparison; Ohio's recent runs 48910938003 (178m build_core)
   and 49053576648 (57m) are earlier baselines, but compare same-ref runs.
3. Collect `python3 scripts/run_metrics.py tuna-os/ohio <run_id> --markdown out.md`
   (the phase report also posts at the end of each caller run).
4. Compare, baseline vs. pruned:
   - **restore**: core restore, chunk restore and `Download and merge`
     in `build_final`. Expected to fall most.
   - **push**: core and chunk archive and push. Archive size in the logs
     (`ls -l` lines) and the `public-objects:` line in the step summary
     give the bytes left out.
   - **build** and **export**: `build_final`'s build target and export OCI.
     These now include on-demand pulls from `cache.projectbluefin.io`, so they
     may grow. The experiment is a win only if restore falls by more than
     build and export grow, wall time included.
   - **queue** and the total wall time.
5. Correctness: the run must finish with no rebuild of an element that a
   public cache has (check that the build log shows pulls, not builds), and a
   warm run must still skip stages as before.

Post both tables on #152. Default-on is decided from those numbers.

## Rolling back

Drop `prune_public_cached: true` from the caller. The input defaults to false
and the archive step then runs as before. Archives already on GHCR that were
pruned stay valid: BuildStream treats a missing blob as not cached and pulls it.
