# Salted: the bst-ci scripts and workflow are a source too, so a change to the
# pipeline changes every key and the canary builds for real (bst-ci#186).
kind: import
sources:
- kind: local
  path: tests/canary/files/c2
- kind: local
  path: scripts
  directory: salt/scripts
- kind: local
  path: .github/workflows/multirunner-build.yml
  directory: salt/workflow
