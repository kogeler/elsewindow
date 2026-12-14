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
server's encoder; over QUIC nothing does, so a server that produces updates
faster than QUIC delivers them grows until it runs out of memory. The live
`detach@quic` case hit this in the GUI-defaults exercise: the target's 1 GiB
limit ended the server while the client received 69 MB in 7 seconds with the
`rgb` profile.

Fix it in the maintained fork, or take an upstream Xpra or aioquic fix through
a rebase: block the writing thread while the stream's unsent data exceeds a
bound, and wake it as the data is sent. Then move `XPRA_TEST_RELEASE`, restore
the new-window steps of the GUI-defaults exercise in the QUIC live cases
(`tests/live_xpra_e2e.py`), and remove the limitation from `doc/cli.md` and
`doc/development.md`.

## QUIC video datagrams for software encoders

The QUIC transport carries every Xpra packet on one reliable stream, and the
reviewed profiles use hardware encoders. When profiles with software encoders
are added, consider sending their video over QUIC datagrams, which the
maintained fork already supports for x264 and openh264.
