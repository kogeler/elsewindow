# Elsewindow Application

`elsewindow` starts one remote GUI application and displays its windows
through Xpra. It uses the published
[`ssh-wrapper`](https://pypi.org/project/ssh-wrapper/) package for its
single-master, mux-only OpenSSH lifecycle.

## Why The Maintained Xpra Fork Is Required

Elsewindow's supported Xpra builds come from the maintained
[`kogeler/xpra` fork](https://github.com/kogeler/xpra/tree/develop), not from an
interchangeable upstream package build. During Elsewindow's implementation,
the required Wayland, GPU, codec, rendering, and remote-application topology
exposed dozens of Xpra defects that prevented the project from operating in
the intended form.

Those defects had three outcomes. Some fixes were contributed directly and
accepted upstream. The upstream maintainer fixed others after reports were
filed as issues. Some required changes were not accepted; the remaining
technical disagreements made continued maintenance of the project fork
necessary. The fork therefore carries additional patches required by the
reviewed Elsewindow profiles and release-backed live tests.

This is an operational compatibility boundary, not a claim that every Xpra
change belongs in Elsewindow. The fork owns its internal patch, codec, GPU,
application, and rendering tests. Elsewindow consumes an immutable fork
release and tests its public commands and complete SSH-owned lifecycle. Users
should not replace that release with a generic upstream build and assume the
same behavior.

## Requirements

Both hosts need Debian 13 or Ubuntu 26.04, OpenSSH, `false`, and a system Python 3.
The [systemd journal](#system-journal) is optional. Elsewindow puts the maintained fork's standalone Xpra
[on both hosts](cli.md#xpra-on-both-hosts) itself.
The Xpra executable contains its own Python and every Python package, including
PyOpenGL with its accelerator and aioquic; it uses GTK, codecs, GL, VA-API and
the other native libraries of the system. Elsewindow's own notification bus and
portal helpers run on the system Python and need the distribution's
`dbus-daemon`, `python3-dbus` and `python3-gi`. The optional
[QUIC transport](cli.md#data-transport) needs `openssl` 3.4 or newer on the remote host.
A session offers to install [missing packages](cli.md#system-packages). The local
side needs a working graphical session. The `h264` profile
additionally requires amd64, a usable DRM render node and a hardware-specific
VA-API driver on both systems.

If a requested H.264 connection falls back to RGB, run `~/.local/bin/xpra opengl`
in the local graphical session. This is the public Xpra OpenGL check that
Elsewindow uses; it prints `success`, `safe`, and any failure message.
The fallback warning also includes
the public check's `error` or `message` field when available. A failed check can
indicate an Xpra regression even when OpenGL and the driver are installed;
the maintained fork owns fixes to the check itself. RGB fallback can increase
bandwidth use and reduce responsiveness.

## Usage

See the [CLI reference](cli.md) for the complete syntax, every option, default,
allowed value, and combination rule. A basic invocation uses a trusted
OpenSSH alias:

```bash
elsewindow --ssh-alias workstation -- xterm
```

An application of a [local Podman or LXD container](cli.md#local-containers) works the
same way without SSH.

The compositor atomically chooses a free `wayland-N` socket and publishes it
through `displayfd`. The launcher validates the owner-controlled session
metadata before attaching. Ordinary session names come from the normalized
executable basename; persistent names come from the account-local session key.
Local windows keep the titles published by the remote application.

## Reviewed Xpra Profiles

Two files in `kogeler/xpra:develop` are the canonical mutable configuration:

- [`fork-maintenance/live-cli.yml`](https://github.com/kogeler/xpra/blob/develop/fork-maintenance/live-cli.yml)
  owns the static server/client base, lifecycle, command, diagnostic, encoding,
  encoder, decoder, CSC, and OpenGL blocks;
- [`fork-maintenance/profiles.yml`](https://github.com/kogeler/xpra/blob/develop/fork-maintenance/profiles.yml)
  owns every client-side quality/network profile and its default.

This package ships local mirrors at
[`elsewindow/live-cli.yml`](../elsewindow/live-cli.yml) and
[`elsewindow/profiles.yml`](../elsewindow/profiles.yml), because an installed
launcher cannot depend on a fork checkout or a network request. The strict
standard-library loader is the only runtime reader. Python and tests do not
copy the YAML option or numeric tables: tests compare the complete parsed
blocks with the assembled production argv. The same assembler supplies the
live version, server-info, and detach commands, translating only the selected
Wayland display, owned runtime paths, SSH URI, and mux wrapper. Before changing
or reviewing an Xpra argument, first read both current `develop` files and
compare the mirrors byte-for-byte; synchronize drift before changing the
assembler. One difference is deliberate until the fork adopts it: the `strict-opengl` policy
of the `rgb` transport, with which the client paints through OpenGL. Keep it when you copy the
file, and drop this exception once the fork has it.

The CLI reference owns the [encoding profiles](cli.md#encoding-profile) and
[network profiles](cli.md#network-profile), including the tables checked
against these mirrors. Detailed codec, GPU, alpha-transition, application, and
rendering acceptance remains exclusively in the fork that produces the build.

The mirrored client base supplies ordinary mouse-wheel forwarding. Production
consumes the canonical base, lifecycle, selected transport, and
selected network blocks exactly. It excludes fork-only diagnostics and helper
commands, translates only the three container-private socket/session paths to
the owned remote runtime, and appends this project's selected clipboard policy,
GUI defaults, remaining auxiliary-data restrictions, and dynamic session/application values.
The [QUIC transport](cli.md#quic-listener) options (listener, TLS material,
authentication, disabled HTTP scripts, and pings) are Elsewindow policy in
`elsewindow/quic.py`, not part of the fork's mirrored profiles; every Xpra
process drops inherited `XPRA_QUIC_*` tuning so the transport stays one
reliable stream with Xpra's defaults.

### Minimal Base Review

The fork's live base retains `--minimal`. Elsewindow appends a small, explicit
GUI policy in `session.py` after the unchanged mirrored blocks: custom cursor
shapes and detected DPI on both peers; mouse-wheel forwarding on both axes,
keyboard-state synchronization and initially unscaled
client scaling on the client. These are defaults, not new public switches.
The mirrored client base enables modal-window handling.
Pointer motion, buttons, focus, resizing and application key combinations
remain ordinary Xpra behavior; raw keycodes and Xpra's own hotkeys stay disabled.
Remote application notifications are also enabled, using the private owned
session bus described in the [security model](security.md).

The complete reviewed set of defaults changed by the fork's current
[`--minimal` parser](https://github.com/kogeler/xpra/blob/develop/xpra/scripts/parsing.py)
is grouped below. The mirrors remain byte-identical; review this boundary again
when changing the consumed Xpra version.

| Affected options | Elsewindow decision |
|---|---|
| `cursors`, `mousewheel`, `keyboard-sync`, `modal-windows` | Restore ordinary GUI behavior; wheel forwarding includes both axes. |
| `dpi`, `desktop-scaling` | Detect DPI; permit client scaling starting at 1:1, without automatic zoom. Application/toolkit HiDPI behavior remains its own responsibility. |
| `notifications` | Enable on both peers; the local desktop controls presentation. |
| `dbus`, `dbus-control` | Use the owned private bus remotely and the existing desktop notification bus locally; disable D-Bus control and Xpra bus autolaunch on both peers. |
| `clipboard` | Apply the selected symmetric clipboard policy, bidirectional by default. |
| `video`, `encodings`, `encoding`, `opengl` | Use the selected canonical transport profile, not independent GUI overrides. |
| `bandwidth-limit`, `bandwidth-detection` | Use the selected canonical network profile and fixed client base. |
| `pings`, `compression-level` | Retain the minimal transport baseline; the owned SSH master and heartbeat supervise lifetime. The QUIC transport alone sends pings every 10 seconds on both peers, so its idle connection stays open. |
| `file-transfer`, `open-files`, `open-url`, `forward-xdg-open`, `printing` | Keep disabled; notification support grants no file or URL opening capability. |
| `audio`, `webcam`, `gstreamer`, `bell` | Keep disabled; no device forwarding or system bell. The opt-in [`--audio`](cli.md#sound) does not use Xpra: it forwards a PulseAudio socket through SSH. |
| `xsettings`, `gsettings-sync` | Keep desktop-settings synchronization disabled; do not copy the local desktop's configuration into the remote account. |
| `start-new-commands`, `mdns`, `ssl-upgrade`, `websocket-upgrade`, `ssh-upgrade`, `rfb-upgrade`, `rdp-upgrade` | Keep disabled; no extra command startup, discovery, or transport upgrades. |
| `mmap` | Keep disabled for SSH hosts. For a local container give both peers one explicit path to the [shared memory](cli.md#shared-memory) of the connection; Xpra never chooses a file itself. |
| `sharing`, `lock`, `remote-logging` | Keep the minimal policy; use the selected transport and the product's own labeled journal stream, without enabling Xpra sharing or extra session locking. |
| `system-tray` | Load the client tray helper required by the current notification presenter; explicitly disable application tray forwarding on the server. |
| `tray`, `splash`, `headerbar`, `border` | Keep Xpra's extra UI disabled. Native window decorations are unaffected. |
| `key-shortcut`, `keyboard-raw` | Keep Xpra hotkeys and raw keycodes disabled, preserving application shortcuts and translated keyboard input. |
| `windows`, `min-size`, `max-size`, `desktop-fullscreen` | Keep seamless windows enabled and the permissive size baseline; do not force a full-desktop mode. This does not disable an application's own fullscreen action. |
| `pixel-depth`, `sync-xvfb` | Keep the reviewed true-color baseline; Xvfb synchronization does not apply to the remote Wayland backend. |
| client `bind` | Keep the minimal attach listener policy; no extra Xpra listener. |

The current fork has a separate startup limitation: its minimal-mode reparse
can duplicate an append-valued `start-child-after-connect` command. Ordinary
sessions may therefore invoke an application twice; an application's own
single-instance behavior can conceal this. The public live GUI fixture is
single-instance, but this is not a product workaround or a guarantee that an
arbitrary application starts only once. That parser behavior belongs to the
maintained fork; the GUI defaults do not change the startup lifecycle.

Likewise, allowing modal hints on the client does not create missing Wayland
metadata. The current release's GTK Wayland dialog can be displayed without
the X11 modal/transient properties on the local window. The live fixture checks
opening and keyboard dismissal; full dialog parenting/stacking correctness
remains a maintained-fork concern.

The application itself runs on the remote Wayland display. Its Vulkan or
OpenGL renderer opens the remote GPU and renders there; Xpra captures the
resulting window image and transports picture updates plus control and input
and clipboard data over the owned SSH mux, or over the
[QUIC transport](cli.md#data-transport) when it is selected. The local machine never receives the
application's GL or Vulkan command stream and never receives access to the
remote render node.

## System Journal

In ordinary and persistent sessions, the local terminal and journal aggregate
four explicitly labeled sources: `elsewindow-local`, `elsewindow-remote`,
`elsewindow-xpra-local`, and `elsewindow-xpra-remote`. The remote journal contains
only the two remote sources. Select verbosity through the
[logging option](cli.md#log-level); that reference describes all levels,
local stdout/stderr routing, and the sensitive-data warning.

Read logs locally on either host:

```bash
journalctl -t elsewindow-local -t elsewindow-remote -t elsewindow-xpra-local -t elsewindow-xpra-remote --since today
journalctl -t elsewindow-remote -t elsewindow-xpra-remote -f
```

Records carry `ELSEWINDOW_SIDE`, `ELSEWINDOW_SESSION`, `ELSEWINDOW_LOG_LEVEL`,
`ELSEWINDOW_CATEGORY`, `ELSEWINDOW_COMPONENT`, `ELSEWINDOW_FORWARDED`, and
`ELSEWINDOW_SOURCE_PID`. Use
`ELSEWINDOW_SESSION=<session-id>` to select one session on either host:

```bash
journalctl 'ELSEWINDOW_SESSION=<session-id>' -f
```

Replace `<session-id>` with the ID printed in `[session=...]` in every message.
Ordinary invocations receive unique IDs. Persistent IDs derive from the remote
machine identity, UID, and canonical executable/argument key, so reconnects keep
one ID without mixing different hosts or accounts. This log namespace does not
change persistent application lookup. Multiple clients for one persistent
application share its ID and receive their own live log subscriptions.
Local startup probes send diagnostics to the local journal even when SSH is
never opened. Persistent startup buffers at most 256 KiB until identification;
failed identification flushes those records with the unique invocation ID.

New remote records travel over dedicated channels of the already authenticated
SSH master. Subscription starts before remote probes or application startup;
resuming a persistent session subscribes to its stable session key before
attaching. No second authentication, reconnection, privileged journal reader,
or TCP log listener is used. Remote helpers publish to private bounded Unix
datagram queues; those queues are not log files and are removed when their
owned SSH observer exits. Slow or disconnected observers do not stop the
application. Reported transport gaps can be investigated in the server journal.
Records produced while disconnected are retained only by the server journal;
the next connection subscribes to new records without replaying history.

A host without journald keeps its session, terminal output and log relay, with a
warning; only the journal records are missing. Delivery failures during a session
are reported without changing application lifetime. Journal
access, rate limits, retention and persistence across reboot remain host policy;
Elsewindow does not change them. Individual records and
partial lines are bounded. Unstructured stdout defaults to info and stderr to
warning; traceback continuations inherit the preceding Xpra severity.

## Lifecycle And Isolation

Ordinary sessions use a heartbeat-owned process group. The opt-in
[persistent option](cli.md#persistent) uses a resumable user service; its
reference covers session identity, compatible reconnect settings, linger
consent, and lifetime limits.

One invocation:

1. validates authority, timeouts, directories, and application argv;
2. opens one deliberate foreground OpenSSH ControlMaster, makes sure that both hosts
   have [the same Xpra](cli.md#xpra-on-both-hosts), and validates its local options;
3. validates the remote public `seamless` command and required options through
   that master's mux socket;
4. starts a foreground Wayland Xpra server in one heartbeat-supervised remote
   process group, or creates/resumes the verified persistent user service;
5. reads and validates the display selected through `displayfd`;
6. attaches one local Xpra client through the same mux socket, or with
   `--transport=quic` to the session's QUIC listener.

The server cannot adopt an existing display. It binds no Xpra TCP listener, and
a UDP listener only with `--transport=quic`.
OpenSSH forwarding except the socket of the opt-in [`--audio`](cli.md#sound),
agent sharing, X11 forwarding, automatic reconnection,
fallback authentication, Xpra audio, webcam, printing, file transfer, URL and
file opening, HTML, SSH upgrades, D-Bus control, and additional command
startup are disabled. Clipboard synchronization follows the validated public
policy and defaults to `both`; notifications use a private session bus and the
same Xpra connection, over SSH or QUIC.

In ordinary mode, normal detach, application exit, cancellation, `SIGHUP`,
`SIGINT`, `SIGTERM`, lease expiry, or SSH-master loss enters the same idempotent
cleanup. The local client
stops first. The remote supervisor then terminates only its recorded process
group and removes its sockets and private runtime state. It never searches by
executable name or modifies an unrelated Xpra session.

In persistent mode, those local disconnect paths leave the remote service
alone. Only the foreground application's exit ends the normal remote lifetime, and so does
[replacing the remote Xpra](cli.md#releases-and-updates).
See [timeouts and intervals](cli.md#timeouts-and-intervals) for the timing
controls that apply to each mode.

Applications that double-fork, move to another cgroup or session, or delegate
to an already-running single-instance process can escape this ownership
boundary. Use an application option that creates a fresh foreground instance.

## Errors And Diagnostics

Stable failures include `missing_dependency`, `xpra_missing`, `connection_start_failed`,
`connection_lost`, `xpra_probe_timeout`, `xpra_ready_timeout`,
`xpra_identity_mismatch`, `xpra_client_failed`, and `xpra_server_exited`.

Providing [Xpra on both hosts](cli.md#xpra-on-both-hosts) adds:

| Code | Meaning |
|---|---|
| `xpra_packages_missing` | A host lacks required system packages and they were not installed; the message holds the command. |
| `xpra_unsupported_system` | A host has no usable Xpra, and the fork has no build for its system. |
| `xpra_release_unavailable` | GitHub cannot be reached, or the release does not exist or is not canonical. |
| `xpra_setup_failed` | A host could not download, verify, or replace its Xpra; the message names the host and the reason. |
| `xpra_update_declined` | The remote Xpra is not usable, and it was not replaced because that stops persistent sessions. |
| `persistent_stop_failed` | A persistent session on the Xpra to replace could not be stopped; nothing was replaced. |

The [QUIC transport](cli.md#quic-listener) adds:

| Code | Meaning |
|---|---|
| `quic_unavailable` | `openssl` is missing on the remote host. |
| `quic_host_required` | OpenSSH reaches the target through `ProxyJump` or `ProxyCommand`, or its `HostName` is not a plain host; set `--quic-host`. |
| `quic_bind_unavailable` | The remote host cannot listen on a `--quic-bind` address, or a wildcard address covers another one. |
| `quic_ports_exhausted` | Every UDP port of `--quic-ports` is in use on the remote host. |
| `quic_listener_failed` | The remote Xpra server could not create its QUIC listener for another reason. |
| `quic_listener_mismatch` | The remote account's UDP sockets on the listener's port are not exactly the planned addresses. |
| `quic_certificate_mismatch` | A persistent session's certificate differs from the one recorded when it started. |
| `quic_transport_mismatch` | A persistent session started with `--transport=ssh` was resumed with `--transport=quic`. |
| `quic_unreachable` | The client could not complete a QUIC handshake with the remote UDP port. |
| `quic_certificate_rejected` | The client refused the server certificate. |
| `quic_authentication_failed` | The server refused the one-time secret. |
| `quic_operation_failed` | A remote QUIC helper operation failed. |

Public errors omit private control paths and full subprocess argv. Selected
Xpra diagnostics are bounded, stripped of control characters, and scrubbed of
private runtime paths.

## Release-backed Image Verification

`make xpra-images` freshly resolves the canonical `kogeler/xpra` standalone
release pinned in
[`XPRA_TEST_RELEASE`](development.md#pinned-xpra-test-release), validates both
distribution builds, and prepares matching Ubuntu 26.04 target and Debian 13
client images. They hold the release's executable and its native libraries, and
no Xpra system package. Build inputs and connection
material are streamed through validated archives; no host path is bind-mounted
and `podman cp` is not used. Consumers execute the images by immutable image ID.

`make live-test` first builds the standalone Elsewindow. Its client
payload excludes the source package, installs that one executable into the
disposable account, and asserts that the running modules, version metadata, and
wrapper come from its unpacked tree before any lifecycle case. The lifecycle
driver runs on the executable's own interpreter, so the live result is
evidence for the published product, not for an editable checkout.

Codec, GPU, application, and direct-Xpra behavioral acceptance belongs to
`kogeler/xpra:develop` under `fork-maintenance/`. This project verifies the
profile loader, exact argv assembly, owned SSH/Xpra lifecycle, package release
contract, and image provenance without redefining the fork's codec tests.
