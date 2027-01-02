#!/usr/bin/env python3
"""Make a repo's BuildStream junctions match an upstream project's.

A junction element's cache key covers its source ref, its patch queues, its
options and its overrides. When two projects junction freedesktop-sdk and
gnome-build-meta with the same ref and the same patch files, the elements
from those junctions get the same cache keys in both. Then one project's
artifact cache serves the other. projectbluefin/dakota pushes every green
`testing` build to cache.projectbluefin.io, so a repo that follows Dakota's
junctions pulls about a thousand elements from that cache instead of
building them (tuna-os/bst-ci#142).

This script does the file work and nothing else; the workflow
follow-junctions.yml finds the upstream commit, checks it out and opens the
pull request. Given the upstream checkout and the caller's checkout, it:

- copies the `ref:` and `track:` of the first git source in each named
  junction element from upstream, leaving the caller's options and
  overrides alone, since those are deliberate local choices;
- mirrors each named patch queue directory from upstream: upstream files are
  copied byte for byte, and caller files upstream lacks are removed, except
  those matching a keep pattern (the caller's own patches, numbered 0100 to
  0199 by default, which sort after upstream's).

It reads only regular files of the upstream checkout. A symbolic link there
is an error and nothing is copied from it: the link could name a file of the
runner, not of upstream.

It prints a Markdown summary, for the pull request body, and exits 0 whether
or not anything changed; the workflow decides from `git diff`.
"""

from __future__ import annotations

import argparse
import fnmatch
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_JUNCTIONS = ["elements/freedesktop-sdk.bst", "elements/gnome-build-meta.bst"]
DEFAULT_QUEUES = [
    "patches/freedesktop-sdk",
    "patches/freedesktop-sdk-dakota",
    "patches/gnome-build-meta",
]
DEFAULT_KEEP = ["01[0-9][0-9]-*"]

# The first git source in a junction element: `- kind: git_repo` (or `git`)
# followed by its indented keys, up to the next list item or top-level key.
_GIT_SOURCE = re.compile(
    r"^(?P<indent>[ \t]*)- kind: (?:git_repo|git)[ \t]*\n(?P<body>(?:(?P=indent)[ \t]+.*\n|[ \t]*\n)*)",
    re.M,
)
_PATCH_QUEUE_PATH = re.compile(r"^[ \t]*- kind: patch_queue[ \t]*\n[ \t]+path:[ \t]*(\S+)", re.M)


class FollowError(Exception):
    """The caller's tree cannot be made to follow upstream automatically."""


@dataclass
class Summary:
    refs: list[tuple[str, str, str, str]] = field(default_factory=list)  # file, key, old, new
    added: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.refs or self.added or self.updated or self.removed)


def upstream_path(upstream: Path, rel: str) -> Path:
    """`upstream/rel`; an error when it leaves the tree or has a symbolic link.

    An absolute `rel`, a `..` part or a result outside `upstream` is an error.
    The upstream tree is another project's commit. A link in it can name any
    file on the runner, such as /proc/self/environ, which holds the job's
    token. Path.is_file() and read_bytes() follow links, so the content of
    that file would go into the caller's repository and its pull request.
    """
    parts = Path(rel).parts
    if Path(rel).is_absolute() or ".." in parts:
        raise FollowError(f"{rel}: path is outside the upstream tree")
    path = upstream
    for part in parts:
        path = path / part
        if path.is_symlink():
            raise FollowError(f"{rel}: upstream has a symbolic link at {path.relative_to(upstream)}")
    if not path.resolve().is_relative_to(upstream.resolve()):
        raise FollowError(f"{rel}: path is outside the upstream tree")
    return path


def source_fields(text: str, path: str) -> tuple[re.Match[str], dict[str, str]]:
    match = _GIT_SOURCE.search(text)
    if not match:
        raise FollowError(f"{path}: no git source found")
    fields = {}
    for line in match.group("body").splitlines():
        key, sep, value = line.strip().partition(":")
        if sep and key in ("ref", "track", "url"):
            fields[key] = value.strip()
    if "ref" not in fields:
        raise FollowError(f"{path}: git source has no ref")
    return match, fields


def read_junction(path: Path, label: str) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise FollowError(f"{label}: not valid UTF-8 ({exc.reason} at byte {exc.start})") from exc


def follow_junction(upstream: Path, caller: Path, rel: str, summary: Summary) -> None:
    up_path, our_path = upstream_path(upstream, rel), caller / rel
    if not up_path.is_file():
        raise FollowError(f"{rel}: missing upstream")
    if not our_path.is_file():
        raise FollowError(f"{rel}: missing in this repo")
    up_text = read_junction(up_path, f"upstream {rel}")
    our_text = read_junction(our_path, rel)
    _, up_fields = source_fields(up_text, f"upstream {rel}")
    match, our_fields = source_fields(our_text, rel)

    if up_fields.get("url") != our_fields.get("url"):
        summary.warnings.append(
            f"`{rel}`: source URL differs from upstream "
            f"({our_fields.get('url')} vs {up_fields.get('url')}); ref copied anyway"
        )

    body = match.group("body")
    new_body = body
    for key in ("ref", "track"):
        new, old = up_fields.get(key), our_fields.get(key)
        if new is None or new == old:
            continue
        if old is None:
            summary.warnings.append(f"`{rel}`: no `{key}:` here to update (upstream has `{new}`)")
            continue
        new_body, n = re.subn(
            rf"^([ \t]+){key}:[ \t]*{re.escape(old)}[ \t]*$",
            lambda m, new=new, key=key: f"{m.group(1)}{key}: {new}",
            new_body,
            count=1,
            flags=re.M,
        )
        if n != 1:
            raise FollowError(f"{rel}: could not rewrite {key}")
        summary.refs.append((rel, key, old, new))
    if new_body != body:
        our_path.write_text(
            our_text[: match.start("body")] + new_body + our_text[match.end("body") :], encoding="utf-8"
        )

    up_queues = _PATCH_QUEUE_PATH.findall(up_text)
    our_queues = _PATCH_QUEUE_PATH.findall(our_text)
    missing = [q for q in up_queues if q not in our_queues]
    if missing:
        summary.warnings.append(
            f"`{rel}`: upstream applies patch queue(s) {', '.join(f'`{q}`' for q in missing)} "
            "that this junction does not; its elements will not match upstream's cache"
        )


def follow_queue(upstream: Path, caller: Path, rel: str, keep: list[str], summary: Summary) -> None:
    up_dir, our_dir = upstream_path(upstream, rel), caller / rel
    up_files = {}
    for p in sorted(up_dir.iterdir()) if up_dir.is_dir() else []:
        if p.is_symlink():
            raise FollowError(f"{rel}: upstream has a symbolic link at {rel}/{p.name}")
        if p.is_file():
            up_files[p.name] = p
    our_files = {p.name: p for p in our_dir.iterdir() if p.is_file()} if our_dir.is_dir() else {}
    if not up_files and not up_dir.is_dir():
        summary.warnings.append(f"`{rel}`: not present upstream; left as is")
        return

    for name in sorted(our_files):
        if name in up_files:
            continue
        if any(fnmatch.fnmatch(name, pat) for pat in keep):
            summary.kept.append(f"{rel}/{name}")
            continue
        our_files[name].unlink()
        summary.removed.append(f"{rel}/{name}")

    our_dir.mkdir(parents=True, exist_ok=True)
    for name in sorted(up_files):
        data = up_files[name].read_bytes()
        target = our_dir / name
        if name in our_files:
            if our_files[name].read_bytes() == data:
                continue
            summary.updated.append(f"{rel}/{name}")
        else:
            summary.added.append(f"{rel}/{name}")
        target.write_bytes(data)


def follow_file(upstream: Path, caller: Path, rel: str, summary: Summary) -> None:
    src, dst = upstream_path(upstream, rel), caller / rel
    if not src.is_file():
        summary.warnings.append(f"`{rel}`: not present upstream; left as is")
        return
    data = src.read_bytes()
    if dst.is_file():
        if dst.read_bytes() == data:
            return
        summary.updated.append(rel)
    else:
        summary.added.append(rel)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(data)


def follow(
    upstream: Path,
    caller: Path,
    junctions: list[str],
    queues: list[str],
    keep: list[str],
    files: list[str] | None = None,
) -> Summary:
    summary = Summary()
    for rel in junctions:
        follow_junction(upstream, caller, rel, summary)
    for rel in queues:
        follow_queue(upstream, caller, rel, keep, summary)
    for rel in files or []:
        follow_file(upstream, caller, rel, summary)
    return summary


def markdown(summary: Summary, upstream_name: str, upstream_sha: str) -> str:
    lines = []
    src = f"`{upstream_name}` at `{upstream_sha[:12]}`" if upstream_sha else f"`{upstream_name}`"
    if not summary.changed:
        lines.append(f"Junctions already match {src}.")
    else:
        lines.append(f"Makes the junctions match {src}, so their elements come from its cache.")
        lines.append("")
        for rel, key, old, new in summary.refs:
            lines.append(f"- `{rel}` `{key}`: `{old}` → `{new}`")
        groups = (("Added", summary.added), ("Updated", summary.updated), ("Removed", summary.removed))
        for label, items in groups:
            for item in items:
                lines.append(f"- {label} `{item}`")
    if summary.kept:
        lines.append("")
        lines.append("Kept this repo's own patches: " + ", ".join(f"`{k}`" for k in summary.kept))
    if summary.warnings:
        lines.append("")
        lines.append("**Warnings**")
        lines.extend(f"- {w}" for w in summary.warnings)
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--upstream-dir", type=Path, required=True)
    parser.add_argument("--repo-dir", type=Path, default=Path("."))
    parser.add_argument("--upstream-name", default="projectbluefin/dakota")
    parser.add_argument("--upstream-sha", default="")
    parser.add_argument("--junction", action="append", dest="junctions")
    parser.add_argument("--queue", action="append", dest="queues")
    parser.add_argument("--keep", action="append")
    parser.add_argument("--copy", action="append", dest="files", help="file to copy verbatim")
    parser.add_argument("--summary", type=Path, help="also write the Markdown summary here")
    args = parser.parse_args(argv)
    try:
        summary = follow(
            args.upstream_dir,
            args.repo_dir,
            args.junctions or DEFAULT_JUNCTIONS,
            args.queues or DEFAULT_QUEUES,
            args.keep or DEFAULT_KEEP,
            args.files or [],
        )
    except FollowError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    text = markdown(summary, args.upstream_name, args.upstream_sha)
    if args.summary:
        args.summary.write_text(text)
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
