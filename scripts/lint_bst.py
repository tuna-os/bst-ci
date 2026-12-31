#!/usr/bin/env python3
"""Static lint for BuildStream .bst element files.

No BuildStream/network required. Two kinds of checks:

1. Structural: valid YAML, `kind:` present and one of a known set,
   dependency keys hold lists of element names or mappings.

2. Cross-reference: every `depends:`/`build-depends:`/`runtime-depends:`
   entry that names a junction element (contains a `:`, e.g.
   `freedesktop-sdk.bst:components/foo.bst`, or a mapping with `junction:`
   and `filename:` keys) is checked against a corpus
   built from every other .bst file under the given root(s). A junction
   dependency referenced ONLY by files passed via --check-new (nowhere
   else in the corpus) is flagged as unconfirmed — it may not actually
   exist in the junctioned project; this script has no way to check that,
   only whether this codebase has ever successfully referenced it before.

Usage:
    lint_bst.py <elements-root> [<elements-root> ...]
    lint_bst.py <elements-root> --check-new <file.bst> [<file.bst> ...]

Exit status: 0 if no errors (unconfirmed-dependency warnings don't fail by
default; pass --strict to make them fatal).
"""
import argparse
import reprlib
import sys
from pathlib import Path

import yaml

KNOWN_KINDS = {
    "meson", "cmake", "autotools", "manual", "make", "script", "pyproject",
    "cargo", "import", "stack", "compose", "filter", "junction",
    "collect_initial_scripts", "collect_manifest", "pip", "distutils",
    "qmake", "modulebuild", "x86image", "flatpak_image",
}

DEPENDS_KEYS = {"depends", "build-depends", "runtime-depends"}
# BuildStream list composition: `depends: {(>): [...]}` is also a list.
LIST_DIRECTIVES = {"(>)", "(<)", "(=)"}


# Element files are untrusted. A value taken from one is cut before it goes into a
# message: an alias chain (`a: &a [*b, *b]`, ...) parses fast but its repr grows as 2^n.
_short = reprlib.Repr(maxlevel=3, maxlist=4, maxdict=4, maxstring=60, maxother=60).repr


def find_bst_files(root: Path) -> list[Path]:
    return sorted(root.rglob("*.bst"))


def file_key(path: Path) -> Path:
    """One key for each spelling of a path. A symlinked file is not its target."""
    return path.parent.resolve() / path.name


def load_yaml(path: Path):
    try:
        with open(path, encoding="utf-8") as f:
            return yaml.safe_load(f)
    # ValueError: bytes that are not UTF-8, or a scalar such as an impossible date.
    # RecursionError, MemoryError: a file nested too deep, or too large, for the parser.
    except (yaml.YAMLError, ValueError, OSError, RecursionError, MemoryError) as e:
        return e


def dependency_lists(value) -> list:
    """The lists a `depends:` value holds: itself, or each `(>)`/`(<)`/`(=)` value."""
    if isinstance(value, dict) and value and value.keys() <= LIST_DIRECTIVES:
        return list(value.values())
    return [value]


def dependency_names(entry) -> list:
    """The names one dependency entry holds; `filename:` may be a list."""
    if isinstance(entry, dict):
        entry = entry.get("filename")
    return entry if isinstance(entry, list) else [entry]


def extract_junction_deps(doc: dict) -> set[str]:
    deps = set()
    for key in DEPENDS_KEYS:
        for entries in dependency_lists(doc.get(key)):
            if not isinstance(entries, list):
                continue
            for entry in entries:
                junction = entry.get("junction") if isinstance(entry, dict) else None
                for name in dependency_names(entry):
                    if not isinstance(name, str):
                        continue
                    # `junction:` plus `filename:` is the long form of `junction:filename`.
                    if isinstance(junction, str):
                        name = f"{junction}:{name}"
                    if ":" in name:
                        deps.add(name)
    return deps


def is_valid_dependency(entry) -> bool:
    if isinstance(entry, dict):
        # BuildStream also accepts a list of names in `filename:`.
        return all(isinstance(n, str) for n in dependency_names(entry))
    return isinstance(entry, str)


def lint_depends(path: Path, key: str, value, errors: list):
    if value is None:
        return
    for entries in dependency_lists(value):
        if not isinstance(entries, list):
            errors.append(f"{path}: `{key}:` is not a list")
            continue
        for entry in entries:
            if not is_valid_dependency(entry):
                errors.append(
                    f"{path}: `{key}:` entry {_short(entry)} is not an element name "
                    "or a mapping with a `filename:`"
                )


def lint_file(path: Path, doc, errors: list, warnings: list):
    if isinstance(doc, Exception):
        errors.append(f"{path}: invalid YAML — {doc}")
        return
    if not isinstance(doc, dict):
        errors.append(f"{path}: top level is not a mapping")
        return

    kind = doc.get("kind")
    if kind is None:
        errors.append(f"{path}: missing `kind:`")
    elif not isinstance(kind, str):
        errors.append(f"{path}: `kind:` is not a string: {_short(kind)}")
    elif kind not in KNOWN_KINDS:
        warnings.append(
            f"{path}: kind {_short(kind)} not in the known-kinds list — "
            "new BuildStream plugin, or a typo?"
        )

    for key in sorted(DEPENDS_KEYS):
        lint_depends(path, key, doc.get(key), errors)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("roots", nargs="+", type=Path)
    ap.add_argument("--check-new", nargs="*", type=Path, default=[],
                     help="Files to report unconfirmed-dependency warnings for")
    ap.add_argument("--strict", action="store_true",
                     help="Treat unconfirmed-dependency warnings as errors")
    args = ap.parse_args()

    all_files: list[Path] = []
    for root in args.roots:
        all_files.extend(find_bst_files(root))

    if not all_files:
        print("No .bst files found under the given root(s)", file=sys.stderr)
        return 1

    docs = {f: load_yaml(f) for f in all_files}

    errors: list[str] = []
    warnings: list[str] = []
    for f, doc in docs.items():
        lint_file(f, doc, errors, warnings)

    # Corpus of junction deps seen anywhere, mapped to the files that use them.
    dep_users: dict[str, set[Path]] = {}
    for f, doc in docs.items():
        if isinstance(doc, dict):
            for dep in extract_junction_deps(doc):
                dep_users.setdefault(dep, set()).add(f)

    # --check-new paths may be spelled differently from the roots.
    scanned: dict[Path, list[Path]] = {}
    for f in docs:
        scanned.setdefault(file_key(f), []).append(f)
    check_new: set[Path] = set()
    for f in args.check_new:
        matches = scanned.get(file_key(f))
        if matches:
            check_new.update(matches)
        else:
            errors.append(f"{f}: --check-new file is not a .bst file under the given root(s)")

    unconfirmed: list[str] = []
    if check_new:
        for f in check_new:
            doc = docs.get(f)
            if not isinstance(doc, dict):
                continue
            for dep in extract_junction_deps(doc):
                users = dep_users.get(dep, set())
                if users <= check_new:
                    unconfirmed.append(
                        f"{f}: {_short(dep)} is not referenced anywhere else in "
                        "this tree — unconfirmed it actually exists upstream"
                    )

    for e in errors:
        print(f"ERROR: {e}")
    for w in warnings:
        print(f"WARNING: {w}")
    for u in unconfirmed:
        print(f"{'ERROR' if args.strict else 'WARNING'}: {u}")

    print(f"\n{len(all_files)} files checked, {len(errors)} errors, "
          f"{len(warnings)} warnings, {len(unconfirmed)} unconfirmed dependencies")

    if errors or (args.strict and unconfirmed):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
