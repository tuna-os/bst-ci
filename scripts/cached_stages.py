#!/usr/bin/env python3
"""Leave out of the run the stages whose exact result is already on GHCR.

Usage: cached_stages.py <base_ref> <matrix.json> [<key_prefix> [<core_key_suffix>]]

<base_ref> is `ghcr.io/<owner>/<repo>/cache-<image><arch>`; a stage's archive
is `<base_ref>-<stage>:<key_prefix><key>`, with the key from
ci-build-matrix.py (`cache_keys` for chunks, `core_key` for core).
<key_prefix> is empty on the default branch and `ref-<hash>-` on any other
ref, so a run only skips a stage whose exact archive its own ref wrote.
<core_key_suffix> goes after core's key only: `-pruned` with
prune_public_cached, so that run does not take an unpruned core archive.
Prints GitHub step outputs:

    early_keys=[...]   chunks of build_early that still need a job
    late_keys=[...]    chunks of build_deps that still need a job
    core_cached=true|false
    core_tag=<key_prefix><core_key><core_key_suffix>|latest   the core archive chunks restore
    final_cached=true|false      whether cache-<image><arch>-final:<final_tag> exists
    final_tag=<key_prefix><final_key>   the tag callers restore and push the final archive under

A job only to find its result on GHCR costs a runner and the queue time
before it (bst-ci#152): on Ohio run 47922584678 three such chunks waited
47 min for runners, and build_final waited for them. A lookup that fails
counts as "not there", so that stage still runs. matrix_keys stays the full
list: build_final restores every chunk, built now or before.
"""

import json
import subprocess
import sys


def on_ghcr(base, stage, key, run=subprocess.run, prefix=""):
    if not key:
        return False
    ref = f"{base}-{stage}:{prefix}{key}"
    try:
        found = run(["oras", "manifest", "fetch", ref], capture_output=True).returncode == 0
    except OSError:
        found = False
    print(f"{ref}: {'on GHCR, no job' if found else 'not there'}", file=sys.stderr)
    return found


def plan(base, data, run=subprocess.run, prefix=""):
    keys = data.get("cache_keys", {})
    early = data.get("early", [])
    todo = [c for c in data.get("matrix", {}) if not on_ghcr(base, c, keys.get(c), run, prefix)]
    core_cached = bool(data.get("core")) and on_ghcr(base, "core", data.get("core_key"), run, prefix)
    final_key = data.get("final_key", "")
    final_cached = bool(final_key) and on_ghcr(base, "final", final_key, run, prefix)
    return {
        "early_keys": [c for c in todo if c in early],
        "late_keys": [c for c in todo if c not in early],
        "core_cached": core_cached,
        "core_tag": f"{prefix}{data['core_key']}" if core_cached else "latest",
        "final_cached": final_cached,
        "final_tag": f"{prefix}{final_key}" if final_key else "",
    }


def outputs(result):
    return "\n".join(
        [
            f"early_keys={json.dumps(result['early_keys'])}",
            f"late_keys={json.dumps(result['late_keys'])}",
            f"core_cached={'true' if result['core_cached'] else 'false'}",
            f"core_tag={result['core_tag']}",
            f"final_cached={'true' if result['final_cached'] else 'false'}",
            f"final_tag={result['final_tag']}",
        ]
    )


# pragma: no mutate start
def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) not in (2, 3, 4):
        print(__doc__.splitlines()[2], file=sys.stderr)
        return 2
    base, matrix = argv[:2]
    prefix = argv[2] if len(argv) > 2 else ""
    core_suffix = argv[3] if len(argv) > 3 else ""
    with open(matrix) as f:
        data = json.load(f)
    if data.get("core_key"):
        data["core_key"] += core_suffix
    print(outputs(plan(base, data, prefix=prefix)))
    return 0


# pragma: no mutate end
if __name__ == "__main__":
    sys.exit(main())
