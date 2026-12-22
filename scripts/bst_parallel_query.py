#!/usr/bin/env python3
"""Run `bst`, but ask the artifact remotes about elements in parallel, and
count an artifact as available only when its content can be pulled.

`bst artifact show` checks the remote caches for each element that is not
cached locally, one element at a time (Stream._resolve_cached_remotely in
BuildStream 2). With three remotes that is about a second per element, so
the planning job of a 1,200-element image spends about 17 minutes there.

This wrapper swaps that loop for a thread pool and then runs the usual `bst`
command line. Each element is still checked by BuildStream's own
Element._cached_remotely(): the gRPC channels it uses are thread-safe and
Remote.init() takes a lock, so the loop changes only how many checks are in
flight. Output and exit status are those of `bst`.

BuildStream's check asks only the remote's index. A remote can list an
artifact after its storage evicted the content: `bst artifact show` then says
"available", the pull finds a blob missing, and BuildStream builds the element
in the job that needed it (bst-ci#239). So for a listed artifact this wrapper
also asks the storage remotes for the content that a pull fetches. It downloads
the artifact proto and the directory listings, and asks with FindMissingBlobs
for the rest. An artifact that cannot be pulled is "not cached", with the
reason on stderr.

The public BuildStream caches do not implement FindMissingBlobs (bst-ci#244).
From such a remote the wrapper also downloads the metadata, public data and
build logs of the artifact. If the remote serves all of that, the artifact is
"available", but its file blobs are not checked: one warning per remote on
stderr says so. File contents are never downloaded.

BST_CI_UNDELIVERABLE names a file that gets the name of each element that is
listed but cannot be pulled, one per line. alignment_check.py reads it.

BST_CI_QUERY_JOBS sets the pool size (default 16). 1, or a BuildStream
without the method this replaces, keeps BuildStream's own loop.

Run it inside the bst2 container with the arguments you would give bst:
    python3 bst_parallel_query.py --no-interactive --config ci.conf \
        artifact show --deps all TARGET
"""

import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

DEFAULT_JOBS = 16


def query_jobs(environ=os.environ):
    """Pool size from BST_CI_QUERY_JOBS; anything but a positive whole number
    gives the default."""
    try:
        jobs = int(environ.get("BST_CI_QUERY_JOBS", DEFAULT_JOBS))
    except ValueError:
        return DEFAULT_JOBS
    return jobs if jobs >= 1 else DEFAULT_JOBS


def make_parallel(serial, jobs):
    """Return a Stream._resolve_cached_remotely that checks `jobs` elements at
    a time, or `serial` itself when there is nothing to gain."""

    def resolve_cached_remotely(self, targets):
        if jobs <= 1 or len(targets) < 2:
            return serial(self, targets)
        with self._context.messenger.simple_task(
            "Querying remotes for cached status", silent_nested=True
        ) as task:
            task.set_maximum_progress(len(targets))
            with ThreadPoolExecutor(max_workers=jobs) as pool:
                futures = [pool.submit(element._cached_remotely) for element in targets]
                for future in as_completed(futures):
                    future.result()
                    task.add_current_progress()

    return resolve_cached_remotely


def patch_stream(jobs):
    """Install the parallel check on BuildStream's Stream. Returns whether it
    did: a BuildStream without the method is left alone."""
    from buildstream._stream import Stream

    serial = getattr(Stream, "_resolve_cached_remotely", None)
    if serial is None:
        print(
            "bst_parallel_query: this BuildStream has no Stream._resolve_cached_remotely; "
            "checking remotes one at a time",
            file=sys.stderr,
        )
        return False
    Stream._resolve_cached_remotely = make_parallel(serial, jobs)
    return True


def patch_artifact_cache():
    """Make BuildStream's remote check confirm the content as well. Returns
    whether it did: a BuildStream without the parts it uses is left alone.

    Follows ArtifactCache.pull and _pull_artifact_storage (BuildStream 2.7):
    the first index that lists the artifact names its proto, and one storage
    remote must then have everything."""
    try:
        import grpc
        from buildstream._artifactcache import REMOTE_ASSET_ARTIFACT_URN_TEMPLATE, ArtifactCache
        from buildstream._exceptions import CASError
        from buildstream._protos.build.buildgrid import local_cas_pb2
        from buildstream._protos.buildstream.v2 import artifact_pb2
    except ImportError as error:
        print(
            f"bst_parallel_query: cannot check artifact content ({error}); asking the remotes' index only",
            file=sys.stderr,
        )
        return False

    undeliverable = os.environ.get("BST_CI_UNDELIVERABLE", "")
    if undeliverable:
        # An empty file says that the check ran and found nothing.
        with open(undeliverable, "w", encoding="utf-8"):
            pass
    undeliverable_lock = threading.Lock()
    warned = set()
    warned_lock = threading.Lock()

    def warn_unchecked(remote):
        """Say once per remote that its file blobs are not checked."""
        with warned_lock:
            if str(remote) in warned:
                return
            warned.add(str(remote))
        print(
            f"warning: {remote} does not implement FindMissingBlobs; file blobs were not checked, "
            "so an artifact it lists as available can still fail to pull",
            file=sys.stderr,
        )

    def missing_blobs(cas, remote, proto_digest):
        """Blobs of the artifact that `remote` is known to lack. Raises
        CASError or grpc.RpcError when content that is downloaded (the proto,
        a directory, or the metadata of a remote without FindMissingBlobs)
        cannot be fetched."""
        cas.fetch_blobs(remote, [proto_digest])
        artifact = artifact_pb2.Artifact()
        with cas.open(proto_digest, "rb") as f:
            artifact.ParseFromString(f.read())
        metadata = [artifact.low_diversity_meta, artifact.high_diversity_meta]
        metadata += [log.digest for log in artifact.logs]
        if artifact.HasField("public_data"):
            metadata.append(artifact.public_data)
        needed = list(metadata)
        if artifact.HasField("files"):
            request = local_cas_pb2.FetchTreeRequest()
            request.instance_name = remote.local_cas_instance_name
            request.root_digest.CopyFrom(artifact.files)
            request.fetch_file_blobs = False
            cas._casd.get_local_cas().FetchTree(request)
            needed += cas.required_blobs_for_directory(artifact.files)
        unique = {digest.hash: digest for digest in needed if digest.hash}
        try:
            return list(cas.missing_blobs(unique.values(), remote=remote))
        except grpc.RpcError as error:
            if error.code() != grpc.StatusCode.UNIMPLEMENTED:
                raise
        # The remote cannot answer, which does not say that a blob is gone.
        warn_unchecked(remote)
        cas.fetch_blobs(remote, metadata)
        return []

    def check_remotes_for_element(self, element):
        index_remotes, storage_remotes = self.get_remotes(element._get_project().name, False)
        uri = REMOTE_ASSET_ARTIFACT_URN_TEMPLATE.format(element.get_artifact_name())
        for remote in index_remotes:
            remote.init()
            response = remote.fetch_blob([uri])
            if response:
                break
        else:
            return False
        reasons = []
        for remote in storage_remotes:
            try:
                remote.init()
                missing = missing_blobs(self.cas, remote, response.blob_digest)
            except (CASError, grpc.RpcError) as error:
                reasons.append(f"{remote}: {error}")
                continue
            if not missing:
                return True
            reasons.append(f"{remote}: {len(missing)} blobs missing, first {missing[0].hash}")
        why = "; ".join(reasons) or "no storage remote"
        print(f"{element._get_full_name()} is listed but cannot be pulled: {why}", file=sys.stderr)
        if undeliverable:
            with undeliverable_lock, open(undeliverable, "a", encoding="utf-8") as f:
                f.write(f"{element._get_full_name()}\n")
        return False

    ArtifactCache.check_remotes_for_element = check_remotes_for_element
    return True


def main():
    from buildstream._frontend import cli

    patch_artifact_cache()
    patch_stream(query_jobs())
    sys.argv[0] = "bst"
    return cli()


if __name__ == "__main__":
    sys.exit(main())
