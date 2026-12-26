"""The summarizer's verdict replaces the "success" that end_session() stores."""

import pytest

from nous.heart import EpisodeInput


async def _start(heart, session):
    return await heart.start_episode(
        EpisodeInput(title="Verdict", summary="Verdict test", trigger="unit_test"),
        session=session,
    )


@pytest.mark.parametrize(
    ("verdict", "stored"),
    [
        ("resolved", "success"),
        ("partial", "partial"),
        ("unresolved", "failure"),
        (" Unresolved ", "failure"),
        ("informational", "success"),
        ("something else", "success"),
        (None, "success"),
        (["unresolved"], "success"),
    ],
)
async def test_verdict_replaces_placeholder(heart, session, verdict, stored):
    episode = await _start(heart, session)
    await heart.end_episode(episode.id, outcome="success", session=session)
    await heart.update_episode_summary(episode.id, {"outcome": verdict}, session=session)
    updated = await heart.get_episode(episode.id, session=session)
    assert updated.outcome == stored


@pytest.mark.parametrize("outcome", ["partial", "failure", "abandoned"])
async def test_verdict_keeps_an_outcome_set_on_purpose(heart, session, outcome):
    episode = await _start(heart, session)
    await heart.end_episode(episode.id, outcome=outcome, session=session)
    await heart.update_episode_summary(episode.id, {"outcome": "resolved"}, session=session)
    updated = await heart.get_episode(episode.id, session=session)
    assert updated.outcome == outcome


async def test_verdict_does_not_close_an_open_episode(heart, session):
    episode = await _start(heart, session)
    await heart.update_episode_summary(episode.id, {"outcome": "unresolved"}, session=session)
    updated = await heart.get_episode(episode.id, session=session)
    assert updated.outcome is None
    assert updated.ended_at is None


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        ("unresolved", "resolved", "success"),
        ("partial", "unresolved", "failure"),
        ("resolved", "unresolved", "failure"),
        ("unresolved", "unresolved", "failure"),
        ("partial", "informational", "partial"),
    ],
)
async def test_revised_summary_revises_its_verdict(heart, session, first, second, expected):
    episode = await _start(heart, session)
    await heart.end_episode(episode.id, outcome="success", session=session)
    for verdict in (first, second):
        await heart.update_episode_summary(episode.id, {"outcome": verdict}, session=session)
    updated = await heart.get_episode(episode.id, session=session)
    assert updated.outcome == expected
    assert updated.structured_summary["outcome"] == second


@pytest.mark.parametrize(
    ("trigger", "explicit", "matching", "revised"),
    [
        ("user_message", "partial", "partial", "unresolved"),
        ("user_message", "failure", "unresolved", "resolved"),
        ("subtask_result", "success", "resolved", "unresolved"),
    ],
)
async def test_a_matching_summary_does_not_own_an_explicit_close(heart, session, trigger, explicit, matching, revised):
    episode = await heart.start_episode(EpisodeInput(summary="Test run", trigger=trigger), session=session)
    await heart.end_episode(episode.id, outcome=explicit, session=session)
    for verdict in (matching, revised):
        await heart.update_episode_summary(episode.id, {"outcome": verdict}, session=session)
    assert (await heart.get_episode(episode.id, session=session)).outcome == explicit
