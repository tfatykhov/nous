"""Account settings and one cancellable Deepgram request per spoken piece."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime
from typing import Any

import httpx
from sqlalchemy import case, update
from sqlalchemy.dialects.postgresql import insert
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from nous.cognitive.ledger_store import forget_own_secret, register_own_secret
from nous.security.credential_cipher import KeyFile, SecretUnavailable, aad_fields
from nous.storage.models import ReadAloud

# The original address also identifies every sealed key, whichever voice is selected.
SPEAK = "https://api.deepgram.com/v1/speak"
FLUX_SPEAK = "https://api.deepgram.com/v2/speak"
VOICE_ID = re.compile(r"(aura-2|flux)-[a-z]+-en")
VOICES = {
    f"{model}-{name.lower()}-en": {"name": name, "model": model, "accent": accent}
    for model, accent, names in (
        ("aura-2", "American", "Thalia Andromeda Helena Apollo Arcas Aries Orion"),
        ("flux", "American", "Sienna Jordan Jess Heather Cole Hannah Cliff Sasha"),
        ("flux", "British", "Warren Florence Sean"),
        ("flux", "Australian", "Ross Tegan"),
        ("flux", "Irish", "Maeve"),
    )
    for name in names.split()
}
SAMPLE = "Good morning. This is how I sound when I read a reply aloud."
_PRIVATE = {"Cache-Control": "no-store, no-transform"}
_ERRORS = {
    "BAD_VOICE_REQUEST": (400, "Choose a reply or a voice sample."),
    "REPLY_UNAVAILABLE": (404, "This reply cannot be read aloud."),
    "DEVICE_VOICE": (409, "Device voice is selected."),
    "VOICE_UNKNOWN": (400, "Deepgram does not recognize this voice. Check its name or choose another voice."),
    "VOICE_KEY_MISSING": (409, "Add a Deepgram key in Settings."),
    "VOICE_KEY_LOCKED": (503, "Nous cannot open the stored key."),
    "VOICE_KEY_REFUSED": (502, "Deepgram did not accept the key."),
    "VOICE_NO_CREDIT": (402, "The Deepgram account has no credit left."),
    "VOICE_LIMIT": (429, "Today’s read aloud limit has been reached."),
    "VOICE_UNAVAILABLE": (503, "Nous could not reach Deepgram."),
    "VOICE_SETTINGS": (503, "Nous could not load the voice settings."),
    "BAD_VOICE_SETTINGS": (400, "Check the voice, daily limit and key."),
}


def _error(code: str) -> JSONResponse:
    status, message = _ERRORS[code]
    return JSONResponse({"error": {"code": code, "message": message}}, status, headers=_PRIVATE)


async def _body(request: Request) -> dict:
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 4096:
            return {}
        raw.extend(chunk)
    try:
        obj = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    return obj if isinstance(obj, dict) else {}


def _valid_voice(value: Any) -> bool:
    return isinstance(value, str) and VOICE_ID.fullmatch(value) is not None


def _today(row: ReadAloud) -> int:
    return row.used_chars if row.used_day == datetime.now(UTC).date() else 0


class Voice:
    def __init__(
        self, db: Any, settings: Any, visible: Callable[[int, int | None], Awaitable[tuple[list[str], bool]]]
    ) -> None:
        self.visible = visible
        self.db = db
        self.agent = settings.agent_id
        self.keys = KeyFile(getattr(settings, "mcp_client_key_file", ""))
        self.fields = aad_fields(self.agent, "read-aloud", SPEAK, "deepgram")
        self.active: dict[asyncio.Task, Any] = {}
        self._client: httpx.AsyncClient | None = None

    async def close(self) -> None:
        pending = list(self.active)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        if self._client:
            await self._client.aclose()

    def denied(self, device_id: Any) -> None:
        for task, device in self.active.items():
            if device == device_id:
                task.cancel()

    def _key(self, row: ReadAloud) -> str | None:
        box = self.keys.box()
        if box and row.ciphertext:
            try:
                return box.open(self.fields, row.key_id, row.nonce, row.ciphertext).decode()
            except (SecretUnavailable, UnicodeError):
                pass
        return None

    def _usable(self, row: ReadAloud) -> bool:
        return _today(row) < row.daily_limit and bool(self._key(row))

    async def live_available(self, session: Any) -> bool:
        try:
            row = await session.get(ReadAloud, self.agent)
            return row is not None and row.provider == "deepgram" and self._usable(row)
        except Exception:
            # A missing voice store must not prevent reading the chat.
            return False

    def _state(self, row: ReadAloud) -> JSONResponse:
        used = _today(row)
        voices = [{"id": voice, **details} for voice, details in VOICES.items()]
        if row.voice not in VOICES and _valid_voice(row.voice):
            model, name, _ = row.voice.rsplit("-", 2)
            voices.append({"id": row.voice, "name": name.capitalize(), "model": model})
        return JSONResponse(
            {
                "provider": row.provider,
                "voice": row.voice,
                "daily_limit": row.daily_limit,
                "used_today": used,
                "key_stored": row.ciphertext is not None,
                "can_store_key": self.keys.box() is not None,
                "usable": self._usable(row),
                "voices": voices,
            },
            headers=_PRIVATE,
        )

    async def settings(self, request: Request) -> Response:
        change = request.method == "PATCH"
        data = await _body(request) if change else {}
        key = data.pop("key", None) if "key" in data else ...
        if "voice" in data and not _valid_voice(data["voice"]):
            return _error("BAD_VOICE_REQUEST")
        if change and (
            not data
            and key is ...
            or data.keys() - {"provider", "voice", "daily_limit"}
            or data.get("provider", "device") not in ("device", "deepgram")
            or "daily_limit" in data
            and (type(data["daily_limit"]) is not int or not 0 <= data["daily_limit"] <= 1_000_000)
            or key is not ...
            and key is not None
            and (
                not isinstance(key, str)
                or not 8 <= len(key) <= 512
                or not key.isascii()
                or not key.isprintable()
                or " " in key
            )
        ):
            return _error("BAD_VOICE_SETTINGS")
        if key is None:
            data.update(key_id=None, nonce=None, ciphertext=None)
        elif key is not ...:
            box = self.keys.box()
            if not box:
                return _error("VOICE_KEY_LOCKED")
            data["key_id"], data["nonce"], data["ciphertext"] = box.seal(self.fields, key.encode())
        try:
            async with self.db.session() as s:
                if change:
                    stmt = insert(ReadAloud).values(agent_id=self.agent, **data)
                    await s.execute(stmt.on_conflict_do_update(index_elements=["agent_id"], set_=data))
                row = await s.get(ReadAloud, self.agent)
                answer = self._state(row or ReadAloud(provider="device", voice=next(iter(VOICES)), daily_limit=10000))
                if change:
                    await s.commit()
                return answer
        except Exception:
            return _error("VOICE_SETTINGS")

    async def words(self, request: Request) -> Response:
        words, running = await self.visible(request.path_params["reply_id"], None)
        if not words and not running:
            return _error("REPLY_UNAVAILABLE")
        return JSONResponse({"pieces": words, **({"running": True} if running else {})}, headers=_PRIVATE)

    async def speak(self, request: Request, recheck: Callable[[], Awaitable[None]]) -> Response:
        data = await _body(request)
        if "voice" in data and not _valid_voice(data["voice"]):
            return _error("BAD_VOICE_REQUEST")
        voice = data.pop("voice", None)
        preview = data.get("preview") is True and set(data) == {"preview"}
        index = data.get("piece", 0)
        if type(index) is not int or index < 0:
            return _error("BAD_VOICE_REQUEST")
        if not preview and (
            set(data) not in ({"reply_id"}, {"reply_id", "piece"}) or type(data["reply_id"]) is not int
        ):
            return _error("BAD_VOICE_REQUEST")

        async def render() -> Response:
            if preview:
                await recheck()
                return await self._fetch(SAMPLE, 1, voice, True)
            words, running = await self.visible(data["reply_id"], index)
            await recheck()
            if running and index >= len(words):
                return Response(status_code=202, headers=_PRIVATE)
            if not words:
                return _error("REPLY_UNAVAILABLE")
            if index == len(words):
                return Response(status_code=204, headers=_PRIVATE)
            if index > len(words):
                return _error("BAD_VOICE_REQUEST")
            return await self._fetch(words[index], -1 if running else len(words), voice, False)

        device = request.state.caller.device

        # The request body has been consumed. Watch for Stop even while waiting for the first byte.
        async def disconnected():
            while (await request.receive())["type"] != "http.disconnect":
                pass

        fetch = asyncio.create_task(render())
        watcher = asyncio.create_task(disconnected())
        self.active[fetch] = device.id if device else None
        try:
            await asyncio.wait((fetch, watcher), return_when=asyncio.FIRST_COMPLETED)
            if fetch.done() and not fetch.cancelled():
                return await fetch
            if fetch.cancelled():
                await recheck()
            return _error("VOICE_UNAVAILABLE")
        finally:
            self.active.pop(fetch, None)
            watcher.cancel()
            fetch.cancel()
            await asyncio.gather(watcher, fetch, return_exceptions=True)

    async def _charge(self, count: int, preview: bool, day: date) -> tuple[str, str] | Response:
        # Concurrent devices compete for the same daily allowance. Roll back if the key cannot be used.
        used = case((ReadAloud.used_day == day, ReadAloud.used_chars), else_=0)
        async with self.db.session() as s:
            row = await s.scalar(
                update(ReadAloud)
                .where(ReadAloud.agent_id == self.agent, used + count <= ReadAloud.daily_limit)
                .values(used_day=day, used_chars=used + count)
                .returning(ReadAloud)
            )
            reserved = row is not None
            if not reserved:
                row = await s.get(ReadAloud, self.agent)
            if not preview and (not row or row.provider != "deepgram"):
                return _error("DEVICE_VOICE")
            if not row or not row.ciphertext:
                return _error("VOICE_KEY_MISSING")
            if not (key := self._key(row)):
                return _error("VOICE_KEY_LOCKED")
            if not reserved:
                return _error("VOICE_LIMIT")
            selected = row.voice
            await s.commit()
            return key, selected

    async def _refund(self, count: int, day: date) -> None:
        async with self.db.session() as s:
            await s.execute(
                update(ReadAloud)
                .where(
                    ReadAloud.agent_id == self.agent,
                    ReadAloud.used_day == day,
                )
                .values(used_chars=ReadAloud.used_chars - count)
            )
            await s.commit()

    async def _fetch(self, words: str, count: int, voice: str | None, preview: bool) -> Response:
        day = datetime.now(UTC).date()
        try:
            charged = await self._charge(len(words), preview, day)
        except Exception:
            return _error("VOICE_SETTINGS")
        if isinstance(charged, Response):
            return charged
        key, selected = charged
        model = voice or selected
        address = FLUX_SPEAK if model.startswith("flux-") else SPEAK
        params = {"model": model, "encoding": "mp3", "mip_opt_out": "true"}
        register_own_secret(key)
        try:
            # Keep a connection across playback. The pool drops idle sockets closed by the peer.
            # Never replay a billable POST after an ambiguous disconnect.
            if self._client is None:
                self._client = httpx.AsyncClient(timeout=15, trust_env=False, limits=httpx.Limits(keepalive_expiry=60))
            client = self._client
            async with asyncio.timeout(20):
                async with client.stream(
                    "POST", address, params=params, headers={"Authorization": f"Token {key}"}, json={"text": words}
                ) as upstream:
                    if upstream.status_code != 200:
                        if upstream.status_code >= 400:
                            await self._refund(len(words), day)
                        code = {
                            400: "VOICE_UNKNOWN",
                            404: "VOICE_UNKNOWN",
                            401: "VOICE_KEY_REFUSED",
                            403: "VOICE_KEY_REFUSED",
                            402: "VOICE_NO_CREDIT",
                        }
                        return _error(code.get(upstream.status_code, "VOICE_UNAVAILABLE"))
                    if upstream.headers.get("content-type", "").split(";")[0] != "audio/mpeg":
                        return _error("VOICE_UNAVAILABLE")
                    audio = bytearray()
                    async for chunk in upstream.aiter_bytes():
                        if len(audio) + len(chunk) > 2_000_000:
                            return _error("VOICE_UNAVAILABLE")
                        audio.extend(chunk)
                    if not audio:
                        return _error("VOICE_UNAVAILABLE")
                    return Response(
                        bytes(audio),
                        media_type="audio/mpeg",
                        headers={
                            **_PRIVATE,
                            "X-Voice-Pieces": str(count),
                        },
                    )
        except (httpx.HTTPError, TimeoutError):
            return _error("VOICE_UNAVAILABLE")
        finally:
            forget_own_secret(key)
