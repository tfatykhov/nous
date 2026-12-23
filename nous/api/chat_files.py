"""Private, immutable copies of files delivered in owner chat."""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import UUID, uuid4

from PIL import Image
from sqlalchemy import delete, select
from starlette.responses import FileResponse, Response

from nous.storage.models import ChatFile, ChatMessage

logger = logging.getLogger(__name__)

ROOT = Path("/var/lib/nous/chat-files")
MAX_BYTES = 2 * 1024**3
BINARY = "application/octet-stream"
IMAGES = {"PNG": "image/png", "JPEG": "image/jpeg", "GIF": "image/gif", "WEBP": "image/webp"}
VIDEOS = {"video/mp4", "video/webm"}


def _kind(media_type: str) -> str:
    if media_type in IMAGES.values():
        return "image"
    return "video" if media_type in VIDEOS else "file"


def _type(data: bytes) -> tuple[str, int | None, int | None]:
    # Require a video track too. Audio, AVIF and other containers can have the same first bytes.
    # MP4's movie header can follow the media data. QuickTime uses 'mhlr' in the handler box.
    if data[4:8] == b"ftyp" and data[8:12] in (
        b"isom",
        b"iso2",
        b"iso4",
        b"iso5",
        b"iso6",
        b"mp41",
        b"mp42",
        b"avc1",
        b"M4V ",
        b"qt  ",
    ):
        if b"hdlr" + bytes(8) + b"vide" in data or b"hdlr" + bytes(4) + b"mhlrvide" in data:
            return "video/mp4", None, None
    if data.startswith(b"\x1aE\xdf\xa3") and b"\x42\x82\x84webm" in data[:128]:
        if any(codec in data[:65536] for codec in (b"V_VP8", b"V_VP9", b"V_AV1")):
            return "video/webm", None, None
    if data.startswith(b"%PDF-"):
        return "application/pdf", None, None
    # Restrict Pillow to the four inline formats. Never decode pixels or guess from the extension.
    try:
        with Image.open(io.BytesIO(data), formats=list(IMAGES)) as image:
            return IMAGES[image.format], image.width, image.height
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return BINARY, None, None


def part(row: ChatFile) -> dict[str, Any]:
    return {
        "type": _kind(row.media_type),
        "id": str(row.id),
        "name": row.name,
        "media_type": row.media_type,
        "size": row.size,
        "width": row.width,
        "height": row.height,
        "caption": row.caption,
    }


class ChatFiles:
    def __init__(self, db: Any, agent_id: str, root: Path = ROOT, max_bytes: int = MAX_BYTES) -> None:
        self.db = db
        self.agent_id = agent_id
        self.root = root
        self.max_bytes = max_bytes

    def prepare(self, message_id: int, name: str, data: bytes, caption: str | None) -> ChatFile:
        """Run in a worker. Only publish a complete file. The caller commits the row with the reply."""
        media_type, width, height = _type(data)
        row = ChatFile(
            id=uuid4(),
            agent_id=self.agent_id,
            message_id=message_id,
            name=name,
            media_type=media_type,
            size=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            width=width,
            height=height,
            caption=caption,
        )
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        temp = self.root / f"{row.id}.tmp"
        try:
            with temp.open("xb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            temp.replace(self.root / str(row.id))
        finally:
            temp.unlink(missing_ok=True)
        return row

    async def serve(self, key: str, download: bool) -> Response:
        try:
            file_id = UUID(key)
        except ValueError:
            return Response(status_code=404)
        async with self.db.session() as s:
            row = await s.scalar(select(ChatFile).where(ChatFile.id == file_id, ChatFile.agent_id == self.agent_id))
            if row is None:
                return Response(status_code=404)
            inline = not download and _kind(row.media_type) != "file"
            disposition = "inline" if inline else "attachment"
            headers = {
                "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(row.name, safe='')}",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "sandbox; default-src 'none'",
                "Cache-Control": "private, max-age=31536000, immutable",
            }
            media_type = row.media_type if inline else BINARY
        path = self.root / str(file_id)
        try:
            info = await asyncio.to_thread(path.lstat)
        except (FileNotFoundError, NotADirectoryError):
            return Response(status_code=404)
        if not stat.S_ISREG(info.st_mode):
            return Response(status_code=404)
        return FileResponse(path, stat_result=info, headers=headers, media_type=media_type)

    def _scan(self, cutoff: float) -> tuple[set[UUID], list[Path]] | None:
        present, stale = set(), []
        if not self.root.exists():
            logger.warning("Skipping chat file cleanup because the storage directory is missing")
            return None
        for path in self.root.iterdir():
            try:
                file_id = UUID(path.stem)
                if path.name == str(file_id):
                    present.add(file_id)
                elif path.name != f"{file_id}.tmp":
                    continue
                if path.stat().st_mtime < cutoff:
                    stale.append(path)
            except (FileNotFoundError, ValueError):
                continue
        return present, stale

    async def sweep(self, before: datetime) -> None:
        """Enforce retention per agent. Only a disk orphan check needs to consider all agents' ids."""
        yesterday = datetime.now(UTC) - timedelta(days=1)
        scan = await asyncio.to_thread(self._scan, yesterday.timestamp())
        if scan is None:
            return
        present, stale = scan
        async with self.db.session() as s:
            rows = (
                await s.execute(
                    select(ChatFile.id, ChatFile.size, ChatFile.created_at, ChatMessage.status)
                    .join(ChatMessage, ChatMessage.id == ChatFile.message_id)
                    .where(ChatFile.agent_id == self.agent_id, ChatMessage.agent_id == self.agent_id)
                    .order_by(ChatFile.created_at, ChatFile.id)
                )
            ).all()
            if rows and not present:
                logger.warning("Skipping chat file cleanup because the storage directory is empty but records exist")
                return
            total = sum(row.size for row in rows if row.id in present)
            removed = []
            for row in rows:
                if row.status == "running":
                    continue
                if row.id not in present:
                    if row.created_at < yesterday:
                        removed.append(row.id)
                elif row.created_at < before or total > self.max_bytes:
                    removed.append(row.id)
                    total -= row.size
            if removed:
                await s.execute(delete(ChatFile).where(ChatFile.agent_id == self.agent_id, ChatFile.id.in_(removed)))
            # Only check unaccounted-for disk ids across agents. Never read another agent's metadata.
            known = {row.id for row in rows}
            unknown = {UUID(p.name) for p in stale if not p.suffix} - known
            if unknown:
                known.update(await s.scalars(select(ChatFile.id).where(ChatFile.id.in_(unknown))))
            await s.commit()
        gone = {self.root / str(i) for i in removed}
        gone.update(p for p in stale if p.suffix == ".tmp" or UUID(p.name) not in known)
        await asyncio.to_thread(self._remove, gone)

    async def discard(self, row: ChatFile) -> None:
        """Remove a copy whose message could not be saved."""
        await asyncio.to_thread(self._remove, {self.root / str(row.id)})

    @staticmethod
    def _remove(paths: set[Path]) -> None:
        for path in paths:
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Could not remove a chat file (%s)", type(exc).__name__)
