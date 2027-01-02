# CI Contract

The workflows in [`.github/workflows/`](../../.github/workflows/) are active
from this repository root. All external actions use full immutable commit
SHAs, checkout credentials are disabled, and the workflow default permission
is `contents: read`.

Workflows are triggers, not build systems. Every step is either an external
action pinned to a full commit SHA or a single `make` target; no workflow
contains a script, a multi-line `run` block, a package cache keyed on a copied
file list, or `actions/github-script`. The GitHub-specific targets in
[`make/github.mk`](../../make/github.mk) run standard-library-only Python under
[`.github/scripts/`](../../.github/scripts/), unit-tested with fake HTTP
answers. Those scripts call the GitHub REST API through `urllib` with the job
token, which only the step that needs it receives as `GITHUB_TOKEN`, never
follow a redirect with credentials, and refuse any repository other than
`kogeler/elsewindow`. Every other target behaves the same locally:

| Workflow step | Make target | Logic |
|---|---|---|
| CI quality | `make doctor`, `make check` | `Makefile`, `tools/tree_policy.py`, `workflow_policy.py` |
| CI compatibility | `make test` | `Makefile` |
| CI distributions | `make package reproducibility smoke-wheel smoke-sdist` | `tools/` |
| CI standalone (amd64, arm64) | `make standalone smoke-standalone` | `tools/*standalone*.py` |
| CI audit, scheduled audit | `make audit` | `dependency_audit.py` |
| CI version | `make github-version-check` | `github_workflows.py version-gate` |
| CI provision | `make xpra-provision-test` | `tests/xpra_provision_acceptance.py` |
| CI live | `make live-test` | `tests/live_harness.py` |
| CI container (Podman, Docker and LXD, amd64 and arm64) | `make container-test-host`, `make container-lifecycle-test`, `make container-test` | `tools/container_test_host.py`, `tests/container_lifecycle_acceptance.py`, `tests/container_acceptance.py` |
| Scheduled Xpra pin check | `make xpra-pin-check` | `tools/xpra_test_release.py` |
| CI gate | `make github-ci-result` | `github_workflows.py ci-result` |
| Release state | `make github-release-state` | `github_workflows.py release-state` |
| GitHub release | `make github-release-publish` | `github_workflows.py release-publish` |
| PR changelog body | `make github-pr-body` | `pr_body.py sync` |
| Pages build | `make docs-audit` | `tools/audit_docs_site.py` |

[`ci.yml`](../../.github/workflows/ci.yml) owns these independent gates:

- quality, strict typing, policy, lock, documentation-link, deterministic
  package, actionlint, and confinement checks;
- the full unit/policy suite on CPython 3.13 and 3.14;
- normalized wheel/sdist build, two-tree reproducibility, clean installation,
  resources, console, and installed typing;
- native one-file build, smoke and a repeated byte-identical build on the official
  `ubuntu-26.04` and `ubuntu-26.04-arm` runners;
- exact-lock audit and pull-request dependency review; a pull request fails
  the audit only on findings its base does not already have, so a newly
  published advisory cannot block every pull request, including the updates
  that fix it. `main` pushes and releases audit strictly. A pull request from a
  fork has no dependency-graph access, so its review step is skipped and the
  audit job covers it;
- Python and Actions CodeQL;
- exact version validation, progression for a new or unpublished version, and
  ordinary maintenance changes that retain an already published current
  version while `Unreleased` notes accumulate;
- provisioning of Xpra on bare Debian 13 and Ubuntu 26.04 hosts on both architectures, using the
  maintained-fork standalone release pinned in `XPRA_TEST_RELEASE` and the job-scoped
  read token for rate-isolated API access inside its disposable hosts;
- one release-backed SSH/Xpra lifecycle gate using the standalone
  executable, over both transports, on a runner of each architecture. It resolves
  the same pinned release with the job token, because runners share the anonymous
  API limit of their addresses;
- applications of bare local Podman, Docker and LXD containers, Debian 13 and Ubuntu 26.04, on a
  runner of each architecture. The runner itself is the client, so a step before
  installs Xpra's client packages, Xvfb and LXD there; that step refuses any machine
  that is not a GitHub runner.

Each architecture job builds its executable natively; no cross-labeled
or foreign-platform artifact is accepted. Their labels come from the public
[GitHub runner-images inventory](https://github.com/actions/runner-images#available-images).

[`release.yml`](../../.github/workflows/release.yml) grants OIDC only to the
PyPI job and `contents: write` only to the GitHub publication job. Its reusable
CI gate runs only when exact publication-state inspection finds work for the
version currently stored in `.version`; an already complete release skips the
gate regardless of which files changed in the triggering push. The workflow
therefore performs the minimal external-state inspection on every direct
`main` push instead of treating a `.version` diff, an ordinary merge, or a
populated `Unreleased` section as release intent. The release candidates the
reusable CI preserves are kept for 30 days, the longest time the protected
`pypi` Environment can await approval. GitHub reads `uv.lock` natively for
its dependency graph, so no workflow submits a custom snapshot.

[`pr-body.yml`](../../.github/workflows/pr-body.yml) runs when a pull request
changes `CHANGELOG.md`. GitHub blocks `pull_request_target` in public
repositories, so it runs on `pull_request` and only for branches of this
repository: a fork never receives its `pull-requests: write` token, and a
fork's body stays unchanged. The job checks out the exact head and runs
`make github-pr-body`, which renders the bounded head changelog and copies a
populated `## Unreleased` section into one marker-delimited PR-body block
without requiring a new version. Manual text outside the block is preserved.
The adapter re-reads the body immediately before writing and never overwrites
a concurrent edit. This is the only workflow granted `pull-requests: write`;
it is never a required check, so its path filter cannot block a merge.

[`pages.yml`](../../.github/workflows/pages.yml) renders the current
repository documentation on direct `main` pushes that change documentation
inputs. Its build job has read-only permissions and runs the same strict offline
audit as `make check`, which is how the CI quality job covers documentation on
every pull request. Only the direct-main deploy job receives `pages: write` and
`id-token: write`; pull requests never start this workflow.

[`dependency-audit.yml`](../../.github/workflows/dependency-audit.yml) runs the
strict audit daily against the default branch, so a new advisory is reported
without waiting for a push. A red scheduled run or `main` audit means the
findings need a dependency update before the next release.

The same workflow checks that the fork still keeps the release pinned in
`XPRA_TEST_RELEASE`. Once that release is deleted, the provisioning and live gates
fail on every pull request, whatever it changes, so the check already fails when
five newer releases exist. [Move the pin](../development.md#pinned-xpra-test-release)
then; open Dependabot pull requests need `@dependabot rebase` afterwards if they
failed.

### Required status checks

The `main` ruleset requires one status check, `CI gate`, plus the ruleset's
CodeQL code scanning rule. That final `ci.yml` job needs every other job and
hands the needs context to `make github-ci-result`, which fails unless each one
succeeded. Only `Dependency review`, which needs a pull request, may be skipped,
and only outside pull requests; an unknown result fails too, and so does a
failure to check out or run the decision. Job names can change freely, and a
new job only has to join the gate's `needs`, which `make workflow-policy`
enforces.

GitHub waits indefinitely for a required check that a pull request never starts,
so every `pull_request` trigger that can carry a required check runs
unconditionally: no `paths`, `paths-ignore`, `branches`, or `branches-ignore`
filters. `make workflow-policy` enforces this for every workflow except one
that only writes pull-request metadata, which is never required. When a job must stay cheap for unrelated changes, let it start and
decide inside its steps instead of filtering the trigger. Renaming `CI gate`
also requires updating the ruleset in the same change. A pull request opened
before such a fix gets the check after its head is updated, for example with
`@dependabot rebase`.

Run `make validate-actions` after workflow changes. This locally checks syntax
and pinned actions in a checksum-bound actionlint container. `make check` also
runs [`workflow_policy.py`](../../.github/scripts/workflow_policy.py), which
requires SHA-pinned actions, single make invocations as the only `run` steps,
the job token only for steps that call the GitHub API, unfiltered required triggers, and
a CI gate that always reports and needs every other job; its own tests use
fixture workflows. The documentation audit validates generated routes, links,
anchors, canonical URLs, sitemap forms, `robots.txt`, and `llms.txt`.
Local success does not claim that hosted jobs ran.
