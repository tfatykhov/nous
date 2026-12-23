"""The Telegram bot sends the owner's secret when it chats, and answers a refused chat in fixed words. No database: the
bot's HTTP client is a real httpx client over a mock transport, so the calls are made as in production."""

from __future__ import annotations

import json
import logging

import httpx
import pytest

from nous.telegram_bot import (
    CHAT_INTERRUPTED,
    CHAT_NO_ANSWER,
    CHAT_NOT_ACCEPTED,
    CHAT_NOT_ANSWERED,
    CHAT_NOT_REACHED,
    CHAT_NOT_SHOWN,
    CHAT_REFUSED,
    CHAT_TIMED_OUT,
    NousTelegramBot,
)

SECRET = "s" * 64
SECRET_HEADER = "x-nous-owner-secret"


class _Api:
    """The REST API as the bot reaches it: ``answers`` maps (method, path) to (status, body); each request's method,
    path and owner-secret header are recorded."""

    def __init__(self, answers: dict[tuple[str, str], tuple[int, object]] | None = None) -> None:
        self.answers = answers or {}
        self.requests: list[tuple[str, str, str | None]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.method, request.url.path, request.headers.get(SECRET_HEADER)))
        status, body = self.answers.get((request.method, request.url.path), (404, {"error": "no such thing"}))
        if isinstance(body, str):
            return httpx.Response(status, text=body, headers={"content-type": "text/event-stream"})
        return httpx.Response(status, json=body)


STREAM_OK = 'data: {"type": "text_delta", "text": "hello"}\n\ndata: {"type": "done"}\n\n'
CHAT_OK = {"response": "hello", "session_id": "s-1", "frame": "conversation", "decision_id": None}
OK_ANSWERS = {
    ("POST", "/chat"): (200, CHAT_OK),
    ("POST", "/chat/stream"): (200, STREAM_OK),
    ("DELETE", "/chat/old-session"): (200, {"status": "ended", "session_id": "old-session"}),
    ("GET", "/identity"): (200, {"agent_id": "nous", "is_initiated": True, "sections": {"character": "kind"}}),
}
REFUSED_BODY = {"error": "forbidden", "detail": "<b>server text</b>"}


def _bot(api: _Api, *, secret: str | None = SECRET) -> NousTelegramBot:
    bot = NousTelegramBot(
        "test-token", "http://nous.test", allowed_users={42}, owner_chat_id=42, owner_route_secret=secret
    )
    bot.tg = []  # (method, params) of every Telegram call

    async def fake_tg(method, params=None, **_fallback):
        bot.tg.append((method, params))
        return {"message_id": 1}

    bot._tg = fake_tg
    bot._http = httpx.AsyncClient(transport=httpx.MockTransport(api))
    return bot


def _message(text: str) -> dict:
    return {
        "update_id": 2,
        "message": {"message_id": 11, "from": {"id": 42, "first_name": "Owner"}, "chat": {"id": 42}, "text": text},
    }


def _sent(bot: NousTelegramBot) -> list[str]:
    return [params["text"] for method, params in bot.tg if method in ("sendMessage", "editMessageText")]


async def _chat_three_ways(bot: NousTelegramBot) -> None:
    """An ordinary message (the stream), /debug (/chat) and /new (DELETE /chat/{session})."""
    await bot._handle_update(_message("hello there"))
    await bot._handle_update(_message("/debug"))
    bot._sessions[42] = "old-session"
    await bot._handle_update(_message("/new"))


async def test_chat_stream_chat_and_new_carry_the_owner_secret() -> None:
    api = _Api(OK_ANSWERS)
    bot = _bot(api)
    await _chat_three_ways(bot)
    chat_calls = [(method, path, header) for method, path, header in api.requests if path.startswith("/chat")]
    assert chat_calls == [
        ("POST", "/chat/stream", SECRET),
        ("POST", "/chat", SECRET),
        ("DELETE", "/chat/old-session", SECRET),
    ]


async def test_a_bot_with_no_secret_sends_no_header() -> None:
    api = _Api(OK_ANSWERS)
    bot = _bot(api, secret=None)
    await _chat_three_ways(bot)
    assert [path for _method, path, _header in api.requests] == ["/chat/stream", "/chat", "/chat/old-session"]
    assert all(header is None for _method, _path, header in api.requests)


@pytest.mark.parametrize("path", ["/chat/stream", "/chat"])
async def test_a_403_is_answered_in_fixed_words(path: str) -> None:
    api = _Api({("POST", "/chat/stream"): (403, REFUSED_BODY), ("POST", "/chat"): (403, REFUSED_BODY)})
    bot = _bot(api)
    await bot._handle_update(_message("hello there" if path == "/chat/stream" else "/debug"))
    assert [p for _m, p, _h in api.requests] == [path]
    assert _sent(bot) == [CHAT_REFUSED]
    assert "server text" not in CHAT_REFUSED and "forbidden" not in CHAT_REFUSED


async def test_a_403_on_new_is_answered_in_the_same_fixed_words() -> None:
    api = _Api({("DELETE", "/chat/old-session"): (403, REFUSED_BODY)})
    bot = _bot(api)
    bot._sessions[42] = "old-session"
    await bot._handle_update(_message("/new"))
    # the new-chat route is asked first; its 404 here sends /new on to the DELETE
    assert api.requests == [("POST", "/conversation/new", SECRET), ("DELETE", "/chat/old-session", SECRET)]
    assert _sent(bot) == [CHAT_REFUSED]


async def test_new_still_starts_a_session_when_the_end_is_accepted() -> None:
    api = _Api(OK_ANSWERS)
    bot = _bot(api)
    bot._sessions[42] = "old-session"
    await bot._handle_update(_message("/new"))
    assert len(_sent(bot)) == 1 and "New session started" in _sent(bot)[0]
    assert 42 not in bot._sessions


async def test_a_refused_chat_is_logged_once_per_process_with_no_secret(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    api = _Api({("POST", "/chat/stream"): (403, REFUSED_BODY), ("POST", "/chat"): (403, REFUSED_BODY)})
    bot = _bot(api)
    for text in ("one", "two", "/debug"):
        await bot._handle_update(_message(text))
    assert _sent(bot) == [CHAT_REFUSED] * 3
    refusals = [r for r in caplog.records if r.name == "nous.telegram_bot" and "403" in r.getMessage()]
    assert len(refusals) == 1
    for record in caplog.records:
        assert SECRET not in record.getMessage() + repr(record.args)


async def test_another_error_is_reported_in_fixed_words() -> None:
    api = _Api({("POST", "/chat"): (500, {"error": "Chat error"})})
    bot = _bot(api)
    await bot._handle_update(_message("/debug"))
    assert _sent(bot) == [CHAT_NOT_ANSWERED]


async def test_identity_still_works_with_no_secret() -> None:
    api = _Api(OK_ANSWERS)
    bot = _bot(api, secret=None)
    await bot._handle_update(_message("/identity"))
    assert api.requests == [("GET", "/identity", None)]
    assert any("character" in text.lower() for text in _sent(bot))


def test_the_refusal_names_the_setting_and_echoes_nothing() -> None:
    assert "NOUS_OWNER_ROUTE_SECRET" in CHAT_REFUSED
    assert json.dumps(REFUSED_BODY) not in CHAT_REFUSED


NEW_ROUTE = ("POST", "/conversation/new")
NEW_FAILED = "⚠️ Could not start a new session. Send /new again."


async def test_new_202_forgets_the_session_and_does_not_delete() -> None:
    api = _Api({NEW_ROUTE: (202, {})})
    bot = _bot(api)
    bot._sessions[42] = "old-session"
    bot._session_last_active[42] = 1.0
    await bot._handle_update(_message("/new"))
    assert api.requests == [("POST", "/conversation/new", SECRET)]
    assert _sent(bot) == ["🔄 New session started."]
    assert 42 not in bot._sessions and 42 not in bot._session_last_active


@pytest.mark.parametrize("remembered", [True, False])
async def test_new_404_ends_the_remembered_session(remembered: bool) -> None:
    api = _Api({NEW_ROUTE: (404, {}), **OK_ANSWERS})
    bot = _bot(api)
    if remembered:
        bot._sessions[42] = "old-session"
    await bot._handle_update(_message("/new"))
    expected = [("POST", "/conversation/new", SECRET)]
    if remembered:
        expected.append(("DELETE", "/chat/old-session", SECRET))
    assert api.requests == expected
    assert _sent(bot) == ["🔄 New session started."]


async def test_new_403_ends_the_remembered_session() -> None:
    api = _Api({NEW_ROUTE: (403, REFUSED_BODY), **OK_ANSWERS})
    bot = _bot(api)
    bot._sessions[42] = "old-session"
    await bot._handle_update(_message("/new"))
    assert [m for m, _p, _h in api.requests] == ["POST", "DELETE"]
    assert _sent(bot) == ["🔄 New session started."]


@pytest.mark.parametrize("status", [503, 0])
async def test_new_503_or_unreachable_says_so_and_keeps_the_session(status: int) -> None:
    api = _Api({NEW_ROUTE: (503, {})})
    bot = _bot(api)
    if status == 0:

        def unreachable(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("down")

        bot._http = httpx.AsyncClient(transport=httpx.MockTransport(unreachable))
    bot._sessions[42] = "old-session"
    bot._session_last_active[42] = 1.0
    await bot._handle_update(_message("/new"))
    assert _sent(bot) == [NEW_FAILED]
    assert bot._sessions[42] == "old-session" and bot._session_last_active[42] == 1.0
    assert all(m != "DELETE" for m, _p, _h in api.requests)


async def test_new_does_not_wait_longer_for_the_route_than_the_delete_did() -> None:
    limits = []

    def answer(request: httpx.Request) -> httpx.Response:
        limits.append(request.extensions["timeout"]["read"])
        return httpx.Response(202, json={})

    bot = _bot(_Api())
    bot._http = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    await bot._handle_update(_message("/new"))
    assert limits == [10]


async def test_new_never_calls_the_route_for_others() -> None:
    api = _Api(OK_ANSWERS)
    # a group chat the owner id belongs to is not private: chat id differs from user id
    group = _bot(api)
    group.owner_chat_id = -100
    group.allowed_users = {42}
    msg = _message("/new")
    msg["message"]["chat"]["id"] = -100
    await group._handle_update(msg)
    # another user in the owner's chat
    other = _bot(api)
    other.allowed_users = None
    msg = _message("/new")
    msg["message"]["from"]["id"] = 7
    await other._handle_update(msg)
    # no secret
    await _bot(api, secret=None)._handle_update(_message("/new"))
    assert all(p != "/conversation/new" for _m, p, _h in api.requests)
    assert _sent(group) == ["🔄 New session started."] and _sent(other) == ["🔄 New session started."]


class _BrokenStream(httpx.AsyncByteStream):
    """A body that gives ``first`` and then fails as a server that went away would."""

    def __init__(self, first: bytes, error: Exception) -> None:
        self.first, self.error = first, error

    async def __aiter__(self):
        if self.first:
            yield self.first
        raise self.error


def _failing_bot(error: Exception, first: bytes = b"") -> NousTelegramBot:
    def handler(request: httpx.Request) -> httpx.Response:
        if first or request.url.path == "/chat/stream" and isinstance(error, httpx.RemoteProtocolError):
            return httpx.Response(200, stream=_BrokenStream(first, error))
        raise error

    bot = _bot(_Api())
    bot._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return bot


CUT = httpx.RemoteProtocolError("peer closed connection without sending complete message body")
SOME_TEXT = b'data: {"type": "text_delta", "text": "partial answer"}\n\n'


async def test_stream_cut_after_text_keeps_the_text_and_says_so() -> None:
    bot = _failing_bot(CUT, SOME_TEXT)
    await bot._chat_streaming(42, "hello")
    sent = _sent(bot)
    assert "partial answer" in sent[0] and CHAT_INTERRUPTED in sent
    assert not any("peer closed" in t or "Error" in t for t in sent)


async def test_stream_cut_before_text_says_no_answer() -> None:
    bot = _failing_bot(CUT)
    await bot._chat_streaming(42, "hello")
    assert _sent(bot) == [CHAT_NO_ANSWER]


@pytest.mark.parametrize("error", [httpx.ConnectError("All connection attempts failed"), httpx.ConnectTimeout("slow")])
@pytest.mark.parametrize("streaming", [True, False])
async def test_server_down_says_the_message_did_not_arrive(error: Exception, streaming: bool) -> None:
    bot = _failing_bot(error)
    await (bot._chat_streaming(42, "hello") if streaming else bot._chat(42, "hello"))
    assert _sent(bot) == [CHAT_NOT_REACHED]


@pytest.mark.parametrize("streaming", [True, False])
async def test_read_timeout_says_it_timed_out_in_fixed_words(streaming: bool) -> None:
    bot = _failing_bot(httpx.ReadTimeout("secret detail"))
    await (bot._chat_streaming(42, "hello") if streaming else bot._chat(42, "hello"))
    assert _sent(bot) == [CHAT_TIMED_OUT]


async def test_chat_cut_without_a_body_says_no_answer() -> None:
    bot = _failing_bot(CUT)
    await bot._chat(42, "hello")
    assert _sent(bot) == [CHAT_NO_ANSWER]


@pytest.mark.parametrize("streaming", [True, False])
async def test_other_errors_never_show_their_text(streaming: bool, caplog: pytest.LogCaptureFixture) -> None:
    bot = _failing_bot(KeyError("hunter2"))
    with caplog.at_level(logging.ERROR):
        await (bot._chat_streaming(42, "hello") if streaming else bot._chat(42, "hello"))
    assert _sent(bot) == [CHAT_NOT_ANSWERED] and "KeyError" in caplog.text and "hunter2" not in caplog.text


@pytest.mark.parametrize("streaming", [True, False])
async def test_a_server_error_status_is_answered_in_fixed_words(streaming: bool) -> None:
    api = _Api({("POST", "/chat"): (500, {"error": "hunter2"}), ("POST", "/chat/stream"): (500, "hunter2")})
    bot = _bot(api)
    await (bot._chat_streaming(42, "hello") if streaming else bot._chat(42, "hello"))
    assert _sent(bot) == [CHAT_NOT_ANSWERED]


@pytest.mark.parametrize("streaming", [True, False])
@pytest.mark.parametrize("status", [400, 404, 413, 429])
async def test_a_message_that_was_not_accepted_is_said_to_be_not_accepted(streaming: bool, status: int) -> None:
    bot = _bot(_Api({("POST", "/chat"): (status, "hunter2"), ("POST", "/chat/stream"): (status, "hunter2")}))
    await (bot._chat_streaming(42, "hello") if streaming else bot._chat(42, "hello"))
    assert _sent(bot) == [CHAT_NOT_ACCEPTED]


@pytest.mark.parametrize(
    ("nous_url", "asked", "ours"),
    [
        ("http://nous:80", "http://nous/chat", True),
        ("http://NOUS:8000", "http://nous:8000/chat", True),
        ("http://nous:8000", "http://nous:8001/chat", False),
        ("https://api.telegram", "https://api.telegram.org/botX/sendMessage", False),
    ],
)
def test_a_failed_request_is_told_apart_by_its_host(nous_url: str, asked: str, ours: bool) -> None:
    bot = _bot(_Api())
    bot.nous_url = nous_url
    assert bot._asked_nous(httpx.ConnectError("down", request=httpx.Request("POST", asked))) is ours


async def test_a_stream_error_event_is_answered_in_fixed_words() -> None:
    body = 'data: {"type": "error", "text": "hunter2"}\n\n'
    bot = _bot(_Api({("POST", "/chat/stream"): (200, body)}))
    await bot._chat_streaming(42, "hello")
    assert _sent(bot) == [CHAT_NOT_ANSWERED]


@pytest.mark.parametrize("streaming", [True, False])
@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError])
async def test_a_failed_call_to_telegram_never_says_that_the_message_did_not_arrive(streaming: bool, error) -> None:
    """The answer is shown with the same HTTP client, so its failure must not read as Nous's."""
    bot = _bot(_Api(OK_ANSWERS))
    told, failed = [], []

    async def tg(method, params=None, **_kw):
        if method in ("sendMessage", "editMessageText") and not failed:
            failed.append(method)
            raise error("telegram is away", request=httpx.Request("POST", "https://api.telegram.org/botX/sendMessage"))
        told.append((params or {}).get("text"))
        return {"message_id": 1}

    bot._tg = tg
    await (bot._chat_streaming(42, "hello") if streaming else bot._chat(42, "hello"))
    said = [text for text in told if text]
    assert not failed or CHAT_NOT_SHOWN in said
    assert not {CHAT_NOT_REACHED, CHAT_NO_ANSWER, CHAT_TIMED_OUT} & set(said)
