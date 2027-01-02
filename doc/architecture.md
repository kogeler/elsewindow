# Architecture

Session diagnostics use a shared standard-library adapter for journald's native
Unix datagram protocol. It preserves Xpra severity from the public logging
format, bounds records, and keeps traceback continuation severity. Elsewindow
events and Xpra messages have four local/remote identifiers and common
side/session fields. The local journal and terminal receive all four; the
server journal receives only remote events. This does not import Xpra internals
or add a Python dependency.
The ordinary remote relay stays inside the heartbeat-owned process group.
It keeps draining to journald after SSH output closes or stops being consumed,
and never duplicates the owner's group-wide stop signal. Raw stdout and stderr
forwarding uses nonblocking writes with separate bounded queues; excess or
undeliverable bytes are counted and reported without delaying application cleanup.
Normal command exit has a bounded final output drain for a briefly delayed
reader; group termination skips that wait.
Local terminal output and native journal
output share one filter; neither sink owns application lifetime.

`elsewindow.log_transport` supplies a bounded live subscription over channels
of the existing SSH master. Remote journal producers fan out through private
Unix datagram sockets to owned SSH observers, without reading journal history
or granting new permissions. Subscription precedes startup, including the
stable persistent log ID resolved by a read-only identity request. That ID hashes
the remote machine ID, UID, and canonical application key without changing the
application registry key. Early local records have a bounded deferred buffer
and receive this same ID before either sink writes them; failure before identity
negotiation instead flushes with the shared invocation ID. Every journal record
contains the ID both as native metadata and in its message, and every terminal
line retains it. Queues and frames
are bounded; pressure or channel loss does not stop the application or trigger
reconnection. Socket cleanup is limited to each observer's exact owned path.
Persistent protocol compatibility prevents silently resuming an older helper
that cannot publish to this transport.

The project has five runtime layers:

1. `elsewindow.cli` validates public authority, application, environment, profile,
   clipboard, and timeout inputs.
2. `elsewindow.live_config` strictly parses the packaged reviewed YAML and
   exposes its server and client profile blocks.
3. `elsewindow.session` combines dynamic owned paths and the selected
   clipboard and security policy with those blocks, then coordinates local and
   remote Xpra processes.
4. the published
   [`ssh-wrapper`](https://pypi.org/project/ssh-wrapper/) package owns the
   OpenSSH master, mux-only commands, environment recovery, bounded diagnostic
   tails, and heartbeat-supervised remote process group.
5. `elsewindow.persistent` uses that same mux to control the standard-library
   `_persistent_agent` entry point. Only explicit persistent mode replaces the
   heartbeat supervisor with a transient systemd user service.

The server always uses Wayland. Its compositor allocates `wayland-N`
atomically and publishes the selected display through `displayfd`. By default
the client attaches through the existing OpenSSH mux rather than a forwarding
socket. Applications render on the remote machine; the data path carries
captured pixels, input, clipboard synchronization, and Xpra control traffic.

## QUIC Data Plane

`--transport=quic` moves only that Xpra data path to a QUIC listener of the
remote server; SSH still authenticates once, supervises the server, and carries
control commands, logs and persistent operations. `elsewindow.quic` holds the
whole listener policy and runs on both hosts: the remote side receives it as
inert source with the other remote helpers.

1. Before SSH starts, the client resolves the host it will reach over UDP: `--quic-host`, or the `HostName` that `ssh -G`
   prints for the SSH target, refusing targets behind `ProxyJump` or
   `ProxyCommand`.
2. A remote facts operation reports `openssl`, IPv6 support, `bindv6only`, the
   runtime directory, the UDP ports already in use, and which explicit bind
   addresses the host cannot listen on. It also removes listener material
   whose recorded owner process died without cleanup. The client refuses
   unusable or overlapping addresses, then derives the bind plan and the free
   candidate ports.
3. The process that owns the server creates the listener material: the
   ordinary relay in the heartbeat process group, or the persistent service.
   It writes a new ECDSA P-256 key, a self-signed certificate and an owner
   record into a private runtime directory and starts Xpra on the first free
   candidate port. Xpra exits with one status for every listener failure, so
   the owner retries the next port only when another socket now holds the
   failed one; otherwise it reports a listener failure. The relay ends with a
   distinct status when every port is taken; a persistent service leaves an
   outcome record for its waiting client instead. The owner removes the
   material as soon as it is asked to stop, and again when it exits. A
   persistent record stores the exact server argv, port and certificate
   digest; services without a listener keep the record schema of earlier
   releases.
4. Readiness accepts the server argv of any candidate port and names the one
   that matched, which fixes the port. The hardened Xpra server hides its file
   descriptors even from its own account, so a remote inspect operation reads
   the account's UDP sockets on that port from the kernel's socket table,
   together with the certificate. The client requires exactly the planned
   addresses on that port, and for a persistent session the recorded port and
   certificate. The verified server argv binds no TCP port.
5. The client stores the certificate and a new 256-bit secret in a private
   local directory and publishes the secret in the remote material directory
   over the mux's standard input, replacing any pending one. It attaches to
   `quic://HOST:PORT/` with the certificate as the only trust anchor; Xpra's
   file authenticator reads the secret for that connection. As soon as `xpra info` lists a new client session ID, or the
   attach fails, the client removes its own secret on both hosts; the remote
   owner also drops a secret older than two minutes.

## Sound

`elsewindow.audio` holds the whole opt-in sound path and runs on both hosts. Xpra has no part in it:

1. Before SSH starts, the client finds the local sound server and connects to it once.
2. After the login a relay listens on a socket in the master's private runtime directory. A remote
   operation creates the session's directory with the client settings, records which connection
   owns it, and removes a dead socket: `sshd` leaves one behind and refuses to bind over it.
3. `ssh -O forward -R` asks the running master for the forwarding. A second remote operation then
   connects to the new socket, because `ssh` can report success without creating it. The relay has to
   see that connection reach the local sound server.
4. Only then the server or the persistent service starts. The launch helper gives the two variables to
   the application alone.
   A persistent service that runs already accepts the client before step 2, so that a refused one never
   takes the socket from another client.
5. At the end the client cancels the forwarding and removes its files. The remote relay, or the
   persistent service, removes the directory when the application ends without its client.

In a container `sshd` is missing, so step 3 differs: a helper from the same module owns the remote
socket, and `Multiplexer` carries its connections as frames through the standard streams of one `exec`
process to the same relay. Podman could hand over the connections themselves, but LXD could not, and
one way for both is simpler; sound needs only about 2 Mbit/s. Each connection has a window of
256 KiB in each direction, so an application that stops reading holds up only itself. If the channel
ends, the session warns and continues without sound.

The relay exists because of how PulseAudio identifies clients: by the process credentials of the
first message. Its library attaches them, `ssh` does not, and the kernel supplies them only after the
server has asked for them, some hundred microseconds after `accept`. Messages that arrive earlier are
refused with "Access denied": a few of a thousand connections under load. The relay attaches the
credentials itself, which also makes the cookie unnecessary.

The socket path depends only on the runtime directory and the stable session ID, so a persistent
application finds the sound server again after a reconnect. The service records whether it was started
with sound.

## Local Containers

`elsewindow.container` replaces the OpenSSH master when the session runs in a local
Podman, Docker or LXD container. `ContainerMaster` has the members of `OpenSSHMaster` that a
session uses, so the supervisor, the log channel, provisioning, persistence and the
attach work unchanged on top of it:

- The master process is one small shell in the container, started as its root. It
  resolves the account, prepares the runtime directory, reports the system, and then
  waits. It ends with Elsewindow or with the container, which is how a session notices
  a stopped container. The name is resolved once to the container ID, except in LXD.
- Every other channel is an `exec` process of its own, as the session's account. Xpra
  gets a private wrapper in the place of `ssh` and runs `xpra _proxy` through it.
- `podman exec` copies standard streams through conmon and Podman itself. The channel
  passes its two pipes as extra descriptors (`--preserve-fds`) instead, so the
  data goes from process to process without a copy in between. `lxc exec`
  and `docker exec` have no such way: their streams pass the daemon.
- LXD starts a command without supplementary groups, so `setpriv` enters the account.
- The runtime directory is `/run/elsewindow/UID`, because logind removes the account's
  own one when its last login ends. Only a persistent session uses that one, which
  lingering keeps.

### The Guard Of The Container

`elsewindow.container_guard` is one more process for each container session, and the only one that
creates, starts, stops or removes a container. It has a session of its own, ignores signals, and acts when its
standard input ends. So it finishes its work also after Elsewindow was killed, at whatever moment: the
creation itself is a child of the guard. It gets the request as its first line of input, because
options of a creation can hold secrets, and imports only the standard library, because it runs from its source.
`container_lifecycle` is the session's side of it, and `container_options` owns the creation command.

- A container is known by its identity, `volatile.uuid` in LXD, and by the time of its start. One that
  somebody started again or replaced meanwhile is left alone. Only a container with the random mark of
  this session is ever removed, or an abandoned temporary one of the same user. Its marks include its name,
  because an image made of a container passes the marks on.
- A runtime that gives no answer says nothing about its container. At the end of a session the guard asks again for
  half a minute and then reports a failure, never a removal.
- One lock file in the private runtime directory holds all locks, as kernel locks of single bytes, so
  nothing has to be cleaned up. Every session holds a shared `use` lock of its container. Starts and the decision to stop
  happen under its exclusive `gate`. The guard that started the container waits for the last
  `use` lock, if necessary long after its Elsewindow has ended. Its `own` lock tells a persistent
  session that the container will not stay.
- A new container is created, compared with the request, and only then started. The words of the
  creation are in an order in which an option without its value takes Elsewindow's last mark and never the image.
- Podman leaves a temporary container behind if a channel was still open at its stop, so the guard
  removes it itself when the runtime did not.

### Shared Memory Of The Pixels

`elsewindow.shared_memory` gives the two Xpra peers of a container one area of memory, which Xpra
uses by its own `mmap` option: the server writes raw pixels there and sends only their position
through the `exec` channel. Xpra prefers the area to every encoding; only a window that is not rectangular
still uses the encoding profile. Each connection has a new area:

1. The client creates the area in its full size. A page that is missing later would kill the process
   that writes to it. For Podman the area is a sealed anonymous file (`memfd`), for LXD a file in a new
   directory of the private runtime directory. Docker can pass neither, so there the holder creates the `memfd`
   itself, and Elsewindow opens it through `/proc/PID/fd`. The kernel allows that only for equal user and group IDs.
   Elsewindow finds the process by a random word and accepts it only from its own user, in the
   control group of exactly this container, and with memory that is sealed in the expected size.
2. A small process of the account, the holder, gets it as an open file. `podman exec` passes the
   descriptor. For LXD a shell of the container's root waits until the file is attached as a disk device,
   opens it, waits until the device is detached, and then becomes the holder.
3. The holder points the link `elsewindow-pixels-SESSION` in the runtime directory to its descriptor.
   The server's command line names this link, and Xpra opens it for each new client. So the
   command line stays the same when a persistent server gets a new client with a new area.
4. The local Xpra opens the same file through the descriptor of Elsewindow itself.

LXD detaches a mount lazily, so a file that is already open stays usable. The device is therefore needed only
during step 2. A guard process attaches and detaches it: it has a session of its own, ignores signals,
and detaches when its input ends, so the death of Elsewindow triggers the removal. The guard
also holds a lock on the file, by which the next session tells an abandoned device from one in use.

Xpra drops an update for which it finds no room in the area. Its size therefore holds seven complete
4K pictures, and the container gate stops a client during such updates and compares the last picture.

## Xpra On Both Hosts

Both hosts run one release of the maintained fork's standalone Xpra, by default
from `~/.local/bin/xpra`. Remote command templates carry the location unexpanded;
the remote helper resolves it in its own account just before it starts Xpra, so
neither `PATH` nor another installed Xpra can change what runs. The Xpra client
receives the same location for the SSH proxy command.

Three modules provide that release at the start of a session:

- `xpra_host.py` acts on one host: it describes the system, the Xpra file and the
  missing packages, and downloads, verifies and replaces the file. It imports only the
  standard library and runs as a short process of its own on both hosts, on the
  remote one as inert source over the owned mux.
- `xpra_release.py` runs on the client alone. It resolves one canonical release
  through the GitHub API and yields the exact address, size and digest of each file.
- `provision.py` compares both hosts, asks for consent, and orders the steps: the question
  about persistent sessions that an update would stop first, then packages, then both downloads, then the end of the persistent sessions that use the
  remote file, and the replacement last.

The version of a file is the build name in the manifest that the fork's launcher
keeps at the end of the executable, so neither a start nor a request is needed.

`tools/prepare_xpra_images.py` uses the same modules: it
feeds a verified build into the Ubuntu target and Debian client build
contexts, verifies the executable and its packages, and publishes immutable
image IDs to a private atomic descriptor.

## Dependencies And Launchers

No application code is imported from another project tree. `pyproject.toml`
declares the one exact runtime pin and the lower-bounded maintainer dependency
groups; the universal `uv.lock` binds the complete graph with hashes. Every maintainer environment syncs the runtime
pin plus one group, so all of them bind the exact published `ssh-wrapper`
wheel obtained from PyPI.

`tools/machine.py` is a standard-library-only namespace selector for Make's
maintainer environments. An application-specific keyed hash of the OS machine
ID and local UID separates them beneath `.venvs/`. None of them is used at run
time.

The repository launcher `bin/elsewindow` starts the standalone executable that
`make standalone` built from the checkout. It compares the recorded source
digest first and refuses a missing or stale build instead of running the
sources.

## Server Command And Desktop Helpers

Production session startup, attach, and the live harness's auxiliary Xpra
commands share the package's strict YAML assembler. Auxiliary command builders
add only runtime-selected targets and the owned mux wrapper; their canonical
flags remain package data rather than a second Python table. The session layer
applies the selected clipboard policy and reviewed GUI defaults explicitly to
both Xpra peers after the mirrored `--minimal` base options. `session_bus.py`
owns a private foreground notification bus for each ordinary or persistent
remote session. The journal relay and persistent worker reuse it without
wrapping or changing the recorded Xpra PID. Only a QUIC listener changes the
recorded command: the persistent worker records the exact argv of the port it
bound.

The application-side desktop helper starts the distribution portal, GTK backend,
and a transient permission store after Xpra supplies its display environment.
These foreground processes share the owned remote process group or cgroup. Their
absence or startup failure disables portal functionality with package guidance;
the helper still starts the application and preserves its arguments and exit
status. No desktop helper adopts another session's bus.
The remote owner also supplies a private one-use application lock. Repeated or
concurrent child-start requests launch neither a second application nor a second
portal owner. This scope remains available without D-Bus and is removed with
the ordinary process group or persistent worker's other owned resources.
Only portal helper processes have bounded CPU affinity and native worker pools;
icon loaders cannot consume one worker per host CPU under a user-service task
limit. The application and Xpra retain their original affinity.

Application environment overrides share the child's bounded JSON launch payload.
The CLI captures explicitly named local values before connecting and normalizes
assignment order. The isolated desktop helper validates the overrides again and
passes them only to the application's `Popen` environment after starting desktop
services. Display, runtime-directory, D-Bus, and Elsewindow control variables are
reserved; the remote helper and Xpra keep their original environment.

The package treats Xpra as a release-backed external application. It validates
only public command surfaces and observes real process, window, picture, and
lifecycle outcomes; it does not import Xpra internals to reproduce codec,
renderer, or downstream-patch tests. Those implementation guarantees belong
to the maintained fork and its live matrices.

## Persistent Session Ownership

The remote agent resolves the executable against the remote login environment,
converts its invocation path to an absolute path, and hashes a JSON argv array.
An explicit application `PATH` overrides the login search path for this lookup.
Executable symlinks are not dereferenced: doing so would change virtualenv or
multicall-binary behavior and keys when versioned application links change.
Argument boundaries and
empty arguments are preserved. The account-local hash names a private lock,
record and transient unit; a fresh random token distinguishes successive
instances with identical argv. Encoding and clipboard policies are not part of
the key, but their complete server command must match before resumption.
The network profile affects only the new local client.
The explicit application environment is recorded separately from the supervisor's
login environment. Resumption requires an identical override mapping, independent
of assignment order, and never modifies an already running application's
environment. The values do not enter public identity replies or mismatch messages.
The control request carries application argv and overrides once, with child
placeholders in the server templates; the remote agent rebuilds the canonical
child command before recording or comparing it.

Under the lock, the agent either verifies an existing service or writes an
atomic record and submits `systemd-run --user`. The service supervisor is
started by the user manager, not the SSH process, with its own control-group
lifetime, no restart and automatic unit collection. Its recorded working
directory and selected login environment are fixed at initial creation.
Xpra starts the foreground child immediately, so an interrupted first attach
does not leave an empty session waiting indefinitely. The same metadata probe,
profile assembler and attach/lifecycle machinery serve both session modes.

Disconnect only cancels observation of the persistent service. Xpra's child
exit policy ends the server for any child exit code; the supervisor removes
its matching record, and systemd reaps remaining cgroup members. Boot does not
restore these transient services. Administrative stops, host failure, and
application delegation to another instance are outside the survival guarantee.

## Distribution Boundaries

PyPI receives one normalized pure-Python wheel and one normalized sdist. Both
contain only the package, metadata, license, README, version source, and build
inputs required by their format.
Runtime metadata is static in `pyproject.toml`; `uv.lock` and the maintainer
groups remain outside the public archive and are never published as extras. Clean smoke installs the exact published `ssh-wrapper`
wheel separately and proves that imports do not resolve from the checkout.

GitHub additionally receives one native executable each for amd64 and arm64.
`tools/build_standalone.py` installs the built wheel and the locked
`ssh-wrapper` wheel into a pinned python-build-standalone interpreter, removes
what Elsewindow never uses, and packs the tree with a pinned `scie-jump`, the
same scheme that the Xpra fork uses. The inputs are pinned in
`tools/standalone/inputs.toml`. Equal inputs give equal bytes. The first start
unpacks the tree into `~/.cache/elsewindow/<digest>/`, and later starts run from
there. A start-up hook in every process of that interpreter removes the
launcher's variables before any child can inherit them, holds a shared lock on
its own release, and removes other Elsewindow releases that no process holds and
none started for a week.
The interpreter runs isolated, so the caller's Python environment has no effect.
The executable contains neither Xpra nor system drivers.
`--diagnose` reports the bundled dependency and resource identities, probes
the external `ssh` and `false` commands, and starts the installed Xpra once.

The live harness uses the same distribution boundary: it removes package
source from the payload, installs the standalone executable in the confined
client, and runs the production lifecycle matrix on that executable's own
unpacked interpreter and modules.
