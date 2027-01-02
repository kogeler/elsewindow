# Getting Started

## Requirements

- Linux with OpenSSH and `false` locally;
- Debian 13 or Ubuntu 26.04 on both hosts, amd64 or arm64, for which the
  maintained fork builds Xpra; the two hosts may differ;
- a system Python 3 on both hosts: it runs Elsewindow's supervisor on the remote
  host and its notification, portal and graphics checks on both;
- a local graphical session and a remote Linux account capable of running the
  Wayland Xpra server.

The Python distribution additionally needs CPython 3.13 or 3.14 and the
published [`ssh-wrapper`](https://pypi.org/project/ssh-wrapper/) wheel pinned in
[`pyproject.toml`](../pyproject.toml). The standalone executable brings both.

Notifications, portal dialogs, native journal recording, GPU acceleration, and
persistence have [additional prerequisites](cli.md#optional-desktop-features).
Elsewindow warns with the relevant host and package names when optional support
is unavailable and continues with the affected feature disabled.

## Xpra

There is nothing to install by hand. The first session finds out what each host
lacks and provides it:

1. It names the missing system packages of a host and asks whether to install
   them with APT, which uses `sudo` on that host. Start it from a terminal, so that
   it can ask. If the account may not use `sudo`, or if you decline, it ends with the complete
   `apt-get install` command for the administrator.
2. Each host downloads the newest standalone Xpra of the maintained fork for its
   own system, about 80 MB, and puts it at `~/.local/bin/xpra`. The remote host
   needs access to `github.com` for this.

Later sessions change nothing while both hosts have the same release.
[Xpra on both hosts](cli.md#xpra-on-both-hosts) describes updates, a certain
release, other directories, and what happens to running sessions.

Generic upstream packages are not a supported substitute. See [why the
maintained fork is required](xpra.md#why-the-maintained-xpra-fork-is-required).
Packages of an earlier Xpra may stay installed: Elsewindow neither uses nor
changes them. The Python environment of Elsewindow releases before 0.5.0 in
`~/.local/share/elsewindow/` is no longer used and can be deleted.

The first start of each release unpacks about 270 MB into `~/.cache/xpra/`. A
running session keeps its version; a later start removes one that nobody has
started for three days.
If the home directory is mounted `noexec`, set `SCIE_BASE` to another directory
in the account's environment, on the remote host also for its SSH commands. The
standalone Elsewindow honours the same variable, and both can share the directory.

## Install The Python Command

Install the latest published release with pip or pipx:

```bash
python3.14 -m pip install elsewindow
# or: pipx install elsewindow
elsewindow --help
elsewindow --diagnose
```

The version prepared by this source tree is recorded only in
[`.version`](../.version).

## Prepare A Source Checkout

From this project directory:

```bash
make standalone
./bin/elsewindow --help
```

`make standalone` builds the same executable that releases publish, and
`bin/elsewindow` starts it. After a source change the launcher refuses the old
build and asks for `make standalone` again. The build needs GNU Make, a system
Python 3.13 or 3.14 with `venv`, and network access for its pinned inputs.

## Download The Standalone Executable

GitHub Releases provide `elsewindow-linux-amd64` and `elsewindow-linux-arm64`;
`dpkg --print-architecture` names yours. Verify the file against the
release's `SHA256SUMS.txt` and set mode `0755`. The executable bundles Python,
Elsewindow, `ssh-wrapper`, and both YAML resources; it still requires system
OpenSSH, `false`, a graphical session, and GPU/VA-API
support where selected. The Xpra builds for arm64 have no hardware video:
an H.264 request falls back to the RGB profile there, with a warning. The two
hosts may have different architectures.

```bash
chmod 0755 ./elsewindow-linux-amd64
./elsewindow-linux-amd64 --diagnose
./elsewindow-linux-amd64 --ssh workstation -- xterm
```

## Start An Application

With a trusted OpenSSH alias:

```bash
elsewindow --ssh workstation -- xterm
```

With a direct host:

```bash
elsewindow --ssh desktop-user@host.example -- /usr/bin/xterm
```

From a container on this machine, without SSH:

```bash
elsewindow --podman toolbox -- xterm
elsewindow --docker toolbox -- xterm
elsewindow --lxc workstation -- xterm
elsewindow --podman --image my-apps --rm -- xterm
```

[Local containers](cli.md#local-containers) describes what the container needs, and when it is started, created, stopped and removed.

Application arguments begin after `--`. To request the reviewed adaptive-alpha
H.264 profile on the default gigabit LAN network profile while allowing only
local-to-remote clipboard synchronization:

```bash
elsewindow \
  --ssh workstation \
  --encoding-profile h264 \
  --network-profile gigabit_lan \
  --clipboard=to-server \
  -- /opt/application/bin/application
```

The [CLI reference](cli.md) owns every option, default, allowed value, and
combination rule, including [clipboard policy](cli.md#clipboard),
[logging](cli.md#log-level), and [persistent sessions](cli.md#persistent).
See [the Xpra guide](xpra.md) for runtime behavior, failure codes, and
ownership limits.
