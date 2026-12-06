#!/usr/bin/env python3
"""Run `bst`, but ask the artifact remotes about elements in parallel.

`bst artifact show` checks the remote caches for each element that is not
cached locally, one element at a time (Stream._resolve_cached_remotely in
BuildStream 2). With three remotes that is about a second per element, so
the planning job of a 1,200-element image spends about 17 minutes there.

This wrapper swaps that loop for a thread pool and then runs the usual `bst`
command line. Each element is still checked by BuildStream's own
Element._cached_remotely(): the gRPC channels it uses are thread-safe and
Remote.init() takes a lock, so the only change is how many checks are in
flight. Output and exit status are those of `bst`.

BST_CI_QUERY_JOBS sets the pool size (default 16). 1, or a BuildStream
without the method this replaces, keeps BuildStream's own loop.

Run it inside the bst2 container with the arguments you would give bst:
    python3 bst_parallel_query.py --no-interactive --config ci.conf \
        artifact show --deps all TARGET
"""

import os
import sys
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


def main():
    from buildstream._frontend import cli

    patch_stream(query_jobs())
    sys.argv[0] = "bst"
    return cli()


if __name__ == "__main__":
    sys.exit(main())
