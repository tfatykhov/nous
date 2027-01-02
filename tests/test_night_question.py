"""Exercise private overnight questions with a scripted provider and real companion actions."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import delete, text
from test_a2ui_actions import JSON, _audits, _body, _surface_row
from test_dreaming import events, service, sql  # noqa: F401
from test_later_news import seed, setting
from test_more_facts import PERSON, add, engine  # noqa: F401

from nous.a2ui.actions import ActionRouter
from nous.a2ui.service import SurfaceService
from nous.autonomy.store import AutonomyStore
from nous.heart import night_question as nq
from nous.heart.later_news import find_during_sleep
from nous.storage.models import A2uiAction, A2uiSurface, Fact

pytestmark = pytest.mark.postgres_only
QUESTION = "Does Elise still keep her climbing gear at the gym?"
CORRECTION = "Elise now stores her climbing equipment at home."
ANSWER = "At home now."


def enable(d, value):
    AutonomyStore(None, d.settings)._set("night_question_mode", value)


@pytest.fixture
async def night(service, engine):  # noqa: F811
    d = service
    assert d.settings.night_question_mode == "off"
    d.settings.goals_timezone = "America/New_York"
    d.morning = datetime.now(ZoneInfo(d.settings.goals_timezone)).replace(hour=8, minute=0, second=0, microsecond=0)
    setting(d, "shadow")
    enable(d, "on")
    d.surfaces = SurfaceService(d.db, d.settings)
    d.router = ActionRouter(d.db, d.settings, d.surfaces, heart=engine._heart)
    yield d
    await d.surfaces.drain()
    await sql(d, "DELETE FROM heart.night_questions WHERE agent_id=:agent")
    await sql(d, "DELETE FROM heart.later_news_attempts WHERE agent_id=:agent")
    async with d.db.session() as session:
        for table in (A2uiAction, A2uiSurface):
            await session.execute(delete(table).where(table.agent_id == d.agent))
        await session.commit()


async def prepare(d, engine, known=True):  # noqa: F811
    d.dep, d.earlier, d.news = await seed(d, engine, known=known)
    assert (await find_during_sleep(d))["outcome"] == "ok"
    # Some cases simulate a reservation just before local midnight. The link must predate it.
    await sql(d, "UPDATE heart.later_news SET created_at=now()-interval '1 day' WHERE agent_id=:agent")
    d.client.calls.clear()
    d.client.result = {"n": 1, "question": QUESTION}


async def latest(d):
    return (await sql(d, "SELECT * FROM heart.night_questions WHERE agent_id=:agent ORDER BY local_day DESC")).first()


async def show(d, engine):  # noqa: F811
    await prepare(d, engine)
    assert await nq.ask_during_sleep(d, now=d.morning) == "asked"
    await nq.sweep(d.surfaces, now=d.morning)
    q = await latest(d)
    return await _surface_row(d.db, q.surface_id)


async def tap(d, card, *, skip=False, owner=True, key=None):
    context = {"questionId": key or card.data_model["question_id"]}
    if not skip:
        context["text"] = ANSWER
    body = _body("memory.skip" if skip else "memory.answer", card.surface_id, nonce=card.nonce, context=context)
    return await d.router.handle(body, content_type=JSON, owner_verified=owner)


@pytest.mark.parametrize("state", ["same", "changed", "unclear", "skipped"])
async def test_answer(night, engine, state):  # noqa: F811
    d = night
    card = await show(d, engine)
    assert card.title == "Nous has a question" and QUESTION in str(card.components)
    d.client.result = {"state": state}
    if state == "changed":
        d.client.result["note"] = CORRECTION
    assert (await tap(d, card, owner=False))[0] == 403
    assert await nq.answer(engine._heart, UUID(card.data_model["question_id"]), "unrelated", ANSWER) == ("closed", None)
    assert (await latest(d)).state == "open"
    assert (await tap(d, card, key=str(uuid4())))[0] == 422
    results = await asyncio.gather(tap(d, card, skip=state == "skipped"), tap(d, card, skip=state == "skipped"))
    assert [r[0] for r in results].count(200) == 1
    q = await latest(d)
    row = await _surface_row(d.db, card.surface_id)
    if state == "skipped":
        assert row.status != "live" and q.state == "skipped" and len(d.client.calls) == 1
    else:
        assert q.state == "answered" and q.result == state
        assert len(d.client.calls) == 2 and d.client.calls[1][0] == nq.PICKER
        assert row.status == "live" and "Button" not in str(row.components)
        expected = {"same": "Kept as it was.", "changed": "Noted: " + CORRECTION, "unclear": "nothing was changed."}
        assert expected[state] in str(row.components)
    async with d.db.session() as session:
        old = await session.get(Fact, UUID(d.dep))
        if state == "changed":
            assert not old.active and old.superseded_by == q.replacement_id
            new = await session.get(Fact, q.replacement_id)
            assert new.content == CORRECTION and new.source == "user_direct"
        else:
            assert old.active and old.superseded_by is None
            assert (old.confirmation_count or 0) == int(state == "same")
    assert await nq.ask_during_sleep(d, now=d.morning + timedelta(days=1)) == "idle"
    for audit in await _audits(d.db, d.agent):
        assert not audit.context and not audit.data_model
    assert all(set(e) == {"question_id", "outcome"} for e in await events(d, "night_question"))


async def test_gates(night, engine, monkeypatch):  # noqa: F811
    d = night
    assert await nq.ask_during_sleep(d) == "idle"
    await prepare(d, engine)
    with monkeypatch.context() as m:
        m.setattr(d.db, "session", lambda: pytest.fail("unexpected read"))
        for parent, child in [("off", "on"), ("on", "off")]:
            setting(d, parent)
            enable(d, child)
            await nq.sweep(d.surfaces)
            assert await nq.ask_during_sleep(d) == "off"
        enable(d, "on")
        d.settings.goals_timezone = "Missing/Zone"
        assert await nq.ask_during_sleep(d) == "unavailable"
    assert not d.client.calls and not await latest(d)


async def test_watch_then_on(night, engine):  # noqa: F811
    d = night
    await prepare(d, engine, known=False)
    enable(d, "shadow")
    assert await nq.ask_during_sleep(d, now=d.morning) == "asked"
    model, prompt = d.client.calls[0]
    assert model == nq.SONNET and "Earlier note (" in prompt and prompt.count(PERSON) == 1
    await nq.sweep(d.surfaces, now=d.morning)
    q = await latest(d)
    assert q.state == "closed" and q.closed_at and not q.surface_id
    assert await nq.history(d.db, d.agent) == [
        dict(day=str(d.morning.date()), question=QUESTION, state="closed", mode="shadow", note=PERSON)
    ]
    assert not await nq.history(d.db, "another")
    tomorrow = d.morning + timedelta(days=1)
    assert await nq.ask_during_sleep(d, now=tomorrow) == "idle"
    enable(d, "on")
    await nq.sweep(d.surfaces, now=tomorrow)
    assert not (await latest(d)).surface_id
    assert await nq.ask_during_sleep(d, now=tomorrow) == "asked"
    assert await nq.ask_during_sleep(d, now=tomorrow + timedelta(days=1)) == "idle"
    assert len(d.client.calls) == 2


async def test_calendar_day_and_three_failures(night, engine):  # noqa: F811
    d = night
    await prepare(d, engine)
    d.client.result = {"n": 9}
    midnight = d.morning.replace(hour=0).astimezone(UTC)
    assert await nq.ask_during_sleep(d, now=midnight - timedelta(seconds=1)) == "failed"
    assert sorted(await asyncio.gather(*(nq.ask_during_sleep(d, now=midnight) for _ in range(2)))) == ["failed", "idle"]
    assert await nq.ask_during_sleep(d, now=midnight + timedelta(days=1)) == "failed"
    assert await nq.ask_during_sleep(d, now=midnight + timedelta(days=2)) == "idle"
    assert len(d.client.calls) == 3 and d.dep in (await latest(d)).candidates


@pytest.mark.parametrize("first", ["none", "shadow", "on", "failed"])
async def test_new_link_renews_eligibility_except_after_live_question(night, engine, first):  # noqa: F811
    d = night
    await prepare(d, engine, known=False)
    if first == "shadow":
        enable(d, "shadow")
    if first == "none":
        d.client.result = {"n": 0}
    if first == "failed":
        d.client.result = {"n": 9}
    for i in range(3 if first == "failed" else 1):
        expected = first if first in ("none", "failed") else "asked"
        assert await nq.ask_during_sleep(d, now=d.morning + timedelta(days=i)) == expected
    if first == "on":
        await nq.sweep(d.surfaces, now=d.morning)
        card = await _surface_row(d.db, (await latest(d)).surface_id)
        assert (await tap(d, card, skip=True))[0] == 200
    next_day = d.morning + timedelta(days=3)
    assert await nq.ask_during_sleep(d, now=next_day) == "idle"
    fresh = await add(engine, "The rent now includes utilities.")
    async with d.db.session() as session:
        row = await session.get(Fact, UUID(fresh))
        row.mentioned_at = next_day - timedelta(hours=1)
        await session.flush()
        await session.execute(
            text("""
            INSERT INTO heart.later_news (agent_id,news_id,news_hash,changed_id,changed_hash,
                                          dependent_id,dependent_hash,created_at)
            SELECT l.agent_id,n.id,sha256(convert_to(n.content,'UTF8')),l.changed_id,l.changed_hash,
                   l.dependent_id,l.dependent_hash,n.mentioned_at
            FROM heart.later_news l JOIN heart.facts n ON n.agent_id=l.agent_id AND n.id=:fresh
            WHERE l.agent_id=:agent AND l.dependent_id IS NOT NULL
        """),
            dict(agent=d.agent, fresh=row.id),
        )
        await session.commit()
    d.client.result = {"n": 1, "question": QUESTION}
    assert await nq.ask_during_sleep(d, now=next_day) == ("idle" if first == "on" else "asked")
    if first != "on":
        assert (await latest(d)).news_id == UUID(fresh)


async def test_unselected_candidates_rest_and_overflow_waits(night, engine):  # noqa: F811
    from test_dreaming import populate

    d = night
    await prepare(d, engine)
    others = await populate(d, 32)
    await sql(
        d,
        """
        INSERT INTO heart.later_news (agent_id,news_id,news_hash,changed_id,changed_hash,
                                      dependent_id,dependent_hash,created_at)
        SELECT l.agent_id,l.news_id,l.news_hash,l.changed_id,l.changed_hash,
               f.id,sha256(convert_to(f.content,'UTF8')),l.created_at
        FROM heart.later_news l JOIN heart.facts f ON f.agent_id=l.agent_id
        WHERE l.agent_id=:agent AND f.content LIKE 'Note %' AND l.dependent_id IS NOT NULL
    """,
    )
    enable(d, "shadow")
    assert await nq.ask_during_sleep(d, now=d.morning) == "asked"
    first = await latest(d)
    assert len(first.candidates) == 30
    d.client.result = {"n": 0}
    assert await nq.ask_during_sleep(d, now=d.morning + timedelta(days=1)) == "none"
    rest = await latest(d)
    assert len(rest.candidates) == 3
    assert set(first.candidates) | set(rest.candidates) == {d.dep, *map(str, others)}
    assert await nq.ask_during_sleep(d, now=d.morning + timedelta(days=2)) == "idle"
    enable(d, "on")
    assert await nq.ask_during_sleep(d, now=d.morning + timedelta(days=2)) == "none"
    assert set((await latest(d)).candidates) == {str(first.dependent_id)}
    assert await nq.ask_during_sleep(d, now=d.morning + timedelta(days=3)) == "idle"


async def test_daytime_window_expiry_and_notice(night, engine):  # noqa: F811

    d = night
    await prepare(d, engine)
    push = Mock(configured=True, notify_surface=AsyncMock(return_value=1), notify_dismiss=AsyncMock())
    d.surfaces._push = push
    start = d.morning.astimezone(UTC) - timedelta(hours=12)
    assert await nq.ask_during_sleep(d, now=start) == "asked"
    for t in [start, start + timedelta(hours=11, minutes=59)]:
        await nq.sweep(d.surfaces, now=t)
        assert not (await latest(d)).surface_id
    await nq.sweep(d.surfaces, now=d.morning.astimezone(UTC))
    await nq.sweep(d.surfaces, now=d.morning)
    await d.surfaces.drain()
    push.notify_surface.assert_awaited_once()
    notice = push.notify_surface.await_args.kwargs
    assert notice["title"] == "Nous has a question" and notice["body"] == ""
    sid = (await latest(d)).surface_id
    await nq.sweep(d.surfaces, now=start + timedelta(days=3))
    assert (await latest(d)).state == "closed"
    assert (await _surface_row(d.db, sid)).status != "live"


@pytest.mark.parametrize(
    "result",
    [{"n": True, "question": QUESTION}, {"n": 2, "question": QUESTION}, {"n": 1, "question": "a" * 301}, [], {"n": 1}],
)
async def test_bad_choice_consumes_day(night, engine, result):  # noqa: F811
    d = night
    await prepare(d, engine)
    d.client.result = result
    assert await nq.ask_during_sleep(d) == "failed"
    assert await nq.ask_during_sleep(d) == "idle"
    assert len(d.client.calls) == 1 and not (await latest(d)).question


@pytest.mark.parametrize("target", ["dep", "earlier", "news", "delete", "replace", "agent"])
async def test_invalidation(night, engine, target):  # noqa: F811
    d = night
    card = await show(d, engine)
    async with d.db.session() as session:
        row = await session.get(Fact, UUID(d.earlier if target == "earlier" else d.news if target == "news" else d.dep))
        if target == "delete":
            await session.delete(row)
        elif target == "replace":
            row.active = False
            row.superseded_by = UUID(d.news)
        elif target == "agent":
            await session.execute(
                text("UPDATE heart.later_news SET agent_id='other' WHERE agent_id=:agent"), dict(agent=d.agent)
            )
        else:
            row.content += " updated"
        await session.commit()
    assert (await tap(d, card))[0] == 422 and len(d.client.calls) == 1
    assert (await latest(d)).state != "open"
    await nq.sweep(d.surfaces, now=d.morning)
    q = await latest(d)
    assert q.state != "open" and (await _surface_row(d.db, card.surface_id)).status != "live"
    if target == "delete":
        assert not q.question and not q.link_id and q.outcome == "asked" and d.dep in q.candidates
        assert not await nq.history(d.db, d.agent)


@pytest.mark.parametrize("cause", ["reject", "malformed", "edited", "disabled"])
async def test_refusal_or_change_during_interpretation(night, engine, monkeypatch, cause):  # noqa: F811

    d = night
    card = await show(d, engine)
    d.client.result = {"state": "changed", "note": CORRECTION}
    if cause == "reject":
        monkeypatch.setattr(engine._heart, "_bus", AsyncMock())
        monkeypatch.setattr(engine._heart.facts, "apply_supersession", AsyncMock(return_value=False))
    elif cause == "malformed":
        d.client.result = {"state": "changed", "note": 42}
    else:

        async def change():
            if cause == "edited":
                await sql(d, "UPDATE heart.facts SET content=content||' updated' WHERE agent_id=:agent")
            else:
                enable(d, "shadow")

        d.client.wait = change
    status, _ = await tap(d, card)
    if cause in ("reject", "malformed"):
        assert status == 200 and (await latest(d)).result == "unclear"
    else:
        assert status == 422
        await nq.sweep(d.surfaces, now=d.morning)
        assert (await latest(d)).state == "closed"
    assert (await sql(d, "SELECT count(*) FROM heart.facts WHERE agent_id=:agent")).scalar() == 3
    if cause == "reject":
        await asyncio.sleep(0)
        engine._heart._bus.emit.assert_not_awaited()


@pytest.mark.parametrize("result", [{"n": 0}, {"n": 1, "question": QUESTION}])
async def test_interruption(night, engine, result):  # noqa: F811
    d = night
    await prepare(d, engine)
    assert await nq.ask_during_sleep(d, lambda: True) == "off"
    assert not d.client.calls

    async def interrupt():
        d.chat_count += 1

    d.client.result = result
    d.client.wait = interrupt
    assert await nq.ask_during_sleep(d) == "interrupted"
    reservation = await latest(d)
    assert reservation.outcome == "failed" and not reservation.question
    d.client.wait = None
    d.client.result = {"n": 0}
    assert await nq.ask_during_sleep(d, now=datetime.now(UTC) + timedelta(days=1)) == "none"


@pytest.mark.parametrize("interrupted", [False, True])
async def test_phase_follows_later_news(night, engine, monkeypatch, interrupted):  # noqa: F811
    from test_sleep_handler import _make_event, _make_sleep_handler, _mock_settings

    d = night
    await prepare(d, engine)
    settings = _mock_settings(later_news_mode="shadow", night_question_mode="on")
    handler, _, heart, bus, _ = _make_sleep_handler(settings=settings)
    heart.dreaming = d

    async def run_phase(name, work):
        return await work() if name in ("later_news", "night_question") else False

    monkeypatch.setattr(handler, "_run_phase", run_phase)
    if interrupted:
        monkeypatch.setattr(
            "nous.heart.later_news.find_during_sleep", AsyncMock(return_value={"outcome": "interrupted"})
        )
    await handler._run_sleep(_make_event("sleep_started"))
    stats = bus.emit.call_args[0][0].data
    if interrupted:
        assert "night_question" not in stats and not d.client.calls
    else:
        assert stats["phases_completed"][-2:] == ["later_news", "night_question"]
        assert stats["night_question"] == "asked"


async def test_owner_history(night, engine):  # noqa: F811
    from test_work_view_dashboard import _client, _settings, make_app

    d = night
    await prepare(d, engine)
    enable(d, "shadow")
    assert await nq.ask_during_sleep(d) == "asked"
    config = _settings(d.agent, later_news_mode="shadow", night_question_mode="shadow")
    async with _client(make_app(d.db, config)) as client:
        path = "/dashboard/night-questions"
        response = await client.get(path)
        assert response.headers["Cache-Control"] == "no-store"
        assert response.json()["questions"] == await nq.history(d.db, d.agent)
        config.night_question_mode = "off"
        assert (await client.get(path)).json()["questions"] == []
        client.headers.clear()
        assert (await client.get(path)).status_code in (401, 403, 404)


async def test_stale_or_foreign_links_are_not_candidates(night, engine):  # noqa: F811
    d = night
    await prepare(d, engine)
    async with d.db.session() as session:
        foreign = Fact(id=uuid4(), agent_id="other-" + d.agent, content="Foreign note")
        session.add(foreign)
        await session.flush()
        await session.execute(
            text("UPDATE heart.later_news SET changed_id=:fid WHERE agent_id=:agent"),
            dict(fid=foreign.id, agent=d.agent),
        )
        await session.commit()
        try:
            assert await nq.ask_during_sleep(d) == "idle"
            assert not d.client.calls
        finally:
            await session.delete(foreign)
            await session.commit()


async def test_latest_link_must_be_valid_and_recent(night, engine):  # noqa: F811
    d = night
    await prepare(d, engine, known=False)
    assert await nq.ask_during_sleep(d, now=d.morning + timedelta(days=8)) == "idle"
    await sql(
        d,
        """
        INSERT INTO heart.later_news (agent_id,news_id,news_hash,changed_id,changed_hash,
                                      dependent_id,dependent_hash,created_at)
        SELECT agent_id,news_id,'',changed_id,changed_hash,dependent_id,dependent_hash,now()+interval '1 minute'
        FROM heart.later_news WHERE agent_id=:agent AND dependent_id IS NOT NULL
    """,
    )
    assert await nq.ask_during_sleep(d) == "idle"
    assert not d.client.calls


async def test_context_and_purpose(night, engine):  # noqa: F811
    from test_dreaming import populate

    d = night
    await prepare(d, engine)
    await populate(d, 50)
    call = d.client.call
    purposes = []

    async def check(payload, call_context):
        purposes.append((call_context.purpose, payload["max_tokens"]))
        return await call(payload, call_context)

    d.client.call = check
    assert await nq.ask_during_sleep(d, now=d.morning) == "asked"
    prompt = d.client.calls[0][1]
    context = prompt.split("Other notes:\n")[1]
    assert "It replaced (" in prompt and PERSON not in context and len(context.splitlines()) == 40
    await nq.sweep(d.surfaces, now=d.morning)
    d.client.result = {"state": "unclear"}
    assert (await tap(d, await _surface_row(d.db, (await latest(d)).surface_id)))[0] == 200
    assert purposes == [("night_question", 4096)] * 2


async def test_only_server_can_publish_and_disable_retires_card(night, engine):  # noqa: F811
    from nous.a2ui.builders.night_question import receipt
    from nous.a2ui.service import ReservedDedupKeyError

    d = night
    card = await show(d, engine)
    with pytest.raises(ReservedDedupKeyError):
        await d.surfaces.push_built(receipt("same", None), dedup_key=card.dedup_key)
    setting(d, "off")
    assert (await tap(d, card))[0] == 422 and len(d.client.calls) == 1
    await nq.sweep(d.surfaces, disable=True)
    assert (await latest(d)).state == "closed"
    assert (await _surface_row(d.db, card.surface_id)).status != "live"


async def test_invalid_json_and_no_private_error_log(night, engine, caplog):  # noqa: F811
    from types import SimpleNamespace

    d = night
    await prepare(d, engine)
    d.client.call = AsyncMock(return_value=SimpleNamespace(content=[{"type": "text", "text": QUESTION}]))
    assert await nq.ask_during_sleep(d) == "failed"
    assert QUESTION not in caplog.text
    assert (await latest(d)).question is None
