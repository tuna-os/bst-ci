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
- An incomplete artifact (the ref is here, a blob it names is not) is not an
  error: the missing blob is not in the archive anyway. A listed one lists the
  objects that are present; an unlisted one protects the objects that are
  present. What a missing directory blob holds is unknown, so that subtree is
  skipped in both cases.
- A missing listed ref, or an unparsable listed or unlisted one, exits 1 and
  writes no list.
- Prints the object and byte counts, and `incomplete artifacts: N publicly
  cached, M other`. `public_list.sh` copies both to the step summary.

## Workflow wiring (applied)

`multirunner-build.yml` has the `prune_public_cached` input (default false).
When true, `build_core`, `build_deps` and `build_early` run
`scripts/public_list.sh` before their CAS archive step. It queries the
remotes in the caller's `buildstream-ci.conf` with an empty cache
(`bst artifact show`), takes the element keys from `bst show`, maps the keys
of the `available` elements to local refs
(`element_cache.py public-refs`), and writes the object list
(`element_cache.py public-objects`). The archive then gets `--base-list`;
chunk archives join it with core's list when `delta_chunk_archives` is on.
Without `buildstream-ci.conf` the step warns and the archive stays whole. If
the step fails, no list exists, so the archive is complete and nothing is
lost, but the job is red.

With the input on, core's exact-key tag ends in `-pruned`
(`<core key>-pruned`, or `ref-<hash>-<core key>-pruned` on another ref), and
the plan looks for that tag only. So a run never skips core because of an
unpruned archive. Core gets the tag only when the list exists. A core that
built nothing is also archived and pushed again, because the archive it
restored can be an unpruned one. The rolling tags and all chunk tags are the
same with the input on and off. So a chunk that is already on GHCR under its
key stays as it is, pruned or not.

`build_final` needs no change if its `buildstream-ci.conf` lists the public
remotes: BuildStream pulls the missing blobs when it exports. Check that it
does before the experiment.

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
     give the bytes left out. The `incomplete artifacts:` line says how many
     artifacts were only partly in the local cache.
   - **build** and **export**: `build_final`'s build target and export OCI.
     These now include on-demand pulls from `cache.projectbluefin.io`, so they
     may grow. The experiment is a win only if restore falls by more than
     build and export grow, wall time included.
   - **queue** and the total wall time.
5. Correctness: the run must finish with no rebuild of an element that a
   public cache has (check that the build log shows pulls, not builds), and a
   warm run must still skip stages as before.

Post both tables on #152. Default-on is decided from those numbers.

## Status

- The wiring is merged and opt-in (#206); the input defaults to false.
- The canary now runs the prune (`prune_public_cached: true`) in passes 1 to 3,
  so the list and `--base-list` archive steps execute whenever the salt
  changes. The canary has no remote caches, so the public list is empty and
  the archives stay whole; passes 2 and 3 restore from those archives to
  confirm the pruned archive path is sound.
- The two `canary.yml` runs on main that should have exercised the prune,
  50455693177 and 50461365524, were both cancelled before any job ran. Nothing
  in the change caused that. So the canary has not yet run the list and
  `--base-list` steps on a fresh salt; they will run on the next canary that a
  pipeline change triggers.
- The canary configures no remote caches. Its public list is therefore always
  empty, and it can only show that the opt-in path does not break a build.
  Whether pruned archives restore correctly, and how much time the prune
  saves, can only be measured on a caller that has public remotes, such as
  Ohio.
- Still to do: the Ohio experiment is tracked as a follow-up issue,
  tuna-os/ohio#302. It asks for a draft PR that pins this bst-ci ref with
  `prune_public_cached: true`, and for its `run_metrics.py` phase timings,
  compared with baseline run 49053576648, posted on #152. The default-on
  decision and the rest of step 5 still wait for those numbers.

## Rolling back

Drop `prune_public_cached: true` from the caller. The input defaults to false
and the archive step then runs as before. Archives already on GHCR that were
pruned stay valid: BuildStream treats a missing blob as not cached and pulls it.
- Until December 2026 the list step passed `--format` to `bst artifact show`,
  which has no such option in BuildStream 2.7 or 2.8. Every run with the input
  on failed in that step, so there are no results from before the fix.
