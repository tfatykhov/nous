import os
from uuid import uuid4

import pytest

from nous.goals.team_outputs import output_page


@pytest.mark.skipif(os.name != "posix", reason="output discovery uses directory descriptors")
def test_output_pages_cover_regular_files_and_exclude_aliases(tmp_path):
    root = uuid4()
    prefix = f"intentions/{root}/tasks/1/out"
    directory = tmp_path / prefix
    directory.mkdir(parents=True)
    expected = {f"{prefix}/file-{i}" for i in range(52)}
    for path in expected:
        (tmp_path / path).touch()
    other = tmp_path / "another-task"
    other.mkdir()
    private = other / "private"
    private.touch()
    (directory / "linked-folder").symlink_to(other, target_is_directory=True)
    (directory / "linked-file").symlink_to(private)
    os.link(private, directory / "hard-linked")
    (directory / ".hidden").touch()

    tasks = [(root, 1)]
    first = output_page(str(tmp_path), tasks, 0)
    second = output_page(str(tmp_path), tasks, 50)
    assert len(first) == 51 and len(second) == 2
    assert set(first[:50] + second) == expected
