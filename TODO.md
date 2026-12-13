# TODO

## Optional Xpra QUIC data transport

Status: idea, not started. Findings below were checked against the maintained
Xpra fork (`develop`, 1666bc8eaa) and the current Elsewindow tree. Items marked
**unverified** still need an experiment. Run the spike at the end before any
design or code change.

### Goal

Let Elsewindow carry the Xpra data stream over Xpra's built-in QUIC transport,
while SSH stays the root of trust and the control plane:

- one `ssh-wrapper` `OpenSSHMaster` and exactly one deliberate SSH
  authentication;
- remote server startup through the heartbeat-supervised
  `OwnedRemoteProcess`;
- losing the master still ends the session and never reconnects.

Only the Xpra data plane would move from the SSH session channel to QUIC.

### How the current transport works

`XpraSession` creates `master.create_mux_wrapper("xpra-ssh")` and runs
`xpra attach <authority>/<display> --ssh=<wrapper>`. Xpra starts its normal
`ssh://` proxy command through that wrapper, so the whole Xpra protocol travels
over the stdin/stdout of one more session channel in the existing
ControlMaster. No forwarding (`-L`, `-R`, `-D`, `-w`) is involved, and
`ssh-wrapper` keeps every kind of forwarding and tunnel disabled.

### Blocking project contracts

This feature contradicts the current required runtime contracts, so it needs
an explicit owner decision before any work:

- `AGENTS.md`: "use only channels backed by the owned master". A QUIC data
  path is, by design, not backed by the master.
- `AGENTS.md`, `README.md`, `doc/index.md`, `doc/xpra.md`,
  `doc/contributing.md`: "no forwarding or Xpra TCP listener". A UDP listener
  is not TCP, but it breaks the intent of this guarantee: no Xpra network
  listener at all.
- Tests enforce the current guarantee: `tests/test_xpra_session.py` (no
  `bind-tcp`) and `verify_no_remote_tcp_listener` in `tests/live_xpra_e2e.py`
  (`ss -Hltn`, TCP only). Any QUIC mode must extend that check to UDP
  (`ss -Hlun`) so the default SSH mode proves it opens no UDP listener either.

Any change must be an explicit opt-in exception in those contracts, never a
silent widening.

### Fundamental network constraint

QUIC runs over UDP, so its traffic necessarily bypasses SSH. Wrapping it in the
SSH stream would be UDP over TCP and would remove the benefit. Consequences:

- the client needs a direct UDP path to the server; `ProxyJump`, bastions and
  NAT without a published port cannot use this mode;
- the remote host gains a network listener that exposes aioquic and the Xpra
  HTTP/3 and WebSocket code to the network before authentication.

### Verified facts about Xpra QUIC in the fork

The QUIC code is upstream code that is still being actively developed
(congestion control, issue #4202). The fork carries no QUIC-specific patches.

Server listener (`xpra/net/socket_util.py`, `xpra/net/quic/listener.py`):

- `--bind-quic=[HOST]:PORT[,options]` creates a UDP socket and an aioquic
  HTTP/3 server. An empty `HOST` means `127.0.0.1` and `*` means all
  addresses.
- The listener needs a certificate and key: per-bind `ssl-cert=`/`ssl-key=`,
  the global `--ssl-cert`/`--ssl-key`, or files found by `find_ssl_cert`.
  Without them startup fails with "missing ssl certificate".
- Port `0` is rejected by default because `--min-port` defaults to `1024`.
  With `--min-port=0`, the kernel allocates a port, Xpra logs
  "allocated quic port N", and `xpra info` reports the actual address under
  `sockets.quic.listeners`. Elsewindow already runs `xpra info` through the
  mux, so it can read the port without parsing logs.
- The Xpra protocol runs as a WebSocket (subprotocol `xpra`) over HTTP/3
  extended CONNECT. WebTransport and plain HTTP requests are also served on
  the same port.
- QUIC is always TLS 1.3. Xpra's own encryption is refused on QUIC
  ("encryption cannot be used with quic connections").
- The server configures no client-certificate verification, so mutual TLS is
  not available and client authentication must happen at the Xpra level.

Authentication (`xpra/server/auth.py`, `xpra/net/quic/websocket.py`):

- QUIC WebSocket connections are created with `options=None`, so per-bind
  `auth=` options on `--bind-quic` are **not** applied. Authentication comes
  only from the global `--quic-auth` (for example `file:filename=...`; `scram`
  and `ratelimit` modules also exist). The client supplies `--password-file`.

Client (`xpra/net/quic/client.py`):

- `xpra attach quic://host:port/` uses aioquic with ALPN `h3`.
- `--ssl-server-verify-mode` sets `verify_mode`. `--ssl-ca-certs=<file>` loads
  that file as the only trust anchor; the value `default` falls back to the
  certifi bundle, so an explicit file is always required.
- `--ssl-server-hostname` sets the SNI and the hostname for verification. If
  it is unset and the host is an IP address, no server name is configured.

Data path and head-of-line blocking:

- By default all Xpra packets share **one** reliable QUIC stream. Loss on that
  stream stalls every following packet, exactly as with TCP.
- Datagrams are used only for packet types both peers agree on. By default the
  sender uses only `audio-data` (`XPRA_QUIC_DATAGRAM_PACKET_TYPES`), and the
  receiver accepts `audio-data` and `window-draw-fragment`.
- Elsewindow disables audio, so in its current configuration **no** traffic
  uses datagrams.
- Video slices as datagrams (`window-draw-fragment`) require server-side
  `XPRA_QUIC_DATAGRAM_PACKET_TYPES` to include `window-draw-fragment` (an
  environment variable, not a CLI option). Slice support exists only in the
  `x264`, `openh264` and `nvenc` encoders, **not in `libva`**, which
  Elsewindow's `h264` profile uses. Wayland subsurface composite stages are
  never fragmented either.
- `XPRA_QUIC_SUBSTREAM_PACKET_TYPES` (environment variable, empty by default)
  can move selected packet types to separate QUIC streams.
- Congestion control is Xpra's own `xpra-reno`.

Keepalive:

- Xpra sets no QUIC idle timeout or keepalive of its own, so aioquic's default
  idle timeout applies (60 s; to be confirmed). `--minimal`, which both
  Elsewindow roles use, sets `pings=0`. An idle session without screen updates
  or input could therefore be dropped by the QUIC idle timeout. **Unverified.**

Packaging:

- In the fork's Debian packaging, `python3-aioquic` is only a `Recommends` of
  `xpra-common`. Elsewindow's installer uses `--no-install-recommends`, so it
  would have to add `python3-aioquic` to `REQUIRED_APT_PACKAGES` explicitly.
  The local client venv uses system site-packages, so it needs the same system
  package (or a hash-locked addition, like PyOpenGL).
- Some features depend on the aioquic version (`>= 1.2`); the
  distribution-packaged version must be checked on every supported target.

### Proposed design (revised)

1. Authentication: unchanged; one master, one authentication.
2. Before server start, create in the owned remote runtime directory (`0700`),
   through the mux:
   - a per-session self-signed certificate and key, with a fixed per-session
     SAN name;
   - a per-session random secret file for `--quic-auth=file:filename=...`.
3. Start the server as today, adding `--bind-quic=<addr>:<port>`, the
   certificate and key, and `--quic-auth`. Bind only to an explicit address,
   never `*`. Either use an explicit port, or `--min-port=0` with port `0` and
   read the port back from `xpra info`.
4. Copy the certificate and the secret back over the authenticated mux into
   private local files. Attach with `quic://host:port/`,
   `--ssl-server-verify-mode=required`, `--ssl-ca-certs=<pinned cert>`,
   `--ssl-server-hostname=<SAN name>` and `--password-file=<secret>`. Trust in
   the QUIC session is thereby derived from the SSH host key. Whether aioquic
   accepts a self-signed leaf as its own trust anchor is **unverified**; if it
   does not, issue a per-session CA and leaf instead.
5. Lifetime in ordinary mode: the listener lives inside the supervised process
   group. Master loss leads to lease expiry, which kills the server and the
   listener.
6. Persistent mode is out of scope at first. There the server outlives SSH
   disconnects, so the listener and its static secret would stay exposed with
   no SSH session at all.
7. Explicit selection, for example `--transport ssh|quic`, default `ssh`. No
   silent fallback to SSH when QUIC fails; report a clear error instead.

### Open questions

- Address: the SSH alias does not always reveal a reachable address
  (`HostName`, proxies). Prefer an explicit `--quic-host`.
- Idle timeout versus `pings=0` (see Keepalive).
- Whether the remote firewall or NAT allows the chosen UDP port.
- The extra pre-authentication surface (HTTP/3 request handling, WebTransport
  on the same port), and whether it can be restricted.
- Live tests: the client and target containers share an internal Podman
  network, so UDP between them needs no port publication. Loss emulation with
  `tc netem` in the target needs `CAP_NET_ADMIN` (already required) and the
  host's `sch_netem` module. Negative cases: wrong certificate, wrong secret,
  unreachable port, master loss, idle longer than the timeout.

### Assessment

The integration is technically feasible without changing `ssh-wrapper`, but
the expected gain for Elsewindow's current profiles is small:

- all traffic stays on one reliable stream, so head-of-line blocking on loss
  remains (audio is off, and `libva` cannot slice video into datagrams);
- remaining differences are Xpra's own congestion control, no TCP/SSH
  layering, and possibly connection migration on mobile links
  (**unverified**).

A real gain would probably need datagram video, which means a software or
NVENC encoder instead of `libva`, or adding slice support to the `libva`
encoder in the fork. The costs are a new network attack surface, fewer
supported topologies, and amended core contracts.

### Next step: spike

1. Manually start a fork server with `--bind-quic`, a pinned self-signed
   certificate and `--quic-auth=file:...`. Confirm: pinning works, a wrong
   certificate or secret is rejected, per-bind `auth=` is ignored, and the
   `xpra info` port report works.
2. Leave a session idle for longer than 60 s with `--minimal` to confirm or
   rule out the idle-timeout drop.
3. Compare SSH and QUIC under `tc netem` (1-3 % loss, 50-100 ms delay) for the
   `rgb` and `h264`/`libva` profiles. Also compare `x264` with
   `XPRA_QUIC_DATAGRAM_PACKET_TYPES=window-draw-fragment`, to measure whether
   datagram video is the real win.

Amend the contracts and design the feature only if the measured difference is
meaningful.
