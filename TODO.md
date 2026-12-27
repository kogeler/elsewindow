# TODO

## QUIC WebTransport and threading defects in the maintained fork

Xpra's QUIC listener accepts WebTransport requests from unauthenticated peers.
`ServerWebTransportConnection.send_accept` asserts that the request is the
connection's first stream, so a later request leaves a half-open connection;
its Xpra protocol then writes DATA without HEADERS (`FrameUnexpected`), and its
close path calls aioquic (`quic.close`, `send_headers`) outside the event loop
thread. A live run saw the server end with heap corruption after such a
request. Fix it in the maintained fork: handle WebTransport on any stream or
refuse it, and run every aioquic call on the loop thread. Then send the
WebTransport request again from `tests/live_support/quic_probe.py` and remove
the limitation from `doc/cli.md` and `doc/security.md`.

## QUIC send backpressure in the maintained fork

`XpraQuicConnection.stream_write` in `xpra/net/quic/connection.py` hands data
to aioquic and returns at once, and aioquic buffers a stream's unsent data
without a limit. Over SSH a full TCP socket blocks the writer and slows the
server's encoder; over QUIC only the encoder's own rate control does. With
`8.0-r43272-3` the live `detach@quic` case ran out of memory. `8.0-r44374-4`
removed aioquic's unused event trace, which grew by about 5 MiB each second, and
the complete GUI exercise passes. A bound is still missing: block the writing
thread while the stream's unsent data exceeds it, in the maintained fork or
through an upstream fix, then remove the limitation from `doc/cli.md`.

## QUIC clients are not told that their server ended

When the application of a `--transport=quic` session exits, the maintained
fork's server logs that it disconnects the client and closes its listener, but
the client receives nothing and keeps running. Release `8.0-r44374-4` does this;
`8.0-r43272-3` ended the client with status 0. The server queues the last packets
on its event loop thread and probably exits before they are sent. Elsewindow
stops the client itself, and treats a server that ended normally before the
attach was confirmed as a normal end (`XpraSession._confirm_quic_attach`). Fix it
in the maintained fork: send the pending packets and the QUIC close before the
process exits.

## QUIC video datagrams for software encoders

The QUIC transport carries every Xpra packet on one reliable stream, and the
reviewed profiles use hardware encoders. When profiles with software encoders
are added, consider sending their video over QUIC datagrams, which the
maintained fork already supports for x264 and openh264.

## Notice outdated inputs of the standalone executable

`tools/standalone/inputs.toml` pins CPython and `scie-jump` by hand. Dependabot
cannot read it and the audit covers only `uv.lock`, so a CPython security release
goes unnoticed until someone follows `doc/maintenance/DEPENDENCIES.md`. Add a
Make target that compares both pins with their newest releases and run it in the
scheduled audit.
