# bst-ci ROADMAP

This document tracks strategic goals, pinning contracts, and maintenance schedules for `bst-ci` shared BuildStream CI infrastructure.

## Strategic Overview

`bst-ci` provides reusable BuildStream CI actions and workflows across all Tuna OS desktop image variant repositories.

## Roadmap Milestones

### Q3 2026: Supply-Chain Hardening & Pinning Policies
- [ ] Enforce strict commit SHA / digest pinning for external GitHub actions and containers.
- [ ] Eliminate implicit fallback checkouts of `main` branch across reusable workflows.
- [ ] Add explicit unit and integration test suites for linting and build-matrix helper scripts.

### Q4 2026: Multi-Architecture Build Acceleration & Observability
- [ ] Implement caching and artifact retention policies for BuildStream runners.
- [ ] Expand architecture coverage matrix for ARM64 and RISC-V image builds.
- [ ] Provide standardized telemetry for image build durations and failure modes.

## Ideas (not scheduled)

- **BuildStream JSON output (upstream, held).** Propose `bst show --format json`
  and `bst build --summary FILE` to replace text parsing in
  `scripts/ci-build-matrix.py` and the canary's `*-build.*.log` name matching.
  File upstream only after apache/buildstream#2234 (`bst artifact export` /
  `import`) gets a positive response, and mention that discussion.
- **GHCR-backed cache server (bst-ci experiment).** A local server on each
  runner that speaks Remote Asset + CAS and stores artifacts on GHCR, so
  `element_cache.py` and the stage archives are not needed. It must bundle CAS
  objects per artifact rather than upload one blob per object. Try after #142
  step 5, and compare with `element_cache.py` on Brussels (warm restore: 98
  elements in 108 s, run tuna-os/brussels 49233707786).
