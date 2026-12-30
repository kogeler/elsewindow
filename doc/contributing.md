# Contributing

Work from this project directory. Keep changes limited to Elsewindow and
its explicit published dependency contract.

Before submitting a change:

```bash
make format
make check
```

Packaging changes also require `make package reproducibility smoke`.
Documentation changes require `make docs-audit`. Workflow changes require
`make validate-actions`. Lifecycle or image changes require
`make live-preflight` and `make live-test`; changes to the
provisioning of Xpra require `make xpra-provision-test`; changes to the container mode
require `make container-test`.

Changes to its package lists or to image preparation also require the relevant
container acceptance target from [Development](development.md). Changes to
Xpra arguments require a fresh comparison with both canonical fork YAML files
and tests of the complete assembled argv.

The exact runtime pin and the lower-bounded maintainer dependency groups
belong in [`pyproject.toml`](../pyproject.toml). Run `make lock` and review the `uv.lock`
diff after changing a dependency. Do not hand-edit the lock.

Tests exercise code: public functions, command lines, and Make targets, with
fixtures. A test never asserts the literal text, values, counts, or inventory
of another maintained file such as the Makefile, a workflow, a Containerfile,
`pyproject.toml`, `AGENTS.md`, or documentation. Put such a rule into the
validator that owns it, [`tools/tree_policy.py`](../tools/tree_policy.py),
[`workflow_policy.py`](../.github/scripts/workflow_policy.py), or
[`lock_validation.py`](../.github/scripts/lock_validation.py), which
`make check` runs on the real tree, and test the validator with fixtures.

Elsewindow has no configuration files. Every parameter of the `elsewindow`
command is a flag with one `ELSEWINDOW_*` environment-variable alias (the
long flag name in upper case, dashes as underscores); an explicit flag wins
over its alias, and the alias wins over the built-in default. Add a flag, its
alias, its default, and its [CLI reference](cli.md) entry together.

## Changelog and release intent

Add release-worthy changes to the existing `## Unreleased` section in
[`CHANGELOG.md`](../CHANGELOG.md). Keep `.version` unchanged in an ordinary
pull request: multiple changes and multiple merged pull requests may
accumulate under `Unreleased` before a maintainer deliberately prepares a
release.

Changing `CHANGELOG.md` triggers the dedicated PR metadata workflow. It copies
the newest populated level-two section—normally `## Unreleased`, even when
`.version` did not change—into a marker-delimited block in the pull-request
body. Manual text outside that block is preserved. Do not edit or duplicate
the marker lines; update the changelog or write outside the managed block.

Only a deliberate release change advances `.version` and moves the accumulated
notes into one matching dated `## [X.Y.Z] - YYYY-MM-DD` section. Follow the
[release contract](maintenance/RELEASES.md) for that operation.

Review for these properties:

- no secondary authentication or reconnect path;
- no forwarding except the one socket of `--audio`, and no Xpra TCP listener;
- no configuration file; every parameter is a flag with its environment alias;
- cleanup targets only recorded owned resources;
- errors remain bounded and path-free;
- profile values have one YAML authority;
- package and image operations fail closed before mutation or publication;
- internal links are relative and repository-owned text is English;
- no source, test, documentation, or tool from another application project is
  present.

Do not commit generated caches, environments, image descriptors, package
archives, credentials, SSH material, or host paths.
