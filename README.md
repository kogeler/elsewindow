# Elsewindow

`elsewindow` starts one GUI application on a remote Linux host and shows
its windows through Xpra. One owned OpenSSH ControlMaster carries every Xpra
control channel; the command opens no Xpra TCP listener, forwards nothing
unless you ask for [sound](doc/cli.md#sound), and
cleans only the server, application process group, sockets, and runtime state
created by that invocation.

The application renders through the remote Wayland compositor and remote GPU.
By default only Xpra picture, input, clipboard, notification, and control
traffic crosses SSH. The opt-in [QUIC transport](doc/cli.md#data-transport)
moves the Xpra data stream to a UDP listener whose certificate and one-time
secret are delivered through that same SSH connection.

## Install And Run

Elsewindow connects two Linux hosts, each Debian 13 or Ubuntu 26.04 on amd64 or
arm64. The local one needs OpenSSH, `false`, and a graphical session, and both need
a system Python 3. The [maintained Xpra build](#the-maintained-xpra-build)
needs no installation of its own: the first session puts it on both hosts.

Take the [standalone executable](#standalone-linux-executable), or install the
latest published Python release (CPython 3.13 or 3.14) with pip or pipx:

```bash
python3.14 -m pip install elsewindow
# or: pipx install elsewindow
elsewindow --diagnose
elsewindow --ssh workstation -- xterm
```

The version prepared by this source tree is recorded only in [`.version`](.version).

`--diagnose` checks packaged versions, profile digests, local commands and
packages, and that an installed Xpra starts, without opening a connection.

The published distribution resolves the exact reviewed
[`ssh-wrapper`](https://pypi.org/project/ssh-wrapper/) release pinned only in
[`pyproject.toml`](pyproject.toml) and locked with hashes in
[`uv.lock`](uv.lock).
For a source checkout, build the standalone executable and use the repository
launcher from any working directory:

```bash
make standalone
./bin/elsewindow --help
```

The launcher starts only that build and refuses one that no longer matches the
checkout's sources. No Python environment is needed at run time.

Use a direct authority when an OpenSSH alias is not appropriate:

```bash
elsewindow \
  --ssh desktop-user@host.example \
  --port 2222 \
  -- /opt/application/bin/application
```

A Podman, Docker or LXD container on this machine works without SSH, ports, or any
preparation of its own. A stopped one is started and stopped again, and `--image` creates a new one; see [local containers](doc/cli.md#local-containers):

```bash
elsewindow --podman toolbox -- xterm
elsewindow --lxc workstation -- xterm
elsewindow --docker --image my-apps --rm -- xterm
```

Their pixels go through [shared memory](doc/cli.md#shared-memory) without any encoding, which saves much
CPU time.

Add [`--audio`](doc/cli.md#sound) to hear the application, of an SSH host or a container. The option
gives the remote account the whole local sound server, including the microphone:

```bash
elsewindow --ssh workstation --audio -- spotify
```

See the [CLI reference](doc/cli.md) for every option, default, and allowed
value, including encoding/network profiles, clipboard policy, logging, and
persistence. Repeat [`--env`](doc/cli.md#application-environment) to set remote
application variables or copy explicitly named local values. Reviewed profile
arguments come from the packaged YAML mirrors.
The [Xpra guide](doc/xpra.md) covers hardware, application, and lifecycle
behavior; the [security model](doc/security.md) explains clipboard and logging
trust boundaries.

## The Maintained Xpra Build

Every session runs the same release of the maintained `kogeler/xpra` fork on both
hosts, as one standalone file in `~/.local/bin/xpra`. Elsewindow takes care of it
at the start of a session, on Debian 13 and Ubuntu 26.04, amd64 and arm64:

- equal releases on both hosts stay as they are, without a request to GitHub;
- if one host has none, or the two differ, both get the newest release;
  if that would stop persistent sessions, Elsewindow asks first;
- `--xpra-upgrade` puts the newest release on both hosts, and
  `--xpra-upgrade=VERSION` a certain one;
- missing system libraries are installed with APT and `sudo` after your consent;
  without `sudo`, the session ends with the list of packages.

Each host downloads its own build and verifies its SHA-256 digest before anything
is replaced. An Xpra from system packages is neither used nor changed.
[Xpra on both hosts](doc/cli.md#xpra-on-both-hosts) has the details.

Elsewindow deliberately uses this maintained fork rather than treating a
generic upstream Xpra build as interchangeable. Project development uncovered
dozens of blocking Xpra defects: some fixes were accepted as direct upstream
contributions, some were implemented by the upstream maintainer after issue
reports, and some were not accepted after technical disagreements. The last
category requires continued maintenance of additional fork patches. The
[Xpra guide](doc/xpra.md#why-the-maintained-xpra-fork-is-required) explains
the resulting user compatibility boundary.

## Standalone Linux Executable

GitHub Releases provide `elsewindow-linux-amd64` and `elsewindow-linux-arm64`
(`dpkg --print-architecture` names yours). Each is one file with Elsewindow,
CPython, `ssh-wrapper`, version metadata, and the reviewed YAML profiles. It
does not hold OpenSSH, Xpra, GPU drivers, VA-API, or distribution packages.
Verify the release's `SHA256SUMS.txt`, make the file executable, and start it
from any place:

```bash
chmod 0755 ./elsewindow-linux-amd64
./elsewindow-linux-amd64 --diagnose
```

The first start unpacks it once into `~/.cache/elsewindow/`; later starts run
from there, and a start removes other versions that were not used for a week.
On arm64 the Xpra build has no hardware video; sessions use the RGB profile.

## Documentation

- [Rendered documentation site](https://kogeler.github.io/elsewindow/)
- [Getting started](doc/getting-started.md)
- [Complete CLI reference](doc/cli.md)
- [Xpra behavior and lifecycle](doc/xpra.md)
- [Security model](doc/security.md)
- [Architecture](doc/architecture.md)
- [Development and validation](doc/development.md)
- [Contributing](doc/contributing.md)
- [Changelog](CHANGELOG.md)
- [Maintainer CI contract](doc/maintenance/CI.md)
- [Dependency maintenance](doc/maintenance/DEPENDENCIES.md)
- [Release maintenance](doc/maintenance/RELEASES.md)

The Pages workflow renders these same maintained Markdown files and validates
every generated route, local link, anchor, canonical URL, sitemap, crawler
file, and advertised `llms.txt` route without network access.

## Automatic Live Validation

`make live-test` resolves the fork release pinned in
[`XPRA_TEST_RELEASE`](XPRA_TEST_RELEASE), builds checksum-bound Ubuntu target and
Debian client images, and runs every ordinary and persistent lifecycle case over
both transports, SSH and QUIC, on a private rootless Podman network. A last case
covers the refusals of the QUIC listener. The payload excludes `elsewindow/`
source and carries the built standalone executable. The harness generates a fresh
Ed25519 key, performs exactly one authentication per invocation, verifies a visible
window and picture updates through the production profile assembler, preserves
an unrelated session, and removes only its labelled containers and network.
All product, test, and key material enters through validated tar streams; the
test uses no host bind, data volume, or copy channel.

Persistent cases exercise real systemd user services, linger consent, resumption
after client/SSH loss, stable application identity and cleanup on application
exit. The same matrix checks all four local/remote log sources in the local
journal and terminal, and only remote sources in the server journal, at the
selected log level. Enable this opt-in mode with
`--persistent`; see the [CLI reference](doc/cli.md#persistent).

Released under the [MIT License](LICENSE).
