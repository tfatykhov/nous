"""Pure functions for inbound multimodal attachment support (F024 / 011.2).

No I/O, no DB. Classification, validation, Claude content-block construction,
and history sanitization. Side-effecting persistence lives in attachment_store.py.
"""

from __future__ import annotations

import base64
import binascii
import io
import os
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from nous.api.models import Attachment, Message

IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
DOCUMENT_TYPES = {"application/pdf"}

TEXT_EXTENSIONS = {
    ".py", ".js", ".ts", ".jsx", ".tsx", ".html", ".css",
    ".c", ".cpp", ".h", ".java", ".go", ".rs", ".rb", ".php",
    ".sh", ".sql", ".yaml", ".yml", ".toml", ".json", ".csv",
    ".tsv", ".xml", ".txt", ".md", ".rst", ".log", ".env",
    ".ini", ".cfg",
}

MAX_IMAGE_SIZE = 20 * 1024 * 1024
MAX_DOCUMENT_SIZE = 32 * 1024 * 1024
MAX_TEXT_FILE_SIZE = 1 * 1024 * 1024
MAX_TOTAL_TEXT_FILE_SIZE = 2 * 1024 * 1024  # aggregate cap across text_file attachments in one message

MAX_FILENAME_LENGTH = 255
_FILENAME_SAFE = re.compile(r"[^\w\s\-.()]", re.UNICODE)
_TEXT_FILE_HEADER = "--- File: "
_TEXT_FILE_SENTINEL = "​"  # zero-width space: marks synthesized text-file blocks; invisible to the model, users never type it


def sanitize_filename(filename: str) -> str:
    """Strip path components, null bytes, unsafe chars; collapse pure-dots; truncate."""
    filename = os.path.basename(filename or "")
    filename = filename.replace("\x00", "")
    filename = _FILENAME_SAFE.sub("_", filename)
    filename = re.sub(r"\s+", " ", filename).strip()
    filename = filename[:MAX_FILENAME_LENGTH]
    if filename.strip(".") == "":  # "", ".", "..", "...." -> unusable as a path segment
        return "unnamed_file"
    return filename or "unnamed_file"


def _ext(filename: str) -> str:
    return os.path.splitext(filename)[1].lower()


def classify_attachment(filename: str, media_type: str) -> str:
    """Return one of: image, document, text_file, unsupported."""
    if media_type in IMAGE_TYPES:
        return "image"
    if media_type in DOCUMENT_TYPES:
        return "document"
    if _ext(filename) in TEXT_EXTENSIONS or media_type.startswith("text/"):
        return "text_file"
    return "unsupported"


def validate_base64_size(data_base64: str) -> int:
    """Actual decoded size from base64 (never trust a client-declared size)."""
    if not data_base64:
        return 0
    padding = data_base64.count("=")
    return (len(data_base64) * 3 // 4) - padding


def validate_attachment(attachment: "Attachment") -> str | None:
    """Return a user-facing error string, or None if valid."""
    if attachment.content_type == "unsupported":
        ext = _ext(attachment.filename) or attachment.media_type
        return (f"\U0001F4CE I can't process {ext} files yet. I support images "
                f"(JPEG, PNG, GIF, WebP), PDFs, and text/code files.")
    if attachment.content_type in ("image", "document", "text_file") and not attachment.data_base64:
        return (f"\U0001F4CE {attachment.filename} appears to be empty. Please resend the file.")
    limits = {"image": MAX_IMAGE_SIZE, "document": MAX_DOCUMENT_SIZE,
              "text_file": MAX_TEXT_FILE_SIZE}
    limit = limits.get(attachment.content_type, 0)
    effective_size = validate_base64_size(attachment.data_base64) if attachment.data_base64 else attachment.size_bytes
    if effective_size > limit:
        return (f"\U0001F4CE {attachment.filename} is too large "
                f"({effective_size / 1024 / 1024:.1f} MB). Max for "
                f"{attachment.content_type} is {limit / 1024 / 1024:.0f} MB.")
    # F9: image/document base64 must actually decode, else the API 400s opaquely.
    if attachment.content_type in ("image", "document") and attachment.data_base64:
        try:
            base64.b64decode(attachment.data_base64, validate=True)
        except (binascii.Error, ValueError):
            return (f"\U0001F4CE {attachment.filename} appears corrupted "
                    f"(unreadable data). Please resend it.")
    return None


def sniff_media(head: bytes) -> str | None:
    """Image or PDF signature in the first 12 bytes. Other input still needs a UTF-8 check."""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"%PDF-"):
        return "application/pdf"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None


def open_picture(raw: bytes, media_type: str):
    """Inspect the header in a worker. Baseline JPEG can be decoded at 1/8 scale.

    Progressive JPEG holds full-size coefficients even with draft. Keep a tighter
    limit there and on formats that decode all pixels. Leave Pillow's global
    decompression bomb check intact for every other caller.
    """
    from PIL import Image, JpegImagePlugin

    from nous.mcp_client.images import JPEG_SCANS_MAX, PNG_PROFILES_MAX

    if media_type == "image/jpeg":
        if raw.count(b"\xff\xda") > JPEG_SCANS_MAX:
            raise ValueError("Too many JPEG scans")
        image = JpegImagePlugin.JpegImageFile(io.BytesIO(raw))
    else:
        if media_type == "image/png" and raw.count(b"iCCP") > PNG_PROFILES_MAX:
            raise ValueError("Too many colour profiles")
        image = Image.open(io.BytesIO(raw), formats=("PNG", "GIF", "WEBP"))
    limit = 210_000_000 if image.format == "JPEG" and not image.info.get("progressive") else 50_000_000
    if image.width * image.height > limit or Image.MIME.get(image.format) != media_type:
        image.close()
        raise ValueError("Unsupported picture")
    return image


def _scaled_jpeg(image, limit: int, *, crop_sd: bool = False) -> tuple[bytes, int, int]:
    """Decode the first frame, orient it and copy only its pixels into a fresh JPEG."""
    from PIL import Image, ImageOps

    from nous.mcp_client.images import _on_white, scale_greyscale

    edge = max(image.size)
    if image.format == "JPEG" and edge > limit:
        image.draft(None, tuple(max(1, n * limit // edge) for n in image.size))
    image.thumbnail((limit, limit), Image.Resampling.LANCZOS)
    picture = scale_greyscale(ImageOps.exif_transpose(image), Image)
    if picture.mode in ("RGBA", "LA", "PA") or "transparency" in picture.info:
        picture = _on_white(picture.convert("RGBA"), Image)
    if crop_sd:
        # YouTube's SD thumbnail contains a widescreen picture centered inside a 4:3 frame.
        height = max(1, picture.width * 9 // 16)
        if height < picture.height:
            top = (picture.height - height) // 2
            picture = picture.crop((0, top, picture.width, top + height))
    clean = Image.frombytes("RGB", picture.size, picture.convert("RGB").tobytes())
    out = io.BytesIO()
    clean.save(out, "JPEG", quality=85)
    return out.getvalue(), clean.width, clean.height


def preview_jpeg(raw: bytes, *, video: bool, crop_sd: bool = False) -> tuple[bytes, int, int]:
    """Use the upload checks plus the tighter pixel budget for outside images. Always re-encode."""
    from nous.mcp_client.images import LONG_EDGE, PIXELS_MAX

    media = sniff_media(raw[:12])
    if media not in IMAGE_TYPES:
        raise ValueError("Unsupported picture")
    with open_picture(raw, media) as image:
        if image.width * image.height > PIXELS_MAX:
            raise ValueError("Too many pixels")
        return _scaled_jpeg(image, 1280 if video else LONG_EDGE, crop_sd=crop_sd)


def _model_picture(att: Attachment) -> dict:
    """Only the model copy is scaled and rotated. A bad picture cannot sink the turn."""
    from nous.mcp_client.images import LONG_EDGE, OUT_MAX_BYTES

    try:
        raw = base64.b64decode(att.data_base64)
        with open_picture(raw, att.media_type) as image:
            edge = max(image.size)
            if edge <= LONG_EDGE and len(raw) <= OUT_MAX_BYTES and image.getexif().get(274, 1) == 1:
                image.load()
                return {"type": "base64", "media_type": att.media_type, "data": att.data_base64}
            data, _, _ = _scaled_jpeg(image, LONG_EDGE)
            encoded = base64.b64encode(data).decode("ascii")
            return {"type": "base64", "media_type": "image/jpeg", "data": encoded}
    except Exception:
        return {}


def build_content_blocks(text: str, attachments: list["Attachment"]) -> list[dict]:
    """Build Claude content blocks: media first, then user text last.

    F11: the final block is always a text block so the prompt-cache breakpoint
    never lands on a base64 image/document block.
    """
    blocks: list[dict] = []
    for att in attachments:
        if att.content_type == "image":
            source = _model_picture(att)
            blocks.append({"type": "image", "source": source} if source else {"type": "text", "text": _ref_label(att)})
        elif att.content_type == "document":
            blocks.append({"type": "document", "source": {
                "type": "base64", "media_type": att.media_type, "data": att.data_base64}})
        elif att.content_type == "text_file":
            try:
                body = base64.b64decode(att.data_base64).decode("utf-8", errors="replace")
                blocks.append({"type": "text",
                               "text": f"{_TEXT_FILE_SENTINEL}{_TEXT_FILE_HEADER}{att.filename} ---\n{body}"})
            except Exception:
                blocks.append({"type": "text", "text": f"[Could not decode file: {att.filename}]"})
    if text:
        blocks.append({"type": "text", "text": text})
    elif not blocks or blocks[-1].get("type") != "text":
        blocks.append({"type": "text", "text": "(no caption)"})
    return blocks


def _ref_label(att: "Attachment | None", kind: str = "file") -> str:
    if att is None:
        return f"[Attached {kind} was analyzed]"
    where = f" — saved at {att.workspace_path}" if att.workspace_path else ""
    label = {"image": "image", "document": "document"}.get(att.content_type, "file")
    return f"[Attached {label}: {att.filename}{where}]"


def sanitize_blocks_for_storage(content: "str | list[dict]", attachments: "list[Attachment] | None" = None) -> "str | list[dict]":
    """Return DB-safe content: strip base64 from image/doc blocks and replace
    text-file body blocks with a reference label. Pure; safe to call repeatedly.

    When ``attachments`` is omitted (e.g. from _save_conversation), base64 is
    still stripped; reference labels degrade to a generic form.
    """
    if isinstance(content, str):
        return content
    # build_content_blocks emits one block per supported attachment, even a picture that fell back to text.
    atts = [a for a in attachments or [] if a.content_type in ("image", "document", "text_file")]
    parts: list[dict] = []
    for index, block in enumerate(content):
        att = atts[index] if index < len(atts) else None
        bt = block.get("type") if isinstance(block, dict) else None
        if bt in ("image", "document"):
            parts.append({"type": "text", "text": _ref_label(att, bt)})
        elif bt == "text" and str(block.get("text", "")).startswith(_TEXT_FILE_SENTINEL):
            parts.append({"type": "text",
                          "text": _ref_label(att, "file") if att else "[Attached file ingested]"})
        elif bt == "text":
            parts.append(block)
    if len(parts) == 1 and parts[0].get("type") == "text":
        return parts[0]["text"]
    return parts


def compact_message_for_history(message: "Message") -> "Message":
    """Swap heavy blocks for actionable on-disk references; clear base64.

    Called on the live in-memory message after the API interaction so tool-loop
    re-sends, dedup, and subsequent turns stay clean. The original file remains
    on disk (see attachment_store). DB-safety itself is enforced separately by
    sanitize_blocks_for_storage in _save_conversation.
    """
    from nous.api.models import Message
    if isinstance(message.content, str):
        return message
    content = sanitize_blocks_for_storage(message.content, message.attachments)
    for att in (message.attachments or []):
        att.data_base64 = ""  # allow GC; original is on disk
    return Message(role=message.role, content=content,
                   attachments=message.attachments, text_content=message.text_content)
