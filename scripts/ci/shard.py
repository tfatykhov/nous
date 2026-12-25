"""Assign whole files to CI jobs, before pytest imports and parametrizes them."""

from pathlib import Path
from zlib import crc32

import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--ci-shard", type=int, choices=range(4), required=True)


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    if collection_path.is_file():
        # Stable across checkouts and file additions. Seed chosen by replaying CI file timings.
        path = collection_path.relative_to(config.rootpath).as_posix()
        if crc32(path.encode(), 480) % 4 != config.getoption("--ci-shard"):
            return True
    return None
