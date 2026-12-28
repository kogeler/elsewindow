# TODO

## QUIC video datagrams for software encoders

The QUIC transport carries every Xpra packet on one reliable stream, and the
reviewed profiles use hardware encoders. When profiles with software encoders
are added, consider sending their video over QUIC datagrams, which the
maintained fork already supports for x264 and openh264.
