"""A chat tool can propose a draft. Only an authenticated card or bot callback can accept it."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta
from typing import Literal
from uuid import uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError
from sqlalchemy import func, select

from nous.a2ui.builders.approval import approval_gate
from nous.cognitive.ledger_store import secret_matches
from nous.goals import commands, server_work, team
from nous.goals.assistance import Target
from nous.goals.store import JOURNAL_MAX_CHARS, GoalRefused, GoalStore, format_short_id
from nous.storage.models import ChatMessage, Goal

PREFIX = "goal-draft:"
BUTTONS = {"start": "Start", "change": "Change", "later": "Not now"}
STALE = "This card is no longer current. Check the draft on the Goals page."


class Draft(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=100)
    objective: str = Field(min_length=1, max_length=750)
    done_when: str = Field(min_length=1, max_length=400)
    preset: Literal["small", "medium", "large"] = "small"
    team: StrictBool = False
    sandbox: StrictBool = False
    internet: Literal["off", "open"] = "off"
    server: server_work.Request | None = None
    targets: list[Target] = Field(default_factory=list, max_length=6)


SCHEMA = {
    "name": "prepare_goal",
    "description": (
        "Prepare a goal for the owner's Start button. Use their words for the objective. "
        "Suggest at most once for work needing multiple sittings. Never after a refusal. "
        "After Change use the owner's next message to revise the draft. Request only necessary permissions. "
        "Use key names only. cents is the outside spending limit for the whole goal."
    ),
    "input_schema": Draft.model_json_schema(),
}


async def current_owner(s, agent_id, offer):
    session = offer["session"]
    reply = await s.scalar(
        select(ChatMessage).where(
            ChatMessage.agent_id == agent_id,
            ChatMessage.id == offer["turn"],
            ChatMessage.session_id == session,
            ChatMessage.origin == offer["origin"],
            ChatMessage.role == "assistant",
            ChatMessage.status == "running",
        ).with_for_update()
    )
    owner = await s.get(ChatMessage, reply.reply_to) if reply and reply.reply_to else None
    if (
        not owner
        or owner.role != "user"
        or owner.session_id != session
        or owner.agent_id != agent_id
        or owner.origin != offer["origin"]
    ):
        raise GoalRefused("Use this only during the owner's own chat.")
    return owner


NOTE_SCHEMA = {
    "name": "pass_goal_note",
    "description": (
        "When the owner gives instructions or information for one numbered goal in this message, pass their "
        "exact message to that goal and confirm where it went. Never for a status question or an approval. "
        "If unclear, ask the owner to restate the note with its goal number."
    ),
    "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
}
_GOAL = re.compile(r"\b(?:g-?|goal\s+#?)([0-9]{1,12})\b", re.I)


def note_tool(db, settings, turn):
    async def pass_goal_note(**kwargs):
        if kwargs or turn.origin not in ("companion", "phone", "telegram", "web"):
            return "Only the owner's current chat message can be sent.", True
        try:
            store = GoalStore(db, settings.agent_id, settings)
            async with db.session() as s:
                owner = await current_owner(s, settings.agent_id, {
                    "session": turn.session_id, "turn": turn.id, "origin": turn.origin,
                })
                words = [p["text"] for p in owner.parts if p.get("type") == "text"]
                if len(words) != 1 or owner.status != "done":
                    raise GoalRefused("Send a single text message with the note and goal number.")
                text = words[0]
                ids = {int(n) for n in _GOAL.findall(text)}
                if len(ids) != 1 or 0 in ids:
                    raise GoalRefused("Please repeat the note with one goal number, for example G-0007.")
                if len(text) > JOURNAL_MAX_CHARS or secret_matches(text):
                    raise GoalRefused("Send a shorter note without credentials.")
                goal = await store._find(s, ids.pop(), lock=True)
                if not goal:
                    raise GoalRefused("Check the goal number and repeat the note.")
                if turn.stopped or turn.finished or turn.cut or turn.suggested:
                    raise GoalRefused("Send a fresh owner message.")
                now = await s.scalar(select(func.clock_timestamp()))
                saved = await store._write_owner_note(s, goal, now, text, actor="owner", source=f"chat:{owner.id}")
                confirmation = f"Added your words to {format_short_id(saved.short_id)} as an owner note."
                if saved.state == "paused":
                    confirmation += " The goal is still paused."
                return confirmation + " No permissions changed.", False
        except GoalRefused as exc:
            return str(exc), True

    return NOTE_SCHEMA, pass_goal_note


async def previous(s, agent_id, offer):
    """Serialize competing suggestions. A later turn may revise a draft only after Change."""
    session = offer["session"]
    lock = func.hashtextextended(f"goal-chat:{agent_id}:{session}", 0)
    await s.execute(select(func.pg_advisory_xact_lock(lock)))
    await current_owner(s, agent_id, offer)
    old = await s.scalar(
        select(Goal)
        .where(
            Goal.agent_id == agent_id,
            Goal.chat_offer["session"].astext == session,
        )
        .with_for_update()
    )
    if old and (
        old.state != "draft"
        or old.chat_offer["state"] != "change"
        or old.chat_offer["turn"] >= offer["turn"]
        or old.updated_at != datetime.fromisoformat(old.chat_offer["revision"])
    ):
        raise GoalRefused("A goal was already offered in this conversation. Do not ask again.")
    return old


def validate(goal, nonce, now):
    offer = goal.chat_offer or {}
    if (
        goal.state != "draft"
        or offer.get("state") != "open"
        or offer.get("nonce") != nonce
        or goal.updated_at != datetime.fromisoformat(offer["revision"])
        or now >= goal.updated_at + timedelta(hours=24)
    ):
        raise GoalRefused(STALE)
    return offer


def summary(goal):
    offer = goal.chat_offer
    lines = [
        goal.objective,
        f"Done when {goal.done_when}",
        f"{goal.deadline_days} days, {goal.total_budget:,} tokens total, {goal.day_budget:,} per day.",
        "Results come back to this chat.",
        "This goal may do without asking",
        "Work with a team." if offer["team"] else "Work alone.",
        f"Use the sandbox with internet {offer['internet']}." if offer["sandbox"] else "No sandbox.",
    ]
    if access := offer["server"]:
        lines += [
            "Run programs on the server until the deadline.",
            server_work.RULES,
            server_work.STOP,
            "Keys given to programs: " + (", ".join(access["keys"]) or "none") + ".",
            "Keys still needed: " + (", ".join(access["needed"]) or "none") + ".",
            server_work.KEYS,
            f"Outside spending limit for the goal is ${access['cents'] / 100:.2f}.",
            server_work.MONEY,
        ]
        if access["memories"]:
            lines += [server_work.MEMORY, "Model companies: " + ", ".join(access["companies"]), server_work.PROVIDERS]
        else:
            lines.append("No memory login for programs.")
    else:
        lines.append("No server programs.")
    if offer.get("targets"):
        lines.append("Start leaves these off. Start and allow also approves the following for the whole goal.")
        lines.extend(Target(**t).line() for t in offer["targets"])
        lines.append("Purchases and trades need separate approval. Browsers, programs and tools with hidden "
                     "destinations follow these limits by instruction.")
    return "\n".join(lines)


def buttons(goal):
    if goal.chat_offer.get("targets"):
        return {"start": "Start", "allow": "Start and allow", "change": "Change", "later": "Not now"}
    return BUTTONS


def card(goal):
    return approval_gate(
        {
            "title": f"Start goal {format_short_id(goal.short_id)}. {goal.title}",
            "summary": summary(goal),
            "options": [{"id": k, "label": v} for k, v in buttons(goal).items()],
            "recommend_first": False,
            "owner_draft": True,
        }
    )


async def _telegram(settings, goal):
    nonce = goal.chat_offer["nonce"]
    choices = [{"text": v, "callback_data": f"f099:g:{nonce}:{k}"} for k, v in buttons(goal).items()]
    async with httpx.AsyncClient(timeout=10) as client:
        result = await client.post(
            f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage",
            json={
                "chat_id": settings.telegram_chat_id,
                "text": f"{goal.title}\n{summary(goal)}",
                "reply_markup": {"inline_keyboard": [choices]},
            },
        )
    if not result.json().get("ok"):
        raise GoalRefused("The draft is saved. Open Goals to review it.")


def tool(db, settings, surfaces, turn):
    telegram = turn.origin == "telegram"

    async def prepare_goal(**values):
        try:
            draft = Draft.model_validate(values)
            if turn.stopped or turn.finished or turn.suggested or turn.card_shown:
                raise GoalRefused("Prepare a goal in a fresh owner message.")
            for text in (draft.title, draft.objective, draft.done_when):
                if not text.isprintable() or secret_matches(text):
                    raise GoalRefused("Use plain text without credentials.")
            if draft.team and (why := team.off(settings)):
                raise GoalRefused(why)
            if draft.sandbox and not draft.team:
                raise GoalRefused("Choose a team for sandbox work.")
            if draft.server:
                if not commands.enabled(settings):
                    raise GoalRefused(commands.NOT_ALLOWED)
                if draft.server.memories and "companies" not in draft.server.model_fields_set:
                    draft.server.companies = server_work.required(settings, draft.team)
                await asyncio.to_thread(server_work.approved, draft.server, settings, team=draft.team)
            args = draft.model_dump()
            offer = {k: args.pop(k) for k in ("team", "sandbox", "internet", "server", "targets")}
            offer.update(
                session=turn.session_id,
                turn=turn.id,
                origin=turn.origin,
                nonce=uuid4().hex,
                state="open",
                proof="telegram" if telegram else "companion",
            )
            store = GoalStore(db, settings.agent_id, settings)
            goal = await store.create(**args, proposed_by="agent", team=False, chat_offer=offer)
            if telegram:
                await _telegram(settings, goal)
            else:
                await surfaces.push_built(
                    card(goal),
                    session_id=turn.session_id,
                    dedup_key=PREFIX + offer["nonce"],
                    reserved_key_ok=True,
                    telegram_ping=False,
                    notify=False,
                )
            turn.card_shown = True
            return "Draft shown. Only the owner's Start button starts it.", False
        except ValidationError:
            return "Check the goal fields. Never include secret values.", True
        except (GoalRefused, ValueError) as exc:
            return str(exc), True
        except Exception:
            return "Could not confirm the card. Check Goals before trying again.", True

    return SCHEMA, prepare_goal


async def choose(db, settings, nonce, option, *, proof, session=None):
    if (
        not settings.goals_enabled
        or not settings.companion_chat_enabled
        or option not in (*BUTTONS, "allow")
        or not re.fullmatch("[a-f0-9]{32}", nonce)
    ):
        raise GoalRefused(STALE)
    store = GoalStore(db, settings.agent_id, settings)
    async with db.session() as s:
        goal = await s.scalar(
            select(Goal)
            .where(
                Goal.agent_id == settings.agent_id,
                Goal.chat_offer["nonce"].astext == nonce,
            )
            .with_for_update()
        )
        if not goal:
            raise GoalRefused(STALE)
        now = await s.scalar(select(func.clock_timestamp()))
        offer = validate(goal, nonce, now)
        if (
            offer["proof"] != proof
            or (proof == "companion" and offer["session"] != session)
            or (proof == "telegram" and goal.origin_channel != f"telegram:{settings.telegram_chat_id}")
        ):
            raise GoalRefused(STALE)
        if option not in buttons(goal):
            raise GoalRefused(STALE)
        if option not in ("start", "allow"):
            goal.chat_offer = {**offer, "state": option, "revision": now.isoformat()}
            goal.updated_at = now
            await s.commit()
            return (
                "Send the changes in your next message."
                if option == "change"
                else "No goal started. The draft is on the Goals page."
            )
        goal_id, revision = goal.id, goal.updated_at
    started = await store.approve(
        goal_id,
        actor="owner",
        proof=proof,
        chat_nonce=nonce,
        revision=revision,
        targets=offer["targets"] if option == "allow" else None,
    )
    return f"Goal {format_short_id(started.short_id)} started. Results will come back to this chat."
