# Release Contract

`.version` is the only human-maintained stable semantic version. After a
release, leave it at the published value while ordinary changes accumulate in
the `## Unreleased` section of `CHANGELOG.md`. A pull request does not imply a
new release, and any number of merged pull requests may share that unreleased
section without changing package metadata or invoking publication.

When a maintainer deliberately prepares a release, advance `.version` once,
move the accumulated notes into one dated `## [X.Y.Z] - YYYY-MM-DD` section,
retain the empty `## Unreleased` heading for later work, and run
`make version-check`. Dynamic package metadata, `elsewindow.__version__`, the
`vX.Y.Z` tag, release name, and generated notes all resolve from that value.

When a pull request changes `CHANGELOG.md`, repository automation copies its
newest populated level-two section into one managed block in the pull-request
body. This means populated `Unreleased` notes are shown even though `.version`
is unchanged. Manual text outside the block remains contributor-owned;
malformed or duplicate markers fail closed.

The release inventory is exact:

| Destination | Artifacts |
|---|---|
| PyPI | wheel and sdist only |
| GitHub Release | the same wheel and sdist bytes, the Linux amd64 and arm64 executables, `SHA256SUMS.txt` |

Reusable CI builds every byte once. Publication jobs only download those
verified artifacts; they never rebuild. Equivalent clean source trees must
produce byte-identical normalized wheel, sdist and executable bytes. The
executable also carries checked provenance of its pinned inputs.

On every direct `main` push, the state job (`make github-release-state`) first
inspects PyPI and GitHub independently. Release need is determined by that external state, never merely
by whether `.version` changed. Existing project, version, tag, tagged source
commit, notes, filename, type, size, SHA-256, yanked state, executable
inventory, and checksum bytes must all match. A complete published match is a
no-op even when `main` and `Unreleased` have advanced: the reusable release CI
and both publication jobs are skipped, and metadata is checked against the
immutable tagged source instead of the new head. An exact draft may resume by
uploading only missing artifacts. Unexpected, duplicate, incomplete
published, moved-tag, or byte-conflicting state fails without deletion or
overwrite.

PyPI publication uses the pinned official action, one GitHub Environment named
`pypi`, and job-scoped `id-token: write`. No API token or password is accepted.
The reusable CI keeps the release candidates for 30 days, the longest time the
`pypi` Environment can await approval, so a late approval still finds them.
GitHub publication (`make github-release-publish`) starts only after PyPI
succeeds or is already an exact match. It first requires the downloaded wheel
and sdist to equal PyPI byte for byte, then creates or recovers an exact draft,
verifies every existing and new asset, uploads `SHA256SUMS.txt` last, and
publishes the immutable `vX.Y.Z` release.

A release run that awaits the `pypi` approval stays open, and release runs of
`main` never overlap: the run of a later push waits until the open one is approved,
rejected or cancelled. To skip a prepared version, cancel its waiting run, and move its
changelog section into that of the next version before that one is merged. The release
notes hold only the section of the released version, so a section left behind would
never be published. Describe the changes since the last published version, without
steps that exist only in the skipped one.

Never edit the notes of a published release on GitHub: the state job compares them with
the tagged `CHANGELOG.md`, and every later `main` push would fail.

The repository settings that publication relies on are:

1. the GitHub `pypi` Environment with a required reviewer;
2. the PyPI Trusted Publisher for repository
   `kogeler/elsewindow`, workflow `release.yml`, environment `pypi`;
3. GitHub Pages with GitHub Actions as the source and a protected `github-pages`
   Environment;
4. private vulnerability reporting and the `main` ruleset with the
   [required checks](CI.md#required-status-checks).

After a publication, verify the hosted hashes and the canonical documentation site.

Local gates always read the current filesystem bytes, including maintained
changes that are not committed. Distribution normalization uses a fixed
ZIP-compatible epoch and never reads a commit timestamp. Artifact and source
digests describe produced release evidence; they are not cached gate results
and cannot authorize skipping a later validation run.

Pages publication is owned only by the narrow workflow described in [the CI
contract](CI.md). Never create a tag, release, upload, publisher, or repository
setting as part of a local validation run.
