"""Private JPEG cache. Only fixed provider keys can cause a fetch on a client read."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import tempfile
import threading
import time
from collections import OrderedDict
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from starlette.responses import Response

from nous.api import chat_files, safe_fetch
from nous.api.attachments import preview_jpeg

VIDEO = re.compile(r"youtube-[A-Za-z0-9_-]{11}|vimeo-[0-9]{1,12}")
PICTURE = re.compile(r"picture-[0-9a-f]{32}")
CACHE_BYTES = 500_000_000
VIDEO_BYTES = 3_000_000
HEADERS = {"Cache-Control": "private", "X-Content-Type-Options": "nosniff"}

# Access logs normally include the path, and httpx logs the pinned address and path.
_fetching = ContextVar("preview_fetch", default=False)
logging.getLogger("uvicorn.access").addFilter(lambda record: "/companion/previews/" not in record.getMessage())
logging.getLogger("httpx").addFilter(
    lambda record: not _fetching.get() and "/companion/previews/" not in record.getMessage()
)


async def _provider(url: str, limit: int = VIDEO_BYTES) -> bytes | None:
    response, _ = await safe_fetch.fetch_checked(url, timeout=8, deadline=8, max_bytes=limit, max_redirects=0)
    if response.status_code >= 500:
        raise safe_fetch.FetchUnavailable("Provider unavailable")
    return response.content if response.status_code == 200 else None


async def _video_bytes(key: str) -> tuple[bytes | None, bool]:
    provider, video_id = key.split("-", 1)
    if provider == "youtube":
        base = f"https://i.ytimg.com/vi/{video_id}/"
        for name in ("maxresdefault", "sddefault", "mqdefault"):
            raw = await _provider(f"{base}{name}.jpg")
            if raw:
                return raw, name == "sddefault"
        return None, False

    info = await _provider(f"https://vimeo.com/api/oembed.json?url=https%3A%2F%2Fvimeo.com%2F{video_id}", 64_000)
    if not info:
        return None, False
    url = json.loads(info)["thumbnail_url"]
    if not isinstance(url, str) or not url.isprintable() or "\\" in url:
        return None, False
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc != "i.vimeocdn.com":
        return None, False
    return await _provider(url), False


class MediaPreviews:
    def __init__(self, files: chat_files.ChatFiles):
        self.files = files
        self._agent = hashlib.sha256(str(files.agent_id).encode()).hexdigest()
        self._slots = asyncio.Semaphore(4)
        self._pending: dict[str, asyncio.Task[bytes | None]] = {}
        self._misses: OrderedDict[str, float] = OrderedDict()
        self._writes = threading.Lock()

    @property
    def root(self) -> Path:
        return self.files.root / "previews"

    def _path(self, key: str) -> Path:
        if key.startswith("picture-"):
            key += "-" + self._agent
        return self.root / (key + ".jpg")

    def _read(self, key: str) -> bytes | None:
        path = self._path(key)
        try:
            if not path.is_symlink():
                return path.read_bytes()
        except OSError:
            pass
        return None

    def _trim(self, budget: int, before: float = 0) -> None:
        video_before = time.time() - 30 * 86400
        remaining = []
        for path in self.root.glob("*.jpg"):
            if path.is_symlink() or not path.is_file():
                continue
            stat = path.stat()
            if stat.st_mtime < (before if path.name.startswith("picture-") else video_before):
                path.unlink(missing_ok=True)
            else:
                remaining.append((stat.st_mtime, path, stat.st_size))
                budget -= stat.st_size
        if budget < 0:
            for _, path, size in sorted(remaining):
                path.unlink(missing_ok=True)
                budget += size
                if budget >= 0:
                    break

    def sweep(self, before: float) -> None:
        with self._writes:
            self._trim(CACHE_BYTES, before)

    def _store(self, key: str, raw: bytes, *, crop_sd: bool = False) -> tuple[bytes, int, int]:
        data, width, height = preview_jpeg(raw, video=not key.startswith("picture-"), crop_sd=crop_sd)
        with self._writes:
            self.files.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.root.mkdir(mode=0o700, exist_ok=True)
            if len(data) > CACHE_BYTES:
                raise ValueError
            self._trim(CACHE_BYTES - len(data))
            with tempfile.NamedTemporaryFile(dir=self.root, delete=False) as temp:
                try:
                    temp.write(data)
                    temp.close()
                    Path(temp.name).replace(self._path(key))
                finally:
                    Path(temp.name).unlink(missing_ok=True)
        return data, width, height

    async def picture(self, url: str) -> dict | None:
        """Only the authorized web_fetch handler calls this. No retries on a later message read."""
        token = _fetching.set(True)
        try:
            async with self._slots:
                response, _ = await safe_fetch.fetch_checked(url, timeout=10, deadline=10, max_bytes=10_000_000)
                if response.status_code == 200:
                    key = "picture-" + uuid4().hex
                    _, width, height = await asyncio.to_thread(self._store, key, response.content)
                    return {"key": key, "width": width, "height": height}
        except Exception:
            pass  # Untrusted decoders and an unavailable volume both leave the link usable.
        finally:
            _fetching.reset(token)
        return None

    async def read_picture(self, key: str) -> Response:
        return _answer(await asyncio.to_thread(self._read, key) if PICTURE.fullmatch(key) else None)

    async def video(self, key: str) -> Response:
        if not VIDEO.fullmatch(key) or self._misses.get(key, 0) > time.monotonic():
            return _answer(None)
        if key not in self._pending:
            self._pending[key] = asyncio.create_task(self._video(key))
        return _answer(await asyncio.shield(self._pending[key]))

    async def _video(self, key: str) -> bytes | None:
        token = _fetching.set(True)
        retry = 3600
        try:
            cached = await asyncio.to_thread(self._read, key)
            if cached:
                return cached
            async with self._slots:
                async with asyncio.timeout(8):
                    raw, crop_sd = await _video_bytes(key)
                if raw:
                    data, _, _ = await asyncio.to_thread(self._store, key, raw, crop_sd=crop_sd)
                    return data
        except (safe_fetch.FetchUnavailable, TimeoutError):
            retry = 60
        except Exception:
            pass  # Never log a provider URL, key, or exception with either in its text.
        finally:
            _fetching.reset(token)
            self._pending.pop(key, None)
        self._misses[key] = time.monotonic() + retry
        self._misses.move_to_end(key)
        if len(self._misses) > 512:
            self._misses.popitem(last=False)
        return None


def _answer(data: bytes | None) -> Response:
    if data:
        return Response(data, media_type="image/jpeg", headers=HEADERS)
    return Response(status_code=404, headers=HEADERS)
