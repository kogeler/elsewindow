# Elsewindow

Elsewindow starts one graphical application on a remote Linux host and shows
its windows locally through Xpra. One owned OpenSSH ControlMaster carries every
control channel. Elsewindow opens no Xpra TCP listener, forwards nothing
unless you ask for [sound](cli.md#sound), and
removes only the process group, sockets, and runtime state owned by that
invocation.

The application renders through the remote Wayland compositor and remote GPU;
by default only Xpra picture, input, clipboard, notification, and control
traffic crosses SSH. The opt-in [QUIC transport](cli.md#data-transport) moves the Xpra data
stream to a UDP listener whose certificate and one-time secret travel over that
same SSH connection.

## Start here

- [Install and run Elsewindow](getting-started.md) between Debian 13 and Ubuntu
  26.04 hosts, amd64 or arm64.
- Run an application of a [local Podman, Docker or LXD container](cli.md#local-containers)
  without SSH.
- Hear the remote application with [`--audio`](cli.md#sound).
- See how it provides [Xpra on both hosts](cli.md#xpra-on-both-hosts) at the start
  of a session.
- Find every option, default, and profile in the [CLI reference](cli.md).
- Review [Xpra behavior and lifecycle](xpra.md).
- Understand the [security and cleanup boundary](security.md).
- Read the [architecture](architecture.md) before changing lifecycle code.

Maintainers can continue with the [development workflow](development.md),
[contribution guide](contributing.md), and the permanent contracts under
[maintenance](maintenance/DEVELOPMENT.md).

## Runtime boundary

Elsewindow depends on the exact reviewed `ssh-wrapper` release and on native
OpenSSH and the [maintained Xpra fork](xpra.md#why-the-maintained-xpra-fork-is-required).
Standalone Linux executables bundle Elsewindow, CPython, `ssh-wrapper`, and the
reviewed YAML profiles; they do not bundle Xpra, OpenSSH, GPU drivers, or
distribution packages. A session downloads Xpra itself and offers to install
missing packages with APT.

The project is MIT licensed. Source, issues, and release history are available
in the [public repository](https://github.com/kogeler/elsewindow).
