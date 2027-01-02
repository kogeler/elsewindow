<!-- Copyright (c) 2026 kogeler. SPDX-License-Identifier: MIT. -->

# Changelog

All notable changes to Elsewindow are documented here.

## Unreleased

## [0.7.0] - 2027-01-02

### Added

- Add `--docker` for local Docker containers, which work like those of Podman and LXD.
- Start a stopped container that `--podman`, `--docker` or `--lxc` names, and stop it again at the end, also
  after Elsewindow was killed. If other Elsewindow sessions use it, it stops after the last one. A
  container that ran before keeps running.
- Add `--image IMAGE`, which creates a new container and stops it at the end. The name is optional then. With
  `--rm` the container is removed at the end, and so is any new one whose application never started. An existing
  container is never replaced or removed.
- Add `--container-option=OPTION`, which passes an option of `podman create`, `docker create` or `lxc init` to
  a new container, for example `--container-option=--gpus=all`. Options for what Elsewindow decides itself are refused.
- Offer to create the account for the application if the container lacks it.
- Name an application that the container does not have before anything is installed there.
- Pass the pixels of local containers through shared memory, without any encoding.
  The picture is exact, and large windows that change often need much less CPU time. It is on by
  default, and no encoding profile applies then, not even an explicit `h264`.
  `--no-shared-memory` or `ELSEWINDOW_SHARED_MEMORY=no` brings back the encoded way. SSH hosts
  are not affected.
  - Each attached session takes 256 MB of memory.
  - Podman hands the memory over as an open file, without a change of the container.
  - Docker shares memory with an account that has your user and group ID, which a newly created account gets.
    Other accounts use the encoding profile, with a warning.
  - LXD attaches one file, never a directory, as a disk device and detaches it as soon as a process in the
    container has opened it, before a window appears. The device is removed also if Elsewindow is
    killed meanwhile. After a power failure at that moment the next session removes it.
  - If shared memory is not available, the session warns and uses the encoding profile.
  - Both sides need the fork's Xpra `8.0-r44916-8` or newer, which `--xpra-upgrade` brings. With an older one the
    session warns and uses the encoding profile.

### Changed

- **Replace `--ssh-alias`, `--host` and `--user` for SSH by `--ssh [USER@]HOST`.** Use `--ssh NAME` instead of
  `--ssh-alias NAME`, and `--ssh USER@HOST` instead of `--host HOST --user USER`. In the environment
  `ELSEWINDOW_SSH` replaces `ELSEWINDOW_SSH_ALIAS` and `ELSEWINDOW_HOST`. `--user` now belongs to containers alone.
- **Remove `--probe-timeout`, `--poll-interval`, `--heartbeat-interval`, `--lease-timeout` and
  `--cleanup-grace`** with their environment variables. Their defaults are fixed now.
- Refuse `--lxc` if the default server of the `lxc` command is not `local`.
- Use the account `app` of a container if neither `--user` nor the container names an ordinary one. Before, that
  was an error with a list of accounts.
- Exit the applications of persistent sessions in containers before this update. Their server has
  a new option, so a session of 0.6.0 keeps running but is refused with
  `persistent_configuration_mismatch`. Persistent sessions of SSH hosts are not affected.

### Fixed

- Wait for the remote Xpra as long as `--ready-timeout` allows. Before, one answer that took more than eight seconds
  ended the start with `xpra_probe_timeout`, for example while `podman commit` of another container held up Podman.
  Commands in local containers have a minute now instead of 15 seconds. So has the first question
  to the remote Xpra with `--transport=quic`, instead of eight seconds.
- Keep the complete help text of Xpra out of the log and the terminal with `--log-level=info` and the debug
  levels. Elsewindow reads it on both hosts at each start to check the options that it needs.
- Let the container test itself end the changes of its 4K window while the client is stopped. Before, a slow
  start of the window could fail the test and with it the release. Elsewindow itself did not change.

## [0.6.0] - 2026-12-30

### Added

- Add `--podman CONTAINER` and `--lxc CONTAINER`, which run an application of a running
  Podman or LXD container on the same machine and show its windows, without SSH. The
  container needs no preparation: no SSH server, port, shared socket, or mount.
  - The container runs Debian 13 or Ubuntu 26.04, on amd64 or arm64, and gets its Xpra like
    any remote host. Missing packages, including `python3`, are installed as the
    container's root after your consent.
  - `--user` selects the account inside; root is refused, because Xpra does not serve
    its applications.
  - `--persistent` works where the container runs a systemd user manager, as LXD
    containers usually do. Elsewhere the session warns and becomes an ordinary one.
  - `--transport=quic` needs an SSH host.
- Add the opt-in `--audio`, which plays the sound of a remote application in the local
  PipeWire or PulseAudio. The samples travel unchanged through the owned SSH master, or from a
  local container through its `exec` channel, without a codec, a port, or another
  authentication. Without the option nothing changes.
  - It gives the remote account the whole local sound server, **including the microphone**.
  - The remote SSH server must allow remote forwarding in both `AllowStreamLocalForwarding`
    and `AllowTcpForwarding`, which is OpenSSH's default.
  - A persistent application keeps its sound across reconnects with `--audio`. Resuming it
    without the option warns that it stays silent; one that was started without it cannot
    gain sound.
  - If only `ELSEWINDOW_AUDIO` asks for it, the session warns that the account can use the
    microphone.
- Explain an application that fails within ten seconds of its start: the remote session has a
  Wayland display and no X11, and many applications need their own option for that.

### Changed

- Exit the applications of persistent sessions before this update. The remote helper changed,
  so a session of 0.5.0 keeps running but is refused with `persistent_configuration_mismatch`.
- `libpulse0` is now an optional package of the remote host. Like the others, it is offered
  together with an installation or update of Xpra, and with `--audio` at any start.
- The default `rgb` profile compresses its pixels with lz4 on both peers. The picture stays
  exact, while large windows need less bandwidth and CPU time.
- The client of the `rgb` profile paints its windows with OpenGL when the local Xpra check finds a
  working GPU, which takes much less CPU time for large windows. Without one it paints as before.

### Fixed

- Offer to install system packages only to an account that may use `sudo`. Before, an
  account without that right got the question too, and the installation failed after your
  consent. Now Elsewindow finds that out first and names the command for the administrator.
- Do not report the portal file dialogs as disabled when a session is just ending.
- Windows of Chromium, Electron, Qt, and other applications that leave their frame to the
  desktop have a title bar and can be closed with it. This needs the fork's Xpra
  `8.0-r44876-7` or newer on the remote host, which `--xpra-upgrade` brings to both hosts.
- Large windows, such as a maximized one on a 4K screen, are drawn faster while their content
  scrolls. This needs the fork's Xpra `8.0-r44916-7` or newer on the remote host. It no longer
  copies large updates again and again in the `rgb` profile, and no longer selects the slowest
  H.264 preset of AMD graphics.
- The client no longer loses its connection when an update of a large window exceeds 16 MB. This
  needs the same release on the local host.

## [0.5.0] - 2026-12-30

Version 0.4.0 was prepared but never published. This section covers everything since
0.3.0.

### Added

- Provide Xpra automatically. At the start of a session Elsewindow makes sure that
  both hosts, Debian 13 or Ubuntu 26.04 on amd64 or arm64, have the same standalone
  release of the maintained fork. Equal releases stay untouched and need no request
  to GitHub; if one host has none or the two differ, both get the newest release.
  Each host downloads and verifies its own build, repeats a download when the network
  or GitHub fails for a moment, and nothing is replaced before both are ready.
- Add `--xpra-upgrade` to put the newest release on both hosts, or a certain one with
  `--xpra-upgrade=VERSION`. Replacing the remote Xpra stops the account's persistent
  sessions that use it, with their applications. Without this option Elsewindow asks
  before it stops them, and otherwise tries to connect with different releases.
  `--xpra-upgrade=off` overrides an exported `ELSEWINDOW_XPRA_UPGRADE`.
- Add `--client-xpra-dir` and `--server-xpra-dir` for another directory than
  `~/.local/bin`.
- Offer to install missing system packages of either host with APT and `sudo`. Without
  `sudo` or consent the session ends with the complete command.
- Support arm64 hosts. The fork's arm64 builds have no hardware video: a requested
  H.264 profile falls back to RGB there, with a warning that names this reason.
- Add the opt-in `--transport=quic`, which carries the Xpra data stream over a
  QUIC listener of the remote server instead of the SSH master. SSH stays the
  default and still authenticates, supervises and controls every session; a
  QUIC failure is an error, never a silent fallback.
  - Each listener takes the first free UDP port of `--quic-ports` (default
    `14600-14615`) and retries the next one only when another socket took its
    port. It listens on every IPv4 and IPv6 address unless `--quic-bind`
    restricts it; addresses the remote host cannot use, or that a wildcard
    already covers, are refused before the server starts.
  - The client connects to `--quic-host`, or to the `HostName` that OpenSSH
    resolves for the SSH target, and refuses targets behind `ProxyJump` or
    `ProxyCommand`.
  - The client trusts only the listener's self-signed certificate, received
    over SSH, and authenticates with a one-time secret per attach that a newer
    attach replaces and only its own attach removes. Xpra's HTTP info scripts
    are disabled.
  - The remote host needs `openssl` 3.4 or newer, one of the system packages that
    Elsewindow offers to install.
  - Persistent sessions keep the transport they were started with; a
    QUIC-started session can also be resumed over SSH, with a warning that its
    listener stays open.
  - Use it with the fork's Xpra `8.0-r44374-7` or newer on both hosts, which
    `--xpra-upgrade` brings. Earlier releases can end a working session 20 seconds
    after it connected, and those before `8.0-r44374-6` also mishandle requests from
    unauthenticated peers.
- Give every `elsewindow` option an `ELSEWINDOW_*` environment alias, named
  after the long option in upper case with dashes as underscores. An explicit
  option wins over its alias, and the alias wins over the built-in default.
  Options and aliases are validated while the command line is parsed, and an
  invalid alias is reported with its name and the reason. `ELSEWINDOW_ENV`
  takes one `--env` entry per line, and `ELSEWINDOW_QUIC_BIND` a comma-separated
  list. Naming the remote host on the command line with `--ssh-alias` or
  `--host` ignores the aliases of every option that describes the remote host.
  `--diagnose` does not read those aliases, `ELSEWINDOW_ENV` or
  `ELSEWINDOW_XPRA_UPGRADE`.
  Elsewindow still reads no configuration file.
- Add `--no-persistent` to override `ELSEWINDOW_PERSISTENT` on the command
  line.

### Changed

- **Breaking:** use the maintained fork's standalone Xpra instead of its DEB
  packages. One file at `~/.local/bin/xpra` on each host holds Python, Xpra, and
  every Python package, including PyOpenGL and aioquic. Elsewindow runs exactly
  that file on both hosts and never searches `PATH` for Xpra. Exit the applications
  of persistent sessions before the update; the next session then installs Xpra on
  both hosts. Xpra unpacks about 270 MB into `~/.cache/xpra/` at its first start.
  The old `~/.local/share/elsewindow/` can be deleted.
- The standalone executables now unpack once into
  `~/.cache/elsewindow/` instead of at every start, and their build is
  reproducible. They are built with `scie-jump` and python-build-standalone instead
  of PyInstaller.
- `bin/elsewindow` in a checkout starts the executable that `make standalone`
  builds, and refuses a stale build.
- `--diagnose` starts the installed Xpra once and reports its version.
- Start the local Xpra client with `--seccomp=default`: it restricts the system calls of
  the threads that parse and decode data from the remote host.
- Persistent services record a QUIC listener in record schema 2; services
  without one keep schema 1.
- Check daily that the fork still keeps the Xpra release pinned for the tests, and
  resolve it with the job token in the live CI job. A deleted release used to
  fail every pull request, including those of Dependabot.

### Removed

- **Breaking:** remove the Xpra installer `tools/install_xpra_release.py`. Elsewindow
  does its work, and neither uses nor removes an Xpra from system packages.
- Remove `--prepare-xpra`, `ELSEWINDOW_XPRA_VENV`, the local Xpra Python
  environment, `make runtime-venv`, `make xpra-venv`, and
  `make xpra-opengl-check`. Run `~/.local/bin/xpra opengl` for the OpenGL check.

### Fixed

- Give a stopping remote Xpra four seconds instead of one to wait for the
  application and its desktop helpers. On a busy host the helpers needed longer,
  and Xpra then left its session directory in the account's runtime directory.
- Do not report the desktop portal as failed, with advice to install packages,
  when its helpers end together with the stopping session.
- Wait up to two seconds for a busy journald instead of a tenth of a second. A
  loaded host lost log records from the journal, and Elsewindow then advised
  installing systemd, which was running.

## [0.3.0] - 2026-12-13

### Added

- Add `make xpra-opengl-check` to show the public OpenGL check's complete result
  from the same isolated environment used by the local client.
- Let the standalone Xpra installer select a specific canonical fork release
  with `--release NAME`, matching the release name or exact tag, for both
  `install` and `resolve`. Without it the newest release is still installed.
  A named release is bound to its exact release tag commit instead of current
  `develop` ancestry, which older releases lose when the fork is rebased.

### Changed

- Replace all eight pip-compile `requirements*.in`/`.txt` pairs with one
  universal `uv.lock`. `pyproject.toml` now holds the one exact `ssh-wrapper`
  pin, lower-bounded `quality`, `test`, `package`, `standalone`, and `docs`
  dependency groups, and the `xpra` and `xpra-build` groups; Make installs a
  hash-pinned uv from `tools/uv/requirements.txt` and syncs every
  machine-scoped environment with `uv sync --locked --no-build`, third-party
  wheels only. The installed product still gives pip a hashed requirement set
  for the local Xpra environment, now exported from `uv.lock` when the wheel,
  sdist, or executable is built, so it can never drift from the lock. Run
  `elsewindow --prepare-xpra` (or `make runtime-venv` in a checkout) once after
  upgrading, because the bundled Xpra lock changed format; the repository
  launcher also checks the recorded `uv.lock` now.
- Update `ssh-wrapper` to 0.2.0. Closing during startup can no longer report a
  ready master or launch a remote supervisor, cancellation always wins over a
  cleanup failure, a child killed by signal N reports status 128 + N, and a
  runtime directory that cannot be removed raises a path-free
  `connection_close_failed` error.
- Refresh every locked dependency, including Ruff 0.17.7, pytest-xdist 3.9.0,
  pip-licenses 6.0.2, pip 26.3.1, filelock 4.5.3, msgpack 1.2.4, uv 0.13.15,
  and the CodeQL action 4.39.6, and set the pytest-asyncio fixture loop scope
  explicitly.
- Make every workflow a trigger: each step is a pinned action or one `make`
  target. Version progression, the `CI gate` decision, release-state
  inspection, GitHub release publication, and the pull-request changelog body
  moved from inline `actions/github-script` and `jq` code into tested,
  standard-library-only Python behind `make github-*` targets, and the pip
  caches keyed on copied lock lists are gone.
- Switch Dependabot to the native `uv` ecosystem with transitive updates,
  including the Xpra groups, plus `pip` updates for the hash-pinned uv. Every
  ecosystem
  opens at most one version update, rebases it automatically, skips releases
  younger than seven days, and groups its security updates, so dependency
  updates no longer conflict with each other.
- Remove the custom dependency-graph snapshot submission: GitHub reads
  `uv.lock` natively.
- Enforce the repository-boundary, workflow, and lock rules in validators that
  `make check` runs (`tools/tree_policy.py`,
  `.github/scripts/workflow_policy.py`, `.github/scripts/lock_validation.py`)
  instead of tests that copied literal text from the Makefile, workflows,
  project metadata, and documentation; the validators are tested with
  fixtures.
- Move the workflow that copies `CHANGELOG.md` into pull-request descriptions
  from `pull_request_target`, which GitHub blocks in public repositories, to
  `pull_request`. It writes only for branches of this repository and renders
  the exact head's changelog; a pull request from a fork keeps its
  description unchanged.
- Audit the hash-pinned uv too, report a stale audit exception as a warning
  instead of failing, and treat an advisory that already affects the same
  package in the pull-request base as inherited even at another affected
  version. Dependency review now starts for every pull request and skips only
  its review step for a fork.
- Require one `CI gate` status check that depends on every other CI job, and
  run the documentation workflow only for deployment because the CI quality job
  already audits documentation on pull requests.
- Fail the required pull-request vulnerability audit only on findings the pull
  request adds. An advisory published against `main` used to block every pull
  request, including the Dependabot updates that fixed it. `main` pushes,
  releases, and a new daily scheduled audit stay strict, and Dependabot groups
  security updates into one pull request.
- Pin the Xpra fork release used by image preparation, the live tests, and
  installer acceptance in the root `XPRA_TEST_RELEASE` file (now
  `8.0-r43272-3`), so a new fork release cannot break the gates before it is
  validated. Users still get the newest release by default.

### Fixed

- Record a failure to remove the SSH master's private runtime directory in the
  session journal and exit with an error. The journal was previously left
  unflushed, and an earlier failure or cancellation still takes precedence.
- The normalized sdist no longer keeps the builder's user and group IDs or
  names when they were stored as PAX records, as happens with large directory
  service IDs or long user names; such builds were not byte-identical across
  builders.
- `make audit` now reports pip-audit's own diagnostic, such as a vulnerability
  service connection error, instead of an unrelated invalid-JSON message.
- Keep the release candidates for 30 days, the longest time the protected
  `pypi` Environment can await approval; a later approval previously failed
  because the one-day artifacts had expired.
- Include the public Xpra OpenGL failure reason in the H.264 fallback warning,
  so an Xpra check regression is visible instead of only package setup advice.
- Update `filelock`, `msgpack`, and `setuptools` in the maintainer locks past
  their published advisories.
- Install Xpra 8.0 and later with the standalone installer. It required the
  GTK CSS assets in `xpra-server`, and stopped before changing the system when
  the release moved them to `xpra-common`. Required runtime files are now
  checked across the whole selected DEB set instead of in one named package.
- Run the documentation build on every pull request. It is a required check,
  and its path filter left pull requests that did not touch documentation
  inputs, including Dependabot updates, waiting forever for it. A unit test now
  rejects path or branch filters on any `pull_request` trigger.

## [0.2.1] - 2026-09-08

### Added

- Include the standard desktop portal and GTK backend in explicit system-package
  preparation and the release-backed disposable images. Startup never installs
  system packages.
- Own a private foreground desktop portal, GTK backend and transient permission
  store for remote file dialogs and portal notifications. OpenURI and unrelated
  desktop portal methods remain disabled.
- Prevent repeated child-start requests from launching a second application or
  competing portal helpers within the same owned session.
- Add repeatable `--env NAME=VALUE` and `--env NAME` application overrides for
  ordinary and persistent sessions. Preserve literal and empty values, isolate
  overrides from session helpers, and require matching values on persistent
  reconnects.
- Document that Zed's default `notify_when_agent_waiting` opens no agent
  notification window in any Wayland session, including Elsewindow's, and that
  `all_screens` delivers them as forwarded windows.
- Cover application-drawn agent notification windows in the live test with a
  lightweight probe of Zed's Wayland flow, the operator's persistent H.264
  `gigabit_lan` command line, and a real xfwm4 desktop across a persistent
  reconnect.
- Resume the ordered live matrix at a fixed failure with
  `make live-test LIVE_FROM=CASE`, and run selected tests without the coverage
  gate with `make test-focused TESTS=...`. Only a complete live run validates a
  change.

### Changed

- Update the published SSH runtime dependency through its single requirements
  input. Derive environment, lock, clean-install, standalone and live identity
  checks from that input instead of maintaining duplicate version constants.
- Missing journald no longer prevents ordinary or persistent application startup;
  warn with setup guidance and retain terminal output and the remote log relay.
- Check optional notification and GPU prerequisites on both hosts. Missing
  support disables delivery or selects RGB for this connection with explicit
  package guidance; absent portal services never prevent application startup.
- Unavailable persistence or declined linger falls back to an ordinary session
  only when no persistent state is recorded, with a warning about disconnect
  cleanup. Never replace or duplicate an existing persistent application.
- Synchronized the maintained fork's client wheel default and pointer diagnostics
  without duplicating the mirrored wheel option in the session policy.

### Fixed

- Prevent an open but unread SSH output pipe from blocking ordinary remote
  shutdown. Bound raw-output queues, retain native journal processing, and report
  dropped bytes without postponing owned application cleanup.
- Wait for the remote dialog's actual focus before sending its dismissal key
  in the live GUI test. Repeat abrupt master loss and retain bounded process,
  owned-path and shutdown-journal evidence on cleanup failure.
- Allow local Xpra environment preparation, reuse, and startup on shared
  filesystems with mapped ownership or broader Unix permissions.
- Use the same resolved Xpra executable for preparation, diagnosis, and session
  startup when PATH contains symbolic links. Allow longer installed-file checks
  on shared storage and report timeouts without treating them as stale
  environments or reinstalling dependencies.
- Read installed file inventories directly with bounded concurrent reads during
  Xpra validation to avoid repeated filesystem metadata scans and detect missing
  package files.
- Consume the canonical Xpra client modal-window default from the mirrored YAML
  instead of duplicating it in Python.
- Mask the current packaged Xpra socket and service in the disposable target so
  its only TCP listener is SSH.

## [0.2.0] - 2026-09-05

### Added

- Enabled remote application notifications by default, with a private owned
  foreground D-Bus session per application session and no Xpra D-Bus control.
- Added a separate system-Python Xpra environment with hash-locked matching
  PyOpenGL and accelerator additions. `make runtime-venv` prepares both local
  environments; installed and standalone commands provide `--prepare-xpra`.
  All local Xpra commands use the prepared interpreter, while ordinary startup
  validates current inputs and installed bytes without installing anything.
- Bundled Xpra setup resources in all artifacts and shared clean setup,
  stale-environment rejection, and repair smoke across wheel, sdist, and
  standalone routes. Extended the existing live topology to exercise the
  prepared client and its public zero-copy capability.
- Support accelerator source builds when a wheel is unavailable, including
  Linux arm64, using a hash-verified archive and separately locked temporary
  build tools. Exercise offline native compilation in every artifact smoke.
- Added synchronized `--log-level` control for Elsewindow and Xpra logs on both
  hosts, with `warning` by default, host-local journald records in ordinary and
  persistent sessions, and matching local stdout/stderr output.
- Added targeted diagnostics with `--log-level=debug-clipboard` and general
  diagnostics with `--log-level=debug`. Both modes warn that system journals
  may contain sensitive data.
- Preserved local Xpra probe diagnostics in the journal, including failures
  before SSH authentication, and added side/session/source-process metadata.
- Extended the existing live topology to verify real journals on both hosts,
  identical local terminal output, and unchanged ordinary/persistent cleanup.
- Aggregate four clearly labeled local/remote Elsewindow and Xpra sources in
  the local terminal and journal. Forward new remote records through owned
  SSH mux channels in both lifecycle modes; keep the remote journal limited
  to remote sources, without granting journal-reading privileges or reconnecting.
- Include one shared session ID in every log message and native journal record
  on both hosts. Keep ordinary invocations distinct and persistent IDs stable
  across reconnects, namespaced by remote machine and account; isolate concurrent
  log subscribers without changing application identity or ownership.
- Added `--persistent` sessions backed by owned transient user systemd
  services. Repeating the same remote executable invocation path and exact
  arguments resumes the application after client or SSH loss; exiting the
  foreground application with any status ends the session. Ordinary
  heartbeat-supervised sessions remain the default.
- Added per-invocation linger checks and interactive consent to enable it for
  the remote account, using the same owned SSH connection for any required
  sudo prompt. Persistent sessions never reconnect or restart automatically.
- Extended the existing release-backed live topology with real systemd,
  linger refusal/consent, detach and client/SSH-loss recovery, cancellation,
  repeated manual reconnects, and cleanup after successful or failed
  application exit.

### Changed

- Isolated all checkout Python environments by an application-specific hash of
  the OS machine ID and local UID, shared by Make and the repository launcher.
  Installed and standalone Xpra defaults use the same host isolation for shared
  data directories. Leave legacy environments and other machines' venvs untouched.
- Persistent resumption requires the original logging policy.
- Consolidated all public CLI options, defaults, profiles, and restrictions
  into one linked reference, with parser-backed documentation checks.
- Synchronized the maintained-fork clipboard YAML blocks and assembled the
  same reviewed policy for both peers without duplicating option values or
  applying the fork's clipboard-test-only X11 overrides.
- Included the persistent-session helper in wheel, source, and standalone
  distributions, verified its packaged bytes, and exposed its source digest
  through `--diagnose`.

### Fixed

- Restored ordinary GUI behavior suppressed by the minimal Xpra base: custom
  cursors, mouse-wheel forwarding, keyboard-state synchronization, modal windows,
  detected DPI, and client scaling initially at 1:1, without new CLI switches.
- Routed `SIGHUP` through normal session cancellation and terminated owned
  local SSH probe processes when their requests are cancelled.

## [0.1.1] - 2026-09-04

### Changed

- Enabled bidirectional Xpra clipboard synchronization by default, with
  explicit `off`, `to-server`, and `both` policies applied to both peers.
- Synchronized the mirrored Xpra keyboard diagnostics with the current
  maintained-fork configuration.
- Moved all exact direct Python versions to six native
  `requirements*.in`/`requirements*.txt` pip-compile pairs so Dependabot can
  update each complete graph instead of treating `pyproject.toml` as a plain
  requirements manifest.
- Aligned both local lock resolver stages with Dependabot's pip and pip-tools
  pair, and made published runtime metadata derive from `requirements.in`
  without a second version authority.
- Made an exact existing release suppress the reusable release CI and both
  publication jobs, while ordinary CI accepts maintenance at an already
  published version and authenticates installer acceptance API requests.
- Added trusted-base PR metadata automation that mirrors a populated
  `Unreleased` section without requiring a version change, preserving manual
  PR text while release-worthy changes accumulate across merges.

## [0.1.0] - 2026-08-30

### Added

- Established Elsewindow as an independent Linux project with one public
  distribution, import package, command, and repository identity.
- Preserved the one-authentication OpenSSH lifecycle, mux-only Xpra channels,
  heartbeat-supervised remote process group, and selective cleanup behavior.
- Shipped reviewed Xpra command and network profiles as package data and kept
  release-backed package installation and container acceptance tooling.
- Added CPython 3.13 and 3.14 governance, deterministic Python distributions,
  Linux standalone artifacts, and fail-closed publication policy.
