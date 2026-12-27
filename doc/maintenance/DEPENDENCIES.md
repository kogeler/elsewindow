# Dependency Contract

One universal [`uv.lock`](../../uv.lock) binds every Python package the
project resolves to exact versions and hashes: the runtime and every maintainer
tool. One hash-pinned requirement owns
the uv release itself.

| Owner in [`pyproject.toml`](../../pyproject.toml) | Declares | Purpose |
|---|---|---|
| `project.dependencies` | the one exact `ssh-wrapper` pin | published runtime |
| group `quality` | lower bounds | Ruff, mypy, Bandit, audit, licenses |
| group `test` | lower bounds | pytest, coverage, and the live harness |
| group `package` | lower bounds | wheel/sdist construction and dependency download |
| group `docs` | lower bounds | strict MkDocs rendering |

[`tools/uv/requirements.txt`](../../tools/uv/requirements.txt) is the only
owner of the exact uv release every host environment and image uses.
[`tools/standalone/inputs.toml`](../../tools/standalone/inputs.toml) is the only
owner of the interpreter and the launcher inside the standalone executable, each
with its URL, version, and SHA-256. Nothing updates them automatically.
`make standalone-outdated` names an input that is behind the newest release of
its series, and the scheduled dependency audit fails on it. Move the pin by hand,
then run `make smoke-standalone` and the live matrix.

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

Xpra's Python packages are not dependencies of this project. The Xpra fork locks
and builds them into its standalone executable, including PyOpenGL and aioquic.

Run `make lock` only after an intentional dependency change in
`pyproject.toml`, and `make refresh-dependencies` for a reviewed whole-graph
upgrade. Both resolve `uv.lock` with the pinned uv and `--no-build`. Never edit
a lock manually.

`make lock-check` proves that `uv.lock` is current without rewriting it and
belongs to `make check`. `make lock-validate` checks the ownership contract
around it: the exact runtime pin, the lower-bounded maintainer groups, only
hashed PyPI artifacts in `uv.lock`, and the single hash-pinned uv. GitHub reads `uv.lock` natively for its dependency
graph; no custom snapshot is submitted.

Dependabot uses the native `uv` ecosystem for the whole universal graph,
including transitive packages, a `pip` ecosystem for
`tools/uv/requirements.txt`, and the GitHub Actions ecosystem. Each opens at
most one version update, rebases it automatically, skips releases younger than
seven days, and groups every security update of its graph into one pull
request. The coordinated `ssh-wrapper` runtime contract stays excluded from
automatic version changes: a person moves it together with the live lifecycle
matrix.

`make audit` exports every `uv.lock` group and audits it together with the hash-pinned uv. It accepts only exact findings in
[`dependency-audit-exceptions.json`](../../.github/dependency-audit-exceptions.json);
an unused exception is reported as stale without failing, so an update that
removes a vulnerable package is never blocked by a file only a person can
edit. `make audit AUDIT_BASELINE=DIR` also audits the locks of a base tree and
only reports an advisory that already affects the same package there, even at
another affected version; CI uses it for pull requests, and every other route
stays strict. A fatal pip-audit error reports pip-audit's own diagnostic.
`make licenses` inventories the package build environment, a conservative
superset of the Python packages in the standalone executable; `make outdated` lists
direct dependencies with newer releases. Maintainer locks are not a public
installation interface: users install the published distribution normally.
