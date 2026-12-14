# Development

[`pyproject.toml`](../pyproject.toml) `project.dependencies` alone pins the
published `ssh-wrapper` distribution. Environment, package, standalone and live
checks derive the expected version from that pin instead of maintaining
version constants of their own. Runtime and development environments install
its PyPI wheel through the universal [`uv.lock`](../uv.lock), synced by the
hash-pinned uv that Make installs from
[`tools/uv/requirements.txt`](../tools/uv/requirements.txt). Unit tests import
that installed distribution; pytest never adds an alternate source directory
to its import path.

Prepare and run the complete local suite:

```bash
make dev-venv
make format
make check
```

Every build, image, container, and test action runs through a Make target;
ad-hoc Podman, build, or test commands and throwaway drivers or derived images
are not part of the workflow, even for diagnosis. A procedure needed more than
once becomes a Make target, or extends an existing one, before it is run. After
each atomic change, run the smallest owning test without the coverage gate:

```bash
make test-focused TESTS=tests/test_desktop.py
```

All Make environments live beneath `.venvs/<machine-user-key>/`; the standard-
library-only `elsewindow/machine.py` selects the same namespace for Make and the
repository launcher before any venv exists. It uses an application-specific
hash of `/etc/machine-id` and the local UID, independently of the checkout path,
hostname, or boot. Shared checkouts cannot reuse another machine's Python or
native extensions. A missing or invalid OS identity fails explicitly instead
of selecting a common directory. Cloned systems must have distinct OS machine
IDs. Old root-level venvs are neither reused nor migrated or deleted.

The five maintainer environments are separated by responsibility, while
`venv-runtime` contains only production requirements. Each one syncs the
runtime pin plus exactly one dependency group of the same lock, and
`venv-uv` holds only the pinned uv:

- `venv-quality` for Ruff, mypy, Bandit, audit, and licenses;
- `venv-test` for pytest and coverage;
- `venv-package` for deterministic wheel/sdist construction;
- `venv-standalone` for native PyInstaller builds;
- `venv-docs` for strict MkDocs rendering.

`make runtime-venv` also depends on `make xpra-venv`. This separate environment
uses the system Xpra Python with system site-packages; only its hash-locked
PyOpenGL pair overrides distribution Python modules. The runtime-only bootstrap
target `make runtime-python-venv` is used by the container harness, which does
not need Xpra installed on its orchestration host. Every session validates the
current Xpra lock, interpreter identity, versions, installed file hashes and
launcher. Explicit setup alone may repair an owned stale environment. Local
venv validation does not require matching filesystem ownership or private Unix
permission bits, including on shared filesystems.

`make clean` removes environments only from the current machine/user namespace;
it still removes shared build artifacts and caches as before. The complete
`.venvs/` tree is excluded from Git, source distributions, and container payloads.
The shared wheel/sdist/standalone smoke prepares the default machine-scoped XDG
location before testing an exact explicit override and stale-environment repair.
The CPython 3.13 compatibility image includes Make and the distribution's
`/usr/bin/python3` to exercise the real pre-venv launcher bootstrap as well.

`make runtime-venv` and `make dev-venv` sync every environment against the
current lock on each run and then revalidate the installed wrapper and its
distribution version. uv recreates an environment whose interpreter changed,
and the repository launcher refuses a runtime whose recorded `uv.lock` differs
from the current one.

The unit suite covers public configuration, strict profile parsing, complete
YAML-to-argv assembly, lifecycle failures and cleanup, public Xpra command
integration, release validation, image provenance, and the installer harness.
Journal tests use private Unix datagram receivers, including the isolated
remote source bootstrap, and never send unit-test records to the host journal.
The [CLI reference](cli.md) is the single option reference. Tests compare its
complete option inventory, defaults, and choices with the production parser;
the profile tables are checked against the packaged YAML mirrors.

Run the destructive package acceptance only on a host with rootless Podman:

```bash
make xpra-installer-test
```

It builds fresh Debian 13 and Ubuntu 26.04 containers and installs the
[pinned Xpra test release](#pinned-xpra-test-release) by running the installer
with `--release` and that release's exact tag. Each guest validates a clean
installation, a declined replacement, and a confirmed purge/reinstallation of
that same release. The gate never requires any other release and never installs
host packages.

### Standalone system installer

`tools/install_xpra_release.py` uses only the Python standard library and
system APT/dpkg commands. It supports only amd64 Debian 13 and Ubuntu 26.04,
checked before network access. With no arguments it installs; `resolve` is the
read-only release diagnostic. Both select the newest canonical release by
default; `--release NAME` selects the canonical release whose name (its package
version) or exact tag equals `NAME`, preferring the newest when a version was
republished. Because the fork rebases `develop`, a named release replaces the
current develop-ancestry check with an exact lightweight release tag that must
point at the commit recorded in its transaction marker. All checksum and payload
validation is unchanged, and the post-install freshness check re-resolves the
same selector.

When an Xpra inventory exists, the helper prints every package, version, and
dpkg status and accepts only interactive `y` or `yes` from `/dev/tty`. It then
validates release metadata and ancestry, asset size and SHA-256, manifest,
checksum list, archive structure, exact versions and architectures, and actual
DEB members. A non-root process invokes `/usr/bin/sudo` itself, copies the
validated payload into a root-owned mode-`0700` stage, revalidates it, simulates
the local-DEB APT transaction, rechecks the inventory, purges only that set,
and installs through APT.

Capability validation requires the native libva encoder and decoder, libyuv,
GTK OpenGL, common/server modules, X11 bindings, and Ubuntu Wayland modules
exactly once across the selected DEB set, not in one named package, so a release
can move a file between selected packages. APT explicitly requests `libva-drm2`,
`python3-opengl`, `python3-venv`, `dbus-daemon`, `python3-dbus`, `python3-gi`,
`xdg-desktop-portal`, `xdg-desktop-portal-gtk`, and `python3-aioquic`;
post-install verification imports every
required module, including Xpra's QUIC client and listener, and requires
aioquic 1.2 or newer. Any
missing, duplicate, symlinked, or unsafe payload fails before mutation.

Resolve and prepare the pinned release-backed client and target images with:

```bash
make xpra-release-status
make xpra-images
```

`make xpra-release-status` resolves the pinned release without preparing
images. `XPRA_RELEASE=NAME` resolves another named release, and an empty
`XPRA_RELEASE=` resolves the newest one.

### Pinned Xpra test release

The root file [`XPRA_TEST_RELEASE`](../XPRA_TEST_RELEASE) is the only place
that selects which `kogeler/xpra` package release the test gates use. It holds
one release name (package version) or exact release tag; comment lines start
with `#`. `tools/xpra_test_release.py` reads and validates it for
`make xpra-images`, every `make live-test` that consumes those images, and
`make xpra-installer-test`. Named-release rules are those of the installer's
`--release` option: the release tag must point at its transaction commit
instead of current `develop` ancestry.

The pin only stabilizes the gates. The standalone installer and the documented
user installation still install the newest release by default, so a newer fork
release can work for users while the gates still test the pinned one.

To move the pin:

1. Run `make xpra-release-status XPRA_RELEASE=` to see the newest release.
2. Write its name to `XPRA_TEST_RELEASE`.
3. Run `make xpra-images`, the complete `make live-test` (resuming failed cases
   with `LIVE_FROM` and finishing with one complete run), and
   `make xpra-installer-test`.
4. Commit the pin only after all of them pass. If the new release fails,
   keep the old pin and report the failing case with the release identity, as
   described below.

The project owns one automatic live topology. Preflight confirms that the two
immutable images and rootless Podman are available; the full target streams
the current project into a confined client image that already contains the
hash-locked published wrapper, without exposing host paths:

```bash
make live-preflight
make live-test
```

After a failure is fixed, resume the ordered matrix at the failed case instead
of repeating the passed ones, and keep resuming until the matrix reaches its
end. A resumed run skips earlier cases, so it cannot validate a change: finish
with one complete `make live-test`. If that fails, resume from its failed case
again and end with another complete run. Skipping the linger consent cases
enables the fixture account's linger through one SSH login and the same sudo
rule the consent case uses, because the later persistent cases require it.

```bash
make live-test LIVE_FROM=persistent@quic
```

Every lifecycle case runs once per transport and is named `CASE@TRANSPORT`.
The cases run in this order: `linger-declined@ssh`, `linger-declined@quic`,
`linger@ssh`, `linger@quic`, `detach@ssh`, `detach@quic`, `abrupt@ssh` and
`abrupt@quic` (four repetitions each), `persistent@ssh`, `persistent@quic`,
`agent-notification@ssh`, `agent-notification@quic`, and `quic`. Each consent
case first disables the fixture account's linger. A QUIC case runs its fixture
application with a distinct marker argument: a persistent log ID is stable per
remote application, so the same command over both transports would share one ID
and mix the two cases' journal records.

Client and target share the internal Podman network, so QUIC needs no
published port. Listener checks use `ss` on the target, independently of the
product's own check. In each SSH case the remote account must own no UDP
socket; in each QUIC case it must own exactly the planned addresses on the
session's port and UDP sockets only within its port range. Only SSH may listen
on TCP. Every QUIC key, certificate and secret must be gone when the case ends;
when logind has already removed the account's runtime directory, as after an
ordinary session without linger, the material is gone with it. `detach@quic`
gives its concurrent session a different port. `persistent@quic` reconnects
over QUIC after a client kill, which leaves the killed QUIC client listed on the
server, and later resumes the QUIC-started service once over SSH; `persistent@ssh` proves
that a QUIC resume of an SSH-started service fails with
`quic_transport_mismatch` without touching it. Every session that must be
refused runs under a deadline, so a regression fails the case instead of
hanging the matrix.

The QUIC cases run the whole GUI-defaults exercise except the steps that open
new dialog windows (the portal file chooser and the modal dialog). Their large
repaints hit the [known QUIC limitation](cli.md#quic-listener): without send
backpressure the remote server runs out of memory, so those steps would only
report that known defect. Restore them once the maintained fork bounds QUIC
writes.

The `quic` case covers the listener's protections and refusals. Its main
session comes from the production parser with `--quic-host` set to the
target's address and two explicit `--quic-bind` addresses:

- an alias with `ProxyCommand` fails with `quic_host_required` before
  authenticating;
- the attached client's command line names the QUIC listener, and the one-time
  secret is already gone on both hosts;
- an outsider with a foreign certificate and a valid pending secret is refused
  with Xpra's certificate status (19), and one with the consumed secret and the
  pinned certificate with its authentication status (28), while the session
  stays attached;
- an HTTP/3 probe (`tests/live_support/quic_probe.py`) gets Xpra's `404 Path
  not found` for every info and menu script name, so no script answers; it
  sends no WebTransport request, which hits the
  [known fork defect](security.md#quic-transport);
- after the GUI settles, the session survives 70 idle seconds, beyond
  aioquic's 60-second timeout, with no picture update in between;
- a listener bound only to `127.0.0.1` is unreachable from the client and
  fails with `quic_unreachable`, which also proves that explicit binds are the
  only listeners;
- ports held by an unrelated account fail with `quic_ports_exhausted`;
- `0.0.0.0` with `::` on a dual-stack host fails with `quic_bind_unavailable`
  before the server starts.

Unit tests alone cover what the topology cannot produce on demand: a port lost
to another socket between the check and the bind, a non-port listener
failure, a changed persistent certificate or listener, secret expiry,
`bindv6only=1`, IPv6 client connections, and a missing aioquic.

The full test builds and verifies the wheel, excludes package source from its
payload, clean-installs the wheel as the disposable client user, and proves
that installed import before the real cases. It prepares the Xpra venv through
the installed command, using hash-verified wheels cached in the immutable client
image and no access to PyPI from the runtime network. The public OpenGL command
must report the matching accelerator and `zerocopy=True`. It uses the same production
profile assembler as the launcher and proves a remote Wayland application
window, picture updates, one authentication per invocation, normal detach,
abrupt SSH-master loss, selective remote cleanup, and complete removal of
labelled Podman resources. The same target boots real systemd/logind, without
privileged mode or a wider ID namespace. The matrix first refuses and then
approves linger through a real terminal and the production mux. Persistent
cases reuse the same window, process-identity and profile checks across detach,
client kill, deliberate master closure, master kill and cancellation. They
wait beyond the ordinary heartbeat lease with all connections closed, compare
the same application/server PID and service token after each reconnect, and
check cleanup after application exit with both zero and nonzero status.
The same ordinary and persistent cases pass explicit application variables,
including empty values and literal shell syntax, and compare the GUI fixture's
observed environment on every attach and reconnect. Unit tests cover local value
capture, helper isolation, custom executable search paths, and rejection of
changed persistent environments.
Unexpected TCP-listener failures include bounded address details, and
unexpected Xpra server sockets are reported in full.
The target masks the package's `xpra.socket` and `xpra.service`; only SSH may
listen on TCP.
Ordinary abrupt master loss is repeated at the default log level within the
same topology, with bounded process, owned-path, and shutdown-timeline diagnostics on
failure. A separate real-pipe regression fills an open SSH-output pipe before
group termination and verifies application cleanup and native journaling without
reading that pipe; closed-pipe, partial-write, and bounded-queue cases are covered
independently. Short-command output must remain complete when a reader briefly
delays consumption. A successful repetition does not waive any later cleanup check.
The same public GTK fixture exercises text/modifier input, both wheel axes,
custom cursor pixels through XFixes, modal-dialog opening/keyboard dismissal, and
notification delivery to a real freedesktop service on the disposable client's
private bus. No Xpra implementation objects or test-only input options are
used. The private remote notification bus retains its process identity across
persistent reconnects and is gone after the owned application/session ends.
The same topology checks portal notification delivery, selects a real remote
file in the GTK portal dialog, rejects OpenURI through the private bus, and
records all three owned portal process identities for cleanup verification.
The client permits modal hints, but the fixture does not equate GTK's Wayland
modal grab with X11 window-manager properties; compositor metadata correctness
remains in the maintained fork.
Keyboard dismissal waits for the remote dialog's observed GTK active state;
local X11 mapping or focus alone does not acknowledge remote keyboard focus.

Applications that draw their own notification windows are covered by
lightweight probes derived from pinned upstream source, never by shipping the
application or relying on a host installation. The agent probe reproduces the
Wayland flow of Zed 1.20.2's agent notifications
(`ConversationView::show_notification`, `AgentNotification::window_options`
and GPUI's Wayland client). The conversation notifies only while its main
window lacks `wl_keyboard` focus, and an open notification suppresses the
next one. With `notify_when_agent_waiting: all_screens` it opens one
borderless, transparent 450x72 top-level per output, without a parent, title
or activation request, sharing the application's app ID. Zed's default
`primary_screen` opens no window on Wayland, because GPUI reports no primary
display there. Regaining main-window focus dismisses the notifications.
The case parses the operator's command line (`--encoding-profile h264
--network-profile gigabit_lan --persistent` with a home-relative application
path) through the production parser. The client display runs the real xfwm4
window manager and an unrelated local application that holds focus while the
agent turn finishes. Every forwarded notification window must be viewable, on
screen and topmost at its center, before and after a persistent reconnect.
Without a render node, the H.264 request falls back to RGB, as it does on such
a host.
Both guests run real journald. The confined client adds only a bounded private
runtime tmpfs; its journal daemon has no capabilities, and the product remains
non-root. A container-only bounded journal policy retains the complete matrix
for exact comparisons, without changing any host's journal policy.
The existing cases exercise the warning default, info lifecycle
records and clipboard debugging on both hosts. They compare local journal
messages with stdout/stderr, including severity routing, and verify native
record identity and filtering throughout ordinary and persistent lifetimes.
The client must contain all four source labels, while the target contains
only remote sources; forwarded records must match originals including source
PID. The persistent case also loses a log-only SSH channel and proves the
application identity survives. Unit tests exercise bounded IPC backpressure,
frame rejection, subscription cleanup and resubscription without history.
Every journal message must visibly contain its native session ID, shared by
both peers and stable across persistent reconnects. Real isolated subprocess
tests complement a simultaneous second ordinary session in the existing live
detach case: each authenticates once, has its own ID and journal records, and
closing one leaves the other application alive. The isolated subprocess
tests cover simultaneous subscribers for the same and different sessions,
including one observer leaving without affecting the others; identity tests
separate remote machines and accounts and cover deferred startup failures.
The graphical fixture uses at most two available CPUs before loading GTK,
bounding native worker pools on high-core-count hosts
without relaxing container process limits or changing production Xpra profiles.
Unrelated resources must survive and every invocation still authenticates once.
The disposable account has narrowly scoped sudo permission only for its own
linger activation. Codec and GPU correctness remain the maintained
fork's responsibility.

Do not add internal Xpra source probes, downstream patch identifiers, or
patch-specific regressions to this project. If a candidate release fails inside
Xpra, preserve its immutable release identity and the externally observed
command/error, then hand those facts to the operator for investigation in the
fork. The fork's own live matrices decide whether its current code and active
queue satisfy the required Xpra behavior.

All runtime containers declare bounded automatic user namespaces. The live
client and target use 2,048 subordinate IDs, enough for the required UID 1001,
without reserving the host's complete rootless mapping. The target image binds
OpenSSH's privilege-separation account to its dedicated low-ID group so its
legacy `nogroup` assignment does not force a 65,536-ID range.

### Distribution Artifacts

Build, normalize, verify, and smoke the Python artifacts with:

```bash
make package
make reproducibility
make smoke-wheel
make smoke-sdist
```

Build and smoke the current native Linux architecture with:

```bash
make standalone
make smoke-standalone
```

CI performs the standalone commands independently on native amd64 and arm64
runners. `make checksums` deliberately fails until all four release artifacts
are assembled in `dist/`; it then writes the one exact release inventory.
Wheel, sdist and standalone smoke share the same environment-setup acceptance:
outside the checkout, install real locked PyPI wheels without an index, execute
an argv fixture through the prepared interpreter, reject changed installed
bytes, then repair them explicitly using the hash-verified source archive and
locked temporary builder without network access. A compiler and system Python
development headers are required for these smoke tests, even on amd64.
Frozen smoke also exercises independent
invocations so an environment cannot depend on a previous extraction directory.

Render and audit the documentation site with:

```bash
make docs-audit
```

This rebuilds `site/` from the current files under `doc/`, then checks local
routes, links, anchors, image alternatives, canonical URLs, both sitemap
representations, `robots.txt`, and `llms.txt` without network access. Use
`make docs-serve` for a local preview; generated `site/` is never a maintained
input.

Before changing production Xpra arguments, compare
[`elsewindow/live-cli.yml`](../elsewindow/live-cli.yml) and
[`elsewindow/profiles.yml`](../elsewindow/profiles.yml) byte-for-byte with
the current `fork-maintenance/` files on the live `kogeler/xpra:develop`
branch. Synchronize drift first. Do not restate canonical option or numeric
values in Python or tests.

Update user and maintainer documentation in the same change as behavior. Run a
real focused test as soon as an atomic implementation step is runnable rather
than accumulating debugging for the end.
