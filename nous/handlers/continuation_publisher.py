"""F099 Phase 2c and 2d: the owner push (spec 4.5.8).

Owner-facing rows (a REPORT, a QUESTION, a PROPOSAL) are written to the inbox at once, so chat shows them at any
hour. Telegram is the push: each row carries ``push_after`` (now, or the end of the quiet hours unless the owner
is chatting on the row's channel, set by ``continuation.owner_push_after`` when the row was written; a goal
session's QUESTION or PROPOSAL is due at once, ``continuation.ask_push_after``), and this sweep sends the rows that
are due, once each.

2d: a PROPOSAL goes out with Approve and Reject buttons, a QUESTION with ``force_reply`` (a reply to the message
is the answer). Both are sent as HTML in which every model-authored string is escaped and inside ``<pre>``: a
proposal's arguments and rationale, and a question, are model output that an injected result may have shaped, and
Telegram turns ``/command`` text in a plain message into a tappable command and parses links and mentions, but
parses no entity inside ``pre``. Before the HTML escape, the characters ``continuation.render_arguments`` shows
as escapes (bidi, zero-width, control) are shown as escapes in the rationale, the note and the question too
(``continuation.render_text``). A REPORT is sent the same way (2d final review m4): the model learns its own
proposal's short id in the turn, so a report it shapes could otherwise carry a tappable ``/approve <id>``.

Phase 3a: with NOUS_INTENTION_CARDS_ENABLED on and the surface service bound, a due PROPOSAL or QUESTION also gets a
companion card (``a2ui/builders/intention_cards.py``), pushed BEFORE its Telegram send. The card leg alerts the phone
through FCM and sends no ``[companion]`` ping; the Telegram message stays and is the fallback. A failed card is a
WARNING and never blocks or delays the message.
"""

from __future__ import annotations

import asyncio
import html
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy import and_, or_, select, update

from nous.a2ui.builders.intention_cards import CardNotBuilt, intention_proposal, intention_question
from nous.a2ui.intention_keys import proposal_key, question_key
from nous.brain import continuation
from nous.config import auto_approval_on
from nous.heart.owner_updates import WRITE_TIMEOUT, mute_telegram
from nous.owner_actions import ACTION_APPROVE, ACTION_REJECT, callback_data
from nous.storage.models import (
    Goal,
    GoalSession,
    Intention,
    IntentionArrival,
    IntentionProposal,
    OwnerUpdate,
    ResultInbox,
)

logger = logging.getLogger(__name__)

PUSH_BATCH = 20
TELEGRAM_TEXT_MAX = continuation.RAW_PUSH_CHARS  # 3900: one constant for the raw pushes
PUSHED_KINDS = (continuation.MSG_REPORT, continuation.MSG_QUESTION, continuation.MSG_PROPOSAL)
# Telegram's force_reply: the owner's client opens a reply to this message, and the reply is the answer.
QUESTION_MARKUP: dict[str, Any] = {"force_reply": True, "input_field_placeholder": "Your answer", "selective": False}

# What one send came to. A refusal is final for its row (the bot is blocked, the chat is gone): the row is
# stamped unsent, so it cannot hold the rows behind it. Any other failure leaves every row due.
SENT, TRANSIENT, REFUSED = "sent", "transient", "refused"
REFUSED_STATUSES = frozenset({400, 403})  # 401 and 404 are a wrong token: a fault for every row, never refused


def _esc(value: str) -> str:
    return html.escape(value, quote=False)


def _pre(value: str) -> str:
    return f"<pre>{_esc(value)}</pre>"


def proposal_keyboard(proposal_id: UUID, tool: str = "", arguments=None) -> dict[str, Any]:
    """The inline keyboard of a PROPOSAL message: Approve and Reject (a request of ``tool`` with words of its own has
    its own, ``continuation.ask_words``), each carrying the proposal's id."""
    words = continuation.ask_words(tool, arguments)
    return {
        "inline_keyboard": [
            *([[{"text":"Allow for this goal","callback_data":f"f099:allow:{proposal_id.hex}"}]]
              if tool == continuation.TASK_START and continuation.standing_choice(arguments or {}) else []),
            [
                {
                    "text": words.yes if words else "Approve",
                    "callback_data": callback_data(proposal_id, ACTION_APPROVE),
                },
                {"text": words.no if words else "Reject", "callback_data": callback_data(proposal_id, ACTION_REJECT)},
            ]
        ]
    }


def render_proposal_html(proposal: Any, note: str | None, line: str | None = None) -> str:
    """The Telegram text of a PROPOSAL, in HTML. Outside ``<pre>``: fixed words, the proposal's 8-hex short id, the
    tool name (a registered name, escaped anyway) and the expiry time. Inside, escaped: the rationale
    (``render_text``), the call exactly as ``continuation.render_arguments`` renders it, and the arrival's note
    (``proposal_note``: one line, at most ``PROPOSAL_NOTE_MAX_CHARS`` UTF-16 units). ``line`` is the line code adds
    (``continuation.proposal_line``). Nothing else is cut: the
    stage-time caps, which count UTF-16 units of what is shown as Telegram does, make the longest message fit one
    Telegram message whole."""
    context = continuation.proposal_note(note)
    words = continuation.ask_words(proposal.tool, proposal.arguments)
    lines = [
        f"<b>{_esc(words.lead) if words else 'Approval needed'}</b> <code>{proposal.id.hex[:8]}</code>",
        *([] if words else [f"Tool: <code>{_esc(proposal.tool)}</code>"]),
        f"<b>{_esc(words.why) if words else 'Why'}</b>",
        _pre(continuation.render_text(proposal.rationale)),
        f"<b>{_esc(words.call) if words else 'Call, exactly as it will run'}</b>",
        _pre(continuation.shown_call(proposal.tool, proposal.arguments)),
    ]
    if line:
        lines.append(_esc(line))
    if context:
        lines += ["<b>Nous says</b>", _pre(context)]
    if proposal.deadline is not None:
        lines.append(
            f"Expires {proposal.deadline.astimezone(UTC):%Y-%m-%d %H:%M} UTC. If you do nothing, it is rejected."
        )
    return "\n".join(lines)


def render_question_html(title: str, body: str) -> str:
    """The Telegram text of a QUESTION, in HTML: the title and the question are model-authored, so both are
    shown with ``render_text``'s escapes and HTML-escaped inside ``<pre>``."""
    quoted = continuation.render_text(f"{title}\n\n{body}")
    return f"<b>Question</b>\n{_pre(quoted)}\nReply to this message to answer it."


def render_report_html(title: str, body: str) -> str:
    """The Telegram text of a REPORT, in HTML: the title (it names the intent) and the body are model-authored, so
    both are shown with ``render_text``'s escapes and HTML-escaped inside ``<pre>``, and nothing sits outside it."""
    return _pre(continuation.render_text(f"{title}\n\n{body}"))


class OwnerPublisher:
    """Sends the owner-facing rows that are due to Telegram, once each (see the module docstring)."""

    def __init__(self, *, database: Any, settings: Any, http_client: Any = None, surface_service: Any = None) -> None:
        self._db = database
        self._settings = settings
        self._http = http_client
        self._surface_service = surface_service  # Phase 3a: the card leg; None while unbound
        self._lock = asyncio.Lock()  # one sweep at a time: the stamp is the idempotence, this spares the duplicate send

    def set_surface_service(self, service: Any) -> None:
        """Bind the surface service (main.py, once it exists; the publisher is built first). While it is None the
        card leg is a no-op."""
        self._surface_service = service

    def _due_kinds(self):
        """The rows to push. With automatic approval on, a PROPOSAL only when the sweep leaves it to the owner."""
        held = continuation.owner_held_tools() if auto_approval_on(self._settings) else None
        if held is None:  # off, or nothing is approved while the owner's settings cannot be read
            return ResultInbox.msg_type.in_(PUSHED_KINDS)
        return or_(
            ResultInbox.msg_type.in_((continuation.MSG_REPORT, continuation.MSG_QUESTION)),
            and_(
                ResultInbox.msg_type == continuation.MSG_PROPOSAL,
                ResultInbox.proposal_id.in_(select(IntentionProposal.id).where(IntentionProposal.tool.in_(held))),
            ),
        )

    async def _in_updates(self, row: ResultInbox) -> bool:
        try:
            async with asyncio.timeout(WRITE_TIMEOUT), self._db.session() as session:
                return (
                    await session.scalar(
                        select(OwnerUpdate.id).where(
                            OwnerUpdate.agent_id == row.agent_id, OwnerUpdate.source_key == f"inbox:{row.id}"
                        )
                    )
                    is not None
                )
        except Exception as exc:
            logger.warning("Could not check owner update (%s)", type(exc).__name__)
            return False

    async def push_due(self, limit: int = PUSH_BATCH, *, now: datetime | None = None) -> int:
        """Send up to ``limit`` due rows; the number sent. Stored reports may also settle without Telegram."""
        settings = self._settings
        token = getattr(settings, "telegram_bot_token", "") or ""
        chat = getattr(settings, "companion_chat_enabled", False) is True
        if not continuation.enabled(settings) or not (token or chat or mute_telegram(settings, "report")):
            return 0
        async with self._lock:
            now = now or datetime.now(UTC)
            since = now - timedelta(hours=settings.result_inbox_max_age_hours)
            async with self._db.session() as session:
                routes = []
                if token or mute_telegram(settings, "report"):
                    routes.append(and_(
                        ResultInbox.channel.like("telegram:%"),
                        self._due_kinds() if token else ResultInbox.msg_type == continuation.MSG_REPORT,
                    ))
                if chat:
                    routes.append(and_(ResultInbox.channel.like(continuation.APP_CHANNEL + "%"), self._due_kinds()))
                rows = (
                    (
                        await session.execute(
                            select(ResultInbox)
                            .where(
                                ResultInbox.agent_id == settings.agent_id,
                                ResultInbox.source_kind == continuation.SOURCE_INTENTION_REPORT,
                                or_(*routes),
                                ResultInbox.pushed_at.is_(None),
                                ResultInbox.push_after.is_not(None),
                                ResultInbox.push_after <= now,
                                ResultInbox.created_at > since,
                            )
                            .order_by(ResultInbox.push_after, ResultInbox.id)
                            .limit(limit)
                        )
                    )
                    .scalars()
                    .all()
                )
                proposals, notes = await self._proposals_of(session, rows)
            pushed = 0
            for row in rows:
                proposal = proposals.get(row.proposal_id) if row.proposal_id is not None else None
                note = notes.get(proposal.arrival_id) if proposal is not None else None
                part = await self._push_card(row, proposal, note, now)
                mirrored = False
                if chat and row.msg_type != continuation.MSG_REPORT:
                    mirrored = await self._chat_request(row, proposal, part)
                if row.channel.startswith(continuation.APP_CHANNEL):
                    stored = row.msg_type == continuation.MSG_REPORT and await self._in_updates(row)
                    if not (mirrored or part or stored):
                        continue
                    result, message_id = SENT, None
                elif (
                    row.msg_type == continuation.MSG_REPORT
                    and mute_telegram(settings, "report")
                    and await self._in_updates(row)
                ):
                    result, message_id = SENT, None
                elif token:
                    result, message_id = await self._send(token, row, proposal, note)
                else:
                    continue
                if result == TRANSIENT:
                    break  # an outage is not hammered: the rows stay due for the next sweep
                # Sent, or refused for good: stamped either way (a refusal with no message id), never sent again.
                async with self._db.session() as session:
                    stamped = (
                        await session.execute(
                            update(ResultInbox)
                            .where(ResultInbox.id == row.id, ResultInbox.pushed_at.is_(None))
                            .values(pushed_at=datetime.now(UTC), push_message_id=message_id)
                            .returning(ResultInbox.id)
                            .execution_options(synchronize_session=False)
                        )
                    ).scalar_one_or_none()
                    await session.commit()
                if stamped is not None and result == SENT:
                    pushed += 1
            return pushed

    @staticmethod
    async def _proposals_of(session: Any, rows: list[ResultInbox]) -> tuple[dict[UUID, Any], dict[UUID, str | None]]:
        """The proposals the PROPOSAL rows show, and the notes of their arrivals (the "Nous says" context)."""
        proposal_ids = [r.proposal_id for r in rows if r.msg_type == continuation.MSG_PROPOSAL and r.proposal_id]
        if not proposal_ids:
            return {}, {}
        proposals = {
            p.id: p
            for p in (
                await session.execute(select(IntentionProposal).where(IntentionProposal.id.in_(proposal_ids)))
            ).scalars()
        }
        arrival_ids = {p.arrival_id for p in proposals.values() if p.arrival_id is not None}
        notes: dict[UUID, str | None] = {}
        if arrival_ids:
            notes = dict(
                (
                    await session.execute(
                        select(IntentionArrival.id, IntentionArrival.note).where(IntentionArrival.id.in_(arrival_ids))
                    )
                ).all()
            )
        return proposals, notes

    async def _chat_request(self, row, proposal, part) -> bool:
        """The card owns the alert. Only a goal with a verified chat origin can also add a chat message."""
        try:
            async with self._db.session() as session:
                updates = session.info.get("owner_updates")
                if not updates or not updates.chat or not updates.chat.enabled:
                    return False
                if part and row.channel.startswith(continuation.APP_CHANNEL):
                    title = "Approval needed" if proposal else "Question"
                    await updates.record(
                        f"inbox:{row.id}", title, row.title or title, row.body, kind="warning", notify=False
                    )
                session_id = await session.scalar(
                    select(Goal.chat_offer["session"].astext)
                    .join(GoalSession, GoalSession.goal_id == Goal.id)
                    .join(IntentionArrival, IntentionArrival.root_id == GoalSession.root_id)
                    .where(Goal.agent_id == row.agent_id, IntentionArrival.id == row.arrival_id)
                )
            if not session_id:
                return False
            if row.msg_type == continuation.MSG_PROPOSAL:
                if not proposal or proposal.state != continuation.PROPOSAL_PENDING:
                    return True
                text = f"Your goal needs approval for {proposal.tool}."
            else:
                text = row.body
            parts = [{"type": "text", "text": text + " Open Goals to respond."}] if not part else [part]
            await updates.chat.background(row.agent_id, f"goal-request:{row.id}", parts, session_id)
            return True
        except Exception as exc:
            logger.warning("Could not mirror a goal request (%s)", type(exc).__name__)
            return False

    async def _push_card(self, row: ResultInbox, proposal: Any, note: str | None, now: datetime) -> dict | None:
        """Phase 3a: the companion card of a PROPOSAL or QUESTION row, pushed BEFORE its Telegram send. The card leg
        alerts the phone through FCM (``notify=True``, fixed ``notify_text``) and sends NO ``[companion]`` Telegram
        ping (``telegram_ping=False``): the message ``_send`` posts next IS the Telegram alert, and the fallback when
        FCM is unconfigured. A failure here is a WARNING with the row id and no model text; the row is stamped by the
        Telegram send whatever happened here, so a card is never retried and never blocks the owner's message. A
        replacement push (a transient Telegram failure left the row due) alerts nothing. Off, or with no service
        bound, this does nothing."""
        service = self._surface_service
        if service is None or not continuation.cards_enabled(self._settings):
            return
        if row.msg_type not in (continuation.MSG_PROPOSAL, continuation.MSG_QUESTION):
            return
        try:
            card = await self._card_for(row, proposal, note, now)
            if card is None:
                return
            built, dedup_key, notify_text = card
            sid = await service.push_built(
                built,
                dedup_key=dedup_key,
                notify=True,
                notify_text=notify_text,
                reserved_key_ok=True,
                telegram_ping=False,
            )
            return {"type": "surface", "surface_id": sid, "title": built.title, "kind": built.kind}
        except Exception as exc:  # never the message: it may carry model text
            why = exc.reason if isinstance(exc, CardNotBuilt) else type(exc).__name__  # a fixed word either way
            logger.warning(
                "F099: the companion card of row %s was not pushed (%s)", row.id.hex[:8], why
            )

    async def _card_for(
        self, row: ResultInbox, proposal: Any, note: str | None, now: datetime
    ) -> tuple[Any, str, str] | None:
        """``(built surface, dedup key, notify text)``, or None when there is nothing to ask the owner: exactly what
        ``_payload`` skips for a PROPOSAL (S7: gone, or no longer pending), and for a QUESTION that nothing waits for
        any more (``continuation.question_awaited``) or whose answer window is over. Fixed words only in the notify
        text: the tool is a registered name (the builder checks it) and a short id."""
        settings = self._settings
        async with self._db.session() as session:
            if row.msg_type == continuation.MSG_PROPOSAL:
                if proposal is None or proposal.state != continuation.PROPOSAL_PENDING:
                    return None
                if proposal.deadline is None or proposal.deadline <= now:
                    return None
                built = intention_proposal(
                    proposal_id=proposal.id,
                    root_id=proposal.root_id,
                    arrival_id=proposal.arrival_id,
                    tool=proposal.tool,
                    deadline=proposal.deadline,
                    intent=await self._root_intent(session, proposal.root_id),
                    rationale=proposal.rationale,
                    arguments=proposal.arguments,
                    note=note,
                    line=continuation.proposal_line(proposal.tool, settings),
                    trace_id=await self._trace_of(session, proposal.arrival_id),
                    now=now,
                )
                notify_text = f"Approval needed {continuation.short_id(proposal.id)}: {proposal.tool}"
                if (words := continuation.ask_words(proposal.tool, proposal.arguments)) is not None:
                    notify_text = f"{words.lead} {continuation.short_id(proposal.id)}"
                return built, proposal_key(proposal.id), notify_text
            if row.arrival_id is None:
                return None
            if not await continuation.question_awaited(
                session, settings.agent_id, row.source_id, settings=settings, now=now
            ):
                return None
            window = timedelta(hours=float(settings.intention_proposal_ttl_hours))
            deadline = continuation.question_window_start(row) + window
            if deadline <= now:
                return None
            arrival = (
                await session.execute(
                    select(IntentionArrival.root_id, IntentionArrival.decision_record_id).where(
                        IntentionArrival.agent_id == settings.agent_id, IntentionArrival.id == row.arrival_id
                    )
                )
            ).first()
            if arrival is None:
                return None
            built = intention_question(
                question_id=row.source_id,
                root_id=arrival.root_id,
                arrival_id=row.arrival_id,
                question=row.body,
                intent=await self._root_intent(session, arrival.root_id),
                deadline=deadline,
                trace_id=str(arrival.decision_record_id) if arrival.decision_record_id else None,
                now=now,
            )
            return built, question_key(row.source_id), "Question from Nous"

    async def _root_intent(self, session: Any, root_id: UUID) -> str:
        intent = (
            await session.execute(
                select(Intention.intent).where(Intention.agent_id == self._settings.agent_id, Intention.id == root_id)
            )
        ).scalar_one_or_none()
        return intent or ""

    async def _trace_of(self, session: Any, arrival_id: UUID | None) -> str | None:
        if arrival_id is None:
            return None
        record = (
            await session.execute(
                select(IntentionArrival.decision_record_id).where(
                    IntentionArrival.agent_id == self._settings.agent_id, IntentionArrival.id == arrival_id
                )
            )
        ).scalar_one_or_none()
        return str(record) if record else None

    def _payload(self, row: ResultInbox, chat_id: str, proposal: Any, note: str | None) -> dict[str, Any] | None:
        """The sendMessage body of ``row``, or None when there is nothing to send (a PROPOSAL whose proposal is
        gone or no longer pending: its buttons would approve nothing). The card leg (``_card_for``) skips the same."""
        if row.msg_type == continuation.MSG_PROPOSAL:
            if proposal is None or proposal.state != continuation.PROPOSAL_PENDING:
                return None
            return {
                "chat_id": chat_id,
                "text": render_proposal_html(proposal, note, continuation.proposal_line(proposal.tool, self._settings)),
                "parse_mode": "HTML",
                "reply_markup": proposal_keyboard(proposal.id, proposal.tool, proposal.arguments),
            }
        # The body gets the room the title leaves, so its [truncated] marker survives the Telegram cut.
        if row.msg_type == continuation.MSG_QUESTION:
            # Counted as Telegram counts (UTF-16 units of the escaped text, like the stage-time caps). 60 covers the
            # 48 fixed characters of render_question_html (its header and its closing line), counted after parsing.
            title = continuation.render_text(row.title)
            room = max(100, TELEGRAM_TEXT_MAX - continuation.utf16_units(title) - 60)
            body = continuation.clip_body(row.body, self._settings, limit=room)
            body = continuation.clip_shown(body, room, marker="\n[truncated]")
            return {
                "chat_id": chat_id,
                "text": render_question_html(title, body),
                "parse_mode": "HTML",
                "reply_markup": QUESTION_MARKUP,
            }
        # A REPORT, counted as the QUESTION is: 2 covers the blank line between the title and the body.
        title = continuation.render_text(row.title)
        room = max(100, TELEGRAM_TEXT_MAX - continuation.utf16_units(title) - 2)
        body = continuation.clip_body(row.body, self._settings, limit=room)  # carry-over 7, C20: the store's one clip
        body = continuation.clip_shown(body, room, marker="\n[truncated]")
        return {"chat_id": chat_id, "text": render_report_html(title, body), "parse_mode": "HTML"}

    async def _send(
        self, token: str, row: ResultInbox, proposal: Any = None, note: str | None = None
    ) -> tuple[str, int | None]:
        """One sendMessage. ``(result, message_id)``: SENT; REFUSED for HTTP 400 or 403, for a row with no chat id,
        or for a PROPOSAL with nothing left to approve (never sent); TRANSIENT for an exception or any other failed
        status (401, 404, 429, 5xx...). The URL carries the bot token, so nothing here logs it, the response, or a
        traceback: a failure names the row and the exception class or the status only."""
        chat_id = row.channel.split(":", 1)[1]
        if not chat_id:
            logger.warning("F099: row %s has no Telegram chat id; it is not pushed", row.id.hex[:8])
            return REFUSED, None
        payload = self._payload(row, chat_id, proposal, note)
        if payload is None:
            logger.info("F099: proposal row %s has nothing left to approve; it is not pushed", row.id.hex[:8])
            return REFUSED, None
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            if self._http is not None:
                response = await self._http.post(url, json=payload, timeout=10)
            else:
                async with httpx.AsyncClient() as client:
                    response = await client.post(url, json=payload, timeout=10)
        except Exception as exc:
            logger.warning("F099: the Telegram push of row %s failed (%s)", row.id.hex[:8], type(exc).__name__)
            return TRANSIENT, None
        status = response.status_code
        if status in REFUSED_STATUSES:
            logger.warning(
                "F099: the Telegram push of row %s was refused (HTTP %s); it is not retried", row.id.hex[:8], status
            )
            return REFUSED, None
        if status >= 400:
            logger.warning("F099: the Telegram push of row %s failed (HTTP %s); it stays due", row.id.hex[:8], status)
            return TRANSIENT, None
        try:
            return SENT, int(response.json()["result"]["message_id"])
        except Exception:
            return SENT, None  # sent, but the id could not be read: still stamped, so it is not sent twice
