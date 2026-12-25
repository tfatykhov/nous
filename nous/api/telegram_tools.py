"""Deliver files to an owner reply or to Telegram."""

from __future__ import annotations

import asyncio
import tempfile
import logging
import os
from collections.abc import Callable
from typing import Any

import httpx

from nous.api import telegram_delivery
from nous.api.call_outcome import CallOutcome, TelegramDelivery, current_outcome
from nous.api.execution_context import ChatDelivery
from nous.api.tools import _tool_error
from nous.api.video_inspection import VideoRefused, inspect_video
from nous.cognitive.execution_ledger import CHAT_FILE_SHOWN
from nous.config import Settings

logger = logging.getLogger(__name__)


def _read_bytes(path: str, limit: int = -1) -> bytes:
    """Read a file's bytes (run off-loop via asyncio.to_thread — AS-6)."""
    with open(path, "rb") as f:
        return f.read(limit)

# Telegram Bot API base URL
_TG_API = "https://api.telegram.org/bot{token}/{method}"

# Extensions that should use sendPhoto
_PHOTO_EXTENSIONS = frozenset({"png", "jpg", "jpeg", "gif", "webp"})

# Size limits (bytes)
_MAX_FILE_SIZE = 50 * 1024 * 1024  # 50MB — Telegram absolute max
_MAX_PHOTO_SIZE = 10 * 1024 * 1024  # 10MB — sendPhoto limit


def _detect_send_method(file_path: str) -> str:
    """Determine Telegram API method based on file extension.

    Images (png, jpg, jpeg, gif, webp) use sendPhoto.
    Everything else (docx, pdf, svg, etc.) uses sendDocument.
    """
    ext = os.path.splitext(file_path)[1].lstrip(".").lower()
    if ext in _PHOTO_EXTENSIONS:
        return "sendPhoto"
    return "sendDocument"


def _validate_file_size(file_path: str) -> tuple[bool, str]:
    """Validate file size against Telegram limits.

    Returns (ok, message). If ok=True but message is non-empty,
    it's a warning (e.g., photo will be sent as document).
    """
    size = os.path.getsize(file_path)
    if size > _MAX_FILE_SIZE:
        return False, f"File too large ({size / 1024 / 1024:.1f}MB). Telegram limit is 50MB."
    if size > _MAX_PHOTO_SIZE and _detect_send_method(file_path) == "sendPhoto":
        return True, f"Photo is {size / 1024 / 1024:.1f}MB (>10MB). Will send as document instead."
    return True, ""


def _file_problem(args: dict[str, Any]) -> str | None:
    """Why send_file could not send the file these arguments name, read without sending; None when it could."""
    file_path = args.get("file_path")
    if not isinstance(file_path, str) or not os.path.isfile(file_path):
        return f"File not found: {file_path}"
    ok, message = _validate_file_size(file_path)
    return None if ok else message


def create_send_file_tool(settings: Settings, http_client: httpx.AsyncClient):
    """Create the send_file tool closure.

    Args:
        settings: App settings (telegram_bot_token, telegram_chat_id).
        http_client: httpx client for Telegram API calls.

    Returns:
        Async callable matching ToolDispatcher signature.
    """

    async def send_file(
        file_path: str,
        caption: str | None = None,
        chat_id: str | None = None,
        cleanup: bool = False,
        send_label: str | None = None,  # harness 2b: read by the idempotency key, not by the send
        step_id: str | None = None,
        _chat_delivery: ChatDelivery | None = None,
        _keep: Callable[[str, bytes, str | None, str], None] | None = None,  # background work: a copy for Updates
    ) -> dict[str, Any]:
        """Attach a file to the app reply, or use Telegram's sendPhoto or sendDocument.

        Args:
            file_path: Path to the file to send.
            caption: Optional caption for the file.
            chat_id: Telegram chat ID. Defaults to NOUS_TELEGRAM_CHAT_ID.
            cleanup: If True, delete the file after successful send.

        Returns:
            MCP-compliant response with send confirmation or error.
        """
        outcome = current_outcome()
        designated = outcome is not None and outcome.telegram_delivery is not None
        app = _chat_delivery is not None and _chat_delivery.app and not designated and step_id is None
        local = app and chat_id is None
        if app and chat_id is not None and (
            not settings.telegram_chat_id or str(chat_id) != str(settings.telegram_chat_id)
        ):
            return _error("chat_id not permitted; files may only be sent to the configured chat.")

        token = settings.telegram_bot_token
        if not local and not token:
            return _error("Telegram bot token not configured. Set NOUS_TELEGRAM_BOT_TOKEN.")

        target_chat = chat_id or settings.telegram_chat_id
        if not local and not target_chat:
            return _error("No chat_id provided and NOUS_TELEGRAM_CHAT_ID not configured.")
        # AS-3: outbound recipient allowlist. When a default chat is configured,
        # an explicit chat_id must match it — prevents file exfiltration to an
        # arbitrary chat if the tool call is manipulated.
        if (
            settings.telegram_chat_id
            and str(target_chat) != str(settings.telegram_chat_id)
        ):
            return _error("chat_id not permitted; files may only be sent to the configured chat.")

        if outcome is not None and outcome.telegram_delivery is not None:
            return await _send_designated(
                outcome,
                outcome.telegram_delivery,
                http_client,
                token,
                str(target_chat),
                file_path,
                step_id,
                caption,
                cleanup,
                _keep,
            )
        if step_id is not None:
            return _error("A delivery step requires its authorized goal session.")

        # Validate file exists
        if not os.path.isfile(file_path):
            return _error(f"File not found: {file_path}")

        # Validate size
        ok, size_msg = _validate_file_size(file_path)
        if not ok:
            return _error("File too large. The limit is 50MB." if local else size_msg)

        if local:
            try:
                content = await asyncio.to_thread(_read_bytes, file_path, _MAX_FILE_SIZE + 1)
                if len(content) > _MAX_FILE_SIZE:
                    return _error("File too large. The limit is 50MB.")
                kept = await _chat_delivery.save(os.path.basename(file_path), content, caption)
            except Exception as exc:
                logger.warning("Cannot attach a chat file (%s)", type(exc).__name__)
                kept = None
            if not kept:
                return _error("Could not store the file in the reply.")
            if outcome is not None:
                outcome.external_ref = f"chat:{kept}"
            if cleanup:
                _cleanup(file_path)
            return _ok(CHAT_FILE_SHOWN)

        # Determine send method
        method = _detect_send_method(file_path)
        if size_msg:
            # Photo too large — downgrade to document
            method = "sendDocument"

        # Build multipart upload
        file_key = "photo" if method == "sendPhoto" else "document"
        url = _TG_API.format(token=token, method=method)

        # Harness Phase 2b: what REACHED Telegram decides the outcome. Before
        # the request leaves (the file read, a connection or pool that never
        # opened) a failure is definite -- it frees the send's idempotency key.
        # Once it may have arrived, a failure is uncertain -- it holds the key,
        # so a retry never sends twice.
        try:
            # AS-6: read off the event loop so a large/slow file doesn't block it.
            content = await asyncio.to_thread(_read_bytes, file_path)
            files = {file_key: (os.path.basename(file_path), content)}
            data: dict[str, str] = {"chat_id": target_chat}
            if caption:
                data["caption"] = caption
        except Exception as e:
            logger.error("Unexpected error sending file %s: %s", file_path, type(e).__name__)
            return _error(f"Failed to send file: {type(e).__name__}")

        try:
            response = await http_client.post(url, files=files, data=data)
        except _NEVER_SENT as e:
            logger.error("Telegram send failed for %s: %s", file_path, type(e).__name__)
            return _error(f"Failed to send file: network error ({type(e).__name__})")
        except Exception as e:
            # a read/write timeout, a dropped response, anything unforeseen:
            # the upload may have been delivered
            return _unconfirmed(file_path, type(e).__name__)

        status = response.status_code if isinstance(response.status_code, int) else None
        try:
            result = response.json()
        except Exception:
            result = None
        if not isinstance(result, dict):
            result = None

        if result is not None and result.get("ok"):
            # Sent. Nothing after this line may turn a delivered file into a failure.
            if (outcome := current_outcome()) is not None:
                sent = result.get("result")
                message_id = sent.get("message_id") if isinstance(sent, dict) else None
                outcome.external_ref = str(message_id) if message_id not in (None, "") else None
            filename = os.path.basename(file_path)
            if _keep is not None:
                try:
                    _keep(filename, content, caption, str(target_chat))
                except Exception as exc:
                    logger.warning("Cannot keep a delivered file (%s)", type(exc).__name__)
            copied = _chat_delivery is None
            if _chat_delivery is not None:
                try:
                    copied = bool(await _chat_delivery.save(filename, content, caption))
                except Exception as exc:
                    logger.warning("Cannot keep a delivered file (%s)", type(exc).__name__)
            if cleanup and copied:
                _cleanup(file_path)
            warning = f" (Note: {size_msg})" if size_msg else ""
            return _ok(
                f"File sent successfully: {filename} via {method} to chat {target_chat}.{warning}"
            )
        if status is not None and status >= 500:
            # a gateway or server error after the upload: it may have been delivered
            return _unconfirmed(file_path, f"HTTP {status}")
        if result is None and not (status is not None and 400 <= status < 500):
            # a reply we cannot read, not a refusal: it may have been delivered
            return _unconfirmed(file_path, f"unreadable reply (HTTP {status})")
        # the API (or a proxy in front of it) answered and refused: definite
        desc = (result or {}).get("description", f"HTTP {status}")
        return _error(f"Telegram API error: {desc}")

    return send_file


def _cleanup(file_path: str) -> None:
    try:
        os.remove(file_path)
    except OSError:
        logger.warning("Failed to clean up file: %s", file_path)


# Errors raised before the request leaves the client: nothing reached Telegram.
_NEVER_SENT = (
    httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout,
    httpx.LocalProtocolError, httpx.UnsupportedProtocol, httpx.ProxyError,
)


async def _send_designated(
    outcome: CallOutcome,
    binding: TelegramDelivery,
    client: httpx.AsyncClient,
    token: str,
    chat: str,
    file_path: str,
    step_id: str | None,
    caption: str | None,
    cleanup: bool,
    keep: Callable[[str, bytes, str | None, str], None] | None = None,
) -> dict[str, Any]:
    if cleanup:
        return _error("The designated artifact must be retained for verification.")
    if file_path != binding.file_path or chat != binding.chat_id or step_id != binding.step_id:
        return _error("The file, destination or delivery step differs from the approved binding.")
    with tempfile.TemporaryFile() as content:
        return await _upload_snapshot(outcome, binding, client, token, chat, file_path, caption, content, keep)


async def _upload_snapshot(outcome, binding, client, token, chat, file_path, caption, content, keep=None):
    try:
        await binding.authorize()
        digest = await binding.copy(_MAX_FILE_SIZE, content)
        if (
            not 0 < content.tell() <= _MAX_FILE_SIZE or digest != binding.sha256
        ):
            return _error("The artifact bytes differ from the approved snapshot.")
        content.seek(0)
        evidence = None
        if binding.video:
            inspection = asyncio.create_task(
                asyncio.to_thread(inspect_video, content, require_audio=binding.video == "video_with_audio")
            )
            try:
                evidence = await asyncio.shield(inspection)
            except asyncio.CancelledError:
                # FFmpeg inherits the snapshot descriptor. Keep it open until the bounded inspection exits.
                await asyncio.gather(inspection, return_exceptions=True)
                raise
            evidence.update(method="sendVideo", sha256=digest)
            content.seek(0)
        attempt, prior = await telegram_delivery.claim(binding)
    except VideoRefused as exc:
        return _error(str(exc))
    except telegram_delivery.UnconfirmedDelivery as exc:
        outcome.uncertain = True
        return _error(str(exc))
    except telegram_delivery.DeliveryConflict as exc:
        return _error(str(exc))
    except Exception as exc:
        logger.warning("Goal delivery authorization or reservation failed (%s)", type(exc).__name__)
        return _error("Could not verify or reserve the designated delivery.")
    if prior is not None:
        outcome.external_ref = str(prior)
        return _ok(f"Already delivered to chat {chat}, message {prior} (SHA-256 {binding.sha256}).")

    try:
        try:
            await binding.authorize()
        except Exception:
            await telegram_delivery.finish(binding, attempt, None)
            return _error("The delivery authorization changed before transmission.")
        outcome.uncertain = True
        try:
            field, method = ("video", "sendVideo") if binding.video else ("document", "sendDocument")
            response = await client.post(
                _TG_API.format(token=token, method=method),
                files={field: (os.path.basename(file_path), content)},
                data={"chat_id": chat, **({"caption": caption} if caption else {})},
                follow_redirects=False,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.UnsupportedProtocol):
            await telegram_delivery.finish(binding, attempt, None)
            outcome.uncertain = False
            return _error("The connection to Telegram could not be established. Delivery can be retried.")
        payload = response.json()
        if (
            400 <= response.status_code < 500
            and isinstance(payload, dict)
            and payload.get("ok") is False
            and type(payload.get("error_code")) is int
            and payload["error_code"] == response.status_code
        ):
            await telegram_delivery.finish(binding, attempt, None)
            outcome.uncertain = False
            return _error("Telegram refused the document. Delivery can be retried.")
        result = payload.get("result") if isinstance(payload, dict) and payload.get("ok") is True else None
        mid = result.get("message_id") if isinstance(result, dict) else None
        peer = result.get("chat") if isinstance(result, dict) else None
        recipient = peer.get("id") if isinstance(peer, dict) else None
        if (
            not 200 <= response.status_code < 300
            or type(mid) is not int
            or not 0 < mid < 2**63
            or type(recipient) is not int
            or str(recipient) != chat
        ):
            raise telegram_delivery.UnconfirmedDelivery
        if evidence is not None:
            video = result.get("video")
            if not isinstance(video, dict) or not isinstance(video.get("file_unique_id"), str) or not video["file_unique_id"]:
                raise telegram_delivery.UnconfirmedDelivery
            evidence["file_unique_id"] = video["file_unique_id"]
        await telegram_delivery.finish(binding, attempt, mid, media_evidence=evidence)
    except Exception as exc:
        logger.warning("Goal delivery receipt unconfirmed (%s)", type(exc).__name__)
        outcome.uncertain = True
        return _error("Telegram may have received the document. Its receipt is unconfirmed.")
    outcome.external_ref = str(mid)
    outcome.uncertain = False
    if keep is not None:
        try:
            content.seek(0)
            keep(os.path.basename(file_path), await asyncio.to_thread(content.read), caption, chat)
        except Exception as exc:
            logger.warning("Cannot keep a delivered file (%s)", type(exc).__name__)
    if binding.verify is not None:
        await binding.verify(binding.goal_id)
    return _ok(f"Delivered to chat {chat}, message {mid} (SHA-256 {binding.sha256}).")


def _unconfirmed(file_path: str, why: str) -> dict[str, Any]:
    """A send that may have been delivered: never a definite failure."""
    if (outcome := current_outcome()) is not None:
        outcome.uncertain = True
    logger.error("Telegram send unconfirmed for %s: %s", file_path, why)
    return _error(f"Could not confirm the file was sent ({why}); it may have been delivered.")


def _ok(text: str) -> dict[str, Any]:
    """MCP-compliant success response."""
    return {"content": [{"type": "text", "text": text}]}


def _error(text: str) -> dict[str, Any]:
    """MCP-compliant error response, flagged so dispatch reports a failure."""
    return _tool_error(f"Error: {text}")


# ---------------------------------------------------------------------------
# Tool schema
# ---------------------------------------------------------------------------

_SEND_FILE_SCHEMA = {
    "description": (
        "Put a picture, video or file in the owner's reply without a card or app. "
        "In companion chat, omit chat_id to attach it here. "
        "Other sends go to Telegram as photos or documents. "
        "Use after generating a file with write_file, bash, or run_python."
    ),
    "type": "object",
    "properties": {
        "step_id": {
            "type": "string",
            "description": "For a team goal with a delivery rule, its designated plan step ID.",
        },
        "file_path": {
            "type": "string",
            "description": "Absolute path to the file to send.",
        },
        "caption": {
            "type": "string",
            "description": "Optional caption displayed with the file.",
        },
        "chat_id": {
            "type": "string",
            "description": "For a Telegram send, the configured chat ID. Usually omit this.",
        },
        "cleanup": {
            "type": "boolean",
            "description": "If true, delete the file after successful send. Default: false.",
        },
        "send_label": {
            "type": "string",
            "description": (
                "Only when one task intentionally sends the same file to the same chat more "
                "than once: a short label that tells the sends apart."
            ),
        },
    },
    "required": ["file_path"],
}


def register_telegram_tools(
    dispatcher, settings: Settings, http_client: httpx.AsyncClient,
) -> None:
    """Keep the normal dispatcher and policy path even for a tokenless app."""
    dispatcher.chat_file_only = not settings.telegram_bot_token
    handler = create_send_file_tool(settings, http_client)
    dispatcher.register("send_file", handler, _SEND_FILE_SCHEMA, dry_check=_file_problem)
