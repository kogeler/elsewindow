# Getting Started

## Requirements

- Linux with OpenSSH and `false` locally;
- the maintained fork's Xpra at `~/.local/bin/xpra` on both hosts;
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
is unavailable and continues with the affected feature disabled. It never
installs system packages during startup.

## Install Xpra

Run the reviewed [`install_xpra_release.py`](../tools/install_xpra_release.py)
helper on both hosts, as the account that uses Xpra.
Generic upstream packages are not a supported substitute. See [why the
maintained fork is required](xpra.md#why-the-maintained-xpra-fork-is-required)
and which upstream fixes were accepted, issue-driven, or retained only in the
fork.

On Debian 13 or Ubuntu 26.04, amd64 or arm64, review the helper before use. The streamed
route is pending until the first reviewed `main` push:

```bash
( set -o pipefail; curl --proto '=https' --tlsv1.2 -fsSL 'https://raw.githubusercontent.com/kogeler/elsewindow/main/tools/install_xpra_release.py' | /usr/bin/python3 - )
```

Do not run the pipeline under `sudo`. The helper confirms the exact installed
Xpra through `/dev/tty`, verifies the complete release, and invokes
`/usr/bin/sudo` itself only for APT, which installs the native libraries. The
executable goes to `~/.local/bin/xpra` of the calling account; Elsewindow looks
only there, on both hosts, whatever `PATH` says. To install a specific canonical
release instead of the newest, append `--release NAME` (its version or exact
tag) after `/usr/bin/python3 -`. Run the helper again to update.

The first start of each release unpacks about 270 MB into `~/.cache/xpra/`. A
running session keeps its version; an unused one is removed at a later start.
If the home directory is mounted `noexec`, set `SCIE_BASE` to another directory
in the account's environment, on the remote host also for its SSH commands. The
standalone Elsewindow honours the same variable. In such a shared directory the
current Xpra release removes Elsewindow's unpacked copy while Elsewindow is not
running; the next start only unpacks it again.

Earlier Elsewindow releases used Xpra system packages and a local Python
environment. The helper offers to purge the packages; exit applications of
persistent sessions first, because they still run on them. The old environment in
`~/.local/share/elsewindow/` is no longer used and can be deleted.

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
OpenSSH, `false`, the maintained Xpra, a graphical session, and GPU/VA-API
support where selected. The Xpra builds for arm64 have no hardware video:
an H.264 request falls back to the RGB profile there, with a warning. The two
hosts may have different architectures.

```bash
chmod 0755 ./elsewindow-linux-amd64
./elsewindow-linux-amd64 --diagnose
./elsewindow-linux-amd64 --ssh-alias workstation -- xterm
```

## Start An Application

With a trusted OpenSSH alias:

```bash
elsewindow --ssh-alias workstation -- xterm
```

With a direct host:

```bash
elsewindow --host host.example --user desktop-user -- /usr/bin/xterm
```

Application arguments begin after `--`. To request the reviewed adaptive-alpha
H.264 profile on the default gigabit LAN network profile while allowing only
local-to-remote clipboard synchronization:

```bash
elsewindow \
  --ssh-alias workstation \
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
