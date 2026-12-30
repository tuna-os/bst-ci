#!/usr/bin/env python3
"""Move BuildStream CAS archives between a runner and GHCR.

The multi-runner workflow keeps the CAS of each stage (core, and every
dependency chunk) as one zstd tarball on GHCR. This script owns that
transport: the reference format, the media type, the archive filter, the
restore stream, the builder shutdown before an archive and the push policy.
The workflow keeps the job topology and the build policy.

Usage:
    cas_transport.py ref <repository> <image_name> <arch_suffix> <stage> <tag>
    cas_transport.py exists <ref>
    cas_transport.py restore <ref> <cache_dir>
    cas_transport.py restore-final <ref> <dest_dir>
    cas_transport.py stop-builders <bst2_image> <workspace>
    cas_transport.py snapshot <cache_dir> <list_file>
    cas_transport.py archive <bst2_image> <cache_dir> <output_dir> <file>
                             [--reserve-bytes N] [--base-list FILE]
                             [--remove-files] [--shards N]
    cas_transport.py archive-final <workspace> <output_dir> <file> <path> [<path> ...]
                                   [--bst2-image IMG] [--reserve-bytes N] [--shards N]
    cas_transport.py push <ref> <file> [<file> ...] [--best-effort]
    cas_transport.py scratch-mount <mount_dir> [--image FILE] [--size SIZE]
                                   [--fstype ext4|xfs]
    cas_transport.py scratch-drop <mount_dir> [--image FILE]

An archive can be split into shards (`archive --shards N`): `<file>` holds
everything outside cas/objects and the objects of shard 0, and
`<file>.part<i>` the objects whose two-hex directory is i modulo N. `push`
sends every file as one layer of the same manifest, and `restore` reads all
the CAS layers of a manifest at the same time, each with its own download,
zstd and cas_untar.py. On a GitHub runner one stream downloads at 58 MB/s
and one writer creates files at 64 MB/s; eight ranges at once reached
220 MB/s (bst-ci#152).

Exit codes: 0 on success. `exists` exits 1 when the reference has no
manifest. `archive --reserve-bytes` exits 1 when it skips or fails the
archive; it prints a workflow warning first and removes the partial file.
Other failures exit non-zero.
"""

import argparse
import concurrent.futures
import contextlib
import fnmatch
import hashlib
import http.client
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

MEDIA_TYPE = "application/vnd.buildstream.cas.tar.zst"

# The archive and the restore use the same filter. Sources are cached
# separately (actions/cache), logs go to artifacts, and staging, tmp and
# sockets are unfinished or live state that must not reach another runner.
EXCLUDES = ("./sources", "./logs", "./cas/staging", "./cas/tmp", "*.sock")

PUSH_ATTEMPTS = 3

# Blob download: block size, and how many connections one blob may use.
BLOCK = 4 * 1024 * 1024
FETCH_ATTEMPTS = 40
# Layers of one sharded archive restored at the same time.
RESTORE_PARALLEL = 8


def ref(repository, image_name, arch_suffix, stage, tag):
    """GHCR reference of one stage's CAS archive."""
    return f"ghcr.io/{repository.lower()}/cache-{image_name}{arch_suffix}-{stage}:{tag}"


def tar_excludes():
    return [f"--exclude={pattern}" for pattern in EXCLUDES]


def excluded(name):
    """True for a path that the archive filter (EXCLUDES) leaves out."""
    for pattern in EXCLUDES:
        if pattern.startswith("./"):
            if name == pattern[2:] or name.startswith(pattern[2:] + "/"):
                return True
        elif fnmatch.fnmatch(os.path.basename(name), pattern):
            return True
    return False


# A CAS object is `cas/objects/<2 hex>/<62 hex>`, named by its SHA-256.
OBJECT_NAME = re.compile(r"cas/objects/([0-9a-f]{2})/([0-9a-f]{62})")
# An OCI layout blob in a final artifact is `<tree>/blobs/sha256/<64 hex>`.
OCI_BLOB_NAME = re.compile(r"(?:[^/]+/)*blobs/sha256/([0-9a-f]{2})[0-9a-f]{62}")
# Read size of the verified extraction (untar).
UNTAR_BLOCK = 1024 * 1024


def warn(message):
    print(f"::warning::{message}", flush=True)


def exists(reference):
    result = subprocess.run(
        ["oras", "manifest", "fetch", reference],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return result.returncode == 0


def cas_layers(manifest_json):
    """[(digest, size)] of every CAS layer in a manifest; error if there is none."""
    layers = [
        (layer["digest"], int(layer["size"]))
        for layer in json.loads(manifest_json).get("layers", [])
        if layer.get("mediaType") == MEDIA_TYPE
    ]
    if not layers:
        raise SystemExit(f"manifest has no {MEDIA_TYPE} layer")
    return layers


def cas_layer(manifest_json):
    """(digest, size) of the CAS layer in a manifest; error if there is none."""
    for layer in json.loads(manifest_json).get("layers", []):
        if layer.get("mediaType") == MEDIA_TYPE:
            return layer["digest"], int(layer["size"])
    raise SystemExit(f"manifest has no {MEDIA_TYPE} layer")


def cas_layer_digest(manifest_json):
    """Digest of the CAS layer in a manifest; error if there is none."""
    return cas_layer(manifest_json)[0]


def split_ref(reference):
    """`ghcr.io/owner/repo/name:tag` -> (registry, `owner/repo/name`, tag)."""
    registry, _, rest = reference.partition("/")
    name, _, tag = rest.rpartition(":")
    return registry, name, tag


def registry_url(registry):
    """Base URL of a registry. A loopback registry (the tests) uses plain HTTP."""
    scheme = "http" if registry.split(":")[0] in ("127.0.0.1", "localhost") else "https"
    return f"{scheme}://{registry}"


def stored_auth(registry, auth_file=None):
    """Basic credential that `oras login` or `podman login` stored, or None."""
    candidates = (
        [auth_file]
        if auth_file
        else [
            os.environ.get("DOCKER_CONFIG") and os.path.join(os.environ["DOCKER_CONFIG"], "config.json"),
            os.path.expanduser("~/.docker/config.json"),
            os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/nonexistent"), "containers/auth.json"),
        ]
    )
    for path in candidates:
        if not path or not os.path.isfile(path):
            continue
        try:
            auths = json.loads(Path(path).read_text()).get("auths", {})
        except (OSError, ValueError):
            continue
        for key in (registry, f"https://{registry}"):
            if auths.get(key, {}).get("auth"):
                return auths[key]["auth"]
    return None


def pull_token(registry, name, basic=None):
    """Registry token limited to `pull` on one repository; anonymous without `basic`."""
    request = urllib.request.Request(
        f"{registry_url(registry)}/token?service={registry}&scope=repository:{name}:pull"
    )
    if basic:
        request.add_header("Authorization", f"Basic {basic}")
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response)["token"]


def stream_blob(reference, digest, size, out, offset=0, token_source=None, opener=None, pause=time.sleep):
    """Write bytes `offset`..`size` of blob `digest` to `out`; return their SHA-256 object.

    GHCR cuts a download of a multi-gigabyte blob after some minutes
    ("stream error: stream ID 1; PROTOCOL_ERROR"), and `oras blob fetch`
    cannot continue it. Each cut here continues with an HTTP Range request
    from the byte it reached, so the consumer of `out` sees one whole stream.
    The caller compares the returned hash with `digest` (when `offset` is 0).
    """
    registry, name, _ = split_ref(reference)
    opener = opener or urllib.request.urlopen
    token_source = token_source or (lambda: pull_token(registry, name, stored_auth(registry)))
    url = f"{registry_url(registry)}/v2/{name}/blobs/{digest}"
    sha = hashlib.sha256()
    token = None
    attempt = 0
    while offset < size:
        attempt += 1
        if attempt > FETCH_ATTEMPTS:
            raise SystemExit(f"blob fetch stopped at byte {offset} of {size} after {FETCH_ATTEMPTS} attempts")
        if token is None:
            # Inside the loop, so a failed token request is retried too.
            try:
                token = token_source()
            except (OSError, http.client.HTTPException) as error:
                print(
                    f"blob fetch: no registry token at byte {offset} (attempt {attempt}): {error}; retrying",
                    file=sys.stderr,
                    flush=True,
                )
                pause(min(30, 2 * attempt))
                continue
        request = urllib.request.Request(url)
        # Not forwarded on the redirect to the signed storage URL.
        request.add_unredirected_header("Authorization", f"Bearer {token}")
        if offset:
            request.add_header("Range", f"bytes={offset}-")
        try:
            with opener(request, timeout=120) as response:
                if offset and response.status != 206:
                    raise SystemExit(f"server ignored Range (HTTP {response.status}); cannot resume")
                while offset < size:
                    block = response.read(min(BLOCK, size - offset))
                    if not block:
                        break
                    out.write(block)
                    sha.update(block)
                    offset += len(block)
        except urllib.error.HTTPError as error:
            if error.code == 404:
                raise SystemExit(f"blob {digest} is not in {registry}/{name} (HTTP 404)") from error
            if error.code == 401:
                token = None
            print(
                f"blob fetch: HTTP {error.code} at byte {offset} (attempt {attempt}); retrying",
                file=sys.stderr,
                flush=True,
            )
            pause(min(30, 2 * attempt))
        except (OSError, http.client.HTTPException) as error:
            if isinstance(error, BrokenPipeError):
                raise SystemExit("blob fetch: the consumer of the stream stopped") from error
            print(
                f"blob fetch: connection cut at byte {offset} (attempt {attempt}): {error}; resuming",
                file=sys.stderr,
                flush=True,
            )
            pause(min(30, 2 * attempt))
    if attempt > 1:
        print(f"blob fetch: complete after {attempt} connections", file=sys.stderr, flush=True)
    return sha


def _make_dirs_nofollow(root, path):
    """Create `path` under `root`, refusing to pass through any symlink."""
    rel = os.path.relpath(path, root)
    if rel == ".":
        return
    current = root
    for part in rel.split(os.sep):
        current = os.path.join(current, part)
        if os.path.islink(current):
            raise SystemExit(f"final archive writes through a symlink: {current!r}")
        try:
            os.mkdir(current)
        except FileExistsError:
            if not os.path.isdir(current):
                raise SystemExit(f"final archive path is not a directory: {current!r}") from None


def _extract_final_tar(stream, staging_dir):
    """Extract a verified final-artifact tar stream into `staging_dir`.

    Creates directories with exist_ok=True so parallel shard extractions never
    race on parent directories, rejects path traversal outside `staging_dir`,
    and preserves regular files, modes, mtimes, symlinks, and hardlinks.
    """
    staging_root = os.path.abspath(staging_dir)
    created_dirs = set()
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        for member in archive:
            archive.members = []
            raw_name = member.name
            if raw_name.startswith("/"):
                raise SystemExit(f"unsafe absolute path in final archive: {raw_name!r}")
            name = os.path.normpath(raw_name)
            if name == ".":
                continue
            if name == ".." or name.startswith("../"):
                raise SystemExit(f"unsafe path traversal in final archive: {raw_name!r}")
            target = os.path.join(staging_root, name)
            if member.isdir():
                _make_dirs_nofollow(staging_root, target)
                created_dirs.add(target)
                continue
            parent = os.path.dirname(target)
            if parent not in created_dirs:
                _make_dirs_nofollow(staging_root, parent)
                created_dirs.add(parent)
            if os.path.lexists(target):
                os.unlink(target)
            if member.issym():
                os.symlink(member.linkname, target)
                created_dirs.clear()
            elif member.islnk():
                link_norm = os.path.normpath(member.linkname)
                if member.linkname.startswith("/") or link_norm == ".." or link_norm.startswith("../"):
                    raise SystemExit(f"unsafe hardlink in final archive: {member.linkname!r}")
                source = os.path.join(staging_root, link_norm)
                _make_dirs_nofollow(staging_root, os.path.dirname(source))
                os.link(source, target, follow_symlinks=False)
            elif member.isfile():
                src = archive.extractfile(member)
                if src is None:
                    raise SystemExit(f"unreadable tar member in final archive: {raw_name!r}")
                with src, open(target, "wb") as out:
                    while block := src.read(1024 * 1024):
                        out.write(block)
                os.chmod(target, stat.S_IMODE(member.mode))
                os.utime(target, (member.mtime, member.mtime))
            else:
                raise SystemExit(f"unsupported tar member type in final archive: {raw_name!r}")
    while stream.read(1024 * 1024):
        pass


def restore_layer(reference, cache_dir, digest, size, pause=time.sleep):
    """Stream one CAS layer into `cache_dir`; return an error message or None."""
    # Not `tar`: cas_untar.py refuses an object whose content is not its name.
    unzstd = subprocess.Popen(["zstd", "-d", "-c", "-T0"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    untar = subprocess.Popen(
        [sys.executable, str(Path(__file__).with_name("cas_untar.py")), str(cache_dir)],
        stdin=unzstd.stdout,
    )
    unzstd.stdout.close()
    found = None
    error = None
    try:
        found = "sha256:" + stream_blob(reference, digest, size, unzstd.stdin, pause=pause).hexdigest()
    except SystemExit as stop:
        error = str(stop)
    with contextlib.suppress(OSError):
        unzstd.stdin.close()
    codes = [untar.wait(), unzstd.wait()]
    if error:
        return error
    if found != digest:
        return f"stream is {found}, the manifest says {digest}"
    if any(codes):
        return f"untar, zstd exit codes: {codes}"
    return None


def restore_final_layer(reference, staging_dir, digest, size, pause=time.sleep):
    """Stream one final-artifact layer into `staging_dir`; return an error or None."""
    unzstd = subprocess.Popen(["zstd", "-d", "-c", "-T0"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    extract_error = [None]

    def _consume():
        try:
            _extract_final_tar(unzstd.stdout, staging_dir)
        except (OSError, tarfile.TarError, SystemExit) as exc:
            extract_error[0] = str(exc)
        finally:
            with contextlib.suppress(OSError):
                unzstd.stdout.close()

    consumer = threading.Thread(target=_consume, daemon=True)
    consumer.start()
    found = None
    error = None
    try:
        found = "sha256:" + stream_blob(reference, digest, size, unzstd.stdin, pause=pause).hexdigest()
    except SystemExit as stop:
        error = str(stop)
    with contextlib.suppress(OSError):
        unzstd.stdin.close()
    zstd_code = unzstd.wait()
    consumer.join()
    if error:
        return error
    if found != digest:
        return f"stream is {found}, the manifest says {digest}"
    if extract_error[0]:
        return extract_error[0]
    if zstd_code:
        return f"zstd exit code: {zstd_code}"
    return None


def _restore_layers(reference, layers, worker, parallel=None):
    workers = max(1, min(parallel or RESTORE_PARALLEL, len(layers)))
    if len(layers) > 1:
        print(f"restore: {len(layers)} layers of {reference}, {workers} at a time", flush=True)
    with concurrent.futures.ThreadPoolExecutor(workers) as pool:
        errors = list(pool.map(worker, layers))
    failed = [f"{digest}: {error}" for (digest, _), error in zip(layers, errors, strict=True) if error]
    if failed:
        raise SystemExit(f"restore of {reference} failed: " + "; ".join(failed))


def restore(reference, cache_dir, pause=time.sleep, parallel=None):
    """Stream the archive at `reference` into `cache_dir`.

    A reference that has no manifest is a cold cache, not an error. Once the
    manifest exists, a failure in the fetch, the decompression or the
    extraction of any layer fails the restore, and so does a stream whose
    SHA-256 is not the layer digest. The layers of a sharded archive hold
    disjoint objects, so they are restored at the same time.
    """
    os.makedirs(cache_dir, exist_ok=True)
    manifest = subprocess.run(
        ["oras", "manifest", "fetch", reference], capture_output=True, text=True, check=False
    )
    if manifest.returncode != 0:
        print(f"No existing cache at {reference}, starting fresh.", flush=True)
        return
    layers = cas_layers(manifest.stdout)
    _restore_layers(
        reference,
        layers,
        lambda layer: restore_layer(reference, cache_dir, layer[0], layer[1], pause),
        parallel=parallel,
    )


def restore_final(reference, dest_dir, pause=time.sleep, parallel=None):
    """Stream a final-artifact archive at `reference` into `dest_dir`.

    Unlike `restore`, a missing manifest fails so the caller falls back to a
    full build. Extraction runs in a private staging directory under
    `dest_dir` and moves entries into place only after every layer matches its
    manifest digest; any failure removes the staging directory cleanly.
    """
    os.makedirs(dest_dir, exist_ok=True)
    manifest = subprocess.run(
        ["oras", "manifest", "fetch", reference], capture_output=True, text=True, check=False
    )
    if manifest.returncode != 0:
        raise SystemExit(f"final archive {reference} is not on GHCR")
    layers = cas_layers(manifest.stdout)
    staging = tempfile.mkdtemp(prefix=".final-restore-", dir=dest_dir)
    try:
        _restore_layers(
            reference,
            layers,
            lambda layer: restore_final_layer(reference, staging, layer[0], layer[1], pause),
            parallel=parallel,
        )
        entries = os.listdir(staging)
        if not entries:
            raise SystemExit(f"final archive {reference} contained no files")
        for name in entries:
            target = os.path.join(dest_dir, name)
            if os.path.isdir(target) and not os.path.islink(target):
                shutil.rmtree(target)
            elif os.path.lexists(target):
                os.unlink(target)
            os.replace(os.path.join(staging, name), target)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def write_object(source, target, member, digest):
    """Write one object; return False when its content is not `digest`."""
    # One name per process: element_cache.py pulls several bundles at once,
    # and two bundles can hold the same object.
    temporary = f"{target}.part.{os.getpid()}"
    sha = hashlib.sha256()
    try:
        with open(temporary, "wb") as out:
            while block := source.read(UNTAR_BLOCK):
                sha.update(block)
                out.write(block)
        if sha.hexdigest() != digest:
            return False
        os.chmod(temporary, member.mode & 0o777)
        # casd expires objects by modification time.
        os.utime(temporary, (member.mtime, member.mtime))
        os.replace(temporary, target)
        return True
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def untar(stream, cache_dir):
    """Extract the CAS tar `stream` into `cache_dir` and refuse damaged objects.

    A CAS object's name is the SHA-256 of its content. buildbox-casd and
    BuildStream trust that name and do not read the content again, so this
    writes an object only after its content matches its name, drops one that
    does not (BuildStream then pulls or builds that artifact again), keeps an
    object already on disk when its size is the same, and writes each file
    under a temporary name first. Both restore paths (`restore` and
    cas_bootstrap.py) extract through here. Returns (objects written, objects
    dropped).
    """
    written = dropped = 0
    directories = set()
    # Streaming mode keeps no list of members: 2.4 million per archive.
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        for member in archive:
            archive.members = []
            name = os.path.normpath(member.name)
            if name == "." or excluded(name):
                continue
            if os.path.isabs(name) or name == ".." or name.startswith("../"):
                raise tarfile.OutsideDestinationError(member, cache_dir)
            target = os.path.join(cache_dir, name)
            match = OBJECT_NAME.fullmatch(name)
            if not match:
                if name.startswith("cas/objects/") and not member.isdir():
                    # A temporary or link name is not an object.
                    continue
                if member.isdir():
                    os.makedirs(target, exist_ok=True)
                    continue
                # Refuses a path outside the cache, before the unlink.
                tarfile.tar_filter(member, cache_dir)
                if os.path.lexists(target):
                    os.unlink(target)
                try:
                    archive.extract(member, cache_dir, filter="tar")
                except ValueError as error:
                    # A hard link needs its target in the member list, which
                    # streaming mode does not keep.
                    raise tarfile.ExtractError(f"cannot extract {member.name!r}") from error
                continue
            if not member.isfile():
                continue
            # An object on disk was verified when it was restored.
            if os.path.exists(target) and os.path.getsize(target) == member.size:
                continue
            parent = os.path.dirname(target)
            if parent not in directories:
                os.makedirs(parent, exist_ok=True)
                directories.add(parent)
            if write_object(archive.extractfile(member), target, member, match[1] + match[2]):
                written += 1
            else:
                dropped += 1
                print(
                    f"::warning::dropped CAS object {match[1]}{match[2]}:"
                    f" its {member.size} bytes do not match its name",
                    flush=True,
                )
    # A tar ends with zero blocks; read them so zstd gets no SIGPIPE.
    while stream.read(UNTAR_BLOCK):
        pass
    return written, dropped


def stop_builders(bst2_image, workspace):
    """Stop the bst2 containers that mount this job's workspace at /src.

    The build client can exit before its container. A container that still
    writes to the CAS during the archive gives a torn archive. Containers of
    other workspaces on a shared runner are left running.
    """
    workspace = os.path.realpath(workspace)
    builders = subprocess.run(
        ["podman", "ps", "--quiet", "--filter", f"ancestor={bst2_image}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    for builder in builders:
        inspect = subprocess.run(
            [
                "podman",
                "inspect",
                "--format",
                '{{range .Mounts}}{{if eq .Destination "/src"}}{{.Source}}{{end}}{{end}}',
                builder,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if inspect.returncode == 0:
            if inspect.stdout.strip() == workspace:
                subprocess.run(["podman", "stop", "--ignore", "--time", "30", builder], check=True)
            continue
        # An auto-removed container has already stopped; other errors fail.
        status = subprocess.run(["podman", "container", "exists", builder], check=False).returncode
        if status != 1:
            raise SystemExit(f"cannot inspect builder {builder} (podman container exists: {status})")


def free_bytes(path):
    return shutil.disk_usage(path).free


def objects(cache_dir):
    """Yield the relative path of every CAS object in `cache_dir`."""
    root = os.path.join(cache_dir, "cas", "objects")
    if not os.path.isdir(root):
        return
    for prefix in os.scandir(root):
        if not prefix.is_dir(follow_symlinks=False):
            continue
        for entry in os.scandir(prefix.path):
            name = f"cas/objects/{prefix.name}/{entry.name}"
            if entry.is_file(follow_symlinks=False) and OBJECT_NAME.fullmatch(name):
                yield name


def snapshot(cache_dir, list_file):
    """Write the CAS objects of `cache_dir` to `list_file`, one per line.

    Taken right after the core CAS is restored, it is the base that
    `archive --base-list` leaves out: a chunk archive then holds only what
    the chunk added, not a second copy of core.
    """
    count = 0
    with open(list_file, "w") as out:
        for name in objects(cache_dir):
            out.write(name + "\n")
            count += 1
    print(f"snapshot: {count} CAS objects in {cache_dir}", flush=True)
    return count


def delta_members(cache_dir, base):
    """Yield archive member names for `cache_dir` minus the objects in `base`.

    Everything outside cas/objects (artifact refs, casd state, directories)
    is always kept; it is small, and a ref must travel with the chunk that
    built it. Only CAS objects that are already in `base` are left out.
    """

    def fail(error):
        raise error

    # os.walk skips an unreadable directory silently; that would drop refs.
    for top, dirs, files in os.walk(cache_dir, onerror=fail):
        rel_top = os.path.relpath(top, cache_dir)
        rel_top = "" if rel_top == "." else rel_top
        kept = []
        for name in sorted(dirs):
            rel = os.path.join(rel_top, name)
            if excluded(rel):
                continue
            if os.path.islink(os.path.join(top, name)):
                yield "./" + rel
                continue
            kept.append(name)
            yield "./" + rel
        dirs[:] = kept
        for name in sorted(files):
            rel = os.path.join(rel_top, name)
            if excluded(rel) or rel in base:
                continue
            yield "./" + rel


def shard_of(name, shards):
    """Shard of an archive member: CAS objects and OCI blobs by hash prefix, the rest in 0."""
    if name.startswith("./"):
        name = name[2:]
    if shards > 1:
        if OBJECT_NAME.fullmatch(name):
            return int(name[len("cas/objects/") : len("cas/objects/") + 2], 16) % shards
        match = OCI_BLOB_NAME.fullmatch(name)
        if match:
            return int(match.group(1), 16) % shards
    return 0


def shard_files(filename, shards):
    """File names of an archive's shards: `filename`, then `filename.part1` and on."""
    return [filename] + [f"{filename}.part{i}" for i in range(1, shards)]


def _run_sharded_archive(
    source_dir,
    output_dir,
    filename,
    files,
    tar_args,
    member_files,
    bst2_image=None,
    reserve_bytes=None,
    remove_files=False,
    sources=None,
    label="CAS",
):
    """Run parallel sharded `tar ... | zstd -T0` pipelines and handle errors."""
    shards = len(files)
    in_dir = "/input" if bst2_image else shlex.quote(str(source_dir))
    out_dir = "/output" if bst2_image else shlex.quote(str(output_dir))
    limit = ""
    if reserve_bytes is not None:
        avail = free_bytes(output_dir)
        print(f"disk free before {label} archive: {avail // 1048576} MiB", flush=True)
        if avail <= reserve_bytes:
            for m in member_files:
                m.unlink(missing_ok=True)
            warn(
                f"only {avail // 1048576} MiB free; skipping the {label} archive and cache push"
                " — the next run rebuilds this stage"
            )
            return False
        # head -c stops the archive before it eats the reserve; zstd then gets
        # SIGPIPE and the pipeline fails into the warning below. Shards split
        # the room evenly: objects are spread over them by their hash.
        limit = f" | head -c {(avail - reserve_bytes) // shards}"
    remove = ""
    errors = None
    if remove_files:
        errors = Path(output_dir, f".{filename}.tar-errors")
        remove = f" --remove-files 2>>{out_dir}/{errors.name}"
    target_args = " ".join(shlex.quote(s) for s in sources) if sources else "."
    pipelines = [
        f"tar -cf - -C {in_dir} {tar_args[i]} {target_args}{remove}"
        f" | zstd -T0{limit} > {out_dir}/{shlex.quote(f)}"
        for i, f in enumerate(files)
    ]
    if len(pipelines) == 1:
        command = pipelines[0]
    else:
        # Each shard in the background; the script fails if any shard does.
        command = " ".join(f"( {p} ) & pids+=($!);" for p in pipelines)
        waits = 'rc=0; for pid in "${pids[@]}"; do wait "$pid" || rc=$?; done; exit $rc'
        command = f"pids=(); {command} {waits}"
    if bst2_image:
        cmd = [
            "podman",
            "run",
            "--rm",
            "-v",
            f"{source_dir}:/input:{'rw' if remove_files else 'ro'}",
            "-v",
            f"{output_dir}:/output:rw",
            bst2_image,
            "bash",
            "-o",
            "pipefail",
            "-c",
            command,
        ]
    else:
        cmd = ["bash", "-o", "pipefail", "-c", command]
    result = subprocess.run(cmd, check=False)
    for m in member_files:
        m.unlink(missing_ok=True)
    returncode = result.returncode
    if errors is not None:
        lines = errors.read_text(errors="replace").splitlines() if errors.exists() else []
        errors.unlink(missing_ok=True)
        for line in lines:
            print(line, file=sys.stderr, flush=True)
        # GNU tar exits 2 when it cannot rmdir a directory that still holds
        # an excluded path. The archive itself is complete.
        harmless = ("Cannot rmdir", "Exiting with failure status due to previous errors")
        if returncode == 2 and lines and all(any(h in line for h in harmless) for line in lines):
            returncode = 0
    if returncode == 0:
        return True
    for f in files:
        Path(output_dir, f).unlink(missing_ok=True)
    if reserve_bytes is None:
        raise SystemExit(f"{label} archive {filename} failed (exit {returncode})")
    warn(f"{label} archive failed; skipping the cache push — the next run rebuilds this stage")
    return False


def archive(
    bst2_image,
    cache_dir,
    output_dir,
    filename,
    reserve_bytes=None,
    base_list=None,
    remove_files=False,
    shards=1,
):
    """Write `cache_dir` as `output_dir/filename` inside the bst2 container.

    The archive runs in the container because the CAS is written by its
    root user. With `reserve_bytes`, the archive keeps that much disk free,
    and a skip or failure is a warning (return False) instead of an error.
    With `base_list` (a `snapshot` file), CAS objects named there are left
    out. The result is still a plain CAS tarball that `restore` reads; it
    only needs the base restored first to be complete.

    With `remove_files`, tar deletes each file from `cache_dir` once it is in
    the archive, so the disk holds the CAS or its archive, not both. Use it
    only when the job does not read the CAS again. tar cannot remove the
    directories that keep excluded paths, and reports that as an error; those
    errors alone do not fail the archive.

    With `shards` above 1 the archive is `shards` files (shard_files), written
    at the same time; see the module docstring.
    """
    shards = max(1, int(shards))
    files = shard_files(filename, shards)
    tar_args = [" ".join(f"--exclude '{pattern}'" for pattern in EXCLUDES)]
    member_files = []
    base = None
    if base_list is not None:
        with open(base_list) as listed:
            base = {line.rstrip("\n") for line in listed if line.strip()}
    if base is not None or shards > 1:
        member_files = [Path(output_dir, f".{f}.members") for f in files]
        counts = [0] * shards
        try:
            with contextlib.ExitStack() as stack:
                outs = [stack.enter_context(open(m, "wb")) for m in member_files]
                for name in delta_members(cache_dir, base or set()):
                    i = shard_of(name, shards)
                    outs[i].write(name.encode() + b"\0")
                    counts[i] += 1
        except OSError as error:
            for m in member_files:
                m.unlink(missing_ok=True)
            member_files = []
            files = [filename]
            shards = 1
            warn(f"cannot list {cache_dir} ({error}); writing a full archive")
        else:
            left_out = f", leaving out up to {len(base)} base CAS objects" if base else ""
            print(f"archive: {sum(counts)} entries in {shards} file(s) {counts}{left_out}", flush=True)
            out_dir = "/output"
            tar_args = [f"--no-recursion --null -T {out_dir}/{shlex.quote(m.name)}" for m in member_files]
    return _run_sharded_archive(
        cache_dir,
        output_dir,
        filename,
        files,
        tar_args,
        member_files,
        bst2_image=bst2_image,
        reserve_bytes=reserve_bytes,
        remove_files=remove_files,
        label="CAS",
    )


def _validate_rel_paths(workspace, paths):
    """Validate that `paths` are non-empty relative paths inside `workspace`."""
    if not paths:
        raise SystemExit("archive-final requires at least one path")
    cleaned = []
    for raw in paths:
        p = Path(raw)
        if p.is_absolute() or ".." in p.parts:
            raise SystemExit(f"path must stay inside workspace: {raw}")
        norm = os.path.normpath(raw)
        if norm in ("", "."):
            raise SystemExit(f"invalid final-artifact path: {raw}")
        full = os.path.join(workspace, norm)
        if not os.path.lexists(full):
            raise SystemExit(f"final-artifact path does not exist: {full}")
        cleaned.append(norm)
    return cleaned


def tree_members(workspace, rel_paths):
    """Yield `(member_name, is_dir)` for every entry under `rel_paths` in `workspace`."""

    def fail(error):
        raise error

    for rel in rel_paths:
        full = os.path.join(workspace, rel)
        if os.path.islink(full) or not os.path.isdir(full):
            yield "./" + rel, False
            continue
        yield "./" + rel, True
        for top, dirs, files in os.walk(full, onerror=fail):
            rel_top = os.path.relpath(top, workspace)
            kept = []
            for name in sorted(dirs):
                member = os.path.join(rel_top, name)
                if os.path.islink(os.path.join(top, name)):
                    yield "./" + member, False
                    continue
                kept.append(name)
                yield "./" + member, True
            dirs[:] = kept
            for name in sorted(files):
                yield "./" + os.path.join(rel_top, name), False


def archive_final(
    workspace,
    output_dir,
    filename,
    paths,
    bst2_image=None,
    reserve_bytes=None,
    shards=1,
):
    """Write checked-out final artifacts (`paths` in `workspace`) as a sharded tar.zst."""
    rel_paths = _validate_rel_paths(workspace, paths)
    shards = max(1, int(shards))
    files = shard_files(filename, shards)
    member_files = []
    sources = rel_paths
    tar_args = [""]
    if shards > 1:
        member_files = [Path(output_dir, f".{f}.members") for f in files]
        counts = [0] * shards
        out_dir = "/output" if bst2_image else shlex.quote(str(output_dir))
        with contextlib.ExitStack() as stack:
            outs = [stack.enter_context(open(m, "wb")) for m in member_files]
            for name, is_dir in tree_members(workspace, rel_paths):
                i = 0 if is_dir else shard_of(name, shards)
                outs[i].write(name.encode() + b"\0")
                counts[i] += 1
        print(f"archive-final: {sum(counts)} entries in {shards} file(s) {counts}", flush=True)
        tar_args = [f"--no-recursion --null -T {out_dir}/{shlex.quote(m.name)}" for m in member_files]
        sources = ["."]
    return _run_sharded_archive(
        workspace,
        output_dir,
        filename,
        files,
        tar_args,
        member_files,
        bst2_image=bst2_image,
        reserve_bytes=reserve_bytes,
        sources=sources,
        label="final",
    )


def push(reference, filename, best_effort=False, retry_delay=10):
    """Push `filename` (a path, or a list of shard files) as the CAS layer(s) of `reference`.

    Without `best_effort`, one attempt and a failure is an error. With it,
    transient registry errors are retried and a final failure is a warning:
    the tag is a cache, so a lost push costs the next run rebuild time only.
    """
    names = [filename] if isinstance(filename, (str, os.PathLike)) else list(filename)
    command = ["oras", "push", reference, *(f"{n}:{MEDIA_TYPE}" for n in names)]
    if not best_effort:
        rc = subprocess.run(command, check=False).returncode
        if rc != 0:
            raise SystemExit(f"push to {reference} failed (exit {rc})")
        return
    for attempt in range(1, PUSH_ATTEMPTS + 1):
        if subprocess.run(command, check=False).returncode == 0:
            return
        if attempt < PUSH_ATTEMPTS:
            print(
                f"cache push attempt {attempt} for {reference} failed; retrying in {attempt * retry_delay}s",
                flush=True,
            )
            time.sleep(attempt * retry_delay)
    warn(
        f"cache push to {reference} failed after {PUSH_ATTEMPTS} attempts"
        " — the next run rebuilds this stage instead of restoring it"
    )


_SIZE_UNITS = {
    "": 1,
    "K": 1024,
    "KB": 1000,
    "KIB": 1024,
    "M": 1024**2,
    "MB": 1000**2,
    "MIB": 1024**2,
    "G": 1024**3,
    "GB": 1000**3,
    "GIB": 1024**3,
    "T": 1024**4,
    "TB": 1000**4,
    "TIB": 1024**4,
}


def parse_size(spec):
    """Parse a byte size like '100G', '512M', or '1048576'."""
    match = re.fullmatch(r"\s*([0-9]+)\s*([A-Za-z]*)\s*", str(spec))
    if not match:
        raise SystemExit(f"invalid size: {spec!r}")
    value = int(match.group(1))
    unit = match.group(2).upper()
    if unit not in _SIZE_UNITS or value <= 0:
        raise SystemExit(f"invalid size: {spec!r}")
    return value * _SIZE_UNITS[unit]


def _sudo_prefix():
    return ["sudo"] if os.geteuid() != 0 else []


def _is_mounted(mount_dir):
    return subprocess.run(["mountpoint", "-q", str(mount_dir)], check=False).returncode == 0


def scratch_mount(mount_dir, image=None, size="100G", fstype="ext4"):
    """Format a sparse image file and mount it at `mount_dir` for the CAS.

    Freeing the CAS afterwards is `scratch-drop` (`umount` plus `rm` of one
    file) instead of walking millions of objects with `rm -rf`. Sets host
    ownership on the mounted root so both the host restore and rootless `bst2`
    containers can write to it.
    """
    if fstype not in ("ext4", "xfs"):
        raise SystemExit(f"unsupported fstype {fstype!r}; use ext4 or xfs")
    size_bytes = parse_size(size)
    mount_path = os.path.abspath(mount_dir)
    image_path = os.path.abspath(image) if image else f"{mount_path}.img"
    os.makedirs(mount_path, exist_ok=True)
    if _is_mounted(mount_path):
        print(f"scratch-mount: {mount_path} is already mounted", flush=True)
        return
    os.makedirs(os.path.dirname(image_path), exist_ok=True)
    try:
        with open(image_path, "wb") as img:
            img.truncate(size_bytes)
        mkfs_bin = shutil.which(f"mkfs.{fstype}") or f"/sbin/mkfs.{fstype}"
        mkfs_cmd = (
            [mkfs_bin, "-F", "-m", "0", "-q", image_path]
            if fstype == "ext4"
            else [mkfs_bin, "-f", "-q", image_path]
        )
        subprocess.run(mkfs_cmd, check=True)
        sudo = _sudo_prefix()
        subprocess.run([*sudo, "mount", "-o", "loop", image_path, mount_path], check=True)
        if sudo:
            subprocess.run([*sudo, "chown", f"{os.getuid()}:{os.getgid()}", mount_path], check=True)
    except (OSError, subprocess.CalledProcessError) as error:
        Path(image_path).unlink(missing_ok=True)
        raise SystemExit(f"scratch-mount failed for {mount_path}: {error}") from error
    print(f"scratch-mount: mounted {image_path} ({size}, {fstype}) at {mount_path}", flush=True)


def scratch_drop(mount_dir, image=None):
    """Unmount `mount_dir` (if mounted) and remove its backing sparse image."""
    mount_path = os.path.abspath(mount_dir)
    image_path = os.path.abspath(image) if image else f"{mount_path}.img"
    if _is_mounted(mount_path):
        subprocess.run([*_sudo_prefix(), "umount", mount_path], check=True)
    Path(image_path).unlink(missing_ok=True)
    print(f"scratch-drop: dropped {mount_path} ({image_path})", flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("ref")
    for name in ("repository", "image_name", "arch_suffix", "stage", "tag"):
        p.add_argument(name)

    p = sub.add_parser("exists")
    p.add_argument("ref")

    p = sub.add_parser("restore")
    p.add_argument("ref")
    p.add_argument("cache_dir")

    p = sub.add_parser("restore-final")
    p.add_argument("ref")
    p.add_argument("dest_dir")

    p = sub.add_parser("stop-builders")
    p.add_argument("bst2_image")
    p.add_argument("workspace")

    p = sub.add_parser("snapshot")
    p.add_argument("cache_dir")
    p.add_argument("list_file")

    p = sub.add_parser("archive")
    p.add_argument("bst2_image")
    p.add_argument("cache_dir")
    p.add_argument("output_dir")
    p.add_argument("file")
    p.add_argument("--reserve-bytes", type=int)
    p.add_argument("--base-list")
    p.add_argument("--remove-files", action="store_true")
    p.add_argument("--shards", type=int, default=1)

    p = sub.add_parser("archive-final")
    p.add_argument("workspace")
    p.add_argument("output_dir")
    p.add_argument("file")
    p.add_argument("path", nargs="+")
    p.add_argument("--bst2-image")
    p.add_argument("--reserve-bytes", type=int)
    p.add_argument("--shards", type=int, default=1)

    p = sub.add_parser("push")
    p.add_argument("ref")
    p.add_argument("file", nargs="+")
    p.add_argument("--best-effort", action="store_true")

    p = sub.add_parser("scratch-mount")
    p.add_argument("mount_dir")
    p.add_argument("--image")
    p.add_argument("--size", default="100G")
    p.add_argument("--fstype", choices=("ext4", "xfs"), default="ext4")

    p = sub.add_parser("scratch-drop")
    p.add_argument("mount_dir")
    p.add_argument("--image")

    args = parser.parse_args(argv)
    delay = os.environ.get("CAS_FETCH_RETRY_DELAY")
    pause = (lambda _s: time.sleep(float(delay))) if delay else time.sleep
    if args.command == "ref":
        print(ref(args.repository, args.image_name, args.arch_suffix, args.stage, args.tag))
    elif args.command == "exists":
        return 0 if exists(args.ref) else 1
    elif args.command == "restore":
        restore(args.ref, args.cache_dir, pause)
    elif args.command == "restore-final":
        restore_final(args.ref, args.dest_dir, pause)
    elif args.command == "snapshot":
        snapshot(args.cache_dir, args.list_file)
    elif args.command == "stop-builders":
        stop_builders(args.bst2_image, args.workspace)
    elif args.command == "archive":
        ok = archive(
            args.bst2_image,
            args.cache_dir,
            args.output_dir,
            args.file,
            args.reserve_bytes,
            args.base_list,
            args.remove_files,
            args.shards,
        )
        return 0 if ok else 1
    elif args.command == "archive-final":
        ok = archive_final(
            args.workspace,
            args.output_dir,
            args.file,
            args.path,
            args.bst2_image,
            args.reserve_bytes,
            args.shards,
        )
        return 0 if ok else 1
    elif args.command == "push":
        push_delay = int(os.environ.get("CAS_PUSH_RETRY_DELAY", "10"))
        push(args.ref, args.file, args.best_effort, push_delay)
    elif args.command == "scratch-mount":
        scratch_mount(args.mount_dir, args.image, args.size, args.fstype)
    elif args.command == "scratch-drop":
        scratch_drop(args.mount_dir, args.image)
    return 0


if __name__ == "__main__":
    sys.exit(main())
