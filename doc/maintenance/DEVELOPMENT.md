# Development Contract

Use the repository root and run focused tests with each change. The normal
local sequence is:

```bash
make dev-venv
make format
make check
```

`make check` covers formatting, lint, strict package typing, Bandit, coverage,
normalized package build, two-clean-tree wheel/sdist reproducibility, strict
documentation rendering and offline site audit, syntax, ShellCheck,
`uv.lock` currency and lock/version policy, the repository-boundary and
workflow validators, actionlint, network denial, and container confinement.
`make ci` adds the advisory audit and the full Python 3.13 compatibility
container, which installs the same universal lock for the minimum Python.

Parallel coverage data is confined to ignored `.artifacts/` state so xdist
workers cannot race repository-boundary inventory checks. `make clean` removes
that state together with the generated reports.

Repository-boundary tests enumerate the payload directly and do not require a
Git executable or `.git` metadata. This is the same boundary used by the
minimal CPython compatibility container. The bounded container archive uses
that filesystem inventory too, so tracked, modified, and untracked maintained
files are treated identically. Generated and agent-owned roots have an
explicit project-owned exclusion list; Git ignore or index state never
selects gate inputs.

Artifact-specific gates are:

```bash
make package
make standalone
make smoke
make reproducibility
```

`make package` produces and verifies exactly one wheel and one sdist. Wheel
and sdist smoke occurs outside the source tree, installs the reviewed runtime
wheel without an index, exercises module and console routes, verifies bundled
YAML and `py.typed`, and type-checks a consumer against the installed package.

`make standalone` builds only the native host architecture. The verifier
checks its exact name, ELF machine, executable mode, source and `uv.lock` provenance,
and absence of private paths. `make smoke-standalone` exercises help, version,
resources, dependency identity, invalid configuration, missing OpenSSH/
Xpra diagnostics, and a clean child environment from an unrelated directory.
Equal inputs give a byte-identical executable; its non-release provenance JSON
records the exact artifact hash, size, pinned inputs, epoch, source digest, and
lock digest. `bin/elsewindow` uses that source digest to refuse a stale build.
Archive timestamps use the fixed `315532800` normalization epoch. A commit
timestamp, repository ref, or local artifact digest is never a prerequisite
for running or accepting the current working tree.

The release-backed gates remain separate because they use real Podman images:

```bash
make live-preflight
make live-test
make xpra-provision-test
make container-lifecycle-test CONTAINER_RUNTIME=podman
make container-test CONTAINER_RUNTIME=podman
```

The live payload excludes the package source and installs the standalone
executable into the client. The driver runs on the executable's own interpreter
and proves the origin of its modules before the detach and master-loss cases. Internal codec, renderer, application,
and downstream-patch acceptance belongs to the maintained Xpra fork.
