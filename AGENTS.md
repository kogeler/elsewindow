# Elsewindow Agent Guide

Elsewindow is an independently buildable and releasable Linux Python project.
Every maintained input, test, workflow, and artifact owner lives in this
repository. Resolve every input beneath this root and never import another
application's source tree.

## Project map

- `README.md` is the public overview and documentation index. `mkdocs.yml`,
  `doc/`, `doc/site/`, and `tools/audit_docs_site.py` own the rendered site and
  its offline publication audit. `doc/cli.md` is the complete CLI option
  reference; keep its inventory, defaults, and allowed values aligned with
  the production parser.
- `elsewindow/` is the typed installed package. `live-cli.yml` and
  `profiles.yml` are package data and the sole mirrored Xpra profile authority;
  `session.py` owns explicit project security and GUI defaults and applies the
  reviewed clipboard policy from the mirrored configuration to both peers.
  `session_bus.py` owns the private foreground remote notification bus.
  `quic.py` owns the opt-in QUIC data plane shared by both hosts: listener
  policy, TLS material, the one-time secret and the remote listener checks.
  `container.py` owns local Podman, Docker and LXD containers in the place of an SSH host.
  `container_guard.py` is the process that creates, starts, stops and removes them; it
  imports only the standard library. `container_lifecycle.py` is the session's side of it,
  and `container_options.py` owns the creation command and the refused options.
  `shared_memory.py` owns the shared area of a container's pixels, and with it the one
  device that an LXD container gets for a moment.
  `audio.py` owns the opt-in sound path on both hosts: the relay, the one forwarding
  request, the container's channel, and the remote directory.
  `desktop.py` owns optional desktop prerequisites and foreground portal helpers.
  `provision.py`, `xpra_release.py` and `xpra_host.py` put one release of the
  fork's Xpra on both hosts; `xpra_host.py` runs on either of them, imports only the
  standard library, and owns the APT package lists.
- `bin/elsewindow` is the repository launcher. It starts only the standalone
  executable that `make standalone` built from the current sources and refuses a
  missing or stale one. `python -m elsewindow` and the installed console command
  are the other supported entry routes.
- `tools/build_standalone.py` builds that executable with `scie-jump` and a
  python-build-standalone interpreter, the scheme of the Xpra fork.
  `tools/standalone/inputs.toml` is the only owner of both pinned inputs, and
  `tools/standalone/sitecustomize.py` runs in every process of the bundled
  interpreter. Equal inputs must give equal bytes.
- `tools/machine.py` selects the shared machine/user namespace for all
  Make venvs beneath `.venvs/`. They serve development only. Keep its bootstrap standard-library-only, fail closed on
  invalid OS identity, and never reuse or remove another machine's environments.
- `tools/prepare_xpra_images.py` prepares release-backed client and target
  images by immutable ID.
- `XPRA_TEST_RELEASE` is the single pin of the `kogeler/xpra` standalone release
  used by `make xpra-images`, the live tests, and `make xpra-provision-test`;
  `tools/xpra_test_release.py` reads it, and the daily `make xpra-pin-check` fails
  before the fork's retention deletes it. It never changes the
  newest-release default for users. Move it only by the procedure in
  `doc/development.md#pinned-xpra-test-release`.
- `tools/container_payload.py` owns every project container file transfer.
- `tools/project_tree.py` enumerates maintained current-tree files without Git
  metadata and is the sole container-context inventory authority.
- `containers/` contains only Elsewindow's client, target, governance, and
  bare provisioning-host images.
- `tests/` contains unit, policy, package, provisioning, and the single automatic
  ephemeral-key live topology.
- `.github/workflows/` contains active root-native CI, documentation, PR
  metadata, scheduled audit, and release automation.
- `.github/scripts/` owns standard-library dependency, lock, changelog-to-PR,
  version, and release policy, the GitHub API client, and every workflow
  decision (`github_api.py`, `github_workflows.py`). `make/github.mk` exposes
  those decisions as `make github-*` targets. `doc/maintenance/` owns
  maintainer procedures.
- `pyproject.toml` owns package metadata, the exact runtime pin, the
  lower-bounded maintainer dependency groups, typing, security scanning, and
  coverage policy. Only the version is dynamic metadata.
- `.version` is the only human-maintained version. Dynamic package metadata,
  `elsewindow.__version__`, the changelog section, `vX.Y.Z` tag, release name,
  and notes must resolve from it.
- Ordinary pull requests keep the published `.version` and accumulate
  release-worthy entries under `CHANGELOG.md` `## Unreleased`. Only deliberate
  release preparation advances the version and creates its dated section.
- That section covers every change since the last version published on PyPI and
  GitHub. Merge the section of a prepared but unpublished version into it.
- Never tell the operator that a pull request or a release is ready while anything
  is open: a check still running, a question that affects its content, or a
  changelog, release note, or document that does not match the code. Compare them with
  the last published version first. Until then say "not ready" and name what is missing.
- `uv.lock` is the only universal lock: it binds the runtime pin and the
  `quality`, `test`, `package`, and `docs` groups with hashes. Every Make environment syncs the runtime pin plus one
  maintainer group with `uv sync --locked --no-build --no-install-project`.
  Never hand-edit a lock.
- `tools/uv/requirements.txt` is the only owner of the hash-pinned uv that Make
  and the disposable images install. uv never downloads or prefers its own
  interpreters.
- `pyproject.toml` `project.dependencies` is the only maintained SSH runtime
  version authority: exactly one exact `ssh-wrapper` pin.
  `tools/runtime_dependency.py` reads its current pin for environment and
  artifact/live checks; do not copy that version into code, tests, or documentation.
- `tools/tree_policy.py`, `tools/cli_reference.py`,
  `.github/scripts/workflow_policy.py`, and `.github/scripts/lock_validation.py`
  own the repository-boundary, CLI reference, workflow, and lock rules that
  `make check` enforces on the real tree.

## Operator parameters

Elsewindow is designed without configuration files. Never add or read a
user, system, per-host, or project configuration file or settings directory.
The packaged Xpra YAML (`live-cli.yml`, `profiles.yml`) is immutable reviewed
policy, not operator configuration.

Every parameter of the `elsewindow` command is a command-line flag, and each
flag has exactly one environment-variable alias: `ELSEWINDOW_` followed by the
long flag name in upper case with dashes replaced by underscores
(`--log-level` becomes `ELSEWINDOW_LOG_LEVEL`). Precedence is fixed: an
explicit flag, then its alias, then the built-in default, which is a code
constant documented in `doc/cli.md`. An alias is validated exactly like its
flag and fails closed. A boolean flag has a negative form so the command line
can override its alias, and a repeatable flag documents one list separator
for its alias. Commands (`--help`, `--version`, `--diagnose`)
and the application argv are not parameters and have no
alias. A variable that Elsewindow sets for its own processes never uses an
alias name. One exception keeps two hosts apart: an explicit `--ssh` drops the aliases of
every option that describes the remote host. `--podman`, `--docker` and `--lxc` count as
such a host. A flag never changes the meaning of another one, and behavior that is clear
without a flag gets none.
`elsewindow/cli.py` `parse_arguments` is the only reader of aliases. Add a
flag, its alias, its default, and its `doc/cli.md` entry in one change. The only
other environment inputs are the standard `GITHUB_TOKEN`, which goes to the GitHub API
alone, and `PULSE_SERVER`, which names the local sound server for `--audio`.

## Required runtime contracts

- Perform one deliberate OpenSSH authentication and use only channels backed
  by the owned master. Never reconnect after master loss. The only exception is
  the opt-in `--transport=quic` Xpra data plane: SSH stays the default, its
  trust (a per-listener pinned certificate and a per-attach one-time secret)
  travels only through the owned master, and a QUIC failure is an error, never
  a silent fallback to SSH. Control commands, logs, the heartbeat and
  persistent operations stay on the master in both transports.
- A local container replaces the SSH host only through `ContainerMaster`, one `exec`
  process for each channel. Only `container_guard.py` creates, starts, stops or removes one:
  it stops only what its session started, and removes only what carries its session's mark
  or an abandoned temporary container of the same user. `--image` only creates, an existing
  container is never removed or configured anew, and the operator's creation options never
  replace what Elsewindow decides. Elsewindow itself never
  shares a socket or opens a port. The configuration of a container stays untouched except for the shared memory
  of its pixels: LXD gets one new file, never a directory, as an optional disk device, only
  until a process inside has opened it, and a process that outlives Elsewindow removes it. Podman
  gets an open descriptor and no mount. `shared_memory.py` owns the first release of the fork that may
  share memory; it is a limit of the product and no pin. Docker's own account with the operator's numbers
  creates the memory. Without shared memory, warn and use the pipes. Enter it as
  root only for the wait after a start, the runtime directory, this file, a consented account, consented
  packages and consented linger; the
  application never runs as root. A container without systemd gets ordinary sessions only.
- Forward sound only with `--audio`: one Unix socket through the owned master, never through
  Xpra, TCP or another connection. Only `audio.control_argv` may omit `ClearAllForwardings`,
  and only together with `-F none`, since the operator's configuration can name forwardings of
  its own. In a container, one `exec` channel carries the socket instead, with bounded
  frames. Never trust the status of `ssh -O forward`; never read, copy or log the PulseAudio
  cookie.
- Open no other forwarding and no Xpra TCP listener, and open an Xpra UDP listener only
  with `--transport=quic`. `elsewindow/quic.py` owns that listener's policy:
  its port range, bind plan, TLS material, secret lifetime and Xpra options.
  Disable automatic reconnection and
  every auxiliary Xpra data and device feature except notifications and the
  reviewed clipboard policy. Keep ordinary cursor, wheel, keyboard-state,
  modal-window, DPI and initially unscaled client-scaling behavior enabled.
  Apply `off`, `to-server`, or `both` explicitly to both peers and
  default to `both`.
- Forward application notifications by default using a private foreground
  D-Bus daemon inside each owned remote process group or persistent cgroup.
  Never adopt a desktop/user bus or enable Xpra D-Bus control or bus autolaunch.
  Load the client's tray helper required by the current notification presenter,
  but keep server-side application tray forwarding and Xpra's own tray disabled.
- Run only the reviewed FileChooser and Notification desktop portal interfaces
  on that private bus, with owned foreground helpers and a transient permission
  store. Disable service activation and unrelated portal methods, including
  OpenURI; never adopt a host document portal or mount a document filesystem.
- Missing optional prerequisites produce host-specific package/setup warnings
  and disable only the affected feature for this session. Journald and log observers must not own application lifetime.
  Essential SSH, ownership, interpreter and Xpra compatibility failures remain
  fatal. Missing persistence prerequisites may select ordinary lifetime only
  without recorded persistent state, with an explicit disconnect-cleanup warning.
- Ordinary sessions run the remote server and application in one
  heartbeat-supervised process group. Explicit `--persistent` sessions run in
  an owned transient user systemd service and survive client and SSH loss.
  Check linger on each invocation and offer to enable it only with interactive
  consent. Cleanup targets only recorded owned resources.
- Aggregate explicitly labeled local/remote Elsewindow and Xpra records in
  the local journal and terminal. Forward new remote records through owned
  SSH mux channels; the remote journal contains only remote sources. Apply one
  shared session ID to every message and native record on both hosts. Keep
  ordinary IDs unique and persistent IDs stable across reconnects and scoped
  to the remote machine, account, and application; isolate concurrent observers.
  Apply one `--log-level` to both peers, default to `warning`, with identical terminal
  filtering. Log observers never reconnect or own application lifetime, and
  their queues and frames are bounded. Clipboard debugging uses
  `--log-level=debug-clipboard`. Journald failures must
  not shorten an already running persistent application's lifetime.
- Before changing an Xpra argument, compare `elsewindow/live-cli.yml` and
  `elsewindow/profiles.yml` byte-for-byte with the current canonical files in
  [`kogeler/xpra:develop/fork-maintenance/`](https://github.com/kogeler/xpra/tree/develop/fork-maintenance/).
- Do not duplicate YAML option or numeric values in Python or tests. Route all
  applicable Xpra version, information, and detach commands through the shared
  YAML command assembler.
- Provide Xpra only at the start of a session, through `provision.py`: equal releases
  on both hosts stay untouched without any request; otherwise both get the newest
  release or the one that `--xpra-upgrade` names. Each host downloads and verifies its own
  build, and no file is replaced before both hosts are ready. Launchers never build
  anything, and Elsewindow never updates itself.
- Before the remote Xpra is replaced, stop exactly the account's verified persistent
  services that run from it, and name their applications. Without `--xpra-upgrade` ask
  first; without consent leave the remote Xpra alone, warn, and try to connect with
  different releases.
- Run Xpra only as the fork's standalone executable, `xpra` in `~/.local/bin` or in
  the directory of `--client-xpra-dir` and `--server-xpra-dir`. Never search `PATH`
  for it, fall back to, change or remove a system Xpra, or build a Python environment for
  it. The remote helper resolves the location in its own account. Import nothing from
  the executable's Python. Never pass `PYTHONHOME` or `PYTHONPATH` to an Xpra
  process that Elsewindow starts, or the launcher's own `SCIE`, `SCIE_ARGV0` and
  `SCIE_BOOT` of Elsewindow's executable to any child. OpenSSH keeps the
  operator's environment, which a `ProxyCommand` may need.
- No runtime route uses a venv. The desktop, notification, and supervisor
  helpers alone run on the system Python of their host.
- Import `ssh_wrapper` only from the locked PyPI wheel. Do not vendor it,
  add another import path, or build a replacement wheel here.
- Treat the maintained Xpra fork release and its live matrices as the authority
  for codec, rendering, application, and downstream-patch correctness. This
  project tests public commands, package provenance, profile assembly, and its
  SSH-owned lifecycle without internal Xpra probes or patch identifiers.

## Provisioning and container contracts

- Elsewindow provides Xpra on Debian 13 and Ubuntu 26.04, amd64 and arm64. It refuses
  another system before network access, unless both hosts already have equal builds.
- The release of a file is the build name in the launcher manifest at its end. Equal
  systems must also have equal SHA-256 digests. Anything else in the place of Xpra is
  replaced, never executed.
- The client alone resolves the release; a host gets the exact address, size and digest
  of one file. The staged file lies beside its destination and is renamed over it.
- On a host, APT is the only command that runs as root. It needs an interactive `y` or `yes` from
  the controlling terminal, calls `/usr/bin/sudo`, installs only names of our own list,
  and uses `--no-remove`. Never ask an account that may not use `sudo`: find that out first.
  Without that right, a terminal or consent, missing required packages
  end the session with the complete command. Never use `dpkg -i`, `autoremove`, or an
  added APT source.
- The package lists of `elsewindow/xpra_host.py` hold what the fork's `standalone.md`
  requires for a role, its optional packages for features Elsewindow uses, the user
  manager of persistent sessions, and the desktop helpers' packages. Compare them
  with that document at every pin move.
- amd64 and arm64 are equal targets: build, provisioning acceptance and the live
  matrix run natively on each in CI. The fork's arm64 builds have no hardware
  video, so `HARDWARE_VIDEO_PACKAGES` is empty there and an H.264 request falls
  back to RGB without driver advice. Base images are pinned by the digest of
  their multi-architecture index.
- Every project-owned Podman transfer uses the bounded payload pipe. Do not add
  bind mounts, named data volumes, or `podman cp`.
- Every rootless runtime container that consumes subordinate IDs declares a
  bounded `--userns=auto:size=...` range. Never use unbounded `auto`, `keep-id`,
  `nomap`, or `--userns=host`.
- The disposable Ubuntu SSH target assigns the `sshd` privilege-separation
  account to its dedicated low-ID `_ssh` group so its 2,048-ID namespace is
  sufficient; do not restore the legacy GID 65534 or widen the namespace.
- The live harness has one automatic route using both immutable release-backed
  images, the production profile assembler, and a newly generated Ed25519 key.
  Both products are only standalone executables there: the harness streams the
  built Elsewindow in and runs the driver on its unpacked interpreter.
  Its same systemd-backed target covers ordinary cleanup and persistent
  linger consent, disconnect/resume identity, and application-exit cleanup.
  An operator-shaped persistent case resumes a lightweight probe of Zed's
  agent-notification windows under a real local window manager. Every
  lifecycle case runs over both transports (`CASE@ssh`, `CASE@quic`), and a
  `quic` case covers the listener's refusals and protections.
- Live tests are autonomous Podman runs that work on any host with rootless
  Podman. Never depend on software installed on the operator's machine. To
  cover a third-party application, reproduce its relevant public protocol flow
  as a lightweight probe derived from the pinned upstream source, and name
  that version and those code paths in the probe, instead of shipping the
  application into an image.
- `make container-test` is the one gate whose client is the machine itself, because its
  container system is a part of the tested path, like `make container-lifecycle-test`, which needs no screen. It names missing packages and never
  installs them; `make container-test-host` does, and only on a GitHub runner. Docker and LXD are
  tested only in CI, on both architectures like Podman. Its snap and images follow
  channels: the image server keeps only the latest builds, so a pinned one would soon be gone.
- Provisioning acceptance and image preparation resolve exactly the release
  pinned in `XPRA_TEST_RELEASE` during each run. Never hard-code a release
  elsewhere, and never require any other release as a gate input.
  Provisioning acceptance also installs the newest one, but never judges its
  sessions. Advance the
  pin only after the candidate passes the complete live matrix and provisioning
  acceptance.

## Change and validation workflow

Keep repository-owned text in English and internal documentation links
relative. Never publish operator-specific absolute paths, usernames, home or
runtime directories, or sibling-checkout layouts in repository documentation
or operator-facing reports. Refer to an external source repository by its
canonical HTTPS GitHub URL; a locally available checkout is only an inspection
detail and its host path must not be recorded. Refer to downstream Xpra work
only as part of the maintained fork at
[`kogeler/xpra`](https://github.com/kogeler/xpra/tree/develop); do not revive a
retired standalone repository identity.
Update implementation, focused tests, and the owning user, architecture,
security, development, or maintenance documentation together. Run the smallest
real test immediately after each atomic change, through
`make test-focused TESTS=...` or the narrowest owning Make target.

Run every build, image, container, and test action only through a Make target.
Never run ad-hoc build, Podman, container, or test commands, one-off drivers,
or throwaway derived images, including for diagnosis or reproduction. When a
build or test procedure is needed more than once, or a reproduction needs a new
scenario, first automate it as a Make target or extend an existing one, and
document it with its owning procedure. Reading sources, logs, and
documentation is not a build or test action.

When `make live-test` fails, fix the cause and resume at the failed case with
`make live-test LIVE_FROM=<case>`; repeat for every later failure until the
matrix reaches its end. Then run one complete `make live-test` without
`LIVE_FROM`; only that complete run validates the change. If it fails, apply
the same resume procedure from the failed case and finish with another
complete run.

Never dismiss an intermittent live failure with a rerun. Reproduce it with
`make live-repeat LIVE_CASE=<case> LIVE_COUNT=<n>`, under a CPU limit when it
needs load, and explain it from the evidence it keeps in `.artifacts/live/`. A
defect of the Xpra fork becomes a task for the fork, never a workaround here.

Workflows are triggers: every step is an external action pinned to one full
commit SHA or one `make` target, and every decision is tested,
standard-library-only Python under `.github/scripts/` behind a `make github-*`
target. Never add a script, a multi-line `run` block, `actions/github-script`,
or a copied lock list to a workflow. Only a step that calls the GitHub API
receives the job token, as `GITHUB_TOKEN`, and the scripts refuse every
repository except `kogeler/elsewindow`. Default workflow permission is
read-only; write permission and `id-token: write` belong only to the smallest
trusted job that requires them.

The `main` ruleset requires one status check, the `CI gate` job in `ci.yml`,
which needs every other job and decides through `make github-ci-result`. Add
each new CI job to its `needs`. Never add `paths`, `paths-ignore`, `branches`,
or `branches-ignore` filters to a `pull_request` trigger that can carry a
required check; a filtered required check never reports and blocks the pull
request indefinitely. Keep the gate name stable and update the `main` ruleset
in the same change when renaming it.

The required exact-lock audit rejects on a pull request only findings absent
from its base commit, because an advisory published against `main` would
otherwise block every pull request, including the updates that fix it. `main`
pushes, releases, and the scheduled `dependency-audit.yml` stay strict.

No workflow uses `pull_request_target`, which GitHub blocks in public
repositories. The PR metadata workflow runs on `pull_request` and writes only
for branches of this repository, so its `pull-requests: write` token never
reaches fork code and a fork's body stays unchanged. Through
`make github-pr-body` it renders the exact head's bounded `CHANGELOG.md`,
replaces only the single marker-delimited body section, and refuses to
overwrite a concurrent edit. A populated `## Unreleased`
section must be rendered without requiring a `.version` change. Release
automation must decide from exact external publication state: an existing
complete release for the current version skips reusable release CI and all
publication jobs even as unreleased changes accumulate. Release candidates
are kept for 30 days, the longest time the `pypi` Environment can await
approval.

Agents must never author, edit, or replace a pull-request body in this
repository; the PR metadata workflow generates it from `CHANGELOG.md`
`## Unreleased`. Create a pull request with an explicitly empty body
(`gh pr create --title "..." --body ""`). Never pass body text, `--body-file`,
`--fill`, `--fill-first`, `--fill-verbose`, `--template`, or `--editor`, and never
change the body later through `gh pr edit`, the GitHub API, or the web UI. This
includes summaries, validation notes, attribution lines, and edits to the
marker-delimited section. Describe release-worthy changes only in
`CHANGELOG.md` `## Unreleased`; report other details to the operator in the
conversation.

Every local gate reads the current filesystem bytes, including modified and
untracked maintained files. Never select inputs from the Git index, require a
commit, derive normalization from commit metadata, or persist a successful
gate result as authority for a later run. Dependency environments may cache
installed tools only when their complete current lock is revalidated before
use. Dependabot uses the native `uv` ecosystem for the whole universal graph,
including transitive packages, and a `pip` ecosystem for
the hash-pinned uv, with at most one open version update per ecosystem, a
seven-day cooldown, and one grouped security update. The coordinated
`ssh-wrapper` pin stays manual.
When the operator supplies a local reference checkout, inspect that checkout
directly and do not substitute an internet copy.

```bash
make format
make check
make docs-audit
make package
make standalone
make smoke
make reproducibility-standalone
make live-preflight
make live-test
make container-lifecycle-test
make container-test
```

`make check` includes `make lock-check`, which proves `uv.lock` current
without rewriting it. `make ci` adds the vulnerability audit and CPython 3.13
compatibility from the same lock. Run
`make standalone` before the repository launcher. Run provisioning
acceptance only through `make xpra-provision-test`; it uses disposable
containers and never changes host package inventory.

After changing a dependency in `pyproject.toml`, run `make lock` and review
the `uv.lock` diff. Use `make refresh-dependencies` only for an intentional
whole-graph upgrade.

Tests exercise code: public functions, command lines, and Make targets, with
fixtures. Never write a test that asserts the literal text, values, counts, or
inventory of another maintained file, such as the Makefile, `make/*.mk`, a
workflow, a Containerfile, `dependabot.yml`, `pyproject.toml`, `MANIFEST.in`,
`AGENTS.md`, `CHANGELOG.md`, or documentation. Such a test only mirrors the
file and must be edited with every change to it. Enforce a rule about those
files in the validator that owns it (`tools/tree_policy.py`,
`.github/scripts/workflow_policy.py`, `.github/scripts/lock_validation.py`, or
a new one behind a Make target in `make check`) and test that validator with
fixture files.

Use `apply_patch` for source edits and preserve unrelated work. Never create a
commit unless the user explicitly requests one in the current conversation.
Never push.
