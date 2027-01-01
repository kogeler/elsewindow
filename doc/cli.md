# CLI Reference

This is the complete reference for the public `elsewindow` command. The
installed console command, repository launcher, `python -m elsewindow`, and
standalone executables accept the same options. See
[Getting started](getting-started.md) for installation and the
[Xpra guide](xpra.md) for runtime requirements,
ownership, and troubleshooting.

## Invocation

Choose one SSH host or one [local container](#local-containers), then put the remote
executable and its arguments after `--`:

```bash
elsewindow [OPTIONS] --ssh-alias ALIAS -- APP [ARG ...]
elsewindow [OPTIONS] --host HOST --user USER [--port PORT] -- APP [ARG ...]
elsewindow [OPTIONS] --podman CONTAINER [--user USER] -- APP [ARG ...]
elsewindow [OPTIONS] --lxc CONTAINER [--user USER] -- APP [ARG ...]
```

For a container, "remote host" in this reference means the container.

All Elsewindow options go before the application. Values after `--` belong to
the application, even when they look like Elsewindow flags. Quote arguments
containing whitespace in the local shell. Argument boundaries and empty
arguments are preserved; the application is passed as argv, not as an
operator-supplied shell script.

The executable must be nonempty. The complete application argv is limited to
256 items and 16,384 UTF-8 bytes in total; NUL bytes are rejected. Executables
without a slash are resolved on the remote `PATH`; paths with a slash refer
to the remote host, not the client. Use an application mode that stays in the
foreground instead of delegating to an existing instance.

## All Options

`disabled` means that the flag is absent. `—` means there is no default value
or no alias. The option inventory, defaults, aliases, and allowed choice tables
are checked against the current CLI parser by the test suite.

| Option | Environment alias | Default | Description |
|---|---|---|---|
| `-h`, `--help` | — | — | Print help and exit without starting a session. |
| `--version` | — | — | Print the Elsewindow version and exit. |
| `--diagnose` | — | disabled | Report packaged identities and local prerequisites without connecting. |
| `--ssh-alias` | `ELSEWINDOW_SSH_ALIAS` | — | Select a trusted OpenSSH host alias. |
| `--host` | `ELSEWINDOW_HOST` | — | Select a direct remote hostname or IP address; requires `--user`. |
| `--podman` | `ELSEWINDOW_PODMAN` | — | Select a running [local Podman container](#local-containers) instead of an SSH host. |
| `--lxc` | `ELSEWINDOW_LXC` | — | Select a running [local LXD container](#local-containers) instead of an SSH host. |
| `--user` | `ELSEWINDOW_USER` | — | Select the remote login user for `--host`, or the account inside a container. |
| `--port` | `ELSEWINDOW_PORT` | `22` | Select the direct SSH port; alias ports come from OpenSSH configuration. |
| `--env` | `ELSEWINDOW_ENV` | — | Set an application variable with `NAME=VALUE`, or copy a named local variable; repeat as needed. |
| `--encoding-profile` | `ELSEWINDOW_ENCODING_PROFILE` | `rgb` | Select a reviewed pixel transport profile. A container with [shared memory](#shared-memory) needs none. |
| `--network-profile` | `ELSEWINDOW_NETWORK_PROFILE` | `gigabit_lan` | Select the attaching client's quality and network policy. |
| `--clipboard` | `ELSEWINDOW_CLIPBOARD` | `both` | Select clipboard synchronization on both peers. |
| `--transport` | `ELSEWINDOW_TRANSPORT` | `ssh` | Select the Xpra data transport: the owned SSH master or a QUIC listener. |
| `--quic-ports` | `ELSEWINDOW_QUIC_PORTS` | `14600-14615` | Select the remote UDP ports a new QUIC listener tries in order. |
| `--quic-bind` | `ELSEWINDOW_QUIC_BIND` | — | Restrict a new QUIC listener to literal remote addresses; repeat as needed. Without it, every IPv4 and IPv6 address. |
| `--quic-host` | `ELSEWINDOW_QUIC_HOST` | — | Select the host the client reaches over QUIC instead of the SSH host or alias `HostName`. |
| `--audio`, `--no-audio` | `ELSEWINDOW_AUDIO` | disabled | [Play the application's sound](#sound) here. Gives the remote account the whole local sound server, including the microphone. |
| `--shared-memory`, `--no-shared-memory` | `ELSEWINDOW_SHARED_MEMORY` | enabled | Pass the pixels of a local container through [shared memory](#shared-memory). Without effect for an SSH host. |
| `--client-xpra-dir` | `ELSEWINDOW_CLIENT_XPRA_DIR` | `~/.local/bin` | [Directory](#directories) of the standalone Xpra on the client. |
| `--server-xpra-dir` | `ELSEWINDOW_SERVER_XPRA_DIR` | `~/.local/bin` | [Directory](#directories) of the standalone Xpra on the remote host. |
| `--xpra-upgrade` | `ELSEWINDOW_XPRA_UPGRADE` | — | Put the newest Xpra release, or the one named by the value, [on both hosts](#releases-and-updates). |
| `--persistent`, `--no-persistent` | `ELSEWINDOW_PERSISTENT` | disabled | Keep the remote application after disconnect and resume it by argv. |
| `--log-level` | `ELSEWINDOW_LOG_LEVEL` | `warning` | Select one Elsewindow/Xpra logging policy on both hosts and for local terminal output. |
| `--connect-timeout` | `ELSEWINDOW_CONNECT_TIMEOUT` | `120` s | Limit startup of the owned SSH master, including authentication. |
| `--ready-timeout` | `ELSEWINDOW_READY_TIMEOUT` | `45` s | Limit waiting for the owned remote Xpra session to become ready. |
| `--probe-timeout` | `ELSEWINDOW_PROBE_TIMEOUT` | `8` s | Limit an individual remote session-metadata readiness probe. |
| `--poll-interval` | `ELSEWINDOW_POLL_INTERVAL` | `1` s | Set the readiness and persistent-service observation interval. |
| `--heartbeat-interval` | `ELSEWINDOW_HEARTBEAT_INTERVAL` | `10` s | Set the ordinary session's ownership-heartbeat interval. |
| `--lease-timeout` | `ELSEWINDOW_LEASE_TIMEOUT` | `45` s | Set how long an ordinary remote supervisor may wait without a valid heartbeat. |
| `--cleanup-grace` | `ELSEWINDOW_CLEANUP_GRACE` | `5` s | Allow graceful termination of the ordinary remote process group before forced cleanup. |

## Environment Aliases

Elsewindow reads no configuration file. Every option except the three commands
(`--help`, `--version`, and `--diagnose`) can instead come from its environment alias: `ELSEWINDOW_` followed by the long option name in
upper case, with dashes replaced by underscores. An explicit option always
wins over its alias, and the alias wins over the built-in default:

```bash
export ELSEWINDOW_SSH_ALIAS=workstation ELSEWINDOW_ENCODING_PROFILE=h264
elsewindow -- xterm
elsewindow --encoding-profile rgb -- xterm
```

An alias is validated exactly like its option, while the command line is
parsed: an invalid value, including an empty one, is an error that names the
variable and the reason. A set alias is never treated as absent. `--help` also
describes the alias rule.

- `ELSEWINDOW_PERSISTENT` accepts `true`, `yes`, or `1` and `false`, `no`, or
  `0`. `--persistent` and `--no-persistent` override it.
- `ELSEWINDOW_ENV` holds one `--env` entry per line, separated by a single
  newline, so its values cannot contain newlines. Any `--env` option replaces
  the whole alias instead of adding to it.
- `ELSEWINDOW_QUIC_BIND` holds one or more `--quic-bind` addresses separated
  by commas. Any `--quic-bind` option replaces the whole alias.
- The remote host is replaced as a whole: if `--ssh-alias`, `--host`, `--podman` or
  `--lxc` is given, the aliases of these four, `--user`, `--port`,
  `--quic-host`, `--quic-bind`, and `--server-xpra-dir` are ignored without
  validation, so an exported account, address, or directory for one host never
  applies to another. Any other option of
  this group replaces only its own alias.
- `--diagnose` does not read the aliases of those options,
  `ELSEWINDOW_ENV`, or `ELSEWINDOW_XPRA_UPGRADE`, so an exported session alias, even an invalid one, does not
  block it.

## Application Environment

Repeat `--env NAME=VALUE` to set variables for the remote application, or use
`--env NAME` to copy an existing local variable before opening SSH:

```bash
elsewindow --ssh-alias workstation \
  --env APP_MODE=debug --env 'APP_LABEL=one two' --env LANG -- xterm
```

`--env NAME=` sets an empty value. An unset local name is an error. Repeated
names use the last assignment; names are case-sensitive and must match
`[A-Za-z_][A-Za-z0-9_]*`. Values preserve whitespace, newlines, equals signs, and
Unicode. The local shell's normal quoting applies; Elsewindow does not expand
variables or execute shell syntax remotely. Options after `--` remain application
arguments.

The overrides affect only the application and its descendants. They supplement
its remote environment without changing SSH, Xpra, the supervisor, or desktop
helpers. `PATH` also controls remote lookup of an executable without a slash.
`DISPLAY`, `WAYLAND_DISPLAY`, `XDG_RUNTIME_DIR`, and names beginning with `DBUS_`
or `ELSEWINDOW_` are reserved for the owned session. Up to 128 variables and
8,192 UTF-8 bytes are accepted, counting each name, value, equals sign, and
terminating NUL; NUL bytes inside values are invalid.

For `--persistent`, the initial explicit variable set is part of the recorded
launch configuration. Reconnect with the same names and values; their order does
not matter. Changing or omitting a recorded override produces
`persistent_environment_mismatch`. Exit the application before starting it with
different values. The session key remains based on the resolved application argv.
Diagnosis cannot be combined with `--env`.

## Informational Commands

`-h` / `--help` prints the accepted syntax. `--version` prints the version
resolved from the packaged version authority. Neither requires an authority
or application, and neither opens SSH.

`--diagnose` reports the Elsewindow and installed `ssh-wrapper` identities,
SHA-256 digests of the packaged YAML and remote-helper sources, Linux support,
resolution of local commands, and the missing system packages of the client. It
names the release of the local Xpra and starts it once; a missing Xpra is no
failure, because the next session installs it. `--diagnose` itself changes nothing.
It exits with status 1 if these checks fail, otherwise 0.
It does not validate GPU rendering or inspect the remote host.
Run it without a session authority or application:

```bash
elsewindow --diagnose
```

## Xpra On Both Hosts

A session always runs one release of the maintained fork's standalone Xpra on
both hosts. After the SSH login, and before anything else, Elsewindow checks both
of them and provides what is missing. It supports Debian 13 and Ubuntu 26.04 on
amd64 and arm64, and the two hosts may differ in both.

### Releases And Updates

| Both hosts have | Without `--xpra-upgrade` | With `--xpra-upgrade` | With `--xpra-upgrade=VERSION` |
|---|---|---|---|
| the same release | nothing changes, GitHub is not asked | the newest release | that release |
| different releases, or one has none | the newest release | the newest release | that release |

`VERSION` is a release of the fork such as `8.0-r44374-7`, or its exact tag. Put the
option before the `--` that starts the application. The alias
`ELSEWINDOW_XPRA_UPGRADE` takes `latest`, `off` or a version, and
`--xpra-upgrade=off` overrides an exported one; exporting `latest` asks
GitHub at every start and updates both hosts whenever the fork publishes a release.
The newest release is the one with the highest version. The fork keeps only its newest releases, so an old version may not exist any more.

Elsewindow reads the release from the file itself, without starting it, and compares
its parts with the digests that the file carries. Files for
equal systems must also have equal SHA-256 digests. A damaged file, a build for
another system, and any other program in this place count as a missing Xpra **and are
replaced**.

The client asks the GitHub API once for the release. Each host then downloads its own
build, about 80 MB, from `github.com` and compares its size and SHA-256 digest with
the release. Only when both hosts are ready are the files replaced, each in one step;
a failed download changes neither host. A download that fails because of the
network is repeated up to four times within half a minute, and so is a request to the API. If the anonymous request limit of the GitHub
API is used up, set `GITHUB_TOKEN`: the client sends it to `api.github.com` only.

Replacing the remote file **stops the account's running
[persistent sessions](#persistent) that use it, together with their applications**.
What happens then depends on how the replacement came about:

- With `--xpra-upgrade` it is your request: the sessions are stopped and named. Save
  your work first.
- Without it, when the releases differ or one is missing, Elsewindow names the
  sessions and asks in the terminal whether to update both hosts. After `y` or `yes` it
  does. After another answer, or without a terminal, the remote Xpra and its sessions
  stay, and Elsewindow tries to connect with different releases, which is **not
  guaranteed to work**. A client without a usable Xpra gets the newest release then. A
  remote host without one ends the start with `xpra_update_declined`.
- When no persistent session uses the file, both hosts are updated without a question.

Ordinary sessions of other clients keep running on the old release.

### Directories

The file is `xpra` in `~/.local/bin` of the local and of the remote account.
`--client-xpra-dir` and `--server-xpra-dir` select another directory on either host;
Elsewindow creates it when needed. A directory is an absolute path or starts with
`~/`, which the host itself resolves. It must not contain spaces, other special
characters, or `..`. Quote a `~` for the server, because your own shell expands it otherwise:

```bash
elsewindow --ssh-alias workstation --server-xpra-dir '~/tools' -- xterm
```

The account must be able to write there. `PATH` is not searched, so another Xpra on
the host, such as a system package, is never used, changed, or removed. The first
start of a new release unpacks it into `~/.cache/xpra/`, which can take a few seconds.

### System Packages

The fork's build uses GTK, OpenGL, codecs, and other libraries of the system.
Elsewindow compares the installed packages with its list for the host's role, client
or server, and its architecture:

- **Required packages are missing.** Elsewindow shows them and asks in the terminal
  whether to install them. After `y` or `yes` it runs `apt-get update` and
  `apt-get install` on that host through `sudo`, which may ask for a password.
  Without a terminal or after another answer the session ends with
  `xpra_packages_missing` and the complete command.
- **Only optional packages are missing.** They are offered together with an
  installation or update of Xpra, not at every start; [`--audio`](#sound) alone always asks for
  its own one. Without them the session runs,
  and the [affected features](#optional-desktop-features) are disabled.

Elsewindow asks only when the account can install packages. Without `sudo`, or if the account
may not use it, you get the complete command for the administrator at once. The `sudo` of
Ubuntu 26.04 tells whether the account has that right. The one of Debian does not tell before
it gets a password; there the account has to be in the group `sudo` or `admin`, or
to have a rule without a password.

APT can only add packages here: an installation that would remove one is refused.
Elsewindow adds no package sources and removes nothing.

## SSH Authority

`--ssh-alias ALIAS` uses a trusted OpenSSH configuration entry, including its
user, port, identity, host-key policy, and supported authentication setup.
Do not combine it with `--host`, `--user`, or a direct port override. Configure
an alias's port in OpenSSH itself.

Alternatively, use `--host HOST --user USER`. The host is a hostname or IP
address, not an SSH URI or a combined `user@host` string. `--port PORT` accepts
an integer from 1 through 65,535 and defaults to 22 in direct mode. IPv6
addresses must be unbracketed.

```bash
elsewindow --ssh-alias workstation -- xterm
elsewindow --host host.example --user desktop-user --port 2222 -- xterm
```

Both forms perform one deliberate authentication and use only channels backed
by the owned master; only the opt-in [QUIC transport](#data-transport) carries
the Xpra data stream outside it. They never reconnect automatically after
master loss.
See the [security model](security.md) for the fixed SSH isolation policy.

## Local Containers

`--podman CONTAINER` and `--lxc CONTAINER` run an application of a container on this
machine and show its windows here. The container must exist and run already; Elsewindow
neither creates, starts nor stops it. It needs no SSH server, open port, shared socket, or
mounted directory:

```bash
elsewindow --podman toolbox --user app -- xterm
elsewindow --lxc workstation --user app -- xterm
```

- **Runtimes.** `--podman` uses the `podman` command of your account, so a rootless
  container must be your own. `--lxc` uses LXD's `lxc` command, for which your account
  needs access to LXD, usually the `lxd` group. That access is equivalent to root on this
  machine, with or without Elsewindow. Classic LXC (`lxc-attach`), Incus, LXD remotes and
  remote Podman services are not supported.
- **System.** The container runs Debian 13 or Ubuntu 26.04, like any
  [remote host](#xpra-on-both-hosts), and gets the same Xpra release as this machine.
  It downloads its own build and therefore needs network access for the first start and for
  updates, but not for later sessions.
- **Account.** `--user` names an account of the container. Without it, Podman's
  configured user of the container applies, and root for LXD. Root is refused with
  `container_account_required`, because Xpra treats a server of root as a system service.
  The message names the ordinary accounts of the container and the command that creates
  one.
- **Packages.** Elsewindow asks before it installs [missing packages](#system-packages),
  as for any host, and does that as the container's root, without `sudo`. A bare container
  often lacks `python3` too, which is a question of its own before. The packages are lost
  when the container is created anew from its image.
- **Changes.** Apart from these packages and Xpra, a session creates only the private
  directory `/run/elsewindow/UID`, which serves as `XDG_RUNTIME_DIR` of the application. An LXD
  container also gets a device for a moment at the start, for the [shared memory](#shared-memory).
- **Persistence.** [`--persistent`](#persistent) needs a systemd user manager in the
  container. LXD containers usually run systemd. Most Podman containers do not; there the
  session warns and becomes an ordinary one.
- **Transport.** The pixels go through [shared memory](#shared-memory), everything else
  through the standard streams of `podman exec` or `lxc exec`. `--transport=quic` and `--port`
  are refused.

[`--audio`](#sound) works here as with an SSH host. These errors belong to containers alone:

| Code | Meaning |
|---|---|
| `container_unavailable` | The container does not exist or run, or your account cannot use its runtime. |
| `container_account_missing` | The container has no such account. |
| `container_account_required` | Root was selected, which cannot run applications here. |
| `container_failed` | The container runs, but did not answer in time or could not prepare the session. |

If the container stops, the session ends with `connection_lost`.

### Shared Memory

The container and your desktop are on the same machine, so its windows need no network encoding. By
default Xpra in the container puts the finished pixels into memory that both sides share, and
the local Xpra draws them from there. Nothing is compressed, and the picture is exact. In a test
with a changing 4K window this took less than half of the CPU time of the compressed way.

**No encoding profile applies then**, not even an explicit `--encoding-profile h264`.
`--no-shared-memory` turns shared memory off, and the pixels go through the `exec` channel as the
[encoding profile](#encoding-profile) says. The same happens, with a warning, if shared memory is not
available, for example because a restricted LXD project forbids disk devices.

Each attached session takes 256 MB of memory. Of this machine the container gets only this area, which
holds nothing but the pixels of its own windows:

- **Podman** receives it as an open file. The configuration of the container does not change.
- **LXD** has no such way. Elsewindow attaches one file, never a directory, as a disk device named
  `elsewindow-` and a random number. As soon as a process in the container has opened the file, before a
  window appears, the device and the file's name are removed; an open file works without them.

The device is removed even if Elsewindow is killed at that moment. Only a power failure just then can leave
it in the container's configuration. It does not keep the container from starting, and the next
session removes it. If LXD refuses the removal, a warning names the command for it.

The [architecture](architecture.md#shared-memory-of-the-pixels) and the
[security model](security.md) explain the details.

## Profiles And Clipboard

Only reviewed profiles are selectable. There are no public switches for an
Xpra backend, display, session name, title, individual encoder, decoder,
colorspace converter, pixel format, or renderer. Those choices come from the
packaged profile configuration; the remote backend is always Wayland.

Custom application cursors, vertical and horizontal mouse-wheel forwarding,
keyboard-state synchronization, and modal-window handling are enabled by
default in both session lifetime modes, as are remote application notifications.
The local desktop's notification service presents them; its do-not-disturb,
permissions, and visibility policies still apply. DPI is detected instead of forced to
a fixed value. Client scaling is allowed but starts at 1:1; there is no automatic
zoom or extra Elsewindow CLI switch for these ordinary GUI features. See the
[minimal-base review](xpra.md#minimal-base-review) for the retained restrictions.

### Encoding Profile

`--encoding-profile PROFILE` selects the pixel transport used by both peers.
The default is `rgb`. It applies to SSH hosts, and to a local container only without
[shared memory](#shared-memory).

<!-- BEGIN GENERATED XPRA ENCODING PROFILES -->
| CLI value | Canonical transport and policy |
|---|---|
| `rgb` | `rgb.strict` |
| `h264` | `h264.adaptive-alpha` |
<!-- END GENERATED XPRA ENCODING PROFILES -->

The strict RGB policy disables video codecs and CSC. The client paints its windows with
OpenGL (`rgb.strict-opengl`) when the local `xpra opengl` check finds a working GPU, and
without it otherwise. Its pixels are exact, and fast lz4 compression reduces the data and the CPU
load of the transport. A large window with many pictures still needs far more bandwidth
than H.264. The adaptive-alpha H.264 policy selects native libva H.264,
server-side libyuv, and native client OpenGL while retaining the canonical
alpha-capable and lossless alternatives declared by the fork.

H.264 requires usable DRM render nodes and hardware-specific VA-API drivers
on both hosts. Before SSH startup, Elsewindow checks the public local
`xpra opengl` result. Missing local acceleration selects the RGB client profile;
an inaccessible remote render device selects RGB on both peers. The fork's Xpra
builds for arm64 have no hardware video, so a local arm64 host selects RGB for the
client and a remote one for both peers, even with a render device. Each fallback
warns, with driver/package guidance where a driver can help, and does not install
anything. Detailed codec, alpha, GPU, and application acceptance
belongs to the [maintained fork](xpra.md#why-the-maintained-xpra-fork-is-required).

### Network Profile

`--network-profile PROFILE` selects the attaching client's minimum quality,
minimum speed, auto-refresh delay, refresh rate, and bandwidth limit.
The default is `gigabit_lan`.
The complete table is checked against the packaged YAML mirror:

<!-- BEGIN GENERATED XPRA NETWORK PROFILES -->
| Profile | Minimum quality | Minimum speed | Auto refresh | Refresh rate | Bandwidth limit |
|---|---:|---:|---:|---:|---:|
| `gigabit_lan` (default) | 90 | 90 | 0.10 s | 60 Hz | unlimited (`0`) |
| `fast_wired` | 82 | 80 | 0.20 s | 60 Hz | 50 Mbps |
| `mobile_5g` | 78 | 75 | 0.30 s | 45 Hz | 25 Mbps |
| `mobile_4g` | 68 | 70 | 0.45 s | 30 Hz | 8 Mbps |
| `power_saving` | 72 | 70 | 0.50 s | 30 Hz | 8 Mbps |
<!-- END GENERATED XPRA NETWORK PROFILES -->

A persistent session may be resumed with a different network profile because
this option affects only the new local client.

### Clipboard

`--clipboard POLICY` applies the clipboard policy explicitly to both Xpra
peers. The default is bidirectional `both`.

| Value | Synchronization |
|---|---|
| `off` | Disabled on the local client and remote server. |
| `to-server` | Local client to remote server only. |
| `both` | Bidirectional. |

Clipboard contents cross the owned SSH mux as Xpra protocol data, or the TLS
QUIC connection with `--transport=quic`; no forwarding socket is opened. Use a
narrower policy when data must not cross that trust boundary. See the [security model](security.md) and
[clipboard logging](#log-level) before debugging with sensitive data.

```bash
elsewindow --ssh-alias workstation --encoding-profile h264 \
  --network-profile mobile_5g --clipboard=to-server \
  -- /opt/application/bin/application
```

## Data Transport

SSH always authenticates the session, starts and supervises the remote
server, and carries control commands, logs, the heartbeat and the persistent
service operations. The transport only selects how the Xpra data stream,
including pixels, input, clipboard and notifications, travels.

### Transport

`--transport TRANSPORT` selects the Xpra data path. The default is `ssh`.

| Value | Xpra data path |
|---|---|
| `ssh` | A channel of the owned SSH master to the remote Xpra Unix socket. The remote host opens no network listener. |
| `quic` | A QUIC connection (UDP, TLS 1.3) to a UDP listener of the remote Xpra server, trusted through the owned SSH master. |

QUIC is opt-in. A failed QUIC connection is an error; Elsewindow never falls
back to SSH silently. Choose `--transport=ssh` explicitly instead.

```bash
elsewindow --transport quic --ssh-alias workstation -- xterm
```

### QUIC Listener

The Xpra build contains its own QUIC stack. The remote host also needs
`/usr/bin/openssl`, one of the [required packages](#system-packages), to create
the listener's certificate. Elsewindow checks it before
starting the server and names the package when it is missing.

Each new QUIC session starts its own listener on the remote host:

- **Port.** The listener takes the first free UDP port of `--quic-ports`,
  `14600-14615` by default, so the range can be opened in a firewall in
  advance. The value is `PORT` or `FIRST-LAST` within 1025-32767, below the
  Linux ephemeral port range, with at most 64 ports. Port 14500, used by the
  system Xpra service, is refused. Ports that are already bound are skipped.
  When a port is taken by another socket between that check and the bind, the
  next port is tried; concurrent sessions therefore use different ports. When
  every port of the range is in use, the session fails with
  `quic_ports_exhausted`. Any other bind failure is not retried and fails with
  `quic_listener_failed` and the server's diagnostic.
- **Addresses.** By default the listener accepts every IPv4 and IPv6 address of
  the remote host: one dual-stack `[::]` socket, separate `0.0.0.0` and `[::]`
  sockets when the host sets `net.ipv6.bindv6only=1`, or `0.0.0.0` alone when
  the host has no IPv6. Repeat `--quic-bind ADDRESS` to listen only on literal
  addresses instead; all of them use the same port. Up to 8 unicast addresses
  without an IPv6 scope are accepted, each once. Before the server starts, the
  remote host must be able to listen on each of them, and no wildcard may cover
  another one (`[::]` covers IPv4 too unless `bindv6only=1`); otherwise the
  session fails with `quic_bind_unavailable`.
- **Client host.** The client connects to `--quic-host` when it is given.
  Otherwise it connects to the `HostName` that OpenSSH resolves for the SSH
  target (`ssh -G`, which does not connect), for `--ssh-alias` and `--host`
  alike, because OpenSSH configuration applies to both. A target that OpenSSH
  reaches through `ProxyJump` or `ProxyCommand`, or whose `HostName` is not a
  plain unscoped address or name, requires `--quic-host`; otherwise the
  session fails with `quic_host_required` before authenticating.

The listener is protected in three ways:

- **Pinned certificate.** The remote host generates a new ECDSA P-256 key and
  self-signed certificate for each listener; the key never leaves it. The
  client receives the certificate over the authenticated SSH master and
  accepts only that certificate, for a fixed `.invalid` server name. Its
  validity starts in 2000, so clock differences between the hosts never reject
  it.
- **One-time secret.** For each attach, the client generates a new 256-bit
  secret and sends it to the remote listener over the SSH master, never in a
  command line. A listener holds one pending secret: a newer attach to the
  same persistent session replaces it, as Xpra's newest client replaces an
  older one, so an attach cut off with its SSH connection never blocks the
  next one. The secret is removed as soon as `xpra info` lists the new client
  or the attach fails, and at the latest after two minutes. Without a pending
  secret, nobody can authenticate.
- **No anonymous services.** The Xpra HTTP pages and info scripts are
  disabled on the QUIC port.

Before it attaches, Elsewindow requires the remote account's UDP sockets on the
listener's port to be exactly the planned addresses; the verified server
command binds no TCP port. QUIC keepalive packets travel every 10 seconds, so
an idle session is not closed. Waiting for the attach to be listed uses
`--ready-timeout`, `--probe-timeout` for each `xpra info` query, and
`--poll-interval` between queries.

QUIC needs UDP from the client to the selected remote port, through every
firewall and NAT between the hosts. If the client cannot complete the QUIC
handshake, the session fails with `quic_unreachable`, naming the host and
port: open the port or use `--transport=ssh`.

Over a link slower than the application draws, Xpra skips outdated window
updates and sends the newest one, so the picture catches up when drawing
stops.

Use the fork's Xpra `8.0-r44374-7` or newer on both hosts for QUIC.
With `8.0-r44374-6` the client now and then ends a working session 20 seconds
after it connected. Before that release a request from an unauthenticated peer
could disturb the server, and unsent updates piled up in its memory. An older
release that both hosts have stays in use until you pass
[`--xpra-upgrade`](#releases-and-updates).

`--quic-ports`, `--quic-bind`, and `--quic-host` are validated with
`--transport=ssh` too, but are not used then, so globally exported aliases do
not get in the way of SSH sessions.

A [persistent](#persistent) session keeps the transport it was started with:

- A session started with `--transport=quic` keeps its listener, port and
  certificate until the application exits, also while no client is attached.
  Resume it with either transport; each QUIC attach gets a new one-time secret,
  and the certificate must match the one recorded when the session started.
  The QUIC ports and addresses of a resumed session are those it was started
  with: Elsewindow warns when `--quic-bind` or `--quic-ports` differ, and when
  an SSH attach leaves the listener open.
- A session started with `--transport=ssh` has no listener and cannot gain
  one, so resuming it with `--transport=quic` fails with
  `quic_transport_mismatch`. Resume it with `--transport=ssh`, or exit the
  application first.
- When a new service cannot bring its listener up, the client reports
  `quic_ports_exhausted` or `quic_listener_failed`, as for an ordinary
  session.

See the [security model](security.md#quic-transport) for the exposed network
surface.

## Sound

`--audio` lets the remote application play into the PipeWire or PulseAudio server of
this desktop. It is off by default:

```bash
elsewindow --ssh-alias workstation --audio -- spotify
elsewindow --podman toolbox --user app --audio -- spotify --ozone-platform=wayland
```

**The flag gives the remote account access to the whole local sound server**, as every
local application has: it can play, record from the microphone, listen to what other
applications play, and change volumes and devices. Use it only with a host and an
application that you trust with that. See the [security model](security.md#sound).

The application speaks the PulseAudio protocol to a Unix socket in a private directory of
the remote account. The owned SSH master carries it here, or for a
[local container](#local-containers) one more `exec` channel. The samples stay as they
are; there is no codec. Xpra's own audio stays disabled, no TCP port is opened, and
there is no second SSH connection or authentication. A container needs no shared socket or
other preparation.

- **Environment.** If only `ELSEWINDOW_AUDIO` asks for sound, each session warns about this
  access. The alias applies to every host and container; `--no-audio` overrides it.
- **Local server.** `PULSE_SERVER` is used if it names a Unix socket, otherwise
  `$XDG_RUNTIME_DIR/pulse/native`. A server on TCP is not supported: such a value is
  ignored with a warning. If nothing answers at the socket, the session ends with
  `audio_unavailable` before SSH starts.
- **Remote SSH server.** Its `AllowStreamLocalForwarding` **and** `AllowTcpForwarding` must
  allow remote forwarding, which is the default of OpenSSH, and `DisableForwarding` must be
  off. OpenSSH applies the TCP setting to Unix sockets too. Otherwise the session ends with
  `audio_failed` before the application starts.
- **Remote library.** Many applications load PulseAudio's client library only when they play, and
  stay silent without it. If `libpulse0` is missing, Elsewindow offers to install it, like the other
  [system packages](#system-packages).
- **Application.** It gets `PULSE_SERVER`, and `PULSE_CLIENTCONFIG` with a file that turns
  off shared memory, which cannot cross hosts, and the start of another sound server. These
  two names cannot be given with `--env` together with `--audio`. The application must
  use PulseAudio's client library, directly or through ALSA's PulseAudio plugin, not
  PipeWire's own.
- **Weak networks.** With `--transport=ssh` sound and picture share one TCP connection, so
  a large picture update or a lost packet can make the sound stutter.
  `--transport=quic` takes the picture off that connection; sound stays on SSH.
  A larger buffer, `--env PULSE_LATENCY_MSEC=200`, helps too, at the cost of delay.
- **Persistent sessions.** The sound socket keeps its path for the whole life of the
  application. While no client is attached, it has no sound server. After a reconnect with
  `--audio` new playback works again at once; whether an interrupted stream resumes by itself
  is up to the application.
  - An application started with `--audio` can be resumed without it. It stays silent then, and
    Elsewindow warns about it.
  - An application started without `--audio` cannot gain sound, because the environment of a
    running process cannot change. The attempt fails with `persistent_audio_mismatch`;
    reconnect without `--audio`, or exit the application first.

## Session Lifetime

Native journal recording is optional. If journald is unavailable on either host,
Elsewindow warns with the `systemd` package and service setup guidance and keeps
the application, terminal output, and owned remote log relay running. A journald
that is only busy is waited for, for up to two seconds in all; after that
Elsewindow warns that records are missing from the journal.

The remote session has a Wayland display and no X11. An application that supports both may
need its own option for Wayland, such as `--ozone-platform=wayland` for many Chromium and
Electron applications. If an application fails within ten seconds of its start, Elsewindow
reminds you of that.

If such an application has no title bar or cannot be closed with it, the remote Xpra is older
than `8.0-r44876-7`. Update both hosts with `--xpra-upgrade`.

### Optional Desktop Features

`--diagnose` reports local optional support once the essential local setup is
valid. Missing optional support does not make diagnosis fail. Remote checks
run after the single SSH authentication; portal startup is checked once the
remote display exists.

Every invocation checks notification prerequisites on both hosts. Missing local
desktop notification service/bindings or remote D-Bus bindings disables delivery
for that connection with a warning identifying the affected host and the
Debian/Ubuntu packages: `dbus-daemon python3-dbus python3-gi`. The local desktop
must also provide a running notification service; `dunst` is an option for a
desktop without one. Do-not-disturb and presentation permissions remain local
desktop policy.

Some applications draw their own notification windows instead of calling the
desktop notification service. Zed's agent notifications are such windows, and
the remote backend is always Wayland. With Zed's default
`"notify_when_agent_waiting": "primary_screen"`, Zed opens no notification
window in any Wayland session: its Wayland backend reports no primary display,
attention requests have no Wayland effect, and the completion sound is not
forwarded. Set this in the remote Zed settings:

```json
{ "agent": { "notify_when_agent_waiting": "all_screens" } }
```

Zed then opens one small borderless window per remote output. Elsewindow
forwards it like any other application window, and the local window manager
places it; Wayland does not let Zed choose the corner of the screen.

Remote portal file dialogs and portal notifications additionally require
`xdg-desktop-portal xdg-desktop-portal-gtk python3-gi`. If these are missing or
cannot start on the private session bus/display, Elsewindow warns and starts
the application without portal support. Ordinary freedesktop notifications do
not require the portal packages. File dialogs select remote files. OpenURI and
local file/URL opening remain disabled.

The clipboard, cursor, wheel, keyboard-state, scaling and modal-window features
use the maintained Xpra and the GTK already required to display the
application; they do not require `xclip`, `wl-clipboard`, a portal, or a desktop
notification daemon. SSH, Python, the verified Xpra, the graphical
display, and session-ownership checks remain essential: without them there is
no usable owned GUI session to continue.

### Persistent

`--persistent` starts or resumes an owned transient user systemd service.
Without it, the ordinary heartbeat-supervised session ends on client or SSH
loss. In persistent mode, client exit and SSH loss leave the remote
application running. Repeat the same invocation to resume it:

```bash
elsewindow --persistent --ssh-alias workstation -- /opt/application/bin/application
```

The session key uses the absolute remote executable invocation path and exact
ordered arguments, including empty arguments, within the remote account and
host. Changing arguments creates a different session. Executable symlinks are
preserved, including virtualenv interpreters and links to versioned programs.
Names without a slash are resolved on remote `PATH` before deriving the key.

An existing session must retain its encoding, clipboard, and logging policy.
Optional remote feature decisions also remain fixed for that running session;
installing or removing packages affects new sessions, not the existing server.
Reconnect still checks current local capabilities and can disable local delivery
or use RGB without replacing the persistent application.
An incompatible reconnect is refused without stopping or replacing it; use
the original settings or exit the application first. The network profile may
change because it applies only to the attaching client. Services created
before journal support cannot be adopted. An update of Elsewindow that changes its remote
helper has the same effect: exit the applications of persistent sessions before it.

The remote account must have a working user systemd manager and linger.
Elsewindow checks this on every invocation. If linger is off, the invoking
terminal must supply exact `y` or `yes` before Elsewindow enables it for that
account, using remote `sudo` when required, and verifies the result. A refusal
or missing terminal leaves the account unchanged. If persistence prerequisites
are unavailable or consent is not granted, a new application runs as an ordinary
session with an explicit warning: disconnecting the client or SSH will stop it.
On Debian/Ubuntu the relevant remote packages are `libpam-systemd
dbus-user-session`, which are among the
[optional packages](#system-packages) of a server;
a working user manager and approved linger are also required.
Recorded persistent state prevents this fallback, including when its service
cannot be inspected: restore the prerequisites to resume it. Elsewindow never
starts a duplicate application to work around an uncertain existing session.
Linger remains enabled afterwards and affects the account's other user
services too; ask the administrator to disable it when no longer wanted.

Persistent sessions survive detach, client crashes, terminal closure, and SSH
loss, but not host reboot, an administrative service stop, or an Xpra crash.
Exiting the foreground application with any status ends its session. There
is no automatic reconnect or restart; each manual invocation authenticates
once. The application starts immediately under the service, so a failed first
attach may leave it running. Retry the same command to inspect and resume it.
Ordinary sessions start the application only after the graphical client
connects. See [lifecycle and isolation](xpra.md#lifecycle-and-isolation).

## Logging

### Log Level

`--log-level LEVEL` selects the same logging policy for Elsewindow and Xpra
on both hosts. The default is `warning`.

| Value | Included records |
|---|---|
| `critical` | Critical failures only. |
| `error` | Errors and critical failures. |
| `warning` | Warnings, errors, and critical failures. |
| `info` | Informational records and all more severe messages, including Elsewindow lifecycle events. |
| `debug` | General Xpra debugging and all more severe records. |
| `debug-clipboard` | Clipboard diagnostics in addition to the warning baseline, including local XFixes selection events. |

The local journal and terminal contain four explicitly marked sources:

| Source | Journal identifier and terminal prefix |
|---|---|
| Local Elsewindow | `elsewindow-local` |
| Remote Elsewindow helper | `elsewindow-remote` |
| Local Xpra | `elsewindow-xpra-local` |
| Remote Xpra | `elsewindow-xpra-remote` |

Every message includes `[session=<id>]`; the same ID is stored in the native
`ELSEWINDOW_SESSION` journal field on both hosts. Ordinary invocations have
unique IDs. Persistent IDs remain stable across reconnects and distinguish
remote machines, accounts, and executable/argument combinations. Concurrent
clients observing the same persistent application share its session ID;
`ELSEWINDOW_SOURCE_PID` distinguishes their producing processes.

The server writes only its two remote sources to its journal. New remote
records travel to the client through the existing authenticated SSH master.
History produced during a disconnection is not replayed. Locally the same
filtered records go to the journal and terminal: warning/error/critical to
stderr, and info/debug to stdout. There is no separate terminal verbosity.
Both debug modes warn that logs may expose clipboard contents or other sensitive data;
use only non-sensitive test data.
Persistent startup briefly buffers early local diagnostics until the remote
identity is known, then writes them with that same ID. If startup fails before
identification, its diagnostics use one unique invocation ID instead.

```bash
elsewindow --log-level=debug-clipboard --ssh-alias workstation -- xterm
```

A persistent service retains its original level; reconnect with that same
level or exit the application before starting with a new policy. A service
created by an older helper without log forwarding must also exit before this
logging protocol can be used; the client never silently replaces it. See
[the system journal](xpra.md#system-journal) for reading records, session
filters, availability requirements, and host-controlled retention.

## Timeouts And Intervals

All seven timing options in the [option table](#all-options) accept finite
seconds from 0.1 through 900, inclusive. Fractional values are supported.
`--lease-timeout` must be strictly greater than twice
`--heartbeat-interval`. These values are validated before opening SSH.

`--connect-timeout` applies to each new owned SSH master.
`--ready-timeout` bounds the readiness-wait phase after the server or service
has been started or selected; `--probe-timeout` limits each remote
session-metadata query in that phase. They are not global launch deadlines:
capability checks, persistent control operations, and linger consent have
their own handling. `--poll-interval` controls readiness polling and repeated
observation of a persistent service, not the Xpra frame rate.

`--heartbeat-interval`, `--lease-timeout`, and `--cleanup-grace` govern the
ordinary remote process group. Lease expiry leads to owned cleanup; the
grace period allows termination before escalation. Within it the remote Xpra
waits up to four seconds for the application and its desktop helpers, so a
shorter grace can end a slow application by force. They do not configure
the persistent service, although the same CLI validation still applies.
Connection, readiness, and probe timeouts remain relevant to each persistent
attach attempt. No timing option enables reconnection or extends ownership
to unrelated resources.

See [errors and diagnostics](xpra.md#errors-and-diagnostics) for runtime
failure codes and the [security model](security.md) for cleanup boundaries.
