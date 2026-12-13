SHELL := /bin/bash
.SHELLFLAGS := -euo pipefail -c
.DEFAULT_GOAL := help
.NOTPARALLEL:

# Fragments resolve beside this file, whatever directory Make runs in.
MAKEFILE_DIR := $(dir $(abspath $(lastword $(MAKEFILE_LIST))))
SYSTEM_PYTHON ?= python3
PODMAN ?= podman
VENV_ROOT := $(shell /usr/bin/python3 -I elsewindow/machine.py)
ifeq ($(VENV_ROOT),)
$(error Cannot select machine-specific environments; check /etc/machine-id)
endif
RUNTIME_VENV := $(VENV_ROOT)/venv-runtime
XPRA_VENV := $(VENV_ROOT)/venv-xpra
QUALITY_VENV := $(VENV_ROOT)/venv-quality
TEST_VENV := $(VENV_ROOT)/venv-test
PACKAGE_VENV := $(VENV_ROOT)/venv-package
STANDALONE_VENV := $(VENV_ROOT)/venv-standalone
DOCS_VENV := $(VENV_ROOT)/venv-docs
RUNTIME_PYTHON := $(RUNTIME_VENV)/bin/python
QUALITY_PYTHON := $(QUALITY_VENV)/bin/python
TEST_PYTHON := $(TEST_VENV)/bin/python
PACKAGE_PYTHON := $(PACKAGE_VENV)/bin/python
STANDALONE_PYTHON := $(STANDALONE_VENV)/bin/python
DOCS_PYTHON := $(DOCS_VENV)/bin/python
MKDOCS := $(DOCS_VENV)/bin/mkdocs
RUFF := $(QUALITY_VENV)/bin/ruff
# uv is an ordinary PyPI package: Make installs the hash-pinned release from
# its one owner file into this machine's namespace. uv.lock is the only
# maintainer lock; every environment syncs the runtime pin plus one group.
UV_REQUIREMENTS := tools/uv/requirements.txt
UV_VENV := $(VENV_ROOT)/venv-uv
UV := $(UV_VENV)/bin/uv
LOCK := uv.lock
# Environments use exactly SYSTEM_PYTHON; uv neither downloads nor prefers its
# own managed interpreters.
export UV_PYTHON_DOWNLOADS := never
export UV_PYTHON_PREFERENCE := only-system
# --locked refuses a stale lock instead of rewriting it, --no-build accepts only
# published wheels, and the project itself is never installed: every
# environment imports the current source tree. uv resolves SYSTEM_PYTHON
# itself, so parsing this file never runs an interpreter from PATH.
UV_SYNC = $(UV) sync --quiet --locked --no-build --no-install-project \
	--no-default-groups --python '$(SYSTEM_PYTHON)'
# The installed product feeds the isolated Xpra additions to pip on hosts that
# have no uv, so every route that ships or prepares them exports the hashed
# requirement sets from the xpra and xpra-build groups of uv.lock. They are
# generated, never maintained or committed.
XPRA_LOCK := elsewindow/requirements-xpra.txt
XPRA_BUILD_LOCK := elsewindow/requirements-xpra-build.txt
UV_EXPORT = $(UV) export --quiet --locked --no-emit-project \
	--format requirements.txt
STANDALONE_ARCH ?=
RUNTIME_STATE := $(RUNTIME_VENV)/.$(LOCK)
DEPENDENCY_WHEEL_DIR := .artifacts/dependency-wheels
SOURCES := elsewindow tests tools doc/site .github/scripts
ARTIFACTS := .artifacts
RUNTIME_EXPORT := $(ARTIFACTS)/runtime-requirements.txt
RELEASE_NOTES := $(ARTIFACTS)/release-notes.md
COVERAGE_REPORT := $(ARTIFACTS)/coverage-report.md
COVERAGE_TOTAL := $(ARTIFACTS)/coverage-total.txt
override NORMALIZATION_EPOCH := 315532800
LOCK_UPGRADE ?=
# A base tree turns the audit into a pull-request gate: only findings the
# change adds fail. Empty means the strict main, release, and scheduled audit.
AUDIT_BASELINE ?=
TESTS ?=
LIVE_FROM ?=
ACTIONLINT_IMAGE := docker.io/rhysd/actionlint@sha256:b1934ee5f1c509618f2508e6eb47ee0d3520686341fec936f3b79331f9315667

GOVERNANCE_CONTEXT := containers/governance/Containerfile \
	containers/toolbox/entrypoint.sh tools/container_payload.py \
	$(UV_REQUIREMENTS)
GOVERNANCE_KEY = $(shell cat $(GOVERNANCE_CONTEXT) | sha256sum | cut -c1-16)
CONFINEMENT_TAG := localhost/elsewindow-confinement:$(GOVERNANCE_KEY)
COMPATIBILITY_TAG := localhost/elsewindow-python313:$(GOVERNANCE_KEY)
ACTIONLINT_CONTEXT := containers/actionlint/Containerfile \
	containers/toolbox/entrypoint.sh tools/container_payload.py
ACTIONLINT_KEY = $(shell { cat $(ACTIONLINT_CONTEXT); \
	printf '%s' '$(ACTIONLINT_IMAGE)'; } | sha256sum | cut -c1-16)
ACTIONLINT_TAG := localhost/elsewindow-actionlint:$(ACTIONLINT_KEY)

PROJECT_ARCHIVE = $(SYSTEM_PYTHON) tools/create_live_payload.py
PAYLOAD_MERGE = $(SYSTEM_PYTHON) tools/container_payload.py merge \
	--destination=. --allow-empty
BOX_CONFINE := --rm --interactive --network=none --userns=auto:size=2048 \
	--security-opt=no-new-privileges --cap-drop=ALL --read-only \
	--read-only-tmpfs=false --ipc=private --pid=private --uts=private \
	--cgroupns=private --systemd=false --no-hosts --unsetenv-all --umask=077 \
	--pids-limit=1024 --memory=8g --memory-swap=8g \
	--ulimit=nofile=4096:4096 --log-driver=none --timeout=1800 --pull=never \
	--tmpfs=/tmp:rw,nosuid,nodev,size=512m,mode=1777 \
	--tmpfs=/work:rw,exec,nosuid,nodev,size=2g,mode=1777 \
	--env=HOME=/tmp/home --env=LANG=C.UTF-8 --env=LC_ALL=C.UTF-8 \
	--env=TZ=UTC --env=PATH=/usr/local/bin:/usr/bin:/bin
BOX_ONLINE = $(subst --network=none,--network=slirp4netns,$(BOX_CONFINE))
LOCK_ONLINE = $(subst size=512m,size=4g,$(BOX_ONLINE))

include $(MAKEFILE_DIR)make/github.mk

.PHONY: help uv-venv runtime-venv runtime-python-venv xpra-venv xpra-opengl-check quality-venv test-venv package-venv standalone-venv \
	docs-venv docs-build docs-audit docs-serve \
	dev-venv dependency-wheels package build standalone smoke-wheel smoke-sdist \
	smoke-standalone smoke reproducibility checksums lock lock-check xpra-requirements \
	refresh-dependencies format format-check lint type-check bandit \
	test test-focused syntax shellcheck lock-validate tree-policy workflow-policy \
	audit audit-raw licenses outdated \
	release-notes coverage-report \
	governance-image compatibility-image validator-image-actionlint \
	validate-actions compatibility-python test-network-block confinement-test \
	doctor image-key image-save-governance image-load-governance \
	xpra-release-status xpra-images xpra-installer-test live-preflight live-test \
	clean-containers check ci clean

help:
	@printf '%s\n' \
		'make runtime-venv       Prepare Elsewindow and isolated local Xpra environments' \
		'make xpra-venv          Prepare only the local Xpra additions' \
		'make xpra-opengl-check  Diagnose local OpenGL using the owned Xpra environment' \
		'make package            Build and validate the wheel and source archive' \
		'make standalone         Build and validate this host architecture binary' \
		'make smoke              Clean-smoke Python artifacts and native binary' \
		'make reproducibility    Compare two clean wheel and sdist builds' \
		'make docs-audit         Render and audit the documentation site' \
		'make docs-serve         Serve the rendered documentation locally' \
		'make lock               Update uv.lock after editing pyproject.toml' \
		'make lock-check         Verify uv.lock without rewriting it' \
		'make refresh-dependencies Upgrade the complete locked graph' \
		'make xpra-requirements  Export the shipped Xpra hash locks from uv.lock' \
		'make test-focused TESTS=tests/test_x.py Run selected tests without coverage' \
		'make check              Run the complete local governance gate' \
		'make ci                 Run host checks, audit, and Python 3.13 compatibility' \
		'make audit              Enforce reviewed vulnerability exceptions' \
		'                        (AUDIT_BASELINE=DIR: only findings absent there fail)' \
		'make release-notes      Render the current changelog section' \
		'make github-...         GitHub workflow adapters (make/github.mk)' \
		'make live-test          Run the automatic Xpra lifecycle matrix' \
		'make live-test LIVE_FROM=CASE Resume at a fixed failed case, then run completely'

runtime-venv: runtime-python-venv xpra-venv

xpra-venv: runtime-python-venv xpra-requirements
	@PYTHONPATH='$(CURDIR)' ELSEWINDOW_XPRA_VENV='$(CURDIR)/$(XPRA_VENV)' \
		$(RUNTIME_PYTHON) -m elsewindow --prepare-xpra

xpra-opengl-check: runtime-venv
	@'$(XPRA_VENV)/bin/xpra' opengl

# Reused only while the installed uv is the exact pinned release.
uv-venv:
	@pinned=$$(sed -n 's/^uv==\([^ ]*\) .*/\1/p' '$(UV_REQUIREMENTS)'); \
	if [[ ! -x '$(UV)' ]] || \
		[[ "$$('$(UV)' --version 2>/dev/null | cut -d' ' -f2)" != "$$pinned" ]]; then \
		if [[ -e '$(UV_VENV)' ]]; then find '$(UV_VENV)' -depth -delete; fi; \
		'$(SYSTEM_PYTHON)' -m venv '$(UV_VENV)'; \
		'$(UV_VENV)/bin/python' -m pip install --quiet --require-hashes \
			--only-binary=:all: --no-deps --requirement '$(UV_REQUIREMENTS)'; \
	fi

# Every sync revalidates the complete current lock and removes anything it does
# not name; the runtime check then proves the exact pyproject.toml pin.
define sync_environment
	@UV_PROJECT_ENVIRONMENT='$(1)' $(UV_SYNC) $(2)
	@'$(1)/bin/python' -I tools/runtime_dependency.py --check-installed
endef

# The repository launcher refuses a runtime whose recorded lock differs.
runtime-python-venv: uv-venv
	@rm -f -- '$(RUNTIME_STATE)'
	$(call sync_environment,$(RUNTIME_VENV),)
	@cp -- '$(LOCK)' '$(RUNTIME_STATE)'

quality-venv: uv-venv
	$(call sync_environment,$(QUALITY_VENV),--group quality)

test-venv: uv-venv
	$(call sync_environment,$(TEST_VENV),--group test)

package-venv: uv-venv
	$(call sync_environment,$(PACKAGE_VENV),--group package)

standalone-venv: uv-venv
	$(call sync_environment,$(STANDALONE_VENV),--group standalone)

docs-venv: uv-venv
	$(call sync_environment,$(DOCS_VENV),--group docs)

dev-venv: quality-venv test-venv package-venv standalone-venv docs-venv

docs-build: docs-venv
	@$(MKDOCS) build --clean --strict

docs-audit: docs-build
	@$(SYSTEM_PYTHON) tools/audit_docs_site.py \
		--site-dir site --site-url 'https://kogeler.github.io/elsewindow/'

docs-serve: docs-venv
	@$(MKDOCS) serve --strict

dependency-wheels: package-venv xpra-requirements
	@if [[ -e '$(DEPENDENCY_WHEEL_DIR)' ]]; then \
		find '$(DEPENDENCY_WHEEL_DIR)' -depth -delete; \
	fi
	@mkdir -p '$(DEPENDENCY_WHEEL_DIR)'
	@$(UV) export --quiet --locked --no-default-groups --no-emit-project \
		--format requirements.txt --output-file '$(RUNTIME_EXPORT)'
	@$(PACKAGE_PYTHON) -m pip download --quiet --require-hashes \
		--only-binary=:all: --no-deps --dest '$(DEPENDENCY_WHEEL_DIR)' \
		--requirement '$(RUNTIME_EXPORT)'
	@$(PACKAGE_PYTHON) tools/download_xpra_dependencies.py '$(DEPENDENCY_WHEEL_DIR)'

package: package-venv xpra-requirements
	@$(PACKAGE_PYTHON) tools/build_distributions.py \
		--python '$(PACKAGE_PYTHON)' --output dist --epoch '$(NORMALIZATION_EPOCH)'
	@$(SYSTEM_PYTHON) tools/verify_distribution.py dist \
		--epoch '$(NORMALIZATION_EPOCH)'

build: package

standalone: standalone-venv xpra-requirements
	@arch=$$($(STANDALONE_PYTHON) -c \
		'from tools.build_standalone import standalone_architecture; print(standalone_architecture())'); \
	requested='$(STANDALONE_ARCH)'; \
	if [[ -n "$$requested" && "$$requested" != "$$arch" ]]; then \
		printf 'Native architecture %s does not match STANDALONE_ARCH=%s\n' \
			"$$arch" "$$requested" >&2; exit 1; \
	fi; \
	$(STANDALONE_PYTHON) tools/build_standalone.py \
		--python '$(STANDALONE_PYTHON)' --output dist \
		--epoch '$(NORMALIZATION_EPOCH)' --expected-architecture "$$arch"; \
	$(SYSTEM_PYTHON) tools/verify_standalone.py "dist/elsewindow-linux-$$arch" \
		--provenance "$(ARTIFACTS)/standalone-provenance-$$arch.json" \
		--architecture "$$arch" --epoch '$(NORMALIZATION_EPOCH)'

smoke-wheel: package dependency-wheels quality-venv
	@$(SYSTEM_PYTHON) tools/smoke_distribution.py --kind wheel \
		--dist-dir dist --dependency-dist '$(DEPENDENCY_WHEEL_DIR)' \
		--python '$(SYSTEM_PYTHON)' --mypy '$(QUALITY_VENV)/bin/mypy' \
		--build-python '$(PACKAGE_PYTHON)'

smoke-sdist: package dependency-wheels quality-venv
	@$(SYSTEM_PYTHON) tools/smoke_distribution.py --kind sdist \
		--dist-dir dist --dependency-dist '$(DEPENDENCY_WHEEL_DIR)' \
		--python '$(SYSTEM_PYTHON)' --mypy '$(QUALITY_VENV)/bin/mypy' \
		--build-python '$(PACKAGE_PYTHON)'

smoke-standalone: standalone dependency-wheels
	@arch=$$($(STANDALONE_PYTHON) -c \
		'from tools.build_standalone import standalone_architecture; print(standalone_architecture())'); \
	$(SYSTEM_PYTHON) tools/smoke_standalone.py "dist/elsewindow-linux-$$arch" \
		--dependency-dist '$(DEPENDENCY_WHEEL_DIR)'

smoke: smoke-wheel smoke-sdist smoke-standalone

reproducibility: package-venv xpra-requirements
	@$(SYSTEM_PYTHON) tools/verify_reproducible.py \
		--python '$(PACKAGE_PYTHON)' --epoch '$(NORMALIZATION_EPOCH)'

checksums:
	@$(SYSTEM_PYTHON) tools/checksums.py --directory dist

governance-image:
	@$(PODMAN) image exists '$(CONFINEMENT_TAG)' || { \
		$(PROJECT_ARCHIVE) | $(PODMAN) build --quiet --pull=missing \
			--target confinement --tag '$(CONFINEMENT_TAG)' \
			--file containers/governance/Containerfile - >/dev/null; }

compatibility-image:
	@$(PODMAN) image exists '$(COMPATIBILITY_TAG)' || { \
		$(PROJECT_ARCHIVE) | $(PODMAN) build --quiet --pull=missing \
			--target compatibility --tag '$(COMPATIBILITY_TAG)' \
			--file containers/governance/Containerfile - >/dev/null; }

# uv resolves the universal lock with the pinned uv and never builds a package.
lock: uv-venv
	@$(UV) lock --no-build $(LOCK_UPGRADE)
	@chmod 0644 '$(LOCK)'

lock-check: uv-venv
	@$(UV) lock --check --no-build

refresh-dependencies:
	@$(MAKE) lock LOCK_UPGRADE=--upgrade

# Exported from the current lock on every use, so a shipped Xpra lock can never
# drift from uv.lock, whichever tool or person updated it.
xpra-requirements: uv-venv
	@$(UV_EXPORT) --only-group xpra --output-file '$(XPRA_LOCK)'
	@$(UV_EXPORT) --only-group xpra-build --output-file '$(XPRA_BUILD_LOCK)'
	@chmod 0644 '$(XPRA_LOCK)' '$(XPRA_BUILD_LOCK)'

format: quality-venv
	@$(RUFF) check --fix $(SOURCES)
	@$(RUFF) format $(SOURCES)

format-check: quality-venv
	@$(RUFF) format --check $(SOURCES)

lint: quality-venv
	@$(RUFF) check $(SOURCES)

type-check: quality-venv
	@$(QUALITY_PYTHON) -m mypy

# The workflow adapters hold the job token, so they get the same scan.
bandit: quality-venv
	@$(QUALITY_PYTHON) -m bandit -q -c pyproject.toml -r elsewindow tools doc/site \
		.github/scripts/github_api.py .github/scripts/github_workflows.py \
		.github/scripts/pr_body.py

test: test-venv
	@mkdir -p '$(ARTIFACTS)'; status=0; $(TEST_PYTHON) -m pytest || status=$$?; \
		$(TEST_PYTHON) -m coverage report --format=markdown > '$(COVERAGE_REPORT)'; \
		$(TEST_PYTHON) -m coverage report --format=total > '$(COVERAGE_TOTAL)'; \
		cp -- coverage.xml '$(ARTIFACTS)/coverage.xml'; exit $$status

# The smallest real test after an atomic change; `make test` stays the complete
# coverage-gated suite.
test-focused: test-venv
	@if [[ -z '$(strip $(TESTS))' ]]; then \
		printf '%s\n' 'set TESTS to pytest paths or node IDs, for example TESTS=tests/test_desktop.py' >&2; \
		exit 2; \
	fi
	@$(TEST_PYTHON) -m pytest --no-cov $(TESTS)

syntax: test-venv
	@$(TEST_PYTHON) -m compileall -q \
		elsewindow tests tools doc/site .github/scripts
	@bash -n bin/elsewindow containers/toolbox/entrypoint.sh \
		containers/live-target/entrypoint.sh containers/live-target/install-base.sh

shellcheck: governance-image
	@$(PROJECT_ARCHIVE) | $(PODMAN) run $(BOX_CONFINE) '$(CONFINEMENT_TAG)' \
		shellcheck bin/elsewindow containers/toolbox/entrypoint.sh \
		containers/live-target/entrypoint.sh containers/live-target/install-base.sh

lock-validate:
	@$(SYSTEM_PYTHON) .github/scripts/lock_validation.py

# Repository-boundary and workflow rules live in these validators, never in
# tests that read another file's text.
tree-policy:
	@$(SYSTEM_PYTHON) tools/tree_policy.py

workflow-policy:
	@$(SYSTEM_PYTHON) .github/scripts/workflow_policy.py

audit: quality-venv
	@$(QUALITY_PYTHON) .github/scripts/dependency_audit.py --uv '$(UV)' \
		$(if $(AUDIT_BASELINE),--baseline-root '$(AUDIT_BASELINE)')

audit-raw: quality-venv
	@$(QUALITY_PYTHON) -m pip_audit --local --strict

licenses: quality-venv standalone-venv
	@$(QUALITY_PYTHON) -m piplicenses --python '$(STANDALONE_PYTHON)' \
		--format=markdown

outdated: uv-venv
	@$(UV) tree --outdated --depth=1 --all-groups

version-check:
	@$(SYSTEM_PYTHON) .github/scripts/version.py check

release-notes:
	@mkdir -p '$(ARTIFACTS)'
	@$(SYSTEM_PYTHON) .github/scripts/version.py notes --output '$(RELEASE_NOTES)'

coverage-report:
	@test -f '$(COVERAGE_TOTAL)' || { \
		printf 'No coverage data; run make test first.\n' >&2; exit 1; }
	@total=$$(cat '$(COVERAGE_TOTAL)'); threshold=$$($(SYSTEM_PYTHON) -c \
		'import pathlib,tomllib; print(tomllib.loads(pathlib.Path("pyproject.toml").read_text())["tool"]["coverage"]["report"]["fail_under"])'); \
		printf '### Coverage: %s%% (threshold %s%%)\n\n' "$$total" "$$threshold"; \
		cat '$(COVERAGE_REPORT)'

test-network-block: governance-image
	@$(PROJECT_ARCHIVE) | $(PODMAN) run $(BOX_CONFINE) '$(CONFINEMENT_TAG)' \
		python -c 'import socket; sock=socket.socket(); sock.settimeout(0.2); raise SystemExit(sock.connect_ex(("1.1.1.1",443)) == 0)'

confinement-test: governance-image
	@$(PROJECT_ARCHIVE) | $(PODMAN) run $(BOX_CONFINE) '$(CONFINEMENT_TAG)' sh -ceu \
		'test "$$(id -u)" -ne 0; grep -Eq "^CapEff:[[:space:]]+0+$$" /proc/self/status; \
		grep -Eq "^NoNewPrivs:[[:space:]]+1$$" /proc/self/status; \
		grep -Eq "^Seccomp:[[:space:]]+2$$" /proc/self/status; \
		test ! -e .git; test ! -S /run/podman/podman.sock; \
		test ! -S /var/run/docker.sock; test -z "$${SSH_AUTH_SOCK:-}"; \
		test -z "$${GITHUB_TOKEN:-}"; touch /tmp/write /work/write; \
		touch elsewindow/.container-mutation'
	@test ! -e elsewindow/.container-mutation

# The universal lock already covers the declared minimum Python, so the
# compatibility run installs the same locked test graph instead of resolving.
compatibility-python: compatibility-image
	@$(PROJECT_ARCHIVE) | $(PODMAN) run $(LOCK_ONLINE) '$(COMPATIBILITY_TAG)' sh -ceu \
		'UV_PYTHON_DOWNLOADS=never UV_PROJECT_ENVIRONMENT=/tmp/python313-tests \
			uv sync --quiet --locked --no-build --no-install-project \
			--no-default-groups --group test --python /usr/local/bin/python3.13; \
		/tmp/python313-tests/bin/python -I tools/runtime_dependency.py --check-installed; \
		/tmp/python313-tests/bin/python -m pytest'

validator-image-actionlint:
	@$(PODMAN) image exists '$(ACTIONLINT_TAG)' || { \
		$(PROJECT_ARCHIVE) | $(PODMAN) build --quiet --pull=missing \
			--build-arg ACTIONLINT_IMAGE='$(ACTIONLINT_IMAGE)' \
			--tag '$(ACTIONLINT_TAG)' --file containers/actionlint/Containerfile - \
			>/dev/null; }

validate-actions: validator-image-actionlint
	@$(PROJECT_ARCHIVE) | $(PODMAN) run $(BOX_CONFINE) '$(ACTIONLINT_TAG)' \
		actionlint -no-color -config-file .github/actionlint.yaml \
		.github/workflows/*.yml

doctor:
	@for required in sha256sum '$(SYSTEM_PYTHON)' '$(PODMAN)'; do \
		type -P "$$required" >/dev/null || { \
			printf 'required command not found: %s\n' "$$required" >&2; exit 1; }; \
	done
	@test "$$($(PODMAN) info --format '{{.Host.Security.Rootless}}')" = true

image-key:
	@printf '%s\n' 'governance=$(GOVERNANCE_KEY)' 'actionlint=$(ACTIONLINT_KEY)'

image-save-governance: governance-image
	@mkdir -p '$(ARTIFACTS)/images'; $(PODMAN) save --quiet --format oci-archive \
		'$(CONFINEMENT_TAG)' > '$(ARTIFACTS)/images/governance.tar'

image-load-governance:
	@$(PODMAN) load --quiet < '$(ARTIFACTS)/images/governance.tar' >/dev/null
	@$(PODMAN) image exists '$(CONFINEMENT_TAG)'

# Defaults to the XPRA_TEST_RELEASE pin used by xpra-images and
# xpra-installer-test; XPRA_RELEASE=NAME selects another, XPRA_RELEASE= the newest.
XPRA_RELEASE = $(shell $(SYSTEM_PYTHON) tools/xpra_test_release.py)

xpra-release-status:
	@$(SYSTEM_PYTHON) tools/install_xpra_release.py resolve \
		$(if $(XPRA_RELEASE),--release '$(XPRA_RELEASE)')

xpra-images:
	@PODMAN='$(PODMAN)' $(SYSTEM_PYTHON) tools/prepare_xpra_images.py prepare

xpra-installer-test:
	@$(SYSTEM_PYTHON) tests/xpra_installer_acceptance.py

LIVE_HARNESS := tests/live_harness.py
LIVE_WHEEL := dist/elsewindow-$(shell cat .version)-py3-none-any.whl
LIVE_CLIENT_CONFINE = --pull=never --userns=auto:size=2048 \
	--security-opt=no-new-privileges --cap-drop=ALL --read-only \
	--read-only-tmpfs=false --ipc=private --pid=private --uts=private \
	--cgroupns=private --systemd=false --no-hosts --unsetenv-all --umask=077 \
	--pids-limit=1024 --memory=8g --memory-swap=8g \
	--ulimit=nofile=4096:4096 --log-driver=none --timeout=1800 \
	--tmpfs=/run:rw,nosuid,nodev,size=64m,mode=0755 \
	--tmpfs=/tmp:rw,nosuid,nodev,size=512m,mode=1777 \
	--tmpfs=/work:rw,exec,nosuid,nodev,size=2g,mode=1777 \
	--mount=type=tmpfs,destination=/home/box,tmpfs-size=16777216,tmpfs-mode=0700,chown=true \
	--env=HOME=/home/box --env=LANG=C.UTF-8 --env=LC_ALL=C.UTF-8 \
	--env=TZ=UTC --env=PATH=/usr/local/bin:/usr/bin:/bin
LIVE_TARGET_CONFINE = --pull=never --userns=auto:size=2048 \
	--cap-drop=ALL --cap-add=AUDIT_WRITE \
	--cap-add=CHOWN --cap-add=DAC_OVERRIDE --cap-add=FOWNER --cap-add=KILL \
	--cap-add=NET_ADMIN --cap-add=NET_BIND_SERVICE --cap-add=SETGID \
	--cap-add=SETUID --cap-add=SETPCAP --cap-add=SYS_CHROOT --ipc=private --pid=private \
	--uts=private --cgroupns=private --systemd=always --pids-limit=512 \
	--memory=1g --memory-swap=1g --log-driver=k8s-file \
	--tmpfs=/tmp:rw,nosuid,nodev,size=512m,mode=1777

live-preflight: runtime-python-venv xpra-images
	@target_image=$$($(SYSTEM_PYTHON) tools/prepare_xpra_images.py image --role target); \
	client_image=$$($(SYSTEM_PYTHON) tools/prepare_xpra_images.py image --role client); \
	PYTHONPATH='$(CURDIR)' PODMAN='$(PODMAN)' $(RUNTIME_PYTHON) $(LIVE_HARNESS) \
		--target-image "$$target_image" --client-image "$$client_image" --preflight-only

live-test: runtime-python-venv package xpra-images
	@target_image=$$($(SYSTEM_PYTHON) tools/prepare_xpra_images.py image --role target); \
	client_image=$$($(SYSTEM_PYTHON) tools/prepare_xpra_images.py image --role client); \
	$(SYSTEM_PYTHON) tools/create_live_payload.py \
		--packaged-wheel '$(LIVE_WHEEL)' | PODMAN='$(PODMAN)' \
	ELSEWINDOW_LIVE_CLIENT_CONFINE='$(LIVE_CLIENT_CONFINE)' \
	ELSEWINDOW_LIVE_TARGET_CONFINE='$(LIVE_TARGET_CONFINE)' \
	PYTHONPATH='$(CURDIR)' $(RUNTIME_PYTHON) $(LIVE_HARNESS) \
		--target-image "$$target_image" \
		--client-image "$$client_image" \
		$(if $(strip $(LIVE_FROM)),--from-case '$(strip $(LIVE_FROM))')

clean-containers:
	@containers=$$($(PODMAN) ps --all --quiet --filter \
		'label=io.elsewindow.live.owner' 2>/dev/null); \
	if [[ -n "$$containers" ]]; then $(PODMAN) rm --force --time 5 $$containers >/dev/null; fi
	@networks=$$($(PODMAN) network ls --quiet --filter \
		'label=io.elsewindow.live.owner' 2>/dev/null); \
	if [[ -n "$$networks" ]]; then $(PODMAN) network rm --force $$networks >/dev/null; fi

check: format-check lint type-check bandit test package reproducibility docs-audit syntax \
	shellcheck lock-check lock-validate tree-policy workflow-policy \
	test-network-block confinement-test version-check validate-actions

ci: check audit compatibility-python

clean:
	@find elsewindow tests tools doc/site .github/scripts -type f \
		-path '*/__pycache__/*' -delete
	@find elsewindow tests tools doc/site .github/scripts -depth -type d \
		-name __pycache__ -empty -delete
	@for path in '$(RUNTIME_VENV)' '$(XPRA_VENV)' '$(QUALITY_VENV)' '$(TEST_VENV)' \
		'$(PACKAGE_VENV)' '$(STANDALONE_VENV)' '$(DOCS_VENV)' '$(UV_VENV)' .pytest_cache \
		.ruff_cache .mypy_cache .coverage coverage.xml '$(ARTIFACTS)' \
		__pycache__ build dist site elsewindow.egg-info; do \
		if [[ -e "$$path" ]]; then find "$$path" -depth -delete; fi; \
	done
