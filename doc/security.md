# Security Model

The user directly selects the SSH authority and remote application argv. The
selected remote account and application are trusted to access everything that
account normally can. Standard OpenSSH configuration, host keys, agents,
ProxyJump configuration, and hardware-token interaction remain trusted input.

One invocation owns one foreground OpenSSH ControlMaster. Every secondary
operation requires its mux socket and is configured so it cannot authenticate
or reconnect independently. OpenSSH forwarding, except the one socket of the opt-in
[`--audio`](#sound), agent sharing, X11 forwarding,
and configured local or remote commands are disabled. Xpra TCP, HTML, SSH
upgrade, Xpra's audio, webcam, printing, file transfer, URL opening,
and automatic reconnection are disabled.

For a [local container](cli.md#local-containers) the authority is your existing access to
Podman, Docker or LXD instead of SSH, and Elsewindow adds none. The groups of Docker and LXD are
equivalent to root on this machine. All data stays in pipes, for
Docker and LXD in their local sockets, and the pixels in [shared memory](cli.md#shared-memory). Elsewindow enters
the container as its root for these purposes only: to wait for its system after a start, to prepare the
account's runtime directory, to create an account after your consent, to
install packages after your consent, to enable linger after your consent, and to open the shared
memory in LXD. The application runs as an ordinary
account, never as root. The container cannot start anything on this machine, but its
application can use the clipboard and notifications like that of any remote host, so a
container isolates less while its windows are shown here.

The shared memory is one new file for each connection. It has no name once both sides have opened it, and
nobody can find it through a directory. Processes of the same account and the root of either side can
reach it, as they can reach the windows' pixels anyway. It carries only pixels from the container to
this machine. The container can write anything into it, so the worst outcome is a wrong picture in its
own windows: Xpra checks every position it reads. The area of Podman and Docker cannot be shortened. LXD needs an
ordinary file, which a hostile container could shorten or enlarge while its session lasts. The former ends its own
client. The latter can fill your runtime directory; use `--no-shared-memory` for a container that you do not
trust that far.
Elsewindow itself never attaches a directory of this machine to a container.

Elsewindow starts a container only if you name a stopped one or an image, and stops only what it
started. It removes only containers that carry the mark of their own session, and stopped temporary ones that an
earlier session of your account marked and a crash of the machine left behind. An option of
[`--container-option`](cli.md#container-options) is your own decision and can take the isolation away, as in the
command of the runtime itself. Its value appears in no message or journal record of Elsewindow.

Application notifications and clipboard synchronization are the reviewed
auxiliary data channels. Notifications are forwarded by default and can expose
remote application titles, message bodies and icons on the local desktop;
notification action/close responses return only through the owned Xpra channel.
The [clipboard policy](cli.md#clipboard) defaults to bidirectional
synchronization. Clipboard data is visible to the trusted remote account and
application; narrow or disable synchronization when the local clipboard may
contain data that should not cross that trust boundary.

Each remote session owns a separate foreground `dbus-daemon` on a private Unix
socket. It never adopts the account's desktop/user bus or forwards arbitrary
D-Bus traffic. The daemon inherits the ordinary heartbeat process group or the
persistent service cgroup and is explicitly reaped by the session supervisor.
Xpra preserves only this supplied bus, does not launch another, and keeps
D-Bus remote control disabled. Concurrent sessions have distinct buses;
persistent reconnects retain the application's original bus.
The bus has no service-activation directories. Elsewindow starts only its owned
portal, GTK backend, and transient permission store; it never activates a host
document portal, mounts a FUSE filesystem, or adopts the user desktop's services.
Portal helpers use in-memory settings and an inert system-bus address, so they
cannot activate host settings, device, or realtime services during startup.
Portal method calls are limited to remote file selection and notifications,
their request cancellation, and D-Bus metadata. Other portal methods, including
OpenURI and the GTK backend's unrelated interfaces, are denied by the private
bus policy. This does not grant local file access or URL opening.
The local Xpra client uses its existing desktop bus to present notifications;
its D-Bus control and bus autolaunch are also disabled.
The current fork's notification presenter requires its client tray helper module.
Elsewindow loads that module but explicitly disables server-side application tray
forwarding and keeps Xpra's own tray icon hidden.

Both targeted clipboard and general [debug logging](cli.md#log-level) can
include sensitive data. Both choices warn; `warning` is the default. Persistent
startup defers early diagnostics until its shared remote identity is known.
The local terminal and journal aggregate four explicitly labeled local/remote
Elsewindow and Xpra sources through the same severity filter. The remote journal
stores only remote sources. Journal readers and administrators
may see clipboard or application data. Use only non-sensitive debugging data.
Journal permissions, rate limits, storage persistence and retention are host
policy; Elsewindow does not modify them. Bounded native-message framing prevents
log text from injecting journal metadata. Missing journald and later delivery
failures produce a warning while terminal output and the bounded remote relay
remain available; neither failure can own application lifetime.

Remote log subscriptions use only existing-master SSH channels. They need no
privileged journal reader and create no TCP listener or persistent log file.
The ordinary remote owner's raw SSH output also uses bounded, nonblocking
queues. A stalled or closed output consumer cannot hold up group shutdown;
unforwarded bytes are reported while native journal processing continues.
Remote IPC directories are private and ownership-checked; observers remove
only their own socket. The local decoder rejects oversized frames, unexpected
metadata, and records for another session, and keeps remote PIDs as explicit
source metadata rather than local process identity. Terminal rendering retains
the source label and shared session ID on every line and strips control characters.
Persistent log IDs are hashes scoped to the remote machine, account and
application, not executable paths or arguments printed in logs. Concurrent
subscribers have separate sockets; closing one does not remove another. Bounded
nonblocking publication prevents a slow or lost observer from controlling the
application lifetime. New connections do not replay disconnected log history.

By default the remote server and application run in one heartbeat-supervised
process group. Normal detach, cancellation, a signal, lease expiry, or master loss
stops the local client first and then terminates only that recorded group and
its private runtime state. The implementation never searches by executable
name and never modifies an unrelated Xpra session. An application that
deliberately escapes its process group can outlive this boundary.

[Persistent mode](cli.md#persistent) explicitly changes that lifetime boundary.
A transient systemd user service owns the supervisor, Xpra and application cgroup. Disconnect,
cancellation and loss of the SSH master stop only local resources. A new
invocation authenticates once and may resume the recorded service; no running
invocation reconnects automatically. Application exit, including failure,
ends Xpra and the service; `Restart=no` prevents accidental relaunch.

Linger is checked on every persistent invocation. When disabled, a controlling
terminal must supply exact `y` or `yes` before Elsewindow attempts to enable
it for the current remote UID. If necessary, fixed `sudo loginctl` runs in a
PTY on the same owned mux. Sudo reads its password directly; Python neither
captures nor stores it. Refusal or lack of a terminal starts no service.
Without recorded persistent state, unavailable prerequisites select an ordinary
session and warn explicitly that disconnecting stops the application. Existing
records and ownership failures prevent that fallback and cannot start a duplicate.
Linger is an account-wide setting, remains enabled after the application exits,
and keeps other user services alive after logout too. There is no
unattended-consent option.

The private runtime registry uses bounded reads, atomic records, no-follow
locks and serialized creation. Resumption validates the service's random
ownership token, systemd invocation, PID/start time and Xpra argv metadata.
An unrelated service or incompatible server/clipboard configuration is never
stopped, replaced or silently adopted. Empty lock files are retained to avoid
split-lock races; active records disappear with their owned service. The
selected account is trusted and can modify its own services and registry.

Public diagnostics are bounded and scrub private SSH runtime paths, QUIC
material paths and control characters.

## Sound

[`--audio`](cli.md#sound) is off by default because it widens what a remote account can do.
The PulseAudio protocol has no useful permissions: whoever reaches the socket can **record
from the microphone**, record what other applications play, and change every device and
volume, for as long as the session is attached. Any process of the remote account can use the
socket, not only the started application, and so can its root.

This holds for a [container](cli.md#local-containers) as well: with `--audio` its applications can hear
the microphone, which the container otherwise keeps from them.

One private Unix socket is forwarded from the remote host to this one, only while a client is
attached. Its remote directory has mode 0700 and belongs to one session. Nothing listens on
TCP, on either host.

- All SSH commands keep `ClearAllForwardings=yes`. Only the request for this one socket, and its
  withdrawal, go without it, because OpenSSH would otherwise drop the request and still report
  success. That command reads no SSH configuration file (`-F none`), so forwardings that your
  own configuration names for the host are not requested along with it, and like every other one it
  can use only the running master.
- The status of `ssh` is not trusted: the remote host must find a listening socket of its own
  account.
- A container has no SSH. A helper in it, run as the application's account, owns the socket and carries its
  connections through one `exec` channel. Elsewindow checks every frame of it: the number of
  connections and the data on the way are limited, and a violation ends the sound, not the session.
  The helper can reach nothing here but the sound server.
- The local end is a relay inside Elsewindow. It adds the credentials of your account to the data,
  as a local application does. The PulseAudio cookie is neither read, copied nor logged.
- At the end the forwarding is withdrawn and the session's own files are removed. After a lost
  connection a dead socket can remain until the session's own server ends, or the next connection
  replaces it. A connection never removes the socket of a newer one.

## QUIC Transport

The default SSH transport opens no network listener. `--transport=quic`
deliberately adds one: a UDP port of the remote Xpra server, reachable from
every address of the remote host unless `--quic-bind` restricts it. Before
authentication that port exposes the upstream Xpra QUIC stack, aioquic, TLS 1.3,
HTTP/3 and WebTransport to the network. Elsewindow reduces that surface and binds its trust to SSH:

- SSH stays the only authentication of the operator. The client takes the
  remote host's UDP address from its own OpenSSH configuration or
  `--quic-host`, never from the remote host.
- Each listener has its own ECDSA P-256 key, generated on the remote host in a
  private runtime directory and never copied. The client receives the
  self-signed certificate over the authenticated master and accepts only that
  certificate, for a reserved `.invalid` name that public CAs never issue. A
  persistent resume also requires the certificate digest recorded when the
  service started.
- Xpra's global QUIC authenticator reads a one-time 256-bit secret that the
  client generates for each attach and sends over the master's standard input,
  never in a command line, log or journal. A listener holds at most one pending
  secret; a newer attach replaces it, so a stale secret of an attach that lost
  its SSH master stops working at once, and each attach removes only its own
  secret. The secret exists only while one attach is pending; without it
  nobody can authenticate. The client removes it when
  the attach is confirmed or fails, and the owning remote process removes a
  stale one after two minutes. Its local copy is a mode-`0600` file in a
  private directory removed with the session.
- The Xpra HTTP pages and info scripts are disabled, so nothing about the
  session, its user or its windows is served before authentication. Stateless
  retry makes a client prove its address before the server keeps state.
- The hardened Xpra server hides its file descriptors even from its own
  account, so Elsewindow checks the kernel's socket table instead: before it
  attaches, the remote account's UDP sockets on the listener's port must be
  exactly the planned addresses. The server command, verified through its
  session metadata, binds no TCP port; binds that a remote `xpra.conf` adds
  are outside this check, as they were before QUIC. Ports outside 1025-32767
  and the system Xpra port 14500 are refused.
- The ordinary heartbeat owner or the persistent service owns the listener and
  its material, so they end with the session; no listener outlives its server.
  Each owner removes its key as soon as it is asked to stop, and the next QUIC
  session removes material whose recorded owner died without cleanup.
- A persistent session started with QUIC keeps its listener open for the
  application's whole lifetime, also while no client is attached and when it
  is resumed over SSH. Only the pending secret protects it in between.

Xpra's listener also accepts sessions over WebTransport, and no Xpra option
disables that. They need the same one-time secret as every other QUIC session. In Xpra
releases of the fork before `8.0-r44374-6` such a request from an unauthenticated
peer could raise errors in the server, and once a live test saw the server
crash after one; do not open a QUIC listener with them.

A QUIC failure, including an unreachable port, a certificate mismatch or a
rejected secret, is an error. Elsewindow never falls back to SSH silently.
QUIC changes only the data path: control commands, logs, the heartbeat and
persistent operations remain on the owned master, and loss of the master still
ends an ordinary session.

Explicit application variables travel as inert JSON over the owned SSH channels.
They are applied only when spawning the application, after the owned desktop
helpers start. Session display, runtime-directory, D-Bus, and Elsewindow variables
cannot be overridden. Names, types, entry count, and byte limits are checked on
both peers. Persistent resumes require the recorded variable set without
changing or replacing the running process. Fixed diagnostics do not print the
values; the selected accounts can inspect them in command payloads and private
persistent state.

The standalone Xpra and Elsewindow executables carry their own Python and every
Python package. No module of the system Python is loaded into them, and
Elsewindow removes inherited `PYTHONHOME` and `PYTHONPATH` before it starts Xpra.
Both unpack once into the account's own `~/.cache/`; the local and remote
accounts remain trusted to control their executables, caches, and
installed-file metadata. Elsewindow starts Xpra only from its
[one directory](cli.md#directories) on each host and never searches `PATH` for it. Native libraries, GPU drivers, GTK, and the desktop
helpers' system Python remain distribution-owned.

The local Xpra client runs with `--seccomp=default`: Xpra restricts the system calls of
the threads that parse and decode data from the remote host. This limits the damage of
a decoder defect, and does not make an untrusted remote host safe.

Maintainer environments beneath `.venvs/` are scoped to the local machine and
UID. The namespace uses HMAC-SHA-256 with a fixed application-specific key,
following the
[systemd machine-ID guidance](https://www.freedesktop.org/software/systemd/man/latest/machine-id.html).
Neither the raw `/etc/machine-id` value nor a substring is placed in directory
names or diagnostics. Missing, invalid, or uninitialized IDs fail closed.

The [diagnostic command](cli.md#informational-commands) performs no SSH
connection. It reports only public versions, SHA-256 digests of packaged
profiles, the Linux platform decision,
resolved local prerequisite commands and missing packages. It starts an installed Xpra for its
version and the system Python for the optional features. A missing command is emitted with
the stable `elsewindow: missing_dependency:` prefix.

At the start of a session Elsewindow may change [Xpra on both
hosts](cli.md#xpra-on-both-hosts). Only the fork's public GitHub releases are a
source. The client accepts a release whose marker, tag, target commit and version
agree and whose tag points directly at that commit. It passes the exact address, size
and SHA-256 digest of one file to each host, over the owned master to the remote
one. A host downloads only over verified HTTPS from GitHub's own names, also after a
redirect, and publishes nothing with another digest. An installed file is compared with
the digests in its own manifest at every start, which finds damage, not a forgery. The fork does not sign its
executables, so this trust ends at GitHub's release state. An unsupported system is
refused before any request.

The download is written with the account's own rights beside its destination and
replaces it atomically once both hosts are ready, and never after the client has
stopped waiting for it. A file that is not the wanted
release is replaced without a question, whatever it is; the directory options exist
for accounts that keep something else there. A link is replaced, not followed.

Only APT runs as root, and only after `y` or `yes` in the controlling terminal; there
is no unattended confirmation. Elsewindow calls fixed `/usr/bin/sudo` with a metadata
update and an installation with `--no-remove`. Package names come from its own fixed
list: a remote host can only say which of them it lacks. Before the question
`sudo --non-interactive --list` tells whether the account may install them; it runs nothing
and asks for no password, but `sudo` can log the refusal. `sudo` reads a password from
the terminal itself, on the remote host through the owned master. Elsewindow adds no
APT source and never removes a package.

`GITHUB_TOKEN` is an optional environment input that raises the API request limit.
The client sends it to `api.github.com` alone, also after a redirect, and never to the remote host.

Before the remote file changes, the account's persistent sessions that run from it
are stopped through their verified user services, without `--xpra-upgrade` only after
consent in the terminal. Such a service that does not match its record stops the update
instead.

Project container contexts and fixtures cross stdin/stdout only through the
validated bounded tar helper. Bind mounts, named data volumes, and `podman cp`
are outside the project contract.

Every rootless runtime container uses an explicit bounded subordinate-ID
range. Governance, live client, and live target policies use 2,048 IDs, which
covers the highest consumed application UID 1001. The Ubuntu target moves the
OpenSSH privilege-separation account from legacy `nogroup` GID 65534 to the
dedicated `_ssh` GID before execution, avoiding an unjustified full-range
allocation. Provisioning hosts and release-image verification use 4,096 IDs. Unbounded
`auto`, `keep-id`, `nomap`, and `--userns=host` are forbidden.

The live target runs systemd as PID 1 and adds only `SETPCAP` to its prior
capability set so system services can reduce their own capability boundaries.
It still excludes `SYS_ADMIN`, privileged mode and host namespaces. Its journal
records SSH authentication, and the auxiliary SSH socket
activation is masked so only the explicit test resources are started.
