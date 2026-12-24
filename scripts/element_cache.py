#!/usr/bin/env python3
"""Keep one BuildStream artifact per GHCR tag (bst-ci#187, #142 step 4).

The stage archives (cas_transport.py) hold every artifact a job staged. This
script keeps a second cache next to them: one OCI artifact per element, tagged
with the element's cache key, pushed as soon as the element is in the local
cache. A job that stops loses only what it had not pushed yet, and a later
job pulls only the elements it needs.

Reference: `ghcr.io/<owner>/<repo>/bst-cache-<image><arch>:<cache key>`. The
package is not the published image and not a stage archive.

Bundle: one zstd tar layer (`BUNDLE_MEDIA_TYPE`) that holds

- the artifact ref file(s) of the element, `artifacts/refs/<project>/<element>/<key>`,
  including the weak-key alias with the same content;
- every CAS object that BuildStream needs to call that artifact cached
  (`Artifact.query_cache` in BuildStream 2): the `files` tree, the low and
  high diversity metadata, the public data and the logs.

The build tree, sources and build root are left out: BuildStream does not
need them to use an artifact as a dependency.

Rules (as in projectbluefin/utah-packages, #142 section 5.6):

- Only elements that the plan says no public cache has are pushed
  (`--plan-keys`). The rest comes from Dakota's, GNOME's and freedesktop-sdk's
  caches. With `--graph-keys`, an unplanned element is pushed too when this job
  had to build it, because no remote delivered it (bst-ci#239).
- A registry or auth error is a warning, never a failed build. The element is
  then built or restored another way.
- A bundle that pulls but does not give the element's ref is an error
  annotation and counts as a miss.
- A failed build (`build_success` false in the artifact) is never pushed.

Usage:
    element_cache.py ref <repository> <image_name> <arch_suffix>
    element_cache.py push <cache_dir> <base_ref> --plan-keys FILE
                          [--own-keys FILE] [--own-names NAMES] [--state FILE]
                          [--graph-keys FILE] [--dry-run]
    element_cache.py watch <cache_dir> <base_ref> --plan-keys FILE
                           [--own-keys FILE] [--own-names NAMES] --state FILE
                           --stop-file FILE
                           [--interval SECONDS]
    element_cache.py pull <cache_dir> <base_ref> --plan-keys FILE
                          [--missing FILE] [--parallel N]
    element_cache.py keys <name=key ...>      (writes keys, one per line)
    element_cache.py public-objects <cache_dir> <public_refs_file> <out_list>
    element_cache.py public-refs <cache_dir> <show_file> <out_refs>
    element_cache.py outputs <plan_keys_file> <final_keys_file>

`outputs` prints the workflow outputs `element_keys` and `final_element_keys`.
A list too long for one environment variable is not printed: see key_outputs.

`public-refs` turns `<state> <element> <key>` lines (scripts/public_list.sh
joins them from `bst artifact show` and `bst show`) into the refs file
`public-objects` reads: every local ref whose key a remote has (state
`available`).

`public-objects` writes the CAS objects that only publicly cached artifacts
need, in the `cas_transport.py archive --base-list` format, so the archive
leaves them out (runbooks/prune-public-cached.md). `public_refs_file` lists
artifact ref paths (relative to `cache_dir`), one per line.

`--plan-keys` holds `name=key` or `key` lines: the elements the plan builds.
`push` sends a planned element when this job built it (BuildStream wrote a
build log for its key) or when its key is in `--own-keys` (the job's own
targets, which a restored stage archive may already hold); `--own-names`
gives those targets as element names, looked up in `--plan-keys`. `watch` runs
`push` every `--interval` seconds until `--stop-file` exists, then once more.

`--graph-keys` (graph-keys.txt of the plan-report artifact) names every element
of the target's graph, planned or not. `push` and `watch` then also send an
unplanned element that this job built. `pull` also gets the unplanned elements
that an earlier run saved; one that nobody saved is not a miss.

When the `--plan-keys` file does not exist, `pull` cannot tell what is missing.
It warns and writes one key that no cache has to `--missing`, so that the
caller restores the stage archives. An empty file is a plan with no elements.

Exit codes: 0 on success, also when a push was skipped with a warning. `pull`
exits 0 and writes the keys it could not get to `--missing`.
"""

import argparse
import concurrent.futures
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cas_transport  # noqa: E402

BUNDLE_MEDIA_TYPE = "application/vnd.buildstream.artifact.tar.zst"
KEY = re.compile(r"[0-9a-f]{64}")
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
# Linux refuses a single `NAME=value` string of 128 KiB or more; the rest is
# for the variable's name.
MAX_OUTPUT_BYTES = 127 * 1024
# In no cache, so a pull of it is always a miss: stands for an unknown plan.
NO_SUCH_KEY = "0" * 64
PULL_PARALLEL = 8

# Artifact proto fields (buildstream/v2/artifact.proto, BuildStream 2.7).
ARTIFACT_BUILD_SUCCESS = 2
ARTIFACT_FILES = 8
ARTIFACT_PUBLIC_DATA = 10
ARTIFACT_LOGS = 11
ARTIFACT_LOW_META = 14
ARTIFACT_HIGH_META = 15
# REAPI Directory: files (FileNode), directories (DirectoryNode); the digest
# of both nodes is field 2.
DIRECTORY_FILES = 1
DIRECTORY_DIRECTORIES = 2
NODE_DIGEST = 2


def warn(message):
    print(f"::warning::{message}", flush=True)


def ref(repository, image_name, arch_suffix):
    """Base reference (no tag) of an image's per-element cache."""
    return f"ghcr.io/{repository.lower()}/bst-cache-{image_name}{arch_suffix}"


# ── Protocol buffers: only the wire format, so no protobuf module is needed ──


def _varint(buf, pos):
    result = shift = 0
    while True:
        if pos >= len(buf):
            raise ValueError("truncated varint")
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7


def fields(buf):
    """Yield (field number, value) for each field of a serialized message.

    A varint field gives an int and a length-delimited field gives bytes.
    Fixed-size fields are skipped; none of the messages read here has one
    that matters.
    """
    if not isinstance(buf, (bytes, bytearray)):
        raise ValueError("message must be bytes")
    pos = 0
    while pos < len(buf):
        tag, pos = _varint(buf, pos)
        number, wire = tag >> 3, tag & 7
        if wire == 0:
            value, pos = _varint(buf, pos)
            yield number, value
        elif wire == 2:
            length, pos = _varint(buf, pos)
            if pos + length > len(buf):
                raise ValueError("truncated field")
            yield number, buf[pos : pos + length]
            pos += length
        elif wire == 1:
            if pos + 8 > len(buf):
                raise ValueError("truncated field")
            pos += 8
        elif wire == 5:
            if pos + 4 > len(buf):
                raise ValueError("truncated field")
            pos += 4
        else:
            raise ValueError(f"unsupported wire type {wire}")


def digest(buf):
    """(hash, size) of a serialized Digest; hash is '' for an empty message."""
    hash_ = ""
    size = 0
    for number, value in fields(buf):
        if number == 1:
            hash_ = value.decode()
        elif number == 2:
            size = value
    return hash_, size


def object_path(hash_):
    return f"cas/objects/{hash_[:2]}/{hash_[2:]}"


class Incomplete(Exception):
    """A CAS object that the artifact needs is not in the local cache."""


class FailedBuild(ValueError):
    """The artifact records a failed build."""


def artifact_objects(cache_dir, artifact, missing=None):
    """Relative paths of the CAS objects that make `artifact` (bytes) cached.

    Raises Incomplete when one is missing, and ValueError when the artifact
    records a failed build. With a list as `missing`, a missing object's hash
    goes there instead, and what a missing directory holds is left out.
    """
    needed = []
    trees = []
    success = False
    for number, value in fields(artifact):
        if number == ARTIFACT_BUILD_SUCCESS:
            success = bool(value)
        elif number == ARTIFACT_FILES:
            trees.append(digest(value))
        elif number in (ARTIFACT_PUBLIC_DATA, ARTIFACT_LOW_META, ARTIFACT_HIGH_META):
            needed.append(digest(value))
        elif number == ARTIFACT_LOGS:
            for sub, log_value in fields(value):
                if sub == NODE_DIGEST:
                    needed.append(digest(log_value))
    if not success:
        raise FailedBuild("the artifact records a failed build")
    found = []
    seen = set()

    def add(hash_, size):
        if not hash_ or hash_ in seen:
            return None
        seen.add(hash_)
        path = object_path(hash_)
        if os.path.isfile(os.path.join(cache_dir, path)):
            found.append(path)
            return path
        # buildbox-casd does not store the empty blob as a file.
        if size == 0 or hash_ == EMPTY_SHA256:
            return None
        if missing is None:
            raise Incomplete(hash_)
        missing.append(hash_)
        return None

    for hash_, size in needed:
        add(hash_, size)
    while trees:
        hash_, size = trees.pop()
        path = add(hash_, size)
        if path is None:
            continue
        directory = Path(cache_dir, path).read_bytes()
        for number, node in fields(directory):
            if number not in (DIRECTORY_FILES, DIRECTORY_DIRECTORIES):
                continue
            for sub, value in fields(node):
                if sub != NODE_DIGEST:
                    continue
                if number == DIRECTORY_FILES:
                    add(*digest(value))
                else:
                    trees.append(digest(value))
    return found


# ── Local cache ──


def local_refs(cache_dir):
    """{key: [relative ref paths]} of every artifact ref in `cache_dir`."""
    root = Path(cache_dir, "artifacts", "refs")
    refs = {}
    if not root.is_dir():
        return refs
    for path in root.glob("*/*/*"):
        if path.is_file() and KEY.fullmatch(path.name):
            refs.setdefault(path.name, []).append(str(path.relative_to(cache_dir)))
    return refs


def built_here(cache_dir, ref_path):
    """True when this cache has a build log for the artifact at `ref_path`.

    BuildStream writes `logs/<project>/<element>/<key[:8]>-build.<time>.log`
    only for an element it built. An element pulled from a remote has none.
    """
    rel = Path(ref_path).relative_to("artifacts/refs")
    logs = Path(cache_dir, "logs", rel.parent)
    return logs.is_dir() and any(logs.glob(f"{rel.name[:8]}-build.*.log"))


def aliases(cache_dir, ref_path):
    """Ref paths next to `ref_path` with the same content (the weak-key ref)."""
    path = Path(cache_dir, ref_path)
    content = path.read_bytes()
    found = []
    for other in path.parent.iterdir():
        if other.name != path.name and KEY.fullmatch(other.name) and other.is_file():
            try:
                if other.read_bytes() == content:
                    found.append(str(other.relative_to(cache_dir)))
            except OSError:
                continue
    return found


def bundle(cache_dir, ref_path, out):
    """Write the bundle of the artifact at `ref_path` to the binary file `out`.

    Returns the number of members. Raises Incomplete or ValueError (see
    artifact_objects) before anything is written.
    """
    artifact = Path(cache_dir, ref_path).read_bytes()
    members = [ref_path, *aliases(cache_dir, ref_path), *artifact_objects(cache_dir, artifact)]
    zstd = subprocess.Popen(["zstd", "-q", "-T0", "-c"], stdin=subprocess.PIPE, stdout=out)
    try:
        with tarfile.open(fileobj=zstd.stdin, mode="w|", format=tarfile.PAX_FORMAT) as archive:
            for member in members:
                archive.add(os.path.join(cache_dir, member), arcname="./" + member, recursive=False)
    finally:
        zstd.stdin.close()
        if zstd.wait() != 0:
            raise OSError(f"zstd exited {zstd.returncode}")
    return len(members)


# ── Registry ──


def read_keys(path):
    """Keys from a file of `key` or `name=key` lines (blank lines ignored)."""
    if not path or not os.path.exists(path):
        return set()
    keys = set()
    for line in Path(path).read_text().split():
        key = line.rpartition("=")[2]
        if KEY.fullmatch(key):
            keys.add(key)
    return keys


def own_keys_for(path, names):
    """Keys of the elements in `names` (space-separated) from a `name=key` file."""
    wanted = set(names.split())
    keys = set()
    if not wanted or not path or not os.path.exists(path):
        return keys
    for line in Path(path).read_text().split():
        name, _, key = line.rpartition("=")
        if name in wanted and KEY.fullmatch(key):
            keys.add(key)
    return keys


def key_outputs(plan_keys_file, final_keys_file):
    """GitHub step outputs with the planned keys, for callers that read them.

    Callers put `element_keys` in an environment variable, and a plan of about
    1,100 elements passes what Linux takes for one. Such a caller then gets
    one key that no cache has, so its pull reports a miss and it restores the
    stage archives. A shortened list would look like the whole plan.
    """
    values = []
    for path in (plan_keys_file, final_keys_file):
        text = Path(path).read_text() if os.path.exists(path) else ""
        values.append(" ".join(text.split()))
    element_keys, final_element_keys = values
    if len(element_keys.encode()) > MAX_OUTPUT_BYTES:
        print(
            "::warning title=element_keys is too long::the plan's keys do not fit in an environment"
            " variable; read plan-keys.txt from the artifact that the plan_artifact output names",
            file=sys.stderr,
        )
        element_keys, final_element_keys = f"see-plan_artifact={NO_SUCH_KEY}", ""
    return f"element_keys={element_keys}\nfinal_element_keys={final_element_keys}"


def remote_tags(base_ref, opener=None):
    """Set of tags of `base_ref`; empty when the package does not exist yet.

    One paged tags/list call instead of one manifest request per element.
    Returns None when the registry cannot be asked.
    """
    registry, name, _ = cas_transport.split_ref(base_ref + ":x")
    opener = opener or urllib.request.urlopen
    try:
        token = cas_transport.pull_token(registry, name, cas_transport.stored_auth(registry))
    except (OSError, ValueError, KeyError) as error:
        warn(f"element cache: no pull token for {registry}/{name} ({error})")
        return None
    url = f"{cas_transport.registry_url(registry)}/v2/{name}/tags/list?n=1000"
    tags = set()
    while url:
        request = urllib.request.Request(url)
        request.add_header("Authorization", f"Bearer {token}")
        try:
            with opener(request, timeout=60) as response:
                tags.update(json.load(response).get("tags") or [])
                link = response.headers.get("Link", "")
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return tags
            warn(f"element cache: cannot list {registry}/{name} (HTTP {error.code})")
            return None
        except (OSError, ValueError) as error:
            warn(f"element cache: cannot list {registry}/{name} ({error})")
            return None
        match = re.search(r"<([^>]+)>;\s*rel=\"next\"", link)
        url = (
            None
            if not match
            else (
                match[1] if match[1].startswith("http") else cas_transport.registry_url(registry) + match[1]
            )
        )
    return tags


def oras_flags(reference):
    """`--plain-http` for a loopback registry (the tests), nothing otherwise."""
    registry = reference.partition("/")[0].split(":")[0]
    return ["--plain-http"] if registry in ("127.0.0.1", "localhost") else []


def oras_push(reference, path):
    """Push `path` as the single bundle layer of `reference`; True on success."""
    directory, name = os.path.split(path)
    result = subprocess.run(
        [
            "oras",
            "push",
            *oras_flags(reference),
            "--disable-path-validation",
            reference,
            f"{name}:{BUNDLE_MEDIA_TYPE}",
        ],
        cwd=directory or ".",
        stdout=subprocess.DEVNULL,
        check=False,
    )
    return result.returncode == 0


# ── Commands ──


def load_state(path):
    if not path or not os.path.exists(path):
        return set()
    return set(Path(path).read_text().split())


def save_state(path, done):
    if path:
        Path(path).write_text("".join(f"{k}\n" for k in sorted(done)))


PUSH_PARALLEL = 4


def push(
    cache_dir,
    base_ref,
    plan_keys,
    own_keys=(),
    state=None,
    dry_run=False,
    tags=None,
    pusher=None,
    parallel=PUSH_PARALLEL,
):
    """Push every planned artifact in `cache_dir` that the registry lacks.

    Returns (pushed, skipped) counts. `tags` is the registry's tag set; it is
    fetched when None, and on a failed listing nothing is pushed. Up to
    `parallel` bundles are written and pushed at the same time.
    """
    pusher = pusher or oras_push
    done = load_state(state)
    refs = local_refs(cache_dir)
    candidates = []
    for key, paths in sorted(refs.items()):
        if key not in plan_keys or key in done:
            continue
        ref_path = sorted(paths)[0]
        if key in own_keys or built_here(cache_dir, ref_path):
            candidates.append((key, ref_path))
    if not candidates:
        return 0, 0
    if tags is None:
        tags = remote_tags(base_ref)
        if tags is None:
            return 0, len(candidates)
    for key, _ in candidates:
        if key in tags:
            done.add(key)
    candidates = [c for c in candidates if c[0] not in tags]

    def one(candidate, tmp):
        """'pushed', 'done' (nothing to push) or 'skipped' (retry later)."""
        key, ref_path = candidate
        path = os.path.join(tmp, f"{key}.tar.zst")
        try:
            try:
                with open(path, "wb") as out:
                    members = bundle(cache_dir, ref_path, out)
            except ValueError as error:
                print(f"element cache: {ref_path} not pushed: {error}", flush=True)
                return "done"
            except Incomplete as missing:
                warn(f"element cache: {ref_path} is missing CAS object {missing}; not pushed")
                return "skipped"
            except OSError as error:
                warn(f"element cache: cannot bundle {ref_path} ({error}); not pushed")
                return "skipped"
            size = os.path.getsize(path)
            if dry_run:
                print(f"element cache: would push {ref_path} ({members} files, {size} bytes)", flush=True)
                return "done"
            if pusher(f"{base_ref}:{key}", path):
                print(f"element cache: pushed {ref_path} ({members} files, {size} bytes)", flush=True)
                return "pushed"
            warn(f"element cache: push of {ref_path} failed; a later job builds or restores it")
            return "skipped"
        finally:
            if os.path.exists(path):
                os.unlink(path)

    pushed = skipped = 0
    with (
        tempfile.TemporaryDirectory(prefix="element-cache-") as tmp,
        concurrent.futures.ThreadPoolExecutor(max(1, parallel)) as pool,
    ):
        results = list(pool.map(lambda c: one(c, tmp), candidates))
    for (key, _), result in zip(candidates, results, strict=True):
        if result == "skipped":
            skipped += 1
            continue
        done.add(key)
        if result == "pushed":
            tags.add(key)
            pushed += 1
    save_state(state, done)
    return pushed, skipped


def watch(cache_dir, base_ref, plan_keys, own_keys, state, stop_file, interval=30, sleep=time.sleep):
    """Run push() until `stop_file` exists, then once more. Returns totals."""
    total_pushed = total_skipped = 0
    tags = None
    while True:
        stopping = os.path.exists(stop_file)
        if tags is None:
            tags = remote_tags(base_ref)
        if tags is not None:
            pushed, skipped = push(cache_dir, base_ref, plan_keys, own_keys, state, tags=tags)
            total_pushed += pushed
            # A skip is retried in the next pass; count only the last pass's.
            total_skipped = skipped
        if stopping:
            break
        sleep(interval)
    print(f"element cache: {total_pushed} artifacts pushed, {total_skipped} not pushed", flush=True)
    return total_pushed, total_skipped


def bundle_layer(manifest_json):
    """(digest, size) of the bundle layer of a manifest."""
    for layer in json.loads(manifest_json).get("layers", []):
        if layer.get("mediaType") == BUNDLE_MEDIA_TYPE:
            return layer["digest"], int(layer["size"])
    raise ValueError(f"manifest has no {BUNDLE_MEDIA_TYPE} layer")


def pull_one(cache_dir, base_ref, key, restore_layer=None):
    """Pull one bundle; return None on success or a reason string."""
    restore_layer = restore_layer or cas_transport.restore_layer
    reference = f"{base_ref}:{key}"
    manifest = subprocess.run(
        ["oras", "manifest", "fetch", *oras_flags(reference), reference],
        capture_output=True,
        text=True,
        check=False,
    )
    if manifest.returncode != 0:
        return "no manifest"
    try:
        layer_digest, size = bundle_layer(manifest.stdout)
    except (ValueError, KeyError) as error:
        return str(error)
    error = restore_layer(reference, cache_dir, layer_digest, size)
    if error:
        return error
    if key not in local_refs(cache_dir):
        print(f"::error::element cache: {reference} gave no artifact ref for {key}", flush=True)
        return "empty bundle"
    return None


def pull(
    cache_dir,
    base_ref,
    plan_keys,
    missing_file=None,
    parallel=PULL_PARALLEL,
    tags=None,
    puller=pull_one,
    graph_keys=(),
):
    """Pull the bundle of every planned key that the local cache lacks.

    Returns (hits, misses). The keys that are missing afterwards go to
    `missing_file`, so the caller can restore them another way. A key only in
    `graph_keys` is pulled when the registry has it and is never a miss.
    """
    os.makedirs(cache_dir, exist_ok=True)
    present = set(local_refs(cache_dir))
    wanted = sorted(k for k in plan_keys if k not in present)
    unplanned = sorted(k for k in set(graph_keys) - set(plan_keys) if k not in present)
    if tags is None and (wanted or unplanned):
        tags = remote_tags(base_ref)
    tags = tags or set()
    to_pull = [k for k in wanted + unplanned if k in tags]
    started = time.monotonic()
    hits = 0
    if to_pull:
        with concurrent.futures.ThreadPoolExecutor(max(1, parallel)) as pool:
            for key, reason in zip(
                to_pull, pool.map(lambda k: puller(cache_dir, base_ref, k), to_pull), strict=True
            ):
                if reason:
                    warn(f"element cache: {key} not pulled: {reason}")
                else:
                    hits += 1
    # A bundle also brings its weak-key alias, so count what is still absent.
    present = set(local_refs(cache_dir))
    misses = [k for k in wanted if k not in present]
    print(
        f"element cache: {len(plan_keys) - len(wanted)} already local, {hits} pulled,"
        f" {len(misses)} missing, in {time.monotonic() - started:.0f}s",
        flush=True,
    )
    if missing_file:
        Path(missing_file).write_text("".join(f"{k}\n" for k in sorted(misses)))
    return hits, len(misses)


def _read_artifact(cache_dir, ref_path):
    path = Path(cache_dir, ref_path)
    if not path.is_file():
        raise FileNotFoundError(f"artifact ref not found: {ref_path}")
    return path.read_bytes()


def public_objects(cache_dir, refs_file, out_list):
    """Write the CAS objects only publicly cached artifacts need to `out_list`.

    `refs_file` lists artifact ref paths (relative to `cache_dir`) that a
    public remote already has. An object that any other local artifact also
    needs is left out of the list, so nothing built here is ever pruned.
    An artifact with missing objects counts with the objects that are present:
    a missing one is not in the archive anyway. Prints how many there were.
    Raises FileNotFoundError or ValueError, and then writes no list. Returns
    (objects, bytes).
    """
    listed = {}
    for line in Path(refs_file).read_text().splitlines():
        line = line.strip()
        if line:
            listed[line] = _read_artifact(cache_dir, line)
    public = set()
    # Sets of artifact contents, so a weak-key alias does not count twice.
    incomplete_public = set()
    incomplete_other = set()
    for ref_path, artifact in listed.items():
        missing = []
        try:
            public.update(artifact_objects(cache_dir, artifact, missing))
        except ValueError as error:
            raise type(error)(f"{ref_path}: {error}") from error
        if missing:
            incomplete_public.add(artifact)
    listed_content = set(listed.values())
    root = Path(cache_dir, "artifacts", "refs")
    protected = set()
    if root.is_dir():
        for path in sorted(root.glob("*/*/*")):
            if not path.is_file():
                continue
            artifact = path.read_bytes()
            if artifact in listed_content:
                continue
            missing = []
            try:
                protected.update(artifact_objects(cache_dir, artifact, missing))
            except FailedBuild:
                continue  # a failed build is never restored or used
            except ValueError as error:
                raise type(error)(f"{path.relative_to(cache_dir)}: {error}") from error
            if missing:
                incomplete_other.add(artifact)
    keep = sorted(public - protected)
    total = sum(os.path.getsize(os.path.join(cache_dir, name)) for name in keep)
    Path(out_list).write_text("".join(f"{name}\n" for name in keep))
    print(
        f"incomplete artifacts: {len(incomplete_public)} publicly cached, {len(incomplete_other)} other"
    )
    return len(keep), total


def public_refs(cache_dir, show_file, out_refs):
    """Write the local ref paths whose key a remote has; return their count.

    `show_file` holds `<state> <element> <key>` lines. Only state `available`
    (a remote has it, the local cache does not answer) counts. Matching on
    the key alone avoids guessing how BuildStream spells the element in the
    ref path.
    """
    keys = set()
    for line in Path(show_file).read_text().splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[0] == "available" and KEY.fullmatch(parts[-1]):
            keys.add(parts[-1])
    refs = local_refs(cache_dir)
    found = sorted(path for key in keys for path in refs.get(key, []))
    Path(out_refs).write_text("".join(f"{path}\n" for path in found))
    return len(found)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("ref")
    for name in ("repository", "image_name", "arch_suffix"):
        p.add_argument(name)

    for command in ("push", "watch", "pull"):
        p = sub.add_parser(command)
        p.add_argument("cache_dir")
        p.add_argument("base_ref")
        p.add_argument("--plan-keys", required=True)
        p.add_argument("--graph-keys")
        if command != "pull":
            p.add_argument("--own-keys")
            p.add_argument("--own-names", default="")
            p.add_argument("--state", required=command == "watch")
        if command == "push":
            p.add_argument("--dry-run", action="store_true")
            p.add_argument("--parallel", type=int, default=PUSH_PARALLEL)
        if command == "watch":
            p.add_argument("--stop-file", required=True)
            p.add_argument("--interval", type=float, default=30)
        if command == "pull":
            p.add_argument("--missing")
            p.add_argument("--parallel", type=int, default=PULL_PARALLEL)

    p = sub.add_parser("public-objects")
    for name in ("cache_dir", "public_refs_file", "out_list"):
        p.add_argument(name)

    p = sub.add_parser("public-refs")
    for name in ("cache_dir", "show_file", "out_refs"):
        p.add_argument(name)

    p = sub.add_parser("outputs")
    for name in ("plan_keys_file", "final_keys_file"):
        p.add_argument(name)

    p = sub.add_parser("keys")
    p.add_argument("pairs", nargs="*")

    args = parser.parse_args(argv)
    if args.command == "ref":
        print(ref(args.repository, args.image_name, args.arch_suffix))
        return 0
    if args.command == "outputs":
        print(key_outputs(args.plan_keys_file, args.final_keys_file))
        return 0
    if args.command == "keys":
        out = io.StringIO()
        for pair in args.pairs:
            key = pair.rpartition("=")[2]
            if KEY.fullmatch(key):
                out.write(key + "\n")
        sys.stdout.write(out.getvalue())
        return 0
    if args.command == "public-refs":
        try:
            count = public_refs(args.cache_dir, args.show_file, args.out_refs)
        except OSError as error:
            print(f"::error::public-refs: {error}", file=sys.stderr)
            return 1
        print(f"public-refs: {count} local artifacts are cached publicly")
        return 0
    if args.command == "public-objects":
        try:
            count, size = public_objects(args.cache_dir, args.public_refs_file, args.out_list)
        except (OSError, ValueError) as error:
            print(f"::error::public-objects: {error}", file=sys.stderr)
            return 1
        print(
            f"public-objects: {count} CAS objects, {size} bytes "
            f"({size / 1048576:.1f} MiB) in public artifacts"
        )
        return 0
    plan_keys = read_keys(args.plan_keys)
    graph_keys = read_keys(args.graph_keys)
    own = (
        set()
        if args.command == "pull"
        else read_keys(args.own_keys) | own_keys_for(args.plan_keys, args.own_names)
    )
    if args.command == "pull":
        if not os.path.exists(args.plan_keys):
            warn(f"element cache: no plan file {args.plan_keys}; restore the stage archives")
            plan_keys = {NO_SUCH_KEY}
        pull(
            args.cache_dir, args.base_ref, plan_keys, args.missing, args.parallel, graph_keys=graph_keys
        )
    elif args.command == "push":
        pushed, skipped = push(
            args.cache_dir,
            args.base_ref,
            plan_keys | graph_keys,
            own,
            args.state,
            args.dry_run,
            parallel=args.parallel,
        )
        print(f"element cache: {pushed} artifacts pushed, {skipped} not pushed", flush=True)
    else:
        watch(
            args.cache_dir,
            args.base_ref,
            plan_keys | graph_keys,
            own,
            args.state,
            args.stop_file,
            args.interval,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
