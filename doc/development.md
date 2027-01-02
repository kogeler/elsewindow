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
library-only `tools/machine.py` selects the namespace before any venv exists. It
uses an application-specific
hash of `/etc/machine-id` and the local UID, independently of the checkout path,
hostname, or boot. Shared checkouts cannot reuse another machine's Python or
native extensions. A missing or invalid OS identity fails explicitly instead
of selecting a common directory. Cloned systems must have distinct OS machine
IDs. Old root-level venvs are neither reused nor migrated or deleted.

The maintainer environments are separated by responsibility and serve only
development; the product never runs from them. Each one syncs the
runtime pin plus exactly one dependency group of the same lock, and
`venv-uv` holds only the pinned uv:

- `venv-quality` for Ruff, mypy, Bandit, audit, and licenses;
- `venv-test` for pytest, coverage, and the live-test harness;
- `venv-package` for deterministic wheel/sdist construction;
- `venv-docs` for strict MkDocs rendering.

To run Elsewindow from a checkout, build and start the standalone executable:

```bash
make standalone
./bin/elsewindow --help
```

The launcher compares the digest of the maintained sources with the one that
the build recorded and refuses a stale build. A rebuild after a change takes a
few seconds; the pinned interpreter and launcher are downloaded once into
`.artifacts/standalone-inputs/` and reused only while their digests are exact.
The launcher [provides Xpra](cli.md#xpra-on-both-hosts) like the released product.

`make clean` removes environments only from the current machine/user namespace;
it still removes shared build artifacts and caches as before. The complete
`.venvs/` tree is excluded from Git, source distributions, and container payloads.

`make dev-venv` syncs every environment against the
current lock on each run and then revalidates the installed wrapper and its
distribution version. uv recreates an environment whose interpreter changed.

The unit suite covers public configuration, strict profile parsing, complete
YAML-to-argv assembly, lifecycle failures and cleanup, public Xpra command
integration, release validation, provisioning, and image provenance.
Journal tests use private Unix datagram receivers, including the isolated
remote source bootstrap, and never send unit-test records to the host journal.
The [CLI reference](cli.md) is the single option reference. `make cli-reference`,
part of `make check`, compares its complete option inventory, aliases, defaults,
and choices with the production parser, and its profile tables with the packaged
YAML mirrors.

Run the provisioning acceptance on a host with rootless Podman:

```bash
make xpra-provision-test
```

It starts one bare Debian 13 and one bare Ubuntu 26.04 host in a network of their own,
with an SSH server and `sudo` but without the libraries of Xpra. The built standalone
Elsewindow then runs in a pseudoterminal, each host once as the client and
once as the server, and uses the real `sudo`, APT, SSH and downloads of the
[pinned Xpra test release](#pinned-xpra-test-release); `sudo` asks for a password on
either host. The cases cover an unsupported system, a start without a terminal, a declined
installation, a server without `sudo`, an account of either system that may not use
it, an interrupted download, the complete installation
by two starts at once, equal releases that stay untouched, a damaged file whose
replacement stops a persistent session, a session on an older release that is kept
without consent and updated with it, a client
without Xpra that brings the newest release to both hosts, and other directories. A
program in the place of an old system package proves that `PATH` is not used. The test
never changes the machine it runs on. Later cases reuse the first downloads.

### Local containers

```bash
make container-lifecycle-test CONTAINER_RUNTIME=podman
make container-test CONTAINER_RUNTIME=podman
```

`CONTAINER_RUNTIME` is `podman`, `docker` or `lxc`. `make container-lifecycle-test` needs only the runtime. It
creates, starts, stops and removes real containers of both systems with the production code: options,
accounts, two sessions at once, a killed Elsewindow, refused containers and abandoned ones.
`make container-test` uses the built executable and real windows. Both targets test the two systems one
after another: they share one runtime, and the load of one system must not meet a random step of the other.

The latter starts one bare Debian 13 and one bare Ubuntu 26.04 container and adds an account, a
runtime directory of another owner, as mounted sockets leave it, and for rootless Podman an
APT setting. The built standalone Elsewindow then provides Python, the libraries and the
[pinned Xpra](#pinned-xpra-test-release), shows a real window on a private Xvfb, and
clicks it. Its sound has to arrive in a private PulseAudio byte by byte, for a persistent
session of LXD also after the client was killed. Further cases cover refused names and accounts, a killed client, a stopped
container, and persistence: LXD containers run systemd and keep the application, while
the others do not and fall back to an ordinary session. At the end the stopped container is started by a
session again, and an image of it shows its window in a temporary container without any question.

The pixels have to use shared memory. A 4K window then changes as fast as it can while its client is
stopped. After three seconds the test asks the window for its last picture, lets the client
continue, and that picture has to be complete. After every session, also a killed one,
no device, link or file of the area may remain, and a planted abandoned device has to
disappear while a foreign one stays.

The container system is a part of the tested path, so unlike the other gates this one uses the
machine itself as the client. It needs Xvfb, PulseAudio, Xpra's client packages and the selected
runtime, names missing packages, and changes nothing outside its own containers and a
temporary directory. CI runs both targets for all three runtimes on both architectures;
`make container-test-host` prepares only the disposable runners. Unlike every other image,
those of LXD and its snap follow a channel: the image server keeps only the latest builds, so a
pinned one would soon be gone. A new LXD can therefore break this gate without a change here.

### Xpra packages

`elsewindow/xpra_host.py` owns the APT package lists: what the fork's `standalone.md`
requires for each role, the Wayland server's libraries, and the optional packages of the
features that Elsewindow uses. The names are the same on both distributions; those that
the fork's document lists separately belong to codecs that Elsewindow does not select.
The live images install exactly these lists, so a missing name fails the live matrix.

Resolve and prepare the pinned release-backed client and target images with:

```bash
make xpra-release-status
make xpra-images
```

`make xpra-release-status` resolves the pinned release without preparing
images. `XPRA_RELEASE=VERSION` resolves another release, and
`XPRA_RELEASE=latest` the newest one.

### Pinned Xpra test release

The root file [`XPRA_TEST_RELEASE`](../XPRA_TEST_RELEASE) is the only place
that selects which `kogeler/xpra` standalone release the test gates use. It
holds one release version or exact release tag; comment lines start
with `#`. `tools/xpra_test_release.py` reads and validates it for
`make xpra-images`, every `make live-test` that consumes those images, and
`make xpra-provision-test`.

The pin only stabilizes the gates. For users Elsewindow installs the newest
release by default, so they can run a newer fork release while the gates still test the
pinned one.

The fork keeps its ten newest standalone releases and deletes older ones
with their tags. Move the pin before the tenth newer release appears: once the
pinned release is gone, every gate that needs it fails with `the Xpra fork has no
standalone release`. The daily `make xpra-pin-check` fails as soon
as five newer releases exist.

To move the pin:

1. Run `make xpra-release-status XPRA_RELEASE=latest` to see the newest release.
2. Compare its `standalone.md` with the package lists in `elsewindow/xpra_host.py`.
3. Write its name to `XPRA_TEST_RELEASE`.
4. Run `make xpra-images`, the complete `make live-test` (resuming failed cases
   with `LIVE_FROM` and finishing with one complete run), and
   `make xpra-provision-test`.
5. Commit the pin only after all of them pass. If the new release fails,
   keep the old pin and report the failing case with the release identity, as
   described below.

The project owns one automatic live topology. Preflight confirms that the two
immutable images and rootless Podman are available; the full target streams
the current project and its standalone executable into a confined client image,
without exposing host paths:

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

To measure an unstable case, repeat only that case. Every named case gets its
own disposable topology, all of them run at the same time, and a failed attempt
does not stop the series:

```bash
make live-repeat LIVE_CASE='gui@ssh gui@quic' LIVE_COUNT=20
taskset -c 0,1 make live-repeat LIVE_CASE='gui@ssh gui@quic' LIVE_COUNT=20
```

`LIVE_CASE` takes the lifecycle cases of the matrix and `gui@TRANSPORT`, one
ordinary session with the complete GUI exercise. A CPU limit such as the
`taskset` above reaches the containers, and naming a case several times loads
the host further; both bring out steps that depend on timing. A series proves
nothing about the matrix, so it never replaces the complete `make live-test`.

A failed case of either target leaves its evidence in `.artifacts/live/`, which
CI keeps as the artifact `live-failure-ARCHITECTURE`: the client's screen, the
server's public state, and the client's journal with the records of both hosts.
A series also keeps the Wayland events of the application and of its remote file
dialog, which name every key, click, focus change and popup that reached them,
and those of the first good attempt to compare them with.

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

The QUIC cases run the same GUI-defaults exercise as the SSH cases, including the
new dialog windows whose large repaints exhausted the server's memory with older
fork releases.

The `audio` case starts private PulseAudio and PipeWire servers with a null sink on the client. The
target plays noise of 24 bits and 44.1 kHz through the forwarded socket, and the same bytes have to
arrive in the sink without a gap. A second of silence goes first, because PulseAudio's monitor misses
the beginning of every new stream, also of a local one. Hundreds of parallel connections prove that none is
refused. The persistent part breaks the SSH connection, plays again after the reconnect, resumes
without `--audio`, and refuses `--audio` for an application that was started without it.

The target's `sshd` forbids every forwarding on port 22, which proves that no other session needs one,
and that `--audio` fails there with `audio_failed`. Only the `audio` case uses port 2222, where `sshd`
allows remote forwarding, and nothing else.

The `quic` case covers the listener's protections and refusals. Its main
session comes from the production parser with `--quic-host` set to the
target's address and two explicit `--quic-bind` addresses:

- an alias with `ProxyCommand` fails with `quic_host_required` before
  authenticating;
- the attached client's command line names the QUIC listener, and the one-time
  secret is already gone on both hosts;
- an outsider with a foreign certificate and a valid pending secret is refused
  with Xpra's certificate status (19), and one with the consumed secret and the
  pinned certificate with one of its authentication statuses (3, 4 or 28), while
  the session
  stays attached;
- an HTTP/3 probe (`tests/live_support/quic_probe.py`) gets Xpra's `404 Path
  not found` for the HTML client's pages and for every info and menu script name,
  so none of them answers;
- the same probe then asks for WebTransport sessions on later streams of that
  connection and on twenty more connections: each request gets an answer, ending one
  session leaves the connection usable, and the attached client stays;
- a WebTransport client with the pinned certificate and the consumed secret is
  refused like the QUIC one;
- the server's own disconnect ends the client with status 0 when the
  application exits, before Elsewindow stops it;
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
`bindv6only=1`, IPv6 client connections, and a missing `openssl`.

The full test builds and verifies the standalone executable, excludes package
source from its payload, and installs only that executable and the pinned
release's Xpra into the home of the disposable client user, each at its real
place in `~/.local/bin`. It proves that no other Xpra exists on either host and
that the running modules come from the unpacked executable. The lifecycle driver
runs on that executable's own interpreter. The public OpenGL command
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
Only SSH may listen on TCP on the target. After each case the client must hold no
Xpra client, SSH master, or QUIC secret of that case.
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
The dialog opens in a folder with one file, which GTK selects by itself, and
the forwarded Return accepts it. Typing a path instead depends on GTK's timing:
the dialog can leave its location entry between two keys and take the rest as a
search.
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

Build and smoke the executable of the native architecture with:

```bash
make standalone
make smoke-standalone
make reproducibility-standalone
```

The last target builds the executable again under another umask and requires the
same bytes. `make package` and `make check` keep an executable that is already in
`dist/`.

`make checksums` deliberately fails until all release artifacts
are assembled in `dist/`; it then writes the one exact release inventory.
Wheel and sdist smoke clean-installs each artifact outside the checkout.
Standalone smoke runs the executable in an empty home with hostile import
state, starts a fixture Xpra, and proves that it inherits none of the launcher's
variables.

Every build and container target works natively on amd64 and arm64 and never
cross-builds: images, the provisioning hosts and the live matrix use the files of
the host's own architecture. CI runs the standalone build, the provisioning
acceptance and the live matrix on a runner of each architecture.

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
