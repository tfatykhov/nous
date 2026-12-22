# Companion chat: the client format

For someone who writes a client (web or Android) for the owner's chat. The owner's private Telegram chat and the
companion app are one conversation: both read and write the same messages. Server code: `nous/api/owner_chat.py`;
the routes are in [rest-api.md](rest-api.md) (`/conversation/*`).

## The switch

`NOUS_COMPANION_CHAT_ENABLED` (default off). Every route needs the owner's or the login proxy's secret: 403
`{"error": "forbidden"}` without one, whatever the switch says. Off, every `/conversation` route then answers 404
`CHAT_OFF` and no message is kept. On, messages are kept for a year. All other errors have the shape
`{"error": {"code", "message"}}`.

## The message

| Field | Meaning |
|---|---|
| `id` | Whole number (up to 64 bits). Messages are ordered by it. |
| `role` | `user`, `assistant` or `new` (a "new chat" marker with no parts). `result` (the result of background work, with parts like any other message) is reserved; the server does not send it yet. |
| `origin` | `telegram` or `companion`: where it was written. A reply has the origin of the message it answers. |
| `status` | `done`, `running`, `stopped`, `failed` or `interrupted` (a reply that was cut off, for example by a restart). |
| `reply_to` | On a reply, the `id` of the message it answers; else null. |
| `client_id` | On a user message, the `client_id` it was sent with; null when there was none. |
| `session` | The id of the session it belongs to; null on a `new` marker. |
| `at` | When the message was accepted (ISO 8601 with an offset). A reply has the time of its question, also when it had to wait. |
| `activity` | While `status` is `running`: `{"state": "waiting" \| "thinking" \| "writing" \| "tool", "tool"?: name}` (`tool` only for state `tool`); else null. |
| `parts` | The message itself, in reading order. |

Every field is always there; one without a value is null, and `parts` may be empty. A reply that breaks off (`stopped`,
`failed`, `interrupted`) keeps the parts it had, up to the last few seconds. A "new chat" marker, and a reply with a
card that was closed since:

```json
{"id": 40, "role": "new", "origin": "telegram", "status": "done", "reply_to": null, "client_id": null,
 "session": null, "at": "2026-01-05T09:00:00+00:00", "activity": null, "parts": []}
{"id": 42, "role": "assistant", "origin": "companion", "status": "done", "reply_to": 41, "client_id": null,
 "session": "5f0c...", "at": "2026-01-05T09:00:04+00:00", "activity": null, "parts": [
  {"type": "text", "text": "Here is the week:"},
  {"type": "surface", "surface_id": "nous:chat:micro_app:ab12cd", "title": "Week 2", "kind": "micro_app",
   "state": "closed", "message": "This was answered or closed."}]}
```

Parts, each with a `type`:

- `{"type": "text", "text": string}`
- `{"type": "surface", "surface_id", "title", "kind", "state", "message"?}`: a card or app the reply showed.
  `state` is `open`, or `closed` with `message`, a plain sentence to show in its place.

Rules for parts:

- Parts are only added at the end and keep their position, so the position in `parts` is the identity of a part.
- The last text part of a running reply grows. Replace what you hold for the part with what you read.
- A part of a type you do not know: show one plain line for it. A surface part without `state` counts as open.
- Only a message with status `running` can still change. In any other message one thing can: the `state` of a card or
  app is as it was when the page was read. While the chat is on the screen, the card stream (`/a2ui/stream`) says when
  one is closed. A card that is replaced is deleted and made again with the same id at once, which is not a close.

A text is Markdown: headings, bold, italic, code, code blocks, flat bullet and numbered lists, and links. Tables in a
reply are turned into lists before a client gets them.

## Newer servers and older clients

The format only grows: nothing is renamed or removed. Fields and values are added, so an old client must not break on
them:

- Ignore any field you do not know. `rev` is a text with no meaning for a client: only give it back as `seen`.
- Show an unknown `role` or `origin` as a plain message, an unknown `status` as a finished one, and an unknown activity
  `state` as "working".
- A route that answers 404 without the code `CHAT_OFF`, or 405, does not exist on that server: hide what needs it.

## Reading

`GET /conversation/messages` with `before`, `after` (a message id), `limit` and `seen`. `limit` of 0 or below counts
as 1; above 100 counts as 100. An id or limit that is not a whole number, or beyond 64 bits, is 400 `BAD_REQUEST`.
Answer: `{"rev", "reset", "more", "messages"}`. Without `after` the messages are the newest page (or those below
`before`), oldest first. With `after` they are the oldest messages above it, in rising order, up to `limit`; `more`
true means there are further ones.

Ids become visible in rising order: a client that has seen an id never misses a lower one that appears later, so the
highest id you hold is a safe place to read on from.

The loop, while the chat is on the screen:

1. First read, with no parameters: the newest page (50 messages). Keep its `rev` as `seen`. `more` true: older messages
   exist.
2. Next read: `seen`, and `after` = the highest `id` you hold (0 for an empty chat), or one below the lowest `id` of a
   message you hold as `running`, whichever is lower. Put each message in its place by `id`, replacing one you hold.
3. When nothing has changed since `seen`, that read waits up to 20 seconds for a change and then answers with the same
   `rev`. While a reply is being written, each answer takes 0.3 seconds, up to 2 seconds for a very long one, so a
   client asks a few times a second at most. Set the client's read timeout above 25 seconds.
4. `more` true on a read with `after`: read the further pages at once, with `after` = the highest `id` of the last
   answer and without `seen`; a read without `seen` never waits. When the last page is in, the `rev` of the first page
   becomes `seen`: what changed meanwhile is then read at once. If a page fails, keep the old `seen` and go to step 2.
5. `reset` true: drop what you hold and use this answer, the newest page, as a first read (`more` then means older
   messages). The server does not send it for a restart, but may send it at any time for another reason.
6. 404 `CHAT_OFF`: stop and show that the chat is off. 403, or an answer that is not JSON (a login page in between):
   stop and say that the owner has to sign in again.
7. Connection lost, a timeout, 5xx or a server restart: wait a moment (a second or two, growing) and read again with
   the same `seen`. After a restart no message stays `running`: a reply that was cut off reads as `interrupted`.
8. Stop the loop when the chat is not on the screen; start again at step 1 when it is.

```
page = GET(); held = merge({}, page); seen = page.rev
while on_screen:
    after = min(max(held.ids, default 0), min(running.ids) - 1)       # no min when nothing runs
    try:
        page = GET(after=after, seen=seen); rev = page.rev
        if page.reset: held = {}
        held = merge(held, page)
        while page.more and not page.reset:
            page = GET(after=highest id of page); held = merge(held, page)
        seen = rev
    except (connection error, timeout, 5xx): sleep(backoff)           # seen stays as it was
    except (404 CHAT_OFF, 403, not JSON): break
```

Older messages: `GET` with `before` = the lowest `id` you hold. If such a page brings a message that is `running`, leave
`seen` out of the next read once.

## Sending

`POST /conversation/messages` with `{"text": string, "client_id"?: string}`. `client_id` is a string of 1 to 64
characters that the client makes up for each message (a UUID is fine). A repeated send with the same `client_id` is
the same message and gets the same answer, for as long as the message is kept.

- 202 `{"id"}`: the id of the reply being made, which is also the one to stop. It runs on the server whether or not the
  page stays open.
- 202 `{"new": true}`: the text was `/new`; a new chat starts.
- No answer (lost connection, timeout), 429 or 5xx: send again with the same `client_id`. Nothing is sent twice.
- Any other 4xx is final: do not send again; its `message` can be shown to the owner.

## Stop and new chat

- `POST /conversation/messages/{id}/stop`: 200 `{"ok": true}`, also for a reply that is finished or unknown. 409
  `TELEGRAM_REPLY` for a reply being written for Telegram, which the app cannot stop: do not offer Stop for a reply
  whose `origin` is `telegram`.
- `POST /conversation/new`: 202 `{"ok": true}`. It counts at once: a reply that is running or waiting still finishes, and
  the next message starts a new session without waiting for it.

## Errors

| Status | Code | Meaning |
|---|---|---|
| 400 | `BAD_REQUEST` | No text or only blanks, a `client_id` that is not 1 to 64 characters, or `before`, `after`, `limit` not a whole number (or beyond 64 bits). |
| 403 | `forbidden` (`{"error": "forbidden"}`) | No valid secret. |
| 404 | `CHAT_OFF` | The chat is switched off. |
| 409 | `TELEGRAM_REPLY` | Stop: the reply is being written for Telegram. |
| 413 | `TOO_LONG` | The text is over 32,000 characters (Unicode code points). |
| 415 | none (`{"error": "Content-Type must be application/json"}`) | A call with only the proxy's secret that is not `application/json`. |
| 422 | `TELEGRAM_ONLY` | A command only the Telegram bot runs (`/start`, `/debug`, `/identity`, `/goal`, ...). |
| 429 | `BUSY` | Four replies are already running or waiting. Send again when one of them has ended. |
| 503 | `NOT_SAVED` | The message could not be saved; nothing was sent. Send again with the same `client_id`. |
