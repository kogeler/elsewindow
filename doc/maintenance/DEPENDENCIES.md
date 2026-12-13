# Dependency Contract

One universal [`uv.lock`](../../uv.lock) binds every Python package the
project resolves to exact versions and hashes: the runtime, every maintainer
tool, and the isolated local Xpra additions. One hash-pinned requirement owns
the uv release itself.

| Owner in [`pyproject.toml`](../../pyproject.toml) | Declares | Purpose |
|---|---|---|
| `project.dependencies` | the one exact `ssh-wrapper` pin | published runtime |
| group `quality` | lower bounds | Ruff, mypy, Bandit, audit, licenses |
| group `test` | lower bounds | pytest and coverage |
| group `package` | lower bounds | wheel/sdist construction and dependency download |
| group `standalone` | lower bounds | native PyInstaller build |
| group `docs` | lower bounds | strict MkDocs rendering |
| group `xpra` | the exact, matched PyOpenGL pair | isolated local Xpra additions |
| group `xpra-build` | lower bounds | temporary accelerator source-build tools |

[`tools/uv/requirements.txt`](../../tools/uv/requirements.txt) is the only
owner of the exact uv release every host environment and image uses.

`ssh-wrapper` is the sole runtime dependency and `pyproject.toml`
`project.dependencies` is its only maintained version authority. The
standard-library helper
[`tools/runtime_dependency.py`](../../tools/runtime_dependency.py) reads that
current pin for every Make environment, clean-install and standalone smoke,
and live dependency identity checks. Make verifies it after every
environment sync, so a stale lock cannot produce a successful preparation
with a different runtime version. Tests change a fixture project to prove that
a new pin needs no copied version constants or documentation edits. Every
environment that needs it installs the reviewed PyPI wheel through the lock.
This repository does not vendor it, build it from another checkout, or add an
import path to an uninstalled source tree.

The maintainer groups are never published as extras. `[tool.uv]` selects no
default group, so each Make environment syncs the runtime pin plus exactly one
maintainer group with `uv sync --locked --no-build --no-install-project`: the
lock must be current, third-party packages come only as published wheels, and
the source tree is imported directly instead of being installed. The sync
removes anything the lock does not name.

Make installs the uv pinned in `tools/uv/requirements.txt` into the
machine-scoped `venv-uv` with `pip --require-hashes --only-binary=:all:` and
reuses it only while it reports exactly that release. uv never downloads or
prefers its own interpreters; every environment uses `SYSTEM_PYTHON`. The
disposable images install the same pinned uv from the same file and only
export requirement sets from the lock; reading the lock runs no package code.

The `xpra` and `xpra-build` groups are independent of the Elsewindow runtime
and are never synced into a Make environment. The installed product feeds
them to pip on hosts that have no uv, so `make xpra-requirements` exports them
from the current lock into `elsewindow/requirements-xpra.txt` and
`elsewindow/requirements-xpra-build.txt` on every route that ships or prepares
them: `make package`, `make standalone`, `make reproducibility`,
`make dependency-wheels`, and `make xpra-venv`. These exports are generated,
ignored by Git, and excluded from the maintained tree, so they can never drift
from `uv.lock`, whichever person or tool updated it. The wheel, sdist and
native executables carry them; the client image exports the same groups
itself. The PyOpenGL pair stays exactly pinned on one upstream version.
`make runtime-venv` prepares this separate environment as well;
`--prepare-xpra` provides the installed and standalone setup route. The build
tools supply Cython, NumPy headers, and setuptools during preparation only;
they are removed from the prepared Xpra venv. When an accelerator wheel is
unavailable, notably on Linux arm64, its hash-verified source archive from
the lock is built without unpinned build-isolation downloads. The host must
provide a C compiler and system Python headers for that route.

Run `make lock` only after an intentional dependency change in
`pyproject.toml`, and `make refresh-dependencies` for a reviewed whole-graph
upgrade. Both resolve `uv.lock` with the pinned uv and `--no-build`. Never edit
a lock manually.

`make lock-check` proves that `uv.lock` is current without rewriting it and
belongs to `make check`. `make lock-validate` checks the ownership contract
around it: the exact runtime pin, the lower-bounded maintainer groups, the
exactly pinned and matched PyOpenGL pair with its build tools, only hashed PyPI
artifacts in `uv.lock` including the accelerator source archive, and the
single hash-pinned uv. GitHub reads `uv.lock` natively for its dependency
graph; no custom snapshot is submitted.

Dependabot uses the native `uv` ecosystem for the whole universal graph,
including transitive packages and both Xpra groups, a `pip` ecosystem for
`tools/uv/requirements.txt`, and the GitHub Actions ecosystem. Each opens at
most one version update, rebases it automatically, skips releases younger than
seven days, and groups every security update of its graph into one pull
request. The coordinated `ssh-wrapper` runtime contract stays excluded from
automatic version changes: a person moves it together with the live lifecycle
matrix.

`make audit` exports every `uv.lock` group, including both Xpra groups, and
audits it together with the hash-pinned uv. It accepts only exact findings in
[`dependency-audit-exceptions.json`](../../.github/dependency-audit-exceptions.json);
an unused exception is reported as stale without failing, so an update that
removes a vulnerable package is never blocked by a file only a person can
edit. `make audit AUDIT_BASELINE=DIR` also audits the locks of a base tree and
only reports an advisory that already affects the same package there, even at
another affected version; CI uses it for pull requests, and every other route
stays strict. A fatal pip-audit error reports pip-audit's own diagnostic.
`make licenses` inventories the complete standalone build environment, a
conservative superset of bundled Python packages; `make outdated` lists
direct dependencies with newer releases. Maintainer locks are not a public
installation interface: users install the published distribution normally.
