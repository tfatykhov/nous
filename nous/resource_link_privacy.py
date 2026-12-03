"""Resource URIs a member received during this run. Only diagnostic copies mask them."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Any


class _ReturnedLinks:
    def __init__(self) -> None:
        self.longest_first: tuple[str, ...] = ()
        self.all_have_colons = True

    def add(self, uris: set[str]) -> None:
        if uris:
            self.longest_first = tuple(sorted(set(self.longest_first) | uris, key=len, reverse=True))
            self.all_have_colons = self.all_have_colons and all(":" in uri for uri in uris)


_uris: ContextVar[_ReturnedLinks | None] = ContextVar("member_resource_uris", default=None)
OMITTED = "[resource link omitted]"


@asynccontextmanager
async def resource_link_scope(*, reuse: bool = False) -> AsyncIterator[None]:
    """Each turn owns its links. Its tool loop and background diagnostic writes share them."""
    if reuse and _uris.get() is not None:
        yield
        return
    token = _uris.set(_ReturnedLinks())
    try:
        yield
    finally:
        _uris.reset(token)


def remember_resource_links(uris: set[str]) -> None:
    known = _uris.get()
    if known is not None:
        known.add(uris)


def diagnostic_copy(value: Any) -> Any:
    """Mask exact returned URIs, including a later tool or model echo, before cutting or serializing."""
    known = _uris.get()
    if known is None or not known.longest_first:
        return value
    if isinstance(value, str):
        if known.all_have_colons and ":" not in value:
            return value
        for uri in known.longest_first:
            value = value.replace(uri, OMITTED)
        return value
    if isinstance(value, dict):
        return {diagnostic_copy(k): diagnostic_copy(v) for k, v in value.items()}
    if isinstance(value, list):
        return [diagnostic_copy(item) for item in value]
    return value
