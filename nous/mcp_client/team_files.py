"""Expand a granted member's checked file references only for the outgoing MCP request."""

from __future__ import annotations

import base64
import bisect
import hashlib
import itertools
import json
import re
from collections.abc import Iterable, Sequence
from typing import Any

from nous.api.call_outcome import ArtifactAccess
from nous.mcp_client.config import FILE_SLOT, FileOperation
from nous.team_task import ARTIFACT_PATH, TeamTaskError

PREFIX = "nous-artifact:"
_REFERENCE = re.compile(f"{PREFIX}((?:{ARTIFACT_PATH})?)")
# A copy is at least this many characters of a sent file's base64 (or of a text file): a shorter piece (under 48
# bytes) is left, as ordinary text may match it.
_COPY_MIN = 64
_BLOCK = _COPY_MIN // 2  # any copy holds a whole block of the sent base64 that starts at a multiple of 32
_INDEX_MAX = 500_000  # blocks looked up at once: an index of about 100 MB, whatever the size of the file
_SEEDS = 8  # places of a repeated block that are tried (a block can repeat with other text around it)
# Base64 characters (either alphabet), in pieces split by whitespace and up to 8 other characters (quotes, commas,
# brackets, pipes, an escaped line break, the backslash of an escaped slash); a letter just after a backslash is an
# escape's, not a piece's. Each separator character but whitespace is one unit, so matching stays linear.
_PIECE_CHARS = r"(?:(?<!\\)|(?=/))[\w+/=-]+"
_SEPARATOR = r"\s*(?:(?:\\[nrt]|[^\w\s+/=-])\s*){0,8}"
_RUN = re.compile(rf"{_PIECE_CHARS}(?:{_SEPARATOR}{_PIECE_CHARS})*+", re.ASCII)  # possessive: no backtrack stack
_PIECE = re.compile(_PIECE_CHARS, re.ASCII)
_URL_SAFE = str.maketrans("-_", "+/")
COPY_WITHHELD = "[copy of the team file withheld]"


async def prepare_arguments(
    tool: str, arguments: dict[str, Any], access: ArtifactAccess, limit: int
) -> dict[str, Any] | None:
    """Return a fresh argument tree, or None for an ordinary call. A reference is a whole string value, or a token
    inside a longer one (code that decodes the file, for one). Count repeated references at wire size."""
    # Each slot's pieces alternate text and paths. With uploads off (no limit), only a value that begins with a
    # reference is one, as before: other text may name the scheme (Nous's own docs, for one) and goes out as it is.
    slots: list[tuple[dict | list, str | int, list[str]]] = []

    def copy_value(value: Any, parent: dict | list, key: str | int) -> Any:
        if isinstance(value, str) and (value.startswith(PREFIX) or (limit and PREFIX in value)):
            pieces = _REFERENCE.split(value)
            if not all(pieces[1::2]):
                raise TeamTaskError("a team file reference must name one assigned file")
            slots.append((parent, key, pieces))
            return "".join(pieces[::2])
        if isinstance(value, dict):
            copied: dict = {}
            for field, item in value.items():
                copied[field] = copy_value(item, copied, field)
            return copied
        if isinstance(value, list):
            items: list = []
            for i, item in enumerate(value):
                items.append(copy_value(item, items, i))
            return items
        return value

    expanded: dict = {}
    for key, value in arguments.items():
        expanded[key] = copy_value(value, expanded, key)
    if not slots:
        return None
    if not limit:
        raise TeamTaskError("team file uploads are disabled for this service")
    if not access.allowed():
        raise TeamTaskError("this service is no longer granted to the member")

    # Bound the full call including ordinary arguments, the RPC envelope and a generous request ID. JSON escapes text
    # character by character and base64 needs no escape, so each occurrence adds exactly its encoded length.
    remaining = limit - _request_bytes(tool, expanded)
    if remaining < 0:
        raise TeamTaskError("the request exceeds this service's team file limit")
    occurrences = [path for _, _, pieces in slots for path in pieces[1::2]]
    paths = list(dict.fromkeys(occurrences))
    files = await access.read(paths, 3 * (remaining // 4))
    if sum(4 * ((len(files[path]) + 2) // 3) for path in occurrences) > remaining:
        raise TeamTaskError("the request exceeds this service's team file limit")
    encoded = {path: base64.b64encode(files[path]).decode("ascii") for path in paths}
    for parent, key, pieces in slots:
        parent[key] = "".join(encoded[piece] if i % 2 else piece for i, piece in enumerate(pieces))
    return expanded


def _request_bytes(tool: str, arguments: dict[str, Any]) -> int:
    """Conservative outgoing JSON size, including envelope, request ID and escaped non-ASCII text."""
    request = {"jsonrpc": "2.0", "id": 10**32, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
    return len(json.dumps(request, ensure_ascii=True))


async def prepare_file_operation(
    operation: FileOperation, arguments: dict[str, Any], access: ArtifactAccess, limit: int
) -> tuple[dict[str, Any], str]:
    """Fill the reviewed template with the checked bytes, and return the digest expected from its recipient."""
    ref = arguments.get("file")
    if set(arguments) != {"file"} or not isinstance(ref, str) or not ref.startswith("nous-artifact:"):
        raise TeamTaskError("a file operation takes exactly one assigned file reference")
    path = ref.removeprefix("nous-artifact:")
    if not path:
        raise TeamTaskError("a team file reference must name one assigned file")
    if limit <= 0:
        raise TeamTaskError("team file uploads are disabled for this service")
    if not access.allowed():
        raise TeamTaskError("this service is no longer granted to the member")

    # FileOperation validated exactly one slot in a string value. JSON adds no escapes for this
    # marker or canonical base64, so replacing it changes the wire size by precisely that difference.
    template = json.dumps(operation.arguments, ensure_ascii=True)
    remaining = limit - _request_bytes(operation.tool, operation.arguments) + len(FILE_SLOT)
    if remaining < 0:
        raise TeamTaskError("the request exceeds this service's team file limit")
    files = await access.read([path], 3 * (remaining // 4))
    if not access.allowed():
        raise TeamTaskError("this service is no longer granted to the member")
    data = files[path]
    if 4 * ((len(data) + 2) // 3) > remaining:
        raise TeamTaskError("the request exceeds this service's team file limit")
    encoded = base64.b64encode(data).decode("ascii")
    return json.loads(template.replace(FILE_SLOT, encoded)), hashlib.sha256(data).hexdigest()


def verify_file_receipt(raw: Any, digest: str) -> bool:
    """Accept a digest-only result. An SDK may mirror its structured receipt in a single JSON text block."""
    if raw.isError or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        return False
    structured = raw.structuredContent
    if structured is not None and structured != {"sha256": digest}:
        return False
    if not raw.content:
        return structured is not None
    if len(raw.content) != 1 or raw.content[0].type != "text":
        return False
    text = raw.content[0].text
    if len(text) > 512:  # a digest and its JSON wrapper fit comfortably, even with formatting
        return False
    if structured is None and text.strip() == digest:
        return True
    try:
        # Preserve duplicate keys so a conflicting receipt cannot pass by keeping only its last digest.
        return json.loads(text, object_pairs_hook=list) == [("sha256", digest)]
    except ValueError:
        return False


def without_file_copies(text: str, files: Sequence[bytes]) -> str:
    """A reply to a call that carried team files, as text the member may read: every run of at least 64 characters
    of a sent file's base64 is cut out, also when the reply splits it (whitespace and up to 8 other characters between
    pieces: a JSON list of chunks, an escaped ``\\n`` or ``\\/``), uses the URL-safe alphabet, or re-encodes a slice
    that starts at any byte; so is every such run of a sent text file (UTF-8 without a NUL byte, so not an archive)
    as it is, with its CRLF as LF, or escaped inside a JSON string. Other text, a token or a digest included, is
    kept. The file's base64 is made only for a reply with such a long run, and a short reply is looked up place by
    place. Call it off the event loop."""
    if len(text) < _COPY_MIN:
        return text
    for decoded in filter(None, map(_as_text, files)):
        # As sent, with its CRLF read as LF, and inside a JSON string (structured content is compared serialized).
        escaped = (json.dumps(decoded, ensure_ascii=only_ascii)[1:-1] for only_ascii in (True, False))
        text = _cut(text, [(text, [0], [0])], {decoded, decoded.replace("\r\n", "\n"), *escaped})
    # Each long run of base64 characters, joined across its separators, with where each of its pieces starts.
    runs: list[tuple[str, list[int], list[int]]] = []
    for run in _RUN.finditer(text):
        if run.end() - run.start() < _COPY_MIN:
            continue
        parts: list[str] = []
        origins: list[int] = []
        for piece in _PIECE.finditer(text, run.start(), run.end()):
            parts.append(piece.group())
            origins.append(piece.start())
        joined = "".join(parts).translate(_URL_SAFE)
        if len(joined) >= _COPY_MIN:
            runs.append((joined, list(itertools.accumulate(map(len, parts[:-1]), initial=0)), origins))
    encoded = (base64.b64encode(data[shift:]).decode("ascii") for data in files for shift in range(3))
    return _cut(text, runs, encoded)


def _as_text(data: bytes) -> str | None:
    try:
        decoded = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return None if "\0" in decoded else decoded


def _cut(text: str, runs: list[tuple[str, list[int], list[int]]], sent: Iterable[str]) -> str:
    """``text`` with each part of a run that matches at least 64 characters of one of the ``sent`` strings cut out
    for ``COPY_WITHHELD``. A run is its characters as compared, and the offsets of its pieces there and in ``text``.
    Any match of 64 holds a whole block of the sent string at a multiple of 32. Against a sent string with more such
    blocks than the runs have places, every place of the runs is indexed and the blocks are looked up (the cost
    follows the reply); otherwise the blocks are indexed, at most ``_INDEX_MAX`` at a time, and each run is looked up
    at every place it has not yet been matched."""
    covered = [bytearray(len(joined)) for joined, _, _ in runs]
    places = sum(max(0, len(joined) - _BLOCK + 1) for joined, _, _ in runs)
    by_block: dict[str, list[tuple[int, int]]] | None = None

    def look_up(index: dict[str, tuple[str, int]], repeats: dict[str, list[tuple[str, int]]]) -> None:
        for (joined, _, _), cover in zip(runs, covered, strict=True):
            j = 0
            while j <= len(joined) - _BLOCK:
                if cover[j]:
                    j = cover.find(0, j)
                    if j < 0:
                        break
                    continue
                block = joined[j : j + _BLOCK]
                found = index.get(block)
                if found is None:
                    j += 1
                    continue
                after = _extend(joined, cover, j, *found)
                for seed in repeats.get(block, ()) if after == j + 1 else ():
                    after = _extend(joined, cover, j, *seed)
                    if after > j + 1:
                        break
                j = after

    # shortcut: a block is tried at its first _SEEDS (8) places in a sent string only. A copy is missed when each of
    # its 32-character blocks appears 8 or more times earlier in the file with other bytes around it every time
    # (a record repeated in varied context). Zero padding is cut: its first place already extends along the run.
    # Raise _SEEDS if such a leak is ever seen.
    index: dict[str, tuple[str, int]] = {}
    repeats: dict[str, list[tuple[str, int]]] = {}  # the next places of a block, only for one that repeats
    for whole in sent if runs else ():
        blocks = range(0, len(whole) - _BLOCK + 1, _BLOCK)
        if places < len(blocks):
            if by_block is None:
                by_block = {}
                for r, (joined, _, _) in enumerate(runs):
                    for j in range(len(joined) - _BLOCK + 1):
                        by_block.setdefault(joined[j : j + _BLOCK], []).append((r, j))
            tried: dict[str, int] = {}
            for p in blocks:
                block = whole[p : p + _BLOCK]
                if block in by_block and tried.get(block, 0) < _SEEDS:
                    tried[block] = tried.get(block, 0) + 1
                    for r, j in by_block[block]:
                        if not covered[r][j]:
                            _extend(runs[r][0], covered[r], j, whole, p)
            continue
        for p in blocks:
            block = whole[p : p + _BLOCK]
            seed = (whole, p)
            if index.setdefault(block, seed) is not seed:
                more = repeats.setdefault(block, [])
                if len(more) < _SEEDS - 1:
                    more.append(seed)
            if len(index) >= _INDEX_MAX:
                look_up(index, repeats)
                index, repeats = {}, {}
    look_up(index, repeats)
    spans: list[tuple[int, int]] = []
    for (_, starts, origins), cover in zip(runs, covered, strict=True):
        a = cover.find(1)
        while a >= 0:
            b = cover.find(0, a)
            b = len(cover) if b < 0 else b
            spans.append((_origin(starts, origins, a), _origin(starts, origins, b - 1) + 1))
            a = cover.find(1, b)
    out: list[str] = []
    last = 0
    for start, end in sorted(spans):
        out += [text[last:start], COPY_WITHHELD]
        last = end
    out.append(text[last:])
    return "".join(out)


def _origin(starts: list[int], origins: list[int], at: int) -> int:
    piece = bisect.bisect_right(starts, at) - 1
    return origins[piece] + at - starts[piece]


def _extend(joined: str, cover: bytearray, j: int, whole: str, p: int) -> int:
    """Mark the match through ``joined[j:j+32]``, which is ``whole[p:p+32]``, as covered when it holds 64 characters
    or more, and return the next place to look at."""
    a = j - _common_before(joined, j, whole, p)
    b = j + _BLOCK + _common_after(joined, j + _BLOCK, whole, p + _BLOCK)
    if b - a < _COPY_MIN:
        return j + 1
    cover[a:b] = b"\1" * (b - a)
    return b


def _common_after(a: str, i: int, b: str, k: int) -> int:
    """How many characters ``a[i:]`` and ``b[k:]`` share at their start, compared in growing slices."""
    n, step = 0, _COPY_MIN
    while True:
        m = min(step, len(a) - i - n, len(b) - k - n)
        if m > 0 and a[i + n : i + n + m] == b[k + n : k + n + m]:
            n += m
            step *= 2
        elif step > _COPY_MIN:
            step = _COPY_MIN
        else:
            break
    while i + n < len(a) and k + n < len(b) and a[i + n] == b[k + n]:
        n += 1
    return n


def _common_before(a: str, i: int, b: str, k: int) -> int:
    """How many characters ``a[:i]`` and ``b[:k]`` share at their end."""
    n, step = 0, _COPY_MIN
    while True:
        m = min(step, i - n, k - n)
        if m > 0 and a[i - n - m : i - n] == b[k - n - m : k - n]:
            n += m
            step *= 2
        elif step > _COPY_MIN:
            step = _COPY_MIN
        else:
            break
    while n < i and n < k and a[i - n - 1] == b[k - n - 1]:
        n += 1
    return n
