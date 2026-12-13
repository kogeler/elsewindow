# GitHub workflow adapters.
#
# Workflows are triggers, not build systems: every executable step is a pinned
# action or one make target, and the logic behind these targets is tested,
# standard-library-only Python under .github/scripts/. Each adapter reads
# GitHub's own values (repository, commit, ref, event, job token in
# GITHUB_TOKEN, step-output file) from the Actions environment, never from make
# variables, and refuses any repository other than kogeler/elsewindow.
# Provider-neutral steps (check, package, standalone, audit, docs, live) stay
# ordinary targets so they run the same way locally.

GITHUB_SCRIPTS := .github/scripts
GITHUB_WORKFLOWS := $(GITHUB_SCRIPTS)/github_workflows.py
# Graphics and accelerator source-build prerequisites that the distribution and
# standalone smoke need on a fresh hosted runner. Nothing else installs system
# packages: startup and every other target only report what is missing.
GITHUB_RUNNER_PACKAGES := python3-venv python3-opengl python3-dev build-essential

.PHONY: github-version-check github-ci-result github-release-state \
	github-release-publish github-pr-body github-runner-packages

# BASE_REF: the exact base commit, empty for a manual run.
github-version-check:
	@$(SYSTEM_PYTHON) $(GITHUB_WORKFLOWS) version-gate

# CI_NEEDS: toJSON(needs) of the always-reporting CI gate job.
github-ci-result:
	@$(SYSTEM_PYTHON) $(GITHUB_WORKFLOWS) ci-result

github-release-state:
	@$(SYSTEM_PYTHON) $(GITHUB_WORKFLOWS) release-state

# dist/ holds exactly the downloaded CI artifacts; PyPI equality, the checksum
# file, and the release notes are generated and verified before any write.
github-release-publish: checksums release-notes
	@$(SYSTEM_PYTHON) $(GITHUB_WORKFLOWS) release-publish \
		--dist dist --notes '$(RELEASE_NOTES)'

github-pr-body:
	@$(SYSTEM_PYTHON) $(GITHUB_SCRIPTS)/pr_body.py sync --changelog CHANGELOG.md

github-runner-packages:
	@if [[ "$${GITHUB_ACTIONS:-}" != true || \
		"$${RUNNER_ENVIRONMENT:-}" != github-hosted ]]; then \
		printf '%s\n' 'github-runner-packages prepares only a GitHub-hosted runner' >&2; \
		exit 1; \
	fi
	@sudo apt-get update
	@sudo DEBIAN_FRONTEND=noninteractive apt-get install --yes \
		--no-install-recommends $(GITHUB_RUNNER_PACKAGES)
