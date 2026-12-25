"""Private, immutable copies of files delivered in owner chat."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import logging
import os
import stat
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import UUID, uuid4

from PIL import Image
from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import FileResponse, Response

from nous.api.attachments import (
    MAX_DOCUMENT_SIZE,
    MAX_IMAGE_SIZE,
    MAX_TEXT_FILE_SIZE,
    MAX_TOTAL_TEXT_FILE_SIZE,
    classify_attachment,
    open_picture,
    sanitize_filename,
    sniff_media,
    validate_attachment,
)
from nous.api.models import Attachment
from nous.api.video_inspection import video_preview
from nous.storage.models import ChatFile, ChatMessage

logger = logging.getLogger(__name__)

ROOT = Path("/var/lib/nous/chat-files")
MAX_BYTES = 2 * 1024**3
MAX_PENDING = 20
BINARY = "application/octet-stream"
IMAGES = {"PNG": "image/png", "JPEG": "image/jpeg", "GIF": "image/gif", "WEBP": "image/webp"}
VIDEOS = {"video/mp4", "video/webm"}
# Audio keeps the part type "file". Clients that cannot play it go on showing the file row.
AUDIO = {"audio/mpeg", "audio/mp4", "audio/wav", "audio/ogg", "audio/flac"}
MP3_KBPS = (32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
MP3_LOW_KBPS = (8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)


class UploadError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def _unsupported() -> UploadError:
    return UploadError(415, "UNSUPPORTED", "Nous reads pictures, PDFs and text files.")


def upload_ids(body: dict[str, Any], settings: Any) -> list[UUID]:
    keys = body.get("files", [])
    if not isinstance(keys, list) or not all(isinstance(key, str) for key in keys):
        raise UploadError(400, "BAD_REQUEST", "Send a list of file ids.")
    files = []
    if keys:
        if not settings.attachments_enabled:
            raise UploadError(404, "ATTACHMENTS_OFF", "Attachments are switched off.")
        limit = min(5, settings.attachments_max_per_message)
        if len(keys) > limit:
            raise UploadError(400, "BAD_REQUEST", f"Attach up to {limit} files per message.")
        try:
            files = [UUID(key) for key in keys]
        except ValueError:
            raise UploadError(400, "BAD_REQUEST", "Invalid file id.") from None
        if len(set(files)) != len(keys):
            raise UploadError(400, "BAD_REQUEST", "Each file needs its own id.")
    return files


async def read_upload(request: Request) -> bytearray:
    """Bound the body from its signature, even if split across chunks. Ignore the claimed length and type."""
    data = bytearray()
    limit = None
    async for chunk in request.stream():
        if limit is None and len(data) + len(chunk) >= 12:
            head = data + chunk[:12]
            media = sniff_media(head)
            if not media and (b"\0" in head or head.startswith(b"PK\x03\x04")):
                raise _unsupported()
            limit = MAX_DOCUMENT_SIZE if media == "application/pdf" else MAX_IMAGE_SIZE if media else MAX_TEXT_FILE_SIZE
        if limit and len(data) + len(chunk) > limit:
            raise UploadError(413, "TOO_LONG", f"This file is too large. The limit is {limit // 1024**2} MB.")
        data.extend(chunk)
    if not data:
        raise UploadError(400, "BAD_REQUEST", "This file is empty.")
    return data


def _inbound_type(data: bytes) -> tuple[str, int | None, int | None]:
    media = sniff_media(data[:12])
    if media == "application/pdf":
        return media, None, None
    try:
        if media:
            with open_picture(data, media) as image:
                return media, image.width, image.height
        if len(data) > MAX_TEXT_FILE_SIZE or b"\0" in data:
            raise _unsupported()
        data.decode("utf-8")
        return "text/plain", None, None
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise _unsupported() from None


def _kind(media_type: str) -> str:
    if media_type in IMAGES.values():
        return "image"
    return "video" if media_type in VIDEOS else "file"


def _mp3_frame(data: bytes, at: int) -> int:
    """The length of the MPEG Layer III frame at this offset, or 0 when none starts there."""
    head = data[at : at + 4]
    if len(head) < 4 or head[0] != 0xFF or head[1] & 0xE6 != 0xE2:
        return 0
    version, rate, sample = head[1] >> 3 & 3, head[2] >> 4, head[2] >> 2 & 3
    if version == 1 or rate in (0, 15) or sample == 3:
        return 0
    kbps = (MP3_KBPS if version == 3 else MP3_LOW_KBPS)[rate - 1]
    hertz = (44100, 48000, 32000)[sample] // {3: 1, 2: 2, 0: 4}[version]
    return (144000 if version == 3 else 72000) * kbps // hertz + (head[2] >> 1 & 1)


def _mp3(data: bytes) -> bool:
    """Two frames in a row, after the tag if there is one. Two bytes alone also start other files."""
    at = 0
    if data.startswith(b"ID3") and len(data) > 10:
        at = 10 + sum((byte & 127) << shift for byte, shift in zip(data[6:10], (21, 14, 7, 0), strict=True))
    length = _mp3_frame(data, at)
    return length > 0 and _mp3_frame(data, at + length) > 0


def _audio(data: bytes) -> str | None:
    if data.startswith(b"fLaC"):
        return "audio/flac"
    if data.startswith(b"RIFF") and data[8:12] == b"WAVE":
        return "audio/wav"
    if data.startswith(b"OggS"):
        # The first pages name every stream in the file.
        head = data[:4096]
        sound = any(codec in head for codec in (b"OpusHead", b"\x01vorbis", b"\x7fFLAC"))
        return "audio/ogg" if sound and b"\x80theora" not in head else None
    return "audio/mpeg" if _mp3(data) else None


def _type(data: bytes) -> tuple[str, int | None, int | None]:
    # Look for the track too. AVIF and other containers can have the same first bytes.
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
        b"M4A ",
        b"M4B ",
        b"qt  ",
    ):
        for track, media in ((b"vide", "video/mp4"), (b"soun", "audio/mp4")):
            if b"hdlr" + bytes(8) + track in data or b"hdlr" + bytes(4) + b"mhlr" + track in data:
                return media, None, None
    if data.startswith(b"\x1aE\xdf\xa3") and b"\x42\x82\x84webm" in data[:128]:
        if any(codec in data[:65536] for codec in (b"V_VP8", b"V_VP9", b"V_AV1")):
            return "video/webm", None, None
    if data.startswith(b"%PDF-"):
        return "application/pdf", None, None
    if audio := _audio(data):
        return audio, None, None
    # Restrict Pillow to the four inline formats. Never decode pixels or guess from the extension.
    try:
        with Image.open(io.BytesIO(data), formats=list(IMAGES)) as image:
            return IMAGES[image.format], image.width, image.height
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return BINARY, None, None


def part(row: ChatFile, seconds: int | None = None) -> dict[str, Any]:
    return {
        "type": _kind(row.media_type),
        "id": str(row.id),
        "name": row.name,
        "media_type": row.media_type,
        "size": row.size,
        "width": row.width,
        "height": row.height,
        "caption": row.caption,
        **({"preview": True, "seconds": seconds} if seconds else {}),
    }


class ChatFiles:
    def __init__(self, db: Any, agent_id: str, root: Path = ROOT, max_bytes: int = MAX_BYTES) -> None:
        self.db = db
        self.agent_id = agent_id
        self.root = root
        self.max_bytes = max_bytes
        self._uploads = asyncio.Lock()
        self._preview_day: date | None = None
        self._failed_previews: set[UUID] = set()

    def prepare(
        self, message_id: int | None, name: str, data: bytes, caption: str | None, *, inbound: bool = False
    ) -> ChatFile:
        """Run in a worker. Only publish a complete file. The caller commits the row with the reply."""
        media_type, width, height = _inbound_type(data) if inbound else _type(data)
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
        self._publish(self.root / str(row.id), data)
        return row

    @staticmethod
    def _publish(path: Path, data: bytes) -> None:
        temp = path.with_suffix(".tmp")
        f = temp.open("xb")
        try:
            with f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)

    def preview(self, row: ChatFile) -> int | None:
        """Only publish a complete JPEG. The message part keeps the duration."""
        path = self.root / str(row.id)
        try:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(path, flags), "rb") as source:
                if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                    return None
                jpeg, width, height, seconds = video_preview(source, webm=row.media_type == "video/webm")
            self._publish(path.with_suffix(".jpg"), jpeg)
            row.width, row.height = width, height
            return seconds
        except Exception as exc:
            self._failed_previews.add(row.id)
            logger.warning("Could not prepare a chat video preview (%s)", type(exc).__name__)
            return None

    async def upload(self, name: str, data: bytearray, draft: str = "") -> dict[str, Any]:
        # One chat per agent. Serialize only publication, never a slow client's body.
        async with self._uploads, self.db.session() as s:
            row = await asyncio.to_thread(self.prepare, None, sanitize_filename(name), data, None, inbound=True)
            result = part(row)
            result.pop("caption")
            victim = None
            try:
                # Lock in the same order as claim and sweep. A file linked meanwhile is no longer pending.
                waiting = list(
                    await s.scalars(
                        select(ChatFile)
                        .where(ChatFile.agent_id == self.agent_id, ChatFile.message_id.is_(None))
                        .order_by(ChatFile.created_at, ChatFile.id)
                        .limit(MAX_PENDING)
                        .with_for_update()
                    )
                )
                if len(waiting) == MAX_PENDING:
                    keep = draft.split(",", 4)[:4]  # the other files in this five-file draft
                    victim = next(file for file in waiting if str(file.id) not in keep)
                    await s.delete(victim)
                s.add(row)
                await s.commit()
            except Exception:
                await self.discard(row)
                raise
            if victim is not None:
                await self.discard(victim)
            return result

    def _attachment(self, row: ChatFile) -> Attachment:
        data = (self.root / str(row.id)).read_bytes()
        if len(data) != row.size or hashlib.sha256(data).hexdigest() != row.sha256:
            raise OSError("Upload changed")
        return Attachment(
            filename=row.name,
            media_type=row.media_type,
            data_base64=base64.b64encode(data).decode("ascii"),
            size_bytes=row.size,
            content_type=classify_attachment(row.name, row.media_type),
        )

    async def claim(self, s: AsyncSession, message: ChatMessage, ids: list[UUID]) -> list[Attachment]:
        """Lock and bind all files in the transaction that accepts the message, preserving the owner's order."""
        rows = await s.scalars(
            select(ChatFile)
            .where(
                ChatFile.agent_id == self.agent_id,
                ChatFile.message_id.is_(None),
                ChatFile.id.in_(ids),
                ChatFile.created_at >= datetime.now(UTC) - timedelta(days=1),
            )
            .order_by(ChatFile.created_at, ChatFile.id)
            .with_for_update()
        )
        files = {row.id: row for row in rows}
        if len(files) != len(ids):
            raise UploadError(400, "BAD_REQUEST", "A file is unavailable or already used. Attach it again.")
        if sum(row.size for row in files.values() if row.media_type == "text/plain") > MAX_TOTAL_TEXT_FILE_SIZE:
            raise UploadError(
                400, "BAD_REQUEST", f"Text files together may be up to {MAX_TOTAL_TEXT_FILE_SIZE // 1024**2} MB."
            )
        result = []
        for key in ids:
            row = files[key]
            try:
                result.append(await asyncio.to_thread(self._attachment, row))
            except OSError:
                raise UploadError(400, "BAD_REQUEST", "A file is unavailable. Attach it again.") from None
            row.message_id = message.id
        message.parts = message.parts + [part(files[key]) for key in ids]
        return result

    async def keep_telegram(self, s: AsyncSession, message: ChatMessage, attachments: list[Attachment]) -> None:
        parts = list(message.parts)
        for att in attachments:
            copy = await asyncio.to_thread(self._telegram_copy, message.id, att)
            if copy is None:
                label = "Picture" if att.content_type == "image" else f"File: {att.filename}"
                parts.append({"type": "text", "text": label})
            else:
                s.add(copy)
                parts.append(part(copy))
        message.parts = parts

    def _telegram_copy(self, message_id: int, att: Attachment) -> ChatFile | None:
        """A copy for chat is optional. A failure must never interrupt Telegram delivery."""
        try:
            if not validate_attachment(att):
                return self.prepare(
                    message_id, att.filename, base64.b64decode(att.data_base64, validate=True), None, inbound=True
                )
        except Exception as exc:
            logger.warning("Could not keep a Telegram chat file (%s)", type(exc).__name__)
        return None

    async def serve(self, key: str, download: bool, *, preview: bool = False) -> Response:
        try:
            file_id = UUID(key)
        except ValueError:
            return Response(status_code=404)
        async with self.db.session() as s:
            row = await s.scalar(select(ChatFile).where(ChatFile.id == file_id, ChatFile.agent_id == self.agent_id))
            if row is None or (preview and row.media_type not in VIDEOS):
                return Response(status_code=404)
            name = row.name + ".jpg" if preview else row.name
            inline = not download and (_kind(row.media_type) != "file" or row.media_type in AUDIO)
            disposition = "inline" if inline else "attachment"
            headers = {
                "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(name, safe='')}",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "sandbox; default-src 'none'",
                "Cache-Control": "private, max-age=31536000, immutable",
            }
            media_type = ("image/jpeg" if preview else row.media_type) if inline else BINARY
        path = self.root / (str(file_id) + (".jpg" if preview else ""))
        try:
            info = await asyncio.to_thread(path.lstat)
        except (FileNotFoundError, NotADirectoryError):
            return Response(status_code=404)
        if not stat.S_ISREG(info.st_mode):
            return Response(status_code=404)
        return FileResponse(path, stat_result=info, headers=headers, media_type=media_type)

    async def _backfill(self, before: datetime) -> None:
        today = datetime.now(UTC).date()
        if self._preview_day == today:
            return
        self._preview_day = today
        # Decode outside the transaction. Only completed messages have stable parts.
        async with self.db.session() as s:
            videos = list(
                await s.scalars(
                    select(ChatFile)
                    .join(ChatMessage)
                    .where(
                        ChatFile.agent_id == self.agent_id,
                        ChatMessage.agent_id == self.agent_id,
                        ChatFile.media_type.in_(VIDEOS),
                        ChatFile.width.is_(None),
                        ChatFile.created_at >= before,
                        ChatMessage.status.not_in(("running", "deleted")),
                        ChatFile.id.not_in(self._failed_previews.copy()),
                    )
                    .order_by(ChatFile.created_at.desc(), ChatFile.id.desc())
                    .limit(50)
                )
            )
        for video in videos:
            seconds = await asyncio.to_thread(self.preview, video)
            if seconds is None:
                self._failed_previews.add(video.id)
                continue
            async with self.db.session() as s:
                message = await s.scalar(
                    select(ChatMessage)
                    .where(ChatMessage.id == video.message_id, ChatMessage.agent_id == self.agent_id)
                    .with_for_update()
                )
                if message is None:
                    continue
                message.parts = [
                    {**p, **part(video, seconds)} if p.get("id") == str(video.id) and p["type"] == "video" else p
                    for p in message.parts
                ]
                s.add(video)
                await s.commit()

    def _scan(self, cutoff: float) -> tuple[set[UUID], dict[UUID, int], list[Path]] | None:
        present, previews, stale = set(), {}, []
        if not self.root.exists():
            logger.warning("Skipping chat file cleanup because the storage directory is missing")
            return None
        for path in self.root.iterdir():
            try:
                file_id = UUID(path.stem)
                info = path.lstat()
                if path.name == str(file_id):
                    present.add(file_id)
                elif path.name == f"{file_id}.jpg":
                    previews[file_id] = info.st_size
                elif path.name != f"{file_id}.tmp":
                    continue
                if info.st_mtime < cutoff:
                    stale.append(path)
            except (FileNotFoundError, ValueError):
                continue
        return present, previews, stale

    async def sweep(self, before: datetime) -> None:
        """Enforce retention per agent. Only a disk orphan check needs to consider all agents' ids."""
        yesterday = datetime.now(UTC) - timedelta(days=1)
        try:
            await self._backfill(before)
        except Exception as exc:
            logger.warning("Could not backfill chat video previews (%s)", type(exc).__name__)
        scan = await asyncio.to_thread(self._scan, yesterday.timestamp())
        if scan is None:
            return
        present, previews, stale = scan
        self._failed_previews.intersection_update(present)
        async with self.db.session() as s:
            rows = (
                await s.execute(
                    select(
                        ChatFile.id,
                        ChatFile.size,
                        ChatFile.created_at,
                        ChatFile.message_id,
                        ChatMessage.status,
                        ChatMessage.origin,
                    )
                    .outerjoin(ChatMessage, ChatMessage.id == ChatFile.message_id)
                    .where(
                        ChatFile.agent_id == self.agent_id,
                        or_(ChatFile.message_id.is_(None), ChatMessage.agent_id == self.agent_id),
                    )
                    .with_for_update(of=ChatFile)
                    .order_by(ChatFile.created_at, ChatFile.id)
                )
            ).all()
            if rows and not present and not previews:
                logger.warning("Skipping chat file cleanup because the storage directory is empty but records exist")
                return

            def expired(row: Any) -> bool:
                return row.created_at < (yesterday if row.message_id is None else before)

            # Expired files go anyway. When space is still short, files of the chat go last.
            rows.sort(key=lambda row: (not expired(row), row.origin != "background"))
            total = sum(row.size + previews.get(row.id, 0) for row in rows if row.id in present)
            removed = []
            for row in rows:
                if row.status == "running":
                    continue
                if row.id not in present:
                    if row.created_at < yesterday:
                        removed.append(row.id)
                elif expired(row) or total > self.max_bytes:
                    removed.append(row.id)
                    total -= row.size + previews.get(row.id, 0)
            if removed:
                await s.execute(delete(ChatFile).where(ChatFile.agent_id == self.agent_id, ChatFile.id.in_(removed)))
            # Only check unaccounted-for disk ids across agents. Never read another agent's metadata.
            known = {row.id for row in rows}
            unknown = {UUID(p.stem) for p in stale if p.suffix != ".tmp"} - known
            if unknown:
                known.update(await s.scalars(select(ChatFile.id).where(ChatFile.id.in_(unknown))))
            await s.commit()
        gone = {self.root / f"{i}{ext}" for i in removed for ext in ("", ".jpg")}
        for path in stale:
            if path.suffix == ".tmp":
                gone.add(path)
            elif UUID(path.stem) not in known:
                gone.add(path)
                if not path.suffix:
                    gone.add(path.with_suffix(".jpg"))
        await asyncio.to_thread(self._remove, gone)

    async def discard(self, row: ChatFile) -> None:
        """Remove an evicted upload or a copy that could not be committed."""
        path = self.root / str(row.id)
        await asyncio.to_thread(self._remove, {path, path.with_suffix(".jpg")})

    @staticmethod
    def _remove(paths: set[Path]) -> None:
        for path in paths:
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Could not remove a chat file (%s)", type(exc).__name__)
