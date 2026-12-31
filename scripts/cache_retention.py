#!/usr/bin/env python3
"""Report, and optionally delete, old versions of GHCR cache packages (bst-ci#188).

Every trusted run pushes stage archives (`cache-<image>-core`, `-chunkN`, ...)
and, with element_cache, one artifact per element (`bst-cache-<image>`).
Nothing deletes old versions: a `:latest` push leaves the previous manifest
untagged, and each junction bump adds hundreds of element keys.

This script marks and sweeps one package at a time:

- **Kept:** every version that was updated within `--grace-days` (default 7);
  every version that carries a tag in `--keep-tags` (default `latest`); every
  version with a tag listed in `--keep-file` (for example the current plan's
  element keys); and the `--keep-newest` newest tagged versions (default 3).
- **Deletable:** everything else.

It only reads packages whose last path segment starts with `cache-` or
`bst-cache-`. The published images are never in scope, even when named.

Report-only by default. `--delete` deletes the deletable versions, at most
`--max-delete` per package (default 500).

Usage:
    cache_retention.py <owner> <package> [<package> ...]
        [--grace-days N] [--keep-newest N] [--keep-tags TAG,...]
        [--keep-file FILE] [--delete] [--max-delete N] [--summary FILE]

`<package>` is the package name as GitHub shows it, for example
`brussels/cache-brussels-core`. The token is GH_TOKEN or GITHUB_TOKEN; it
needs `read:packages` (`packages: read` in a workflow), and `delete:packages`
(`packages: write`) for `--delete`.

Exit codes: 0 on success, also when a package does not exist. 2 for a
package name outside the cache scope, or for a `--keep-file` that cannot be read
(nothing is reported or deleted then).
"""

import argparse
import datetime
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://api.github.com"
CACHE_NAME = re.compile(r"(?:^|/)(?:bst-)?cache-[^/]+$")


def in_scope(package):
    """True for a cache package name; False for anything else."""
    return bool(CACHE_NAME.search(package))


class GitHub:
    """The few REST calls this script makes."""

    # pragma: no mutate start
    def __init__(self, token, opener=None):
        self.token = token
        self.opener = opener or urllib.request.urlopen
        self._owner_kind = {}

    def _request(self, method, url):
        request = urllib.request.Request(url, method=method)
        request.add_header("Accept", "application/vnd.github+json")
        request.add_header("X-GitHub-Api-Version", "2022-11-28")
        if self.token:
            request.add_header("Authorization", f"Bearer {self.token}")
        return self.opener(request, timeout=60)

    def owner_path(self, owner):
        """`orgs/<owner>` or `users/<owner>`."""
        if owner not in self._owner_kind:
            try:
                with self._request("GET", f"{API}/orgs/{owner}"):
                    self._owner_kind[owner] = "orgs"
            except urllib.error.HTTPError as error:
                if error.code != 404:
                    raise
                self._owner_kind[owner] = "users"
        return f"{self._owner_kind[owner]}/{owner}"

    def versions(self, owner, package):
        """Every version of a container package; [] when it does not exist."""
        name = urllib.parse.quote(package, safe="")
        url = f"{API}/{self.owner_path(owner)}/packages/container/{name}/versions?per_page=100"
        found = []
        while url:
            try:
                with self._request("GET", url) as response:
                    found.extend(json.load(response))
                    link = response.headers.get("Link", "") or ""
            except urllib.error.HTTPError as error:
                if error.code == 404:
                    return []
                raise
            match = re.search(r'<([^>]+)>;\s*rel="next"', link)
            url = match[1] if match else None
        return found

    # pragma: no mutate end
    def delete(self, owner, package, version_id):
        name = urllib.parse.quote(package, safe="")
        url = f"{API}/{self.owner_path(owner)}/packages/container/{name}/versions/{version_id}"
        with self._request("DELETE", url):
            pass


def tags_of(version):
    return (version.get("metadata", {}).get("container", {}) or {}).get("tags", []) or []


def timestamp(version):
    text = version.get("updated_at") or version.get("created_at")
    return datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))


def plan(versions, now, grace_days=7, keep_newest=3, keep_tags=("latest",), keep_keys=frozenset()):
    """Split versions into (kept, deletable), each a list of (version, reason)."""
    grace = now - datetime.timedelta(days=grace_days)
    tagged = sorted((v for v in versions if tags_of(v)), key=timestamp, reverse=True)
    newest = {v["id"] for v in tagged[:keep_newest]}
    kept, deletable = [], []
    for version in sorted(versions, key=timestamp, reverse=True):
        tags = set(tags_of(version))
        if tags & set(keep_tags):
            kept.append((version, "kept tag"))
        elif tags & keep_keys:
            kept.append((version, "in keep file"))
        elif timestamp(version) >= grace:
            kept.append((version, "within grace"))
        elif version["id"] in newest:
            kept.append((version, "newest tagged"))
        else:
            deletable.append((version, "untagged" if not tags else "old tag"))
    return kept, deletable


# pragma: no mutate start
def report_row(package, versions, kept, deletable):
    untagged = sum(1 for _, reason in deletable if reason == "untagged")
    return f"| `{package}` | {len(versions)} | {len(kept)} | {len(deletable)} | {untagged} |"


# pragma: no mutate end
# pragma: no mutate start
def main(argv=None, github=None, now=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("owner")
    parser.add_argument("packages", nargs="+")
    parser.add_argument("--grace-days", type=float, default=7)
    parser.add_argument("--keep-newest", type=int, default=3)
    parser.add_argument("--keep-tags", default="latest")
    parser.add_argument("--keep-file")
    parser.add_argument("--delete", action="store_true")
    parser.add_argument("--max-delete", type=int, default=500)
    parser.add_argument("--summary")
    args = parser.parse_args(argv)

    packages = [p for chunk in args.packages for p in chunk.split()]
    outside = [p for p in packages if not in_scope(p)]
    if outside:
        print(f"::error::not a cache package, refusing: {' '.join(outside)}", file=sys.stderr)
        return 2
    keep_keys = set()
    if args.keep_file is not None:
        try:
            text = Path(args.keep_file).read_text()
        except (OSError, UnicodeError) as error:
            print(f"::error::cannot read keep file {args.keep_file!r}: {error}", file=sys.stderr)
            return 2
        keep_keys = {line.rpartition("=")[2] for line in text.split()}
    keep_tags = tuple(t for t in args.keep_tags.split(",") if t)
    github = github or GitHub(os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN"))
    now = now or datetime.datetime.now(datetime.UTC)

    mode = "deleting" if args.delete else "report only, nothing deleted"
    lines = [
        f"### Cache retention ({mode})",
        "",
        f"Kept: tags {', '.join(keep_tags) or 'none'}, versions from the last {args.grace_days:g} days,"
        f" the {args.keep_newest} newest tagged versions"
        + (f", {len(keep_keys)} keys from the keep file" if keep_keys else "")
        + ".",
        "",
        "| Package | Versions | Kept | Deletable | of which untagged |",
        "|---|---|---|---|---|",
    ]
    total_deleted = 0
    for package in packages:
        versions = github.versions(args.owner, package)
        kept, deletable = plan(versions, now, args.grace_days, args.keep_newest, keep_tags, keep_keys)
        lines.append(report_row(package, versions, kept, deletable))
        if args.delete:
            for version, _ in deletable[: args.max_delete]:
                try:
                    github.delete(args.owner, package, version["id"])
                    total_deleted += 1
                except urllib.error.HTTPError as error:
                    print(f"::warning::cannot delete {package} version {version['id']}: HTTP {error.code}")
    if args.delete:
        lines += ["", f"Deleted {total_deleted} versions."]
    text = "\n".join(lines) + "\n"
    print(text)
    if args.summary:
        with open(args.summary, "a") as out:
            out.write(text)
    return 0


# pragma: no mutate end
if __name__ == "__main__":
    sys.exit(main())
