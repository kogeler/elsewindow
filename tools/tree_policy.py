# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Enforce the repository boundary on the current maintained tree.

Standard-library only; `make tree-policy` runs it on the real tree and unit
tests run it on fixture trees. The rules keep one project identity, keep
private host paths out of published documentation, keep Python from importing
another project or the Xpra implementation, keep the live harness on its one
automatic route, keep every project container transfer on the bounded payload
pipe, and keep every Markdown link relative and resolvable.
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

if __package__:
    from .project_tree import ProjectTreeError, project_files
else:
    from project_tree import ProjectTreeError, project_files

ROOT = Path(__file__).resolve().parents[1]
# Assembled from parts so this file never matches its own rules.
FOREIGN_IDENTITIES = (
    "remote_" + "ssh_" + "mcp",
    "remote-" + "ssh-" + "mcp",
    "remote_" + "ssh_" + "core",
    "remote_" + "xpra",
    "remote-" + "xpra-" + "run",
    "xpra_" + "lab",
    "xpra-" + "lab",
    "xpra " + "lab",
    "xpra." + "lab",
    "kogeler/" + "remote-" + "xpra",
    "Remote " + "Xpra Run",
)
PRIVATE_PATHS = ("/home/" + "agents/",)
FOREIGN_MODULES = frozenset(
    {
        "remote_" + "ssh_" + "mcp",
        "remote_" + "ssh_" + "core",
        "joplin_" + "md_" + "sync",
    }
)
HOST_LOCAL_DOCUMENT_MARKERS = (
    "/" + "home/",
    "/" + "Users/",
    "/" + "run/user/",
    "file" + "://",
    "\\" + "Users\\",
)
MANUAL_LIVE_ROUTES = (
    "--" + "scenario",
    "--" + "public-key",
    "--" + "identity-file",
    "strip-" + "session-environment",
    "fi" + "do",
)
HOST_FILESYSTEM_CHANNELS = ("podman" + " cp", "--" + "volume", "type=" + "bind")
MARKDOWN_LINK = re.compile(r"(?<!!)\[[^\]]*\]\(([^)]+)\)")


class TreePolicyError(ValueError):
    """The maintained tree violates the repository boundary."""


def _text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return None


def _imports(tree: ast.AST) -> set[str]:
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name.partition(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            modules.add(node.module.partition(".")[0])
    return modules


def _link_problem(root: Path, path: Path, raw_target: str) -> str | None:
    target = raw_target.strip().split(maxsplit=1)[0].strip("<>")
    parsed = urlsplit(target)
    if parsed.scheme in {"http", "https", "mailto"}:
        return None
    if parsed.scheme or target.startswith("/"):
        return "is not relative"
    relative = unquote(parsed.path)
    if not relative:
        return None
    resolved = (path.parent / relative).resolve()
    if not resolved.is_relative_to(root):
        return "leaves the project"
    if not resolved.exists():
        return "does not resolve"
    return None


def violations(root: Path) -> list[str]:
    """Return every boundary violation of the maintained tree under root."""
    root = root.resolve()
    found: list[str] = []
    for path in project_files(root):
        relative = path.relative_to(root)
        name = relative.as_posix()
        text = _text(path)
        if text is None:
            continue
        folded = text.casefold()
        for marker in (*FOREIGN_IDENTITIES, *PRIVATE_PATHS):
            if marker.casefold() in folded:
                found.append(f"{name}: foreign identity or private path {marker!r}")
        if path.suffix.lower() in {".md", ".rst"}:
            for marker in HOST_LOCAL_DOCUMENT_MARKERS:
                if marker in text:
                    found.append(f"{name}: host-local path marker {marker!r}")
        if path.suffix.lower() == ".md":
            for target in MARKDOWN_LINK.findall(text):
                problem = _link_problem(root, path, target)
                if problem is not None:
                    found.append(f"{name}: link {target!r} {problem}")
        if path.suffix == ".py":
            try:
                modules = _imports(ast.parse(text, filename=name))
            except SyntaxError as error:
                found.append(f"{name}: cannot parse: {error.msg}")
                continue
            for module in sorted(modules & FOREIGN_MODULES):
                found.append(f"{name}: imports another project {module!r}")
            if relative.parts[0] == "elsewindow" and "xpra" in modules:
                found.append(f"{name}: imports the Xpra implementation")
            if relative.parts[:2] == ("tests", "live_support"):
                for marker in MANUAL_LIVE_ROUTES:
                    if marker in folded:
                        found.append(f"{name}: manual live route {marker!r}")
        if name == "Makefile" or relative.parts[0] in {"make", "containers"}:
            for marker in HOST_FILESYSTEM_CHANNELS:
                if marker in folded:
                    found.append(f"{name}: host filesystem channel {marker!r}")
    return found


def main(argv: list[str] | None = None) -> int:
    """Check the tree and return a process status."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    arguments = parser.parse_args(argv)
    try:
        problems = violations(arguments.root)
    except (OSError, ProjectTreeError) as error:
        print(f"tree policy error: {error}", file=sys.stderr)
        return 1
    for problem in problems:
        print(f"tree policy: {problem}", file=sys.stderr)
    if problems:
        return 1
    print("tree policy passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
