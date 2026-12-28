# Elsewindow

`elsewindow` starts one GUI application on a remote Linux host and shows
its windows through Xpra. One owned OpenSSH ControlMaster carries every Xpra
control channel; the command opens no forwarding or Xpra TCP listener and
cleans only the server, application process group, sockets, and runtime state
created by that invocation.

The application renders through the remote Wayland compositor and remote GPU.
By default only Xpra picture, input, clipboard, notification, and control
traffic crosses SSH. The opt-in [QUIC transport](doc/cli.md#data-transport)
moves the Xpra data stream to a UDP listener whose certificate and one-time
secret are delivered through that same SSH connection.

## Install And Run

Elsewindow runs on Linux with OpenSSH, `false`, and a local graphical session.
Both hosts need the [maintained Xpra build](#installing-the-maintained-xpra-build)
in `~/.local/bin/xpra` and a system Python 3.
[Optional desktop features](doc/cli.md#optional-desktop-features)
have separate system prerequisites: missing support produces a warning and
disables only that feature for the session. Startup never installs packages.

Take the [standalone executable](#standalone-linux-executable), or install the
latest published Python release (CPython 3.13 or 3.14) with pip or pipx:

```bash
python3.14 -m pip install elsewindow
# or: pipx install elsewindow
elsewindow --diagnose
elsewindow --ssh-alias workstation -- xterm
```

The version prepared by this source tree is recorded only in [`.version`](.version).

`--diagnose` checks packaged versions, profile digests, local commands, and that
the installed Xpra starts, without opening a connection.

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
  --host host.example \
  --user desktop-user \
  --port 2222 \
  -- /opt/application/bin/application
```

See the [CLI reference](doc/cli.md) for every option, default, and allowed
value, including encoding/network profiles, clipboard policy, logging, and
persistence. Repeat [`--env`](doc/cli.md#application-environment) to set remote
application variables or copy explicitly named local values. Reviewed profile
arguments come from the packaged YAML mirrors.
The [Xpra guide](doc/xpra.md) covers hardware, application, and lifecycle
behavior; the [security model](doc/security.md) explains clipboard and logging
trust boundaries.

## Installing The Maintained Xpra Build

[`tools/install_xpra_release.py`](tools/install_xpra_release.py) is a
standard-library installer for Debian 13 and Ubuntu 26.04 on amd64 and arm64. Run it on both
hosts as the account that uses Xpra. It resolves the newest canonical standalone
release from `kogeler/xpra:develop`, verifies the executable against the digest
that GitHub reports, the release's `SHA256SUMS`, and the identity in its build
manifest, installs the native libraries with APT, and puts the
executable at `~/.local/bin/xpra`. That one file holds Python, Xpra, and all of
its Python packages; nothing from the system Python is used. Elsewindow always
looks there, so `PATH` does not matter.

If Xpra system packages or an earlier executable exist, the installer lists them
and requires interactive confirmation before it replaces them. Pass
`--release NAME` (a version or exact tag) to install a specific canonical
release instead of the newest one; with a streamed script use
`/usr/bin/python3 - --release NAME`.

Elsewindow deliberately uses this maintained fork rather than treating a
generic upstream Xpra build as interchangeable. Project development uncovered
dozens of blocking Xpra defects: some fixes were accepted as direct upstream
contributions, some were implemented by the upstream maintainer after issue
reports, and some were not accepted after technical disagreements. The last
category requires continued maintenance of additional fork patches. The
[Xpra guide](doc/xpra.md#why-the-maintained-xpra-fork-is-required) explains
the resulting user compatibility boundary.

Review the installer and the [security contract](doc/security.md). The streamed
route below is pending until the first reviewed `main` push; it must not be
treated as available before then:

```bash
( set -o pipefail; curl --proto '=https' --tlsv1.2 -fsSL 'https://raw.githubusercontent.com/kogeler/elsewindow/main/tools/install_xpra_release.py' | /usr/bin/python3 - )
```

Do not prefix the pipeline or Python process with `sudo`: the executable belongs
to the calling account. The script reads its confirmation from the controlling
terminal and invokes `/usr/bin/sudo` itself only for APT.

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
  (published by the first reviewed direct `main` push)
- [Getting started](doc/getting-started.md)
- [Complete CLI reference](doc/cli.md)
- [Xpra behavior and lifecycle](doc/xpra.md)
- [Security model](doc/security.md)
- [Architecture](doc/architecture.md)
- [Development and validation](doc/development.md)
- [Contributing](doc/contributing.md)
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
