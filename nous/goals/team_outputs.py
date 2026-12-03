"""List the names a coordinator can pass to a connected-service task."""

import os
import stat
import time
from collections.abc import Iterator
from itertools import islice
from pathlib import Path
from uuid import UUID

from nous import team_task
from nous.api.builtin_tools import _DIR_FD, PreconditionFailed, _parent_dir, _ParentMissing


def _walk(directory: int, folder: str, deadline: float) -> Iterator[str]:
    # Stream entries so requesting a single page never materializes a whole output directory.
    with os.scandir(directory) as entries:
        for entry in entries:
            if time.monotonic() >= deadline:
                raise team_task.PathRefused("Output listing took too long. Use a known output path from the producer.")
            path = f"{folder}/{entry.name}"
            try:
                team_task.artifact_owner(path)
            except team_task.PathRefused:
                continue
            try:
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    child = os.open(entry.name, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                    try:
                        yield from _walk(child, path, deadline)
                    finally:
                        os.close(child)
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    yield path
            except OSError:
                continue


def _output_names(workspace_dir: str, root_id: UUID, number: int, deadline: float) -> Iterator[str]:
    if not _DIR_FD:
        return
    root = Path(workspace_dir).resolve()
    folder = team_task.task_folder(root_id, number).path + "/out"
    try:
        with _parent_dir(root / folder / "entry", root) as (directory, _):
            yield from _walk(directory, folder, deadline)
    except (OSError, _ParentMissing, PreconditionFailed):
        pass


def output_page(workspace_dir: str, tasks: list[tuple[UUID, int]], offset: int) -> list[str]:
    deadline = time.monotonic() + 3
    paths = (path for root, n in tasks for path in _output_names(workspace_dir, root, n, deadline))
    return list(islice(paths, offset, offset + 51))
