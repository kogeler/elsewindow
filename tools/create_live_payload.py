"""Stream the current project as one bounded tar archive."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import container_payload
from tools.build_standalone import StandaloneBuildError, current
from tools.project_tree import ProjectTreeError, project_files


def entries(
    standalone: Path | None = None,
) -> tuple[container_payload.PayloadEntry, ...]:
    selected = tuple(
        container_payload.PayloadEntry(
            path, PurePosixPath(path.relative_to(ROOT).as_posix())
        )
        for path in project_files(ROOT)
        if standalone is None or path.relative_to(ROOT).parts[0] != "elsewindow"
    )
    if standalone is None:
        return selected
    if standalone.resolve() != current(ROOT).resolve() or standalone.is_symlink():
        raise container_payload.PayloadError(
            "the live payload requires the current standalone build in dist"
        )
    return (
        *selected,
        container_payload.PayloadEntry(
            standalone.resolve(), PurePosixPath("release/elsewindow")
        ),
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--standalone", type=Path)
    arguments = parser.parse_args()
    try:
        container_payload.write_archive(
            sys.stdout.buffer, entries(arguments.standalone)
        )
    except (
        OSError,
        UnicodeError,
        ProjectTreeError,
        StandaloneBuildError,
        container_payload.PayloadError,
    ) as error:
        print(f"live payload: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
