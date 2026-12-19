# Canary project

`canary.yml` builds this project with the real `multirunner-build.yml`, three
times in one run ([#186](https://github.com/tuna-os/bst-ci/issues/186)).

| Pass | Target | Must build |
|---|---|---|
| 1 | `all.bst` | No check |
| 2 | `all.bst` | Only `all.bst` |
| 3 | `all-perturbed.bst` | Only `c2.bst` and `all-perturbed.bst` |

`all-perturbed.bst` is `all.bst` with `c2.bst` in place of `c.bst`. The plan
gives `chunk0-b` the same elements and the same key in passes 1 and 3. Thus
`a.bst` and `b.bst` must come from the cache.

Each element imports `scripts/` and `.github/workflows/multirunner-build.yml`
as a second source. A change to the pipeline changes every cache key, and
pass 1 builds all the elements again. If pass 1 built all four elements,
pass 3 must build exactly `c2.bst` and `all-perturbed.bst`.

The final job builds its target in every pass, as the final job of a caller
does: no stage archive holds the target.

The project files are at the root of the repository: `project.conf`,
`buildstream-ci.conf` and `Justfile`. `multirunner-build.yml` builds the root
project of the caller, and here the caller is this repository. The elements
are import and stack elements, so the build needs no base system and takes
seconds.

The caches are packages of this repository: `cache-canary-*` and
`bst-cache-canary`. Runs for pull requests do not push to `bst-cache-canary`.
Thus `element_cache` is tested by the runs on `main` and by manual runs.
