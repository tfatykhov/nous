"""Server-issued memory question and its read-only result."""

from nous.brain.continuation import card_text

from ..dsl import Button, Column, Surface, Text, TextField, event
from .intention_cards import fence

PREFIX = "night-question:"
TITLE = "Nous has a question"


def build(q, link, remaining):
    sid = str(q.id)
    card = Surface(
        kind="night_question",
        origin="memory",
        title=TITLE,
        priority=2,
        allowed_actions=["memory.answer", "memory.skip"],
        expires_in=remaining,
    )
    card.data({"question_id": sid, "answer": ""})
    card.add(
        Column("root", children=["header", "question", "note", "field", "send", "skip"], align="stretch"),
        Text("header", "## " + TITLE),
        Text("question", fence(card_text(q.question, 600))),
        Text("note", fence(card_text(f"{link.dep_date.date()}  {link.dependent}", 4020)), variant="caption"),
        TextField("field", label="Your answer", value={"path": "/answer"}, variant="longText"),
        Button(
            "send",
            child="send_l",
            variant="primary",
            action=event("memory.answer", {"questionId": sid, "text": {"path": "/answer"}}),
        ),
        Text("send_l", "Answer"),
        Button("skip", child="skip_l", action=event("memory.skip", {"questionId": sid})),
        Text("skip_l", "Skip"),
    )
    return card.build()


def receipt(state, note):
    message = "I did not understand that, nothing was changed."
    if state == "changed":
        message = fence(card_text(f"Noted: {note}", 4020))
    elif state == "same":
        message = "Kept as it was."
    card = Surface(kind="night_question", origin="memory", title=TITLE)
    card.add(Column("root", children=["result"]), Text("result", message))
    return card.build()
